"""Logging, graceful shutdown and file-heartbeat health checks for workers."""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

HEARTBEAT_FILE = Path(os.environ.get("HEARTBEAT_FILE", "/tmp/heartbeat"))


def setup_logging(service: str) -> logging.Logger:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format=f"%(asctime)s %(levelname)s {service} %(name)s: %(message)s",
        stream=sys.stdout,
    )
    return logging.getLogger(service)


class Stopper:
    """Set on SIGTERM/SIGINT; use .wait(seconds) as an interruptible sleep."""

    def __init__(self) -> None:
        self._event = threading.Event()
        signal.signal(signal.SIGTERM, self._handle)
        signal.signal(signal.SIGINT, self._handle)

    def _handle(self, *_):
        self._event.set()

    @property
    def stopped(self) -> bool:
        return self._event.is_set()

    def wait(self, seconds: float) -> bool:
        return self._event.wait(seconds)


def heartbeat() -> None:
    HEARTBEAT_FILE.touch()


def check_heartbeat(max_age: float) -> int:
    """Exit code for a Docker healthcheck: 0 if the heartbeat is fresh."""
    try:
        age = time.time() - HEARTBEAT_FILE.stat().st_mtime
    except FileNotFoundError:
        print("no heartbeat yet")
        return 1
    if age > max_age:
        print(f"heartbeat stale: {age:.0f}s > {max_age:.0f}s")
        return 1
    print(f"ok ({age:.0f}s)")
    return 0


if __name__ == "__main__":  # python -m routing_common.runtime <max_age>
    sys.exit(check_heartbeat(float(sys.argv[1]) if len(sys.argv) > 1 else 120))
