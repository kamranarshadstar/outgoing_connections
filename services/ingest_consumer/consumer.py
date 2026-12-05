"""Ingest Consumer (ingest-consumer).

Reads target events from the Message Broker (Redis Stream consumer group),
aggregates each batch per destination IP and performs one idempotent
INSERT ... ON CONFLICT upsert into destination_routes per batch. Messages are
acknowledged only after the database transaction commits (at-least-once);
messages left un-acked by a crashed consumer are reclaimed via XAUTOCLAIM.
"""
from __future__ import annotations

import socket
from dataclasses import dataclass
from datetime import datetime

import redis

from routing_common.config import database_dsn, env_int, env_str, redis_url
from routing_common.db import connect
from routing_common.netutil import normalize_domain, parse_public_ip, parse_timestamp
from routing_common.runtime import Stopper, heartbeat, setup_logging

log = setup_logging("ingest-consumer")

STREAM = env_str("BROKER_STREAM", "routing:events")
GROUP = env_str("BROKER_GROUP", "ingest-consumers")
CONSUMER = env_str("CONSUMER_NAME", socket.gethostname())
BATCH_SIZE = env_int("CONSUMER_BATCH_SIZE", 500)
BLOCK_MS = env_int("CONSUMER_BLOCK_MS", 5000)
CLAIM_IDLE_MS = env_int("CONSUMER_CLAIM_IDLE_MS", 60_000)

UPSERT_SQL = """
INSERT INTO destination_routes AS r
       (destination_ip, domain, status, hit_count, first_seen, last_seen)
SELECT u.ip, u.domain, 'pending', u.hits, u.first_seen, u.last_seen
  FROM unnest(%(ips)s::inet[], %(domains)s::text[], %(hits)s::bigint[],
              %(firsts)s::timestamptz[], %(lasts)s::timestamptz[])
       AS u(ip, domain, hits, first_seen, last_seen)
ON CONFLICT (destination_ip) DO UPDATE SET
    hit_count  = r.hit_count + EXCLUDED.hit_count,
    last_seen  = GREATEST(r.last_seen, EXCLUDED.last_seen),
    first_seen = LEAST(r.first_seen, EXCLUDED.first_seen),
    domain     = COALESCE(EXCLUDED.domain, r.domain),
    -- a stale destination that is seen again becomes routable again
    status     = CASE WHEN r.status = 'stale' THEN 'active' ELSE r.status END
"""


@dataclass
class Agg:
    hits: int
    first: datetime
    last: datetime
    domain: str | None


def aggregate(messages) -> dict[str, Agg]:
    """Collapse a batch of stream messages into one row per destination IP."""
    out: dict[str, Agg] = {}
    for _msg_id, fields in messages:
        ip = parse_public_ip(fields.get("ip", ""))  # defence in depth
        if ip is None:
            log.warning("dropping invalid event %s", fields)
            continue
        try:
            ts = parse_timestamp(fields.get("ts"))
        except (ValueError, OverflowError, OSError):
            log.warning("dropping event with bad timestamp %s", fields)
            continue
        domain = normalize_domain(fields.get("domain"))
        key = str(ip)
        cur = out.get(key)
        if cur is None:
            out[key] = Agg(1, ts, ts, domain)
            continue
        cur.hits += 1
        cur.first = min(cur.first, ts)
        if ts >= cur.last:
            cur.last = ts
            cur.domain = domain or cur.domain
        elif cur.domain is None:
            cur.domain = domain
    return out


def ensure_group(r: redis.Redis) -> None:
    try:
        r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        log.info("created consumer group %s on %s", GROUP, STREAM)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def write_batch(conn, rows: dict[str, Agg]) -> None:
    ips = sorted(rows)  # stable lock order across consumers -> no deadlocks
    params = {
        "ips": ips,
        "domains": [rows[i].domain for i in ips],
        "hits": [rows[i].hits for i in ips],
        "firsts": [rows[i].first for i in ips],
        "lasts": [rows[i].last for i in ips],
    }
    with conn.transaction():
        conn.execute(UPSERT_SQL, params)


def main() -> None:
    import psycopg

    stopper = Stopper()
    dsn = database_dsn()
    r = redis.Redis.from_url(redis_url(), decode_responses=True, socket_timeout=(BLOCK_MS / 1000) + 10)
    conn = connect(dsn, stopper, autocommit=True)
    log.info("consumer %s reading %s (group %s)", CONSUMER, STREAM, GROUP)
    claim_cursor = "0-0"

    while not stopper.stopped:
        try:
            ensure_group(r)
            # 1. reclaim messages abandoned by dead consumers, then 2. read new ones
            claim_cursor, messages, *_ = r.xautoclaim(STREAM, GROUP, CONSUMER, CLAIM_IDLE_MS,
                                                      start_id=claim_cursor, count=BATCH_SIZE)
            if not messages:
                resp = r.xreadgroup(GROUP, CONSUMER, {STREAM: ">"}, count=BATCH_SIZE, block=BLOCK_MS)
                messages = resp[0][1] if resp else []
            heartbeat()
            if not messages:
                continue
            rows = aggregate(messages)
            if rows:
                write_batch(conn, rows)
            r.xack(STREAM, GROUP, *[m[0] for m in messages])
            r.xdel(STREAM, *[m[0] for m in messages])
            log.info("processed %d events -> %d destination(s)", len(messages), len(rows))
        except redis.RedisError as exc:
            log.warning("broker error: %s", exc)
            stopper.wait(2)
        except psycopg.Error as exc:
            log.error("database error, batch will be retried: %s", exc)
            try:
                conn.close()
            finally:
                if not stopper.wait(2):
                    conn = connect(dsn, stopper, autocommit=True)
    log.info("shutting down")


if __name__ == "__main__":
    main()
