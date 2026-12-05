"""Enricher Worker (enricher-worker).

Processes `status = 'pending'` rows in destination_routes:
  1. local GeoIP/ASN `.mmdb` databases under GEOIP_DIR (hot-reloaded on change)
  2. optional, rate-limited external fallback (ip-api.com) for IPs the local
     databases cannot resolve - disabled unless EXTERNAL_LOOKUP_ENABLED=true
then writes asn / org_name and sets `status = 'active'`.

It never assigns `category` and never sets `target_isp`
(that is the Route Exporter's job).
"""
from __future__ import annotations

import time
from pathlib import Path

import httpx
import maxminddb

from routing_common.config import database_dsn, env_bool, env_float, env_int, env_str
from routing_common.db import connect
from routing_common.runtime import Stopper, heartbeat, setup_logging

log = setup_logging("enricher-worker")

GEOIP_DIR = Path(env_str("GEOIP_DIR", "/data/geoip"))
BATCH_SIZE = env_int("ENRICH_BATCH_SIZE", 200)
IDLE_SECONDS = env_float("ENRICH_IDLE_SECONDS", 5)
EXTERNAL_ENABLED = env_bool("EXTERNAL_LOOKUP_ENABLED", False)
EXTERNAL_URL = env_str("EXTERNAL_LOOKUP_URL", "http://ip-api.com/json/{ip}?fields=status,message,as,asname,org,isp")
EXTERNAL_RPM = env_float("EXTERNAL_LOOKUP_RATE_PER_MIN", 40)  # ip-api.com free tier: 45/min
EXTERNAL_RETRIES = env_int("EXTERNAL_LOOKUP_MAX_RETRIES", 3)
EXTERNAL_TIMEOUT = env_float("EXTERNAL_LOOKUP_TIMEOUT", 5)
# After this many failed passes an unresolvable IP is activated without ASN/org
# (it will then route via org-independent rules or the default ISP).
MAX_ATTEMPTS = env_int("ENRICH_MAX_ATTEMPTS", 3)


def _parse_asn(value) -> int | None:
    if value is None:
        return None
    s = str(value).strip().upper().removeprefix("AS")
    return int(s) if s.isdigit() and 0 < int(s) < 2**31 else None


def extract(record: dict) -> tuple[int | None, str | None]:
    """Pull (asn, org) out of the common mmdb layouts.

    Supports MaxMind GeoLite2/GeoIP2 ASN & ISP, DB-IP ASN Lite, IPinfo
    (lite/asn/country_asn) and GeoIP2 Enterprise/City `traits`.
    """
    if not isinstance(record, dict):
        return None, None
    traits = record.get("traits") if isinstance(record.get("traits"), dict) else {}
    asn = _parse_asn(record.get("autonomous_system_number")
                     or traits.get("autonomous_system_number")
                     or record.get("asn"))
    org = (record.get("autonomous_system_organization")
           or traits.get("autonomous_system_organization")
           or record.get("as_name")
           or record.get("organization") or traits.get("organization")
           or record.get("isp") or traits.get("isp")
           or (record.get("name") if record.get("asn") else None))
    org = str(org).strip() if org else None
    return asn, org or None


class LocalDatabases:
    """All *.mmdb files under GEOIP_DIR, re-opened when files change."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._signature: tuple = ()
        self._readers: list[tuple[str, maxminddb.Reader]] = []

    def refresh(self) -> None:
        files = sorted(self.root.rglob("*.mmdb")) if self.root.is_dir() else []
        signature = tuple((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in files)
        if signature == self._signature:
            return
        for _, reader in self._readers:
            reader.close()
        readers = []
        for f in files:
            try:
                reader = maxminddb.open_database(str(f), maxminddb.MODE_MMAP)
            except Exception as exc:  # noqa: BLE001
                log.error("cannot open %s: %s", f, exc)
                continue
            readers.append((f.name, reader))
            log.info("loaded %s (%s)", f, reader.metadata().database_type)
        # ASN/ISP-type databases first: they are authoritative for asn/org
        readers.sort(key=lambda nr: 0 if any(k in nr[1].metadata().database_type.lower()
                                               for k in ("asn", "isp")) else 1)
        self._readers = readers
        self._signature = signature
        if not readers:
            log.warning("no .mmdb databases found under %s", self.root)

    def lookup(self, ip: str) -> tuple[int | None, str | None]:
        asn = org = None
        for _name, reader in self._readers:
            try:
                rec = reader.get(ip)
            except ValueError:
                continue
            a, o = extract(rec) if rec else (None, None)
            asn = asn or a
            org = org or o
            if asn and org:
                break
        return asn, org


class ExternalLookup:
    """Rate-limited (token interval) external fallback with retry/backoff."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self.client = client or httpx.Client(timeout=EXTERNAL_TIMEOUT,
                                             headers={"User-Agent": "route-enricher/1.0"})
        self.min_interval = 60.0 / max(EXTERNAL_RPM, 0.1)
        self.next_allowed = 0.0

    def _throttle(self, stopper: Stopper) -> None:
        delay = self.next_allowed - time.monotonic()
        if delay > 0:
            stopper.wait(delay)
        self.next_allowed = max(self.next_allowed, time.monotonic()) + self.min_interval

    def lookup(self, ip: str, stopper: Stopper) -> tuple[int | None, str | None] | None:
        """(asn, org) on success, None on a transient failure (retry later)."""
        backoff = 2.0
        for attempt in range(1, EXTERNAL_RETRIES + 1):
            if stopper.stopped:
                return None
            self._throttle(stopper)
            try:
                resp = self.client.get(EXTERNAL_URL.format(ip=ip))
                # ip-api.com signals the remaining quota in X-Rl / X-Ttl
                if resp.headers.get("X-Rl") == "0":
                    self.next_allowed = time.monotonic() + float(resp.headers.get("X-Ttl", 60))
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise httpx.HTTPStatusError("retryable", request=resp.request, response=resp)
                resp.raise_for_status()
                data = resp.json()
                if data.get("status") == "fail":  # e.g. "reserved range": permanent
                    return None, None
                as_field = (data.get("as") or "").split(" ", 1)
                asn = _parse_asn(as_field[0]) if as_field[0] else None
                org = data.get("org") or data.get("isp") or data.get("asname") or (as_field[1] if len(as_field) > 1 else None)
                return asn, (org or None)
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("external lookup %s failed (attempt %d/%d): %s", ip, attempt, EXTERNAL_RETRIES, exc)
                stopper.wait(backoff)
                backoff *= 2
        return None


def main() -> None:
    import psycopg

    stopper = Stopper()
    dsn = database_dsn()
    local = LocalDatabases(GEOIP_DIR)
    external = ExternalLookup() if EXTERNAL_ENABLED else None
    attempts: dict[int, int] = {}
    conn = connect(dsn, stopper, autocommit=True)
    log.info("enricher started (geoip_dir=%s, external_fallback=%s)", GEOIP_DIR, EXTERNAL_ENABLED)

    while not stopper.stopped:
        heartbeat()
        try:
            local.refresh()
            # Rows are read without locks; external lookups can be slow and must
            # not block the Ingest Consumer's upserts. The final UPDATE is
            # guarded by status = 'pending', so re-processing is harmless.
            rows = conn.execute(
                "SELECT id, host(destination_ip) FROM destination_routes "
                "WHERE status = 'pending' ORDER BY id LIMIT %s",
                (BATCH_SIZE,),
            ).fetchall()
            if not rows:
                stopper.wait(IDLE_SECONDS)
                continue

            done: list[tuple[int, int | None, str | None]] = []
            for row_id, ip in rows:
                asn, org = local.lookup(ip)
                if not (asn and org) and external is not None:
                    result = external.lookup(ip, stopper)
                    if result is None:
                        attempts[row_id] = attempts.get(row_id, 0) + 1
                        if attempts[row_id] < MAX_ATTEMPTS:
                            continue  # stay pending, retry next pass
                    else:
                        asn, org = asn or result[0], org or result[1]
                    heartbeat()
                attempts.pop(row_id, None)
                done.append((row_id, asn, org))

            if done:
                with conn.cursor() as cur, conn.transaction():
                    cur.executemany(
                        "UPDATE destination_routes "
                        "SET asn = COALESCE(%s, asn), org_name = COALESCE(%s, org_name), status = 'active' "
                        "WHERE id = %s AND status = 'pending'",
                        [(asn, org, row_id) for row_id, asn, org in done],
                    )
                resolved = sum(1 for _, a, o in done if a or o)
                log.info("enriched %d row(s) (%d with asn/org)", len(done), resolved)
            if len(done) < len(rows):
                stopper.wait(IDLE_SECONDS)  # some rows deferred; avoid a hot loop
        except psycopg.Error as exc:
            log.error("database error: %s", exc)
            conn.close()
            if not stopper.wait(3):
                conn = connect(dsn, stopper, autocommit=True)
    log.info("shutting down")


if __name__ == "__main__":
    main()
