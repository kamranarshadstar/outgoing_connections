"""PostgreSQL connection helper with retry (psycopg 3)."""
from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)


def connect(dsn: str, stopper=None, *, autocommit: bool = False):
    import psycopg

    delay = 1.0
    while True:
        try:
            return psycopg.connect(dsn, autocommit=autocommit, connect_timeout=10)
        except psycopg.OperationalError as exc:
            log.warning("database unavailable (%s); retrying in %.0fs", exc, delay)
            if stopper is not None and stopper.wait(delay):
                raise SystemExit(0)
            if stopper is None:
                time.sleep(delay)
            delay = min(delay * 2, 30)
