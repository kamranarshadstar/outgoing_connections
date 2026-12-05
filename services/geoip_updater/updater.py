"""GeoIP Updater (geoip-updater).

Keeps the local `.mmdb` databases used by the Enricher Worker up to date on a
schedule. Sources are declared in GEOIP_SOURCES_FILE (JSON, bind-mounted):

  type "npm"  - an npm package (e.g. the wp-statistics/geo builds published as
                `geolite2-city` / `dbip-city-lite`, the same files jsDelivr
                serves). The latest version is resolved from the registry, the
                tarball is verified against the registry's sha512 `integrity`,
                and is only downloaded when the version changed.
  type "url"  - a plain URL (.mmdb, .mmdb.gz, .tar.gz/.tgz). Supports
                {year}/{month} templating with fallback to previous months
                (DB-IP monthly files), conditional GET (ETag/Last-Modified) and
                optional HTTP basic auth from env vars (MaxMind).

Every candidate is validated before it goes live: it must open as an MMDB,
answer a probe lookup containing `expect_key`, and must not be an older build
than the file it replaces. Files are swapped with an atomic rename, so the
Enricher Worker (which hot-reloads on change) never sees a partial file.

Status for each source is written to <GEOIP_DIR>/.geoip-state.json.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import logging
import os
import random
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import maxminddb

from routing_common.config import env_float, env_int, env_str
from routing_common.runtime import Stopper, heartbeat, setup_logging

log = logging.getLogger("geoip-updater")

GEOIP_DIR = Path(env_str("GEOIP_DIR", "/data/geoip"))
SOURCES_FILE = Path(env_str("GEOIP_SOURCES_FILE", "/config/geoip-sources.json"))
INTERVAL_HOURS = env_float("GEOIP_UPDATE_INTERVAL_HOURS", 12)
JITTER_MINUTES = env_float("GEOIP_UPDATE_JITTER_MINUTES", 15)
MAX_DOWNLOAD_BYTES = env_int("GEOIP_MAX_DOWNLOAD_MB", 512) * 1024 * 1024
MAX_MMDB_BYTES = env_int("GEOIP_MAX_MMDB_MB", 1024) * 1024 * 1024
HTTP_TIMEOUT = env_float("GEOIP_HTTP_TIMEOUT", 60)
STATE_FILE_NAME = ".geoip-state.json"
# The Web UI's "Check now" button creates this file on the shared control volume
TRIGGER_FILE = Path(env_str("GEOIP_TRIGGER_FILE", "/control/geoip-update-request"))
PROGRESS_FILE = Path(env_str("GEOIP_PROGRESS_FILE", str(TRIGGER_FILE.parent / "geoip-progress.json")))
TRIGGER_POLL_SECONDS = 2


class Progress:
    """Live status of the current update pass, read by the Web UI dashboard.

    Written atomically to the shared control volume. Failing to write it
    (e.g. `--once` without /control) never affects the update itself.
    """

    def __init__(self, path: Path | None = PROGRESS_FILE):
        self.path = path
        self.data: dict = {}
        self._last_write = 0.0
        self._warned = False

    def start(self, trigger: str, names: list[str]) -> None:
        self.data = {"state": "running", "trigger": trigger, "started_at": _now(), "finished_at": None,
                     "sources": [{"name": n, "status": "queued", "detail": None} for n in names]}
        self.write()

    def source(self, name: str, status: str, detail: str | None = None, throttle: bool = False) -> None:
        for s in self.data.get("sources", []):
            if s["name"] == name:
                s["status"], s["detail"] = status, detail
        self.write(throttle)

    def finish(self) -> None:
        if self.data:
            self.data["state"] = "done"
            self.data["finished_at"] = _now()
            self.write()

    def write(self, throttle: bool = False) -> None:
        if self.path is None or (throttle and time.monotonic() - self._last_write < 0.5):
            return
        self._last_write = time.monotonic()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".progress-")
            with os.fdopen(fd, "w") as fh:
                json.dump(self.data, fh)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
        except OSError as exc:
            if not self._warned:
                log.warning("cannot write progress file %s: %s", self.path, exc)
                self._warned = True


def _mb(n: int) -> str:
    return f"{n / 2**20:.1f} MB"


def _reporter(progress: "Progress | None", name: str):
    def report(status: str, detail: str | None = None, throttle: bool = False) -> None:
        if progress is not None:
            progress.source(name, status, detail, throttle)
    return report
USER_AGENT = "geoip-updater/1.0"


class SourceError(Exception):
    pass


class NotModified(Exception):
    pass


@dataclass
class Source:
    name: str
    type: str
    dest: str
    expect_key: str
    enabled: bool = True
    package: str | None = None
    member: str | None = None
    url: str | None = None
    months_back: int = 2
    auth_env: tuple[str, str] | None = None
    probe_ip: str = "8.8.8.8"
    max_age_days: float | None = None
    licence: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "Source":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        if known.get("auth_env"):
            known["auth_env"] = tuple(known["auth_env"])
        src = cls(**known)
        if src.type not in ("npm", "url"):
            raise ValueError(f"{src.name}: unknown type {src.type!r}")
        if src.type == "npm" and not src.package:
            raise ValueError(f"{src.name}: npm source needs 'package'")
        if src.type == "url" and not src.url:
            raise ValueError(f"{src.name}: url source needs 'url'")
        dest = Path(src.dest)
        if dest.is_absolute() or ".." in dest.parts or dest.suffix != ".mmdb":
            raise ValueError(f"{src.name}: dest must be a relative path ending in .mmdb")
        return src


def load_config(path: Path) -> tuple[list[Source], str]:
    cfg = json.loads(path.read_text())
    registry = cfg.get("npm_registry", "https://registry.npmjs.org").rstrip("/")
    return [Source.from_dict(s) for s in cfg["sources"]], registry


# --------------------------------------------------------------- HTTP ------
def _request(url: str, headers: dict | None = None) -> urllib.request.Request:
    h = {"User-Agent": USER_AGENT}
    h.update(headers or {})
    return urllib.request.Request(url, headers=h)


def fetch_json(url: str) -> dict:
    with urllib.request.urlopen(_request(url, {"Accept": "application/json"}), timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read(5 * 1024 * 1024))


def download(url: str, dest: Path, headers: dict | None = None, on_progress=None) -> dict:
    """Stream url to dest (size-capped). Returns response headers. Raises NotModified on 304.

    on_progress(bytes_so_far, total_or_None) is called after every chunk."""
    try:
        resp = urllib.request.urlopen(_request(url, headers), timeout=HTTP_TIMEOUT)
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            raise NotModified() from exc
        raise
    length = resp.headers.get("Content-Length")
    expected = int(length) if length and length.isdigit() else None
    with resp, open(dest, "wb") as out:
        total = 0
        while chunk := resp.read(256 * 1024):
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise SourceError(f"download exceeds {MAX_DOWNLOAD_BYTES // 2**20} MiB")
            out.write(chunk)
            heartbeat()
            if on_progress:
                on_progress(total, expected)
        return dict(resp.headers.items())


def verify_integrity(path: Path, integrity: str | None) -> None:
    """Verify an npm Subresource-Integrity string (sha512-<base64>)."""
    if not integrity:
        raise SourceError("registry returned no integrity hash")
    algo, _, expected = integrity.split()[0].partition("-")
    if algo not in ("sha512", "sha384", "sha256"):
        raise SourceError(f"unsupported integrity algorithm {algo}")
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    if base64.b64encode(h.digest()).decode() != expected:
        raise SourceError("integrity check failed (tarball does not match registry hash)")


# ---------------------------------------------------------- unpacking ------
def _copy_capped(src, out_path: Path) -> None:
    with open(out_path, "wb") as out:
        total = 0
        while chunk := src.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_MMDB_BYTES:
                raise SourceError(f"database exceeds {MAX_MMDB_BYTES // 2**20} MiB when unpacked")
            out.write(chunk)


def extract_mmdb(archive: Path, name_hint: str, member: str | None, out_path: Path) -> None:
    """Turn a downloaded .tgz/.tar.gz/.gz/.mmdb into a plain .mmdb at out_path.

    Tar members are read individually (never extractall), so archive paths
    cannot escape the target directory.
    """
    hint = name_hint.lower()
    if hint.endswith((".tgz", ".tar.gz")) or tarfile.is_tarfile(archive):
        with tarfile.open(archive, "r:*") as tar:
            if member:
                info = tar.getmember(member)
            else:
                cands = [m for m in tar.getmembers() if m.isfile() and m.name.endswith((".mmdb", ".mmdb.gz"))]
                if len(cands) != 1:
                    raise SourceError(f"archive has {len(cands)} .mmdb candidates; set 'member'")
                info = cands[0]
            if not info.isfile():
                raise SourceError(f"{info.name} is not a regular file")
            fh = tar.extractfile(info)
            if info.name.endswith(".gz"):
                fh = gzip.GzipFile(fileobj=fh)
            _copy_capped(fh, out_path)
        return
    with open(archive, "rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b":
        with gzip.open(archive, "rb") as fh:
            _copy_capped(fh, out_path)
    else:
        shutil.copyfile(archive, out_path)


def validate_mmdb(path: Path, src: Source) -> dict:
    try:
        reader = maxminddb.open_database(str(path), maxminddb.MODE_FILE)
    except Exception as exc:  # noqa: BLE001
        raise SourceError(f"not a valid MMDB: {exc}") from exc
    try:
        meta = reader.metadata()
        record = reader.get(src.probe_ip)
        if not isinstance(record, dict) or not _has_key(record, src.expect_key):
            raise SourceError(f"probe lookup {src.probe_ip} has no '{src.expect_key}' field")
        return {"database_type": meta.database_type, "build_epoch": int(meta.build_epoch),
                "node_count": meta.node_count}
    finally:
        reader.close()


def _has_key(record: dict, key: str) -> bool:
    return key in record or key in (record.get("traits") or {})


def current_build(path: Path) -> int | None:
    if not path.exists():
        return None
    try:
        with maxminddb.open_database(str(path), maxminddb.MODE_FILE) as r:
            return int(r.metadata().build_epoch)
    except Exception:  # noqa: BLE001  (corrupt existing file -> replace it)
        return None


# ----------------------------------------------------------- per source ----
def month_candidates(template: str, months_back: int, today: date | None = None) -> list[str]:
    """Render {year}/{month} for this month and up to `months_back` earlier ones."""
    if "{year}" not in template and "{month}" not in template:
        return [template]
    today = today or datetime.now(timezone.utc).date()
    y, m = today.year, today.month
    out = []
    for _ in range(months_back + 1):
        out.append(template.format(year=f"{y:04d}", month=f"{m:02d}"))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out


def update_source(src: Source, registry: str, state: dict, root: Path = GEOIP_DIR,
                  report=lambda *a, **k: None) -> str:
    """Bring one source up to date. Returns 'updated' or 'unchanged'.

    report(status, detail=None, throttle=False) receives live progress."""
    dest = root / src.dest

    def downloaded(n: int, total: int | None) -> None:
        detail = f"{_mb(n)} of {_mb(total)} ({n * 100 // total}%)" if total else _mb(n)
        report("downloading", detail, throttle=True)

    dest.parent.mkdir(parents=True, exist_ok=True)
    st = state.setdefault(src.name, {})
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".geoip-") as tmpdir:
        tmp = Path(tmpdir)
        download_path = tmp / "download"
        meta: dict = {}

        if src.type == "npm":
            report("checking", f"latest version of {src.package}")
            pkg = urllib.parse.quote(src.package, safe="@")
            info = fetch_json(f"{registry}/{pkg.replace('/', '%2F')}/latest")
            version = info["version"]
            if st.get("version") == version and dest.exists():
                return "unchanged"
            tarball = info["dist"]["tarball"]
            log.info("%s: downloading %s@%s", src.name, src.package, version)
            report("downloading", f"{src.package}@{version}")
            download(tarball, download_path, on_progress=downloaded)
            report("verifying", "registry integrity hash")
            verify_integrity(download_path, info["dist"].get("integrity"))
            meta = {"version": version, "url": tarball}
            name_hint = tarball
        else:
            headers = {}
            if src.auth_env:
                user, pw = (os.environ.get(v, "") for v in src.auth_env)
                if not (user and pw):
                    raise SourceError(f"credentials {src.auth_env} not set")
                headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
            last_err: Exception | None = None
            cands = month_candidates(src.url, src.months_back)
            if dest.exists() and st.get("url") in cands:
                # never fall back past the month we already hold
                cands = cands[: cands.index(st["url"]) + 1]
            for url in cands:
                h = dict(headers)
                if dest.exists() and st.get("url") == url:
                    if st.get("etag"):
                        h["If-None-Match"] = st["etag"]
                    if st.get("last_modified"):
                        h["If-Modified-Since"] = st["last_modified"]
                try:
                    log.info("%s: fetching %s", src.name, _redact(url))
                    report("checking", urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
                    resp_headers = download(url, download_path, h, on_progress=downloaded)
                except NotModified:
                    return "unchanged"
                except urllib.error.HTTPError as exc:
                    last_err = exc
                    if exc.code == 404:
                        continue  # not published yet: try previous month
                    raise
                meta = {"url": url, "etag": resp_headers.get("ETag"),
                        "last_modified": resp_headers.get("Last-Modified")}
                name_hint = urllib.parse.urlparse(url).path
                break
            else:
                raise SourceError(f"no candidate URL available ({last_err})")

        candidate = tmp / (dest.name + ".part")
        report("verifying", "unpacking and test lookup")
        extract_mmdb(download_path, name_hint, src.member, candidate)
        info = validate_mmdb(candidate, src)
        existing = current_build(dest)
        if existing is not None and info["build_epoch"] < existing:
            raise SourceError(f"refusing downgrade: build {info['build_epoch']} < current {existing}")
        if existing is not None and info["build_epoch"] == existing and dest.exists():
            st.update(meta)  # same build re-published; remember version/etag
            return "unchanged"
        report("installing", dest.name)
        os.chmod(candidate, 0o644)
        with open(candidate, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(candidate, dest)  # atomic swap; readers keep their old mmap
        st.update(meta)
        st.update(info)
        st["sha256"] = _sha256(dest)
        st["updated_at"] = _now()
        log.info("%s: installed %s (%s, built %s)", src.name, dest, info["database_type"],
                 datetime.fromtimestamp(info["build_epoch"], timezone.utc).date())
        return "updated"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _redact(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.hostname or "", p.path, "", ""))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state(root: Path) -> dict:
    try:
        return json.loads((root / STATE_FILE_NAME).read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(root: Path, state: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".state-")
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, root / STATE_FILE_NAME)


def run_once(root: Path = GEOIP_DIR, sources_file: Path = SOURCES_FILE,
             progress: Progress | None = None, trigger: str = "schedule") -> bool:
    """One update pass over all enabled sources. Returns True if all succeeded."""
    sources, registry = load_config(sources_file)
    root.mkdir(parents=True, exist_ok=True)
    state = load_state(root)
    ok = True
    if progress is not None:
        progress.start(trigger, [s.name for s in sources if s.enabled])
    for src in sources:
        if not src.enabled:
            continue
        report = _reporter(progress, src.name)
        st = state.setdefault(src.name, {})
        st["dest"] = src.dest
        st["checked_at"] = _now()
        try:
            result = update_source(src, registry, state, root, report)
            st["last_result"] = result
            st.pop("last_error", None)
            current = st.get("version") or st.get("url", "").rsplit("/", 1)[-1]
            if result == "unchanged":
                log.info("%s: up to date (%s)", src.name, current)
                report("up to date", current)
            else:
                built = datetime.fromtimestamp(st["build_epoch"], timezone.utc).date()
                report("updated", f"{current}, built {built}")
        except Exception as exc:  # noqa: BLE001 - one bad source must not stop the others
            ok = False
            st["last_result"] = "error"
            st["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
            level = logging.WARNING if (root / src.dest).exists() else logging.ERROR
            log.log(level, "%s: update failed, keeping existing file: %s", src.name, st["last_error"])
            report("error", st["last_error"])
        if src.max_age_days and st.get("build_epoch"):
            age = (time.time() - st["build_epoch"]) / 86400
            st["age_days"] = round(age, 1)
            if age > src.max_age_days:
                log.warning("%s: database is %.0f days old (max_age_days=%s)", src.name, age, src.max_age_days)
        save_state(root, state)
        heartbeat()
    if progress is not None:
        progress.finish()
    return ok


def consume_trigger() -> bool:
    try:
        TRIGGER_FILE.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("cannot read trigger file %s: %s", TRIGGER_FILE, exc)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Scheduled .mmdb updater")
    parser.add_argument("--once", action="store_true", help="run a single update pass and exit")
    args = parser.parse_args()
    setup_logging("geoip-updater")

    if args.once:
        return 0 if run_once() else 1

    stopper = Stopper()
    progress = Progress()
    trigger = "startup"
    log.info("geoip-updater started (dir=%s, sources=%s, every %sh)", GEOIP_DIR, SOURCES_FILE, INTERVAL_HOURS)
    while not stopper.stopped:
        consume_trigger()  # a request made while we were down is served by this pass
        try:
            run_once(progress=progress, trigger=trigger)
        except Exception as exc:  # noqa: BLE001 - e.g. malformed sources file
            log.error("update pass failed: %s", exc)
            if progress.data.get("state") != "running":  # failed before the pass started
                progress.start(trigger, [])
            progress.data["error"] = f"{type(exc).__name__}: {exc}"[:300]
            progress.finish()
        trigger = "schedule"
        heartbeat()
        delay = INTERVAL_HOURS * 3600 + random.uniform(0, JITTER_MINUTES * 60)
        log.info("next check in %.1fh", delay / 3600)
        deadline = time.monotonic() + delay
        while not stopper.stopped and time.monotonic() < deadline:
            heartbeat()  # keep healthcheck green while idle
            if consume_trigger():
                log.info("update requested from the Web UI")
                trigger = "web-ui"
                progress.start(trigger, [])  # show "running" at once, before sources load
                break
            stopper.wait(min(TRIGGER_POLL_SECONDS, max(0, deadline - time.monotonic())))
    log.info("shutting down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
