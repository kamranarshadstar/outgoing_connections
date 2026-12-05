"""Route Exporter (route-exporter).

Every EXPORT_INTERVAL_SECONDS, and within seconds of a Routing Rules change
(PostgreSQL NOTIFY route_export, sent by triggers and by the Web UI's
"Apply now"):
  1. marks `active` rows whose last_seen is older than ROUTE_TTL_HOURS as `stale`
  2. resolves every `active` row against enabled routing_rules
     (ip > domain > asn > org > category > country > default ISP) and updates target_isp
  3. atomically writes firewall routing files to EXPORT_DIR:
       routes.json          full export with rule provenance
       routes.csv           flat table
       status.json          last cycle summary (read by the Web UI)
       isp/<isp>.txt        one CIDR per line (IPv4 /32, IPv6 /128) per ISP,
                            usable as an ipset / nftables set / pf table /
                            OPNsense-pfSense URL table / MikroTik address list
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from routing_common.resolver import Rule, RuleSet
from routing_common.config import database_dsn, env_float, env_int, env_str
from routing_common.db import connect
from routing_common.runtime import Stopper, heartbeat, setup_logging

log = setup_logging("route-exporter")

EXPORT_DIR = Path(env_str("EXPORT_DIR", "/exports"))
INTERVAL = env_float("EXPORT_INTERVAL_SECONDS", 60)
TTL_HOURS = env_float("ROUTE_TTL_HOURS", 168)
DEFAULT_ISP = env_str("DEFAULT_ISP", "")  # used only when no 'default' rule exists
FETCH_SIZE = env_int("EXPORT_FETCH_SIZE", 5000)
DEBOUNCE_SECONDS = env_float("EXPORT_DEBOUNCE_SECONDS", 1.0)
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def atomic_write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_rules(conn) -> RuleSet:
    rows = conn.execute(
        "SELECT id, match_type, match_value, target_isp, priority "
        "FROM routing_rules WHERE enabled ORDER BY id"
    ).fetchall()
    rs = RuleSet.build([Rule(*r) for r in rows], fallback_isp=DEFAULT_ISP or None)
    for bad in rs.invalid:
        log.warning("ignoring invalid rule id=%s %s=%r", bad.id, bad.match_type, bad.match_value)
    return rs


def run_cycle(conn) -> dict:
    with conn.transaction():
        stale = conn.execute(
            "UPDATE destination_routes SET status = 'stale' "
            "WHERE status = 'active' AND last_seen < NOW() - make_interval(secs => %s)",
            (TTL_HOURS * 3600,),
        ).rowcount
        rules = load_rules(conn)

        routes, changes = [], []
        rule_hits: dict[str, int] = defaultdict(int)
        with conn.cursor(name="export_rows") as cur:  # server-side cursor
            cur.itersize = FETCH_SIZE
            cur.execute(
                "SELECT id, host(destination_ip), family(destination_ip), domain, asn, org_name, "
                "category, country_code, target_isp, hit_count, first_seen, last_seen "
                "FROM destination_routes WHERE status = 'active' ORDER BY destination_ip"
            )
            for (rid, ip, fam, domain, asn, org, category, country, current, hits, first, last) in cur:
                dec = rules.resolve(ip, domain, asn, org, category, country)
                if dec.target_isp != current:
                    changes.append((dec.target_isp, rid))
                if dec.target_isp is None:
                    continue
                rule_hits[str(dec.rule_id or 'DEFAULT_ISP')] += 1
                routes.append({
                    "destination_ip": ip,
                    "prefix": f"{ip}/{32 if fam == 4 else 128}",
                    "target_isp": dec.target_isp,
                    "matched_rule_id": dec.rule_id,
                    "match_type": dec.match_type,
                    "match_value": dec.match_value,
                    "domain": domain,
                    "asn": asn,
                    "org_name": org,
                    "category": category,
                    "country_code": country,
                    "hit_count": hits,
                    "first_seen": first.isoformat(),
                    "last_seen": last.isoformat(),
                })
        if changes:
            with conn.cursor() as cur:
                cur.executemany("UPDATE destination_routes SET target_isp = %s WHERE id = %s", changes)

    write_exports(routes)
    return {"stale_marked": stale, "routes": len(routes), "target_isp_updated": len(changes),
            "rule_hits": dict(rule_hits), "routes_digest": routes_digest(routes)}


def routes_digest(routes: list[dict]) -> str:
    """Fingerprint of what was exported (which IP goes where, decided by which
    rule). It changes only when routing changes, not on every interval, so the
    Web UI can refresh its pages exactly when there is something new to show."""
    h = hashlib.sha256()
    for r in routes:  # already ordered by destination_ip
        h.update(f"{r['destination_ip']}|{r['target_isp']}|{r['matched_rule_id']}\n".encode())
    return h.hexdigest()[:16]


def write_exports(routes: list[dict]) -> None:
    generated = datetime.now(timezone.utc).isoformat()
    by_isp: dict[str, list[str]] = defaultdict(list)
    for r in routes:
        by_isp[r["target_isp"]].append(r["prefix"])

    atomic_write(EXPORT_DIR / "routes.json", json.dumps({
        "generated_at": generated,
        "route_count": len(routes),
        "isps": {isp: len(p) for isp, p in sorted(by_isp.items())},
        "routes": routes,
    }, indent=2) + "\n")

    buf = io.StringIO()
    cols = ["destination_ip", "prefix", "target_isp", "match_type", "match_value",
            "matched_rule_id", "domain", "asn", "org_name", "country_code", "category", "hit_count", "last_seen"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(routes)
    atomic_write(EXPORT_DIR / "routes.csv", buf.getvalue())

    isp_dir = EXPORT_DIR / "isp"
    written = set()
    for isp, prefixes in sorted(by_isp.items()):
        name = (_SAFE.sub("_", isp).strip("._") or "unnamed") + ".txt"
        atomic_write(isp_dir / name,
                     f"# target_isp={isp} generated_at={generated} count={len(prefixes)}\n"
                     + "".join(p + "\n" for p in prefixes))
        written.add(name)
    # ISPs that no longer have routes get an empty list (firewalls keep polling
    # the same URL/file) rather than a stale one.
    if isp_dir.is_dir():
        for f in isp_dir.glob("*.txt"):
            if f.name not in written:
                atomic_write(f, f"# generated_at={generated} count=0\n")


def wait_for_trigger(conn, stopper: Stopper, seconds: float) -> str:
    """Sleep up to `seconds`, waking early on NOTIFY route_export.

    Returns the wake-up reason. Bursts of notifications (e.g. several rule
    edits in a row) are coalesced into one export.
    """
    deadline = time.monotonic() + seconds
    while not stopper.stopped:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "interval"
        sources = {n.payload for n in conn.notifies(timeout=min(remaining, 2.0))}
        if sources:
            time.sleep(DEBOUNCE_SECONDS)
            sources |= {n.payload for n in conn.notifies(timeout=0.01)}  # drain the burst
            return "change in " + ",".join(sorted(sources))
        heartbeat()
    return "stop"


def write_status(stats: dict, reason: str, started: float) -> None:
    """Small summary for the Web UI (the full data is in routes.json)."""
    atomic_write(EXPORT_DIR / "status.json", json.dumps({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trigger": reason,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "interval_seconds": INTERVAL,
        "ttl_hours": TTL_HOURS,
        **stats,
    }, indent=2) + "\n")


def main() -> None:
    import psycopg

    stopper = Stopper()
    dsn = database_dsn()
    conn = None
    reason = "startup"
    log.info("route exporter started (interval=%ss, ttl=%sh, export_dir=%s)", INTERVAL, TTL_HOURS, EXPORT_DIR)
    while not stopper.stopped:
        try:
            if conn is None or conn.closed:
                conn = connect(dsn, stopper, autocommit=True)
                conn.execute("LISTEN route_export")  # Web UI "Apply now" + rule-change triggers
            started = time.monotonic()
            stats = run_cycle(conn)
            write_status(stats, reason, started)
            heartbeat()
            log.info("export cycle (%s): %s", reason, {k: v for k, v in stats.items() if k != "rule_hits"})
        except psycopg.Error as exc:
            log.error("database error: %s", exc)
            conn.close()
            stopper.wait(3)
            continue
        except OSError as exc:
            log.error("cannot write exports to %s: %s", EXPORT_DIR, exc)
        try:
            reason = wait_for_trigger(conn, stopper, INTERVAL)
        except psycopg.Error as exc:
            log.error("database error while waiting: %s", exc)
            conn.close()
            reason = "reconnect"
    log.info("shutting down")


if __name__ == "__main__":
    main()
