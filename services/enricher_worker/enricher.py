"""Enricher Worker (enricher-worker).

Processes `status = 'pending'` rows in destination_routes:
  1. local `.mmdb` databases under GEOIP_DIR, kept current by geoip-updater
     (wp-statistics/geo City database -> country_code, ASN database -> asn /
     org_name). Files are hot-reloaded when they change.
  2. optional, rate-limited external fallback (ip-api.com) for IPs the local
     databases cannot resolve - disabled unless EXTERNAL_LOOKUP_ENABLED=true
then writes the metadata and sets `status = 'active'`.

When the databases are updated, rows enriched before the update are
re-enriched from the new files (local lookups only, status unchanged).

It never assigns `category` and never sets `target_isp`
(that is the Route Exporter's job).
"""
from __future__ import annotations

import time
from pathlib import Path

import httpx

from routing_common.config import database_dsn, env_bool, env_float, env_int, env_str
from routing_common.db import connect
from routing_common.geo import Geo, LocalDatabases, extract, parse_asn, parse_country  # noqa: F401
from routing_common.runtime import Stopper, heartbeat, setup_logging

log = setup_logging("enricher-worker")

GEOIP_DIR = Path(env_str("GEOIP_DIR", "/data/geoip"))
BATCH_SIZE = env_int("ENRICH_BATCH_SIZE", 200)
REFRESH_BATCH_SIZE = env_int("ENRICH_REFRESH_BATCH_SIZE", 1000)
IDLE_SECONDS = env_float("ENRICH_IDLE_SECONDS", 5)
# Leave rows pending until at least one database exists (first download running)
REQUIRE_DATABASES = env_bool("ENRICH_REQUIRE_DATABASES", True)
EXTERNAL_ENABLED = env_bool("EXTERNAL_LOOKUP_ENABLED", False)
EXTERNAL_URL = env_str("EXTERNAL_LOOKUP_URL",
                       "http://ip-api.com/json/{ip}?fields=status,message,countryCode,as,asname,org,isp")
EXTERNAL_RPM = env_float("EXTERNAL_LOOKUP_RATE_PER_MIN", 40)  # ip-api.com free tier: 45/min
EXTERNAL_RETRIES = env_int("EXTERNAL_LOOKUP_MAX_RETRIES", 3)
EXTERNAL_TIMEOUT = env_float("EXTERNAL_LOOKUP_TIMEOUT", 5)
# After this many failed passes an unresolvable IP is activated without ASN/org
# (it will then route via org-independent rules or the default ISP).
MAX_ATTEMPTS = env_int("ENRICH_MAX_ATTEMPTS", 3)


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

    def lookup(self, ip: str, stopper: Stopper) -> Geo | None:
        """Geo on success (possibly empty), None on a transient failure (retry later)."""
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
                    return Geo()
                as_field = (data.get("as") or "").split(" ", 1)
                asn = parse_asn(as_field[0]) if as_field[0] else None
                org = (data.get("org") or data.get("isp") or data.get("asname")
                       or (as_field[1] if len(as_field) > 1 else None))
                return Geo(asn, org or None, parse_country(data.get("countryCode")))
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("external lookup %s failed (attempt %d/%d): %s", ip, attempt, EXTERNAL_RETRIES, exc)
                stopper.wait(backoff)
                backoff *= 2
        return None


def enrich_pending(conn, local: LocalDatabases, external: ExternalLookup | None,
                   attempts: dict[int, int], stopper: Stopper) -> tuple[int, int]:
    """One batch of pending rows. Returns (rows_selected, rows_activated)."""
    # Rows are read without locks; external lookups can be slow and must not
    # block the Ingest Consumer's upserts. The final UPDATE is guarded by
    # status = 'pending', so re-processing is harmless.
    rows = conn.execute(
        "SELECT id, host(destination_ip) FROM destination_routes "
        "WHERE status = 'pending' ORDER BY id LIMIT %s",
        (BATCH_SIZE,),
    ).fetchall()
    done: list[tuple[int, Geo]] = []
    for row_id, ip in rows:
        geo = local.lookup(ip)
        if not geo.network_known and external is not None:
            result = external.lookup(ip, stopper)
            heartbeat()
            if result is None:
                attempts[row_id] = attempts.get(row_id, 0) + 1
                if attempts[row_id] < MAX_ATTEMPTS:
                    continue  # stay pending, retry next pass
            else:
                geo = geo.merge(result)
        attempts.pop(row_id, None)
        done.append((row_id, geo))

    if done:
        with conn.cursor() as cur, conn.transaction():
            cur.executemany(
                "UPDATE destination_routes SET asn = COALESCE(%s, asn), "
                "org_name = COALESCE(%s, org_name), country_code = COALESCE(%s, country_code), "
                "enriched_at = NOW(), status = 'active' "
                "WHERE id = %s AND status = 'pending'",
                [(g.asn, g.org, g.country, row_id) for row_id, g in done],
            )
        resolved = sum(1 for _, g in done if g.asn or g.org or g.country)
        log.info("enriched %d row(s) (%d with metadata)", len(done), resolved)
    return len(rows), len(done)


def refresh_enriched(conn, local: LocalDatabases) -> int:
    """Re-enrich rows enriched before the newest database file was installed."""
    if local.newest is None:
        return 0
    rows = conn.execute(
        "SELECT id, host(destination_ip) FROM destination_routes "
        "WHERE status IN ('active', 'stale') AND (enriched_at IS NULL OR enriched_at < %s) "
        "ORDER BY id LIMIT %s",
        (local.newest, REFRESH_BATCH_SIZE),
    ).fetchall()
    if not rows:
        return 0
    updates = [(g.asn, g.org, g.country, row_id) for row_id, ip in rows for g in [local.lookup(ip)]]
    with conn.cursor() as cur, conn.transaction():
        cur.executemany(
            "UPDATE destination_routes SET asn = COALESCE(%s, asn), "
            "org_name = COALESCE(%s, org_name), country_code = COALESCE(%s, country_code), "
            "enriched_at = NOW() WHERE id = %s",
            updates,
        )
    return len(rows)


def main() -> None:
    import psycopg

    stopper = Stopper()
    dsn = database_dsn()
    local = LocalDatabases(GEOIP_DIR)
    external = ExternalLookup() if EXTERNAL_ENABLED else None
    attempts: dict[int, int] = {}
    conn = connect(dsn, stopper, autocommit=True)
    log.info("enricher started (geoip_dir=%s, external_fallback=%s)", GEOIP_DIR, EXTERNAL_ENABLED)
    last_wait_log = 0.0

    while not stopper.stopped:
        heartbeat()
        try:
            local.refresh()
            if REQUIRE_DATABASES and not local.loaded:
                if time.monotonic() - last_wait_log > 60:
                    log.info("waiting for .mmdb databases in %s (geoip-updater first run?)", GEOIP_DIR)
                    last_wait_log = time.monotonic()
                stopper.wait(IDLE_SECONDS)
                continue

            selected, activated = enrich_pending(conn, local, external, attempts, stopper)
            if selected:
                if activated < selected:
                    stopper.wait(IDLE_SECONDS)  # some rows deferred; avoid a hot loop
                continue

            # idle: bring older rows up to date with newly installed databases
            refreshed = refresh_enriched(conn, local)
            if refreshed:
                log.info("re-enriched %d row(s) from updated databases", refreshed)
            else:
                stopper.wait(IDLE_SECONDS)
        except psycopg.Error as exc:
            log.error("database error: %s", exc)
            conn.close()
            if not stopper.wait(3):
                conn = connect(dsn, stopper, autocommit=True)
    log.info("shutting down")


if __name__ == "__main__":
    main()
