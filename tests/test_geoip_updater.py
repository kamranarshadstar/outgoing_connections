"""geoip-updater: packaging formats, integrity, validation, scheduling helpers.

Uses file:// URLs (urllib supports them) and a fake npm registry directory,
so no network access is needed.
"""
import base64
import gzip
import hashlib
import io
import json
import tarfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from datetime import date
from pathlib import Path

import pytest
from mmdb_writer import MMDBWriter
from netaddr import IPSet

import updater


def make_mmdb(path: Path, record: dict, db_type: str, build_epoch: int | None = None) -> bytes:
    w = MMDBWriter(ip_version=6, database_type=db_type, ipv4_compatible=True)
    w.insert_network(IPSet(["8.8.8.0/24"]), record)
    if build_epoch is None:
        w.to_db_file(str(path))
    else:  # mmdb_writer stamps build_epoch from time.time()
        with mock.patch("mmdb_writer.time.time", return_value=build_epoch):
            w.to_db_file(str(path))
    return path.read_bytes()


def tgz(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def sri(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "heartbeat", lambda: None)
    root = tmp_path / "geoip"
    reg = tmp_path / "registry"
    reg.mkdir()
    return root, reg, tmp_path


def publish_npm(reg: Path, tmp: Path, pkg: str, version: str, mmdb: bytes, integrity: str | None = None):
    tarball = tmp / f"{pkg}-{version}.tgz"
    data = tgz({"package/README.md": b"x", "package/GeoLite2-City.mmdb.gz": gzip.compress(mmdb)})
    tarball.write_bytes(data)
    (reg / pkg).mkdir(exist_ok=True)
    (reg / pkg / "latest").write_text(json.dumps({
        "version": version,
        "dist": {"tarball": tarball.as_uri(), "integrity": integrity or sri(data)}}))


CITY_SRC = dict(name="city", type="npm", package="geolite2-city",
                member="package/GeoLite2-City.mmdb.gz",
                dest="wp-statistics/geo/GeoLite2-City.mmdb", expect_key="country")


def test_npm_install_then_unchanged_then_update(env):
    root, reg, tmp = env
    src = updater.Source.from_dict(CITY_SRC)
    city = make_mmdb(tmp / "c1.mmdb", {"country": {"iso_code": "US"}}, "GeoLite2-City", 1_700_000_000)
    publish_npm(reg, tmp, "geolite2-city", "1.0.1", city)
    state: dict = {}
    assert updater.update_source(src, reg.as_uri(), state, root) == "updated"
    dest = root / src.dest
    assert dest.read_bytes() == city and state["city"]["version"] == "1.0.1"

    # same version -> nothing downloaded
    assert updater.update_source(src, reg.as_uri(), state, root) == "unchanged"

    city2 = make_mmdb(tmp / "c2.mmdb", {"country": {"iso_code": "DE"}}, "GeoLite2-City", 1_700_100_000)
    publish_npm(reg, tmp, "geolite2-city", "1.0.2", city2)
    assert updater.update_source(src, reg.as_uri(), state, root) == "updated"
    assert dest.read_bytes() == city2
    assert not list(dest.parent.glob(".geoip-*"))  # temp dirs cleaned up


def test_npm_integrity_mismatch_keeps_existing(env):
    root, reg, tmp = env
    src = updater.Source.from_dict(CITY_SRC)
    city = make_mmdb(tmp / "c.mmdb", {"country": {"iso_code": "US"}}, "GeoLite2-City")
    publish_npm(reg, tmp, "geolite2-city", "1.0.1", city, integrity="sha512-AAAA")
    with pytest.raises(updater.SourceError, match="integrity"):
        updater.update_source(src, reg.as_uri(), {}, root)
    assert not (root / src.dest).exists()


def test_validation_rejects_wrong_database(env):
    root, reg, tmp = env
    src = updater.Source.from_dict(CITY_SRC)
    asn_only = make_mmdb(tmp / "a.mmdb", {"autonomous_system_number": 15169}, "GeoLite2-ASN")
    publish_npm(reg, tmp, "geolite2-city", "1.0.1", asn_only)
    with pytest.raises(updater.SourceError, match="'country'"):
        updater.update_source(src, reg.as_uri(), {}, root)

    publish_npm(reg, tmp, "geolite2-city", "1.0.2", b"not an mmdb at all")
    with pytest.raises(updater.SourceError, match="not a valid MMDB"):
        updater.update_source(src, reg.as_uri(), {}, root)


def test_refuses_downgrade(env):
    root, reg, tmp = env
    src = updater.Source.from_dict(CITY_SRC)
    new = make_mmdb(tmp / "n.mmdb", {"country": {"iso_code": "US"}}, "GeoLite2-City", 1_800_000_000)
    publish_npm(reg, tmp, "geolite2-city", "2.0.0", new)
    state: dict = {}
    updater.update_source(src, reg.as_uri(), state, root)
    old = make_mmdb(tmp / "o.mmdb", {"country": {"iso_code": "US"}}, "GeoLite2-City", 1_700_000_000)
    publish_npm(reg, tmp, "geolite2-city", "2.0.1", old)
    with pytest.raises(updater.SourceError, match="downgrade"):
        updater.update_source(src, reg.as_uri(), state, root)
    assert (root / src.dest).read_bytes() == new


@pytest.fixture()
def http_dir(tmp_path):
    """Serve a directory over real HTTP (404s included) on localhost."""
    served = tmp_path / "www"
    served.mkdir()
    handler = partial(SimpleHTTPRequestHandler, directory=str(served))
    handler.log_message = lambda *a, **k: None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield served, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_url_gz_with_month_fallback(env, http_dir, monkeypatch):
    root, _reg, tmp = env
    served, base = http_dir
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    asn = make_mmdb(tmp / "asn.mmdb", {"autonomous_system_number": 15169,
                                       "autonomous_system_organization": "Google LLC"}, "DBIP-ASN-Lite")
    # December not published yet (404) -> falls back to November
    (served / "dbip-asn-lite-2026-11.mmdb.gz").write_bytes(gzip.compress(asn))
    monkeypatch.setattr(updater, "month_candidates",
                        lambda t, n, today=None: [t.format(year="2026", month=m) for m in ("12", "11")])
    src = updater.Source.from_dict(dict(
        name="asn", type="url", url=base + "/dbip-asn-lite-{year}-{month}.mmdb.gz",
        dest="asn/dbip-asn-lite.mmdb", expect_key="autonomous_system_number"))
    state: dict = {}
    assert updater.update_source(src, "unused", state, root) == "updated"
    assert (root / "asn/dbip-asn-lite.mmdb").read_bytes() == asn
    assert state["asn"]["url"].endswith("2026-11.mmdb.gz")
    # second pass: conditional GET on the file we hold -> 304 or same build -> unchanged
    assert updater.update_source(src, "unused", state, root) == "unchanged"


def test_run_once_isolates_failures_and_writes_state(env):
    root, reg, tmp = env
    city = make_mmdb(tmp / "c.mmdb", {"country": {"iso_code": "US"}}, "GeoLite2-City")
    publish_npm(reg, tmp, "geolite2-city", "1.0.1", city)
    cfg = tmp / "sources.json"
    cfg.write_text(json.dumps({"npm_registry": reg.as_uri(), "sources": [
        dict(CITY_SRC),
        dict(name="broken", type="url", url=(tmp / "missing.mmdb").as_uri(),
             dest="asn/x.mmdb", expect_key="autonomous_system_number"),
        dict(name="off", type="url", enabled=False, url="https://example.invalid/x.mmdb",
             dest="asn/y.mmdb", expect_key="x"),
    ]}))
    progress_file = tmp / "control" / "geoip-progress.json"
    assert updater.run_once(root, cfg, updater.Progress(progress_file), trigger="web-ui") is False
    progress = json.loads(progress_file.read_text())
    assert progress["state"] == "done" and progress["trigger"] == "web-ui" and progress["finished_at"]
    steps = {s["name"]: s for s in progress["sources"]}
    assert set(steps) == {"city", "broken"}  # disabled sources are not listed
    assert steps["city"]["status"] == "updated" and steps["city"]["detail"].startswith("1.0.1")
    assert steps["broken"]["status"] == "error" and steps["broken"]["detail"]
    state = json.loads((root / ".geoip-state.json").read_text())
    assert state["city"]["last_result"] == "updated"
    assert state["broken"]["last_result"] == "error" and "last_error" in state["broken"]
    assert "off" not in state
    assert (root / CITY_SRC["dest"]).exists()


def test_month_candidates_wrap_year():
    got = updater.month_candidates("x-{year}-{month}", 2, today=date(2027, 1, 15))
    assert got == ["x-2027-01", "x-2026-12", "x-2026-11"]
    assert updater.month_candidates("static.mmdb", 2) == ["static.mmdb"]


@pytest.mark.parametrize("bad", [
    {"dest": "../escape.mmdb"}, {"dest": "/abs.mmdb"}, {"dest": "x.txt"}, {"type": "ftp"}, {"package": None},
])
def test_source_config_validation(bad):
    with pytest.raises(ValueError):
        updater.Source.from_dict({**CITY_SRC, **bad})


def test_progress_reports_each_step_and_download_percent(env):
    root, reg, tmp = env
    src = updater.Source.from_dict(CITY_SRC)
    city = make_mmdb(tmp / "c.mmdb", {"country": {"iso_code": "US"}}, "GeoLite2-City")
    publish_npm(reg, tmp, "geolite2-city", "1.0.1", city)
    seen = []
    updater.update_source(src, reg.as_uri(), {}, root, lambda status, detail=None, throttle=False:
                          seen.append(status))
    order = [s for i, s in enumerate(seen) if i == 0 or seen[i - 1] != s]
    assert order == ["checking", "downloading", "verifying", "installing"]


def test_progress_write_failure_is_harmless(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    p = updater.Progress(blocker / "sub" / "progress.json")  # parent is a file: cannot write
    p.start("schedule", ["a"])
    p.source("a", "checking")
    p.finish()
    assert p.data["state"] == "done"
