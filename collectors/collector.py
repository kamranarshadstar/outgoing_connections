#!/usr/bin/env python3
"""Sample Host Collector / Edge Collector.

Observes outbound connections and sends minimal target events
(`destination_ip`, optional `domain`, `timestamp`) to the Ingest Endpoint.
Private, loopback, link-local, multicast, broadcast, reserved and other
non-public destinations are dropped *before* anything is sent.

Python 3.9+ standard library only, so it can run on servers and on
Linux-based firewalls / gateways without installing anything.

Sources (--source):
  proc       Host Collector: /proc/net/tcp{,6} + udp{,6} remote addresses (Linux)
  ss         Host Collector: `ss -Htun state established` (Linux)
  conntrack  Edge Collector: `conntrack -L` on a Linux router/gateway (original
             direction destination of forwarded + local flows)
  netstat    Host Collector: `netstat -an` (BSD/pfSense/OPNsense/macOS/Windows)
  stdin      Edge Collector: read lines "<ip> [domain]" or JSON
             {"destination_ip": ..., "domain": ...} from stdin, e.g. piped
             from firewall/DNS logs

Examples:
  ./collector.py --endpoint http://ingest.example:8080 --source proc --interval 30
  sudo ./collector.py --endpoint http://ingest.example:8080 --source conntrack
  tail -F /var/log/dnsmasq.log | ./my-parser | ./collector.py --source stdin
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

log = logging.getLogger("collector")
BROADCAST = ipaddress.IPv4Address("255.255.255.255")
TCP_STATES_OUTBOUND = {"01", "02"}  # ESTABLISHED, SYN_SENT


# ---------------------------------------------------------------- filtering --
def public_ip(value: str):
    """Return a normalised public IP string, or None for non-public addresses."""
    try:
        ip = ipaddress.ip_address(value.strip().strip("[]").split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified or ip == BROADCAST or not ip.is_global):
        return None
    return str(ip)


# ----------------------------------------------------------------- sources --
def _proc_addr(hex_addr: str) -> str:
    raw = bytes.fromhex(hex_addr)
    if len(raw) == 4:
        return socket.inet_ntop(socket.AF_INET, raw[::-1])
    # IPv6: four little-endian 32-bit words
    return socket.inet_ntop(socket.AF_INET6, b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4)))


def source_proc(proc_root: str = "/proc"):
    for name in ("tcp", "tcp6", "udp", "udp6"):
        path = os.path.join(proc_root, "net", name)
        try:
            with open(path) as fh:
                next(fh, None)
                for line in fh:
                    parts = line.split()
                    if len(parts) < 4:
                        continue
                    rem_hex, _port = parts[2].split(":")
                    if name.startswith("tcp") and parts[3] not in TCP_STATES_OUTBOUND:
                        continue
                    if set(rem_hex) == {"0"}:
                        continue  # unconnected UDP socket
                    yield _proc_addr(rem_hex), None
        except FileNotFoundError:
            continue


def _run(cmd: list[str]) -> str:
    if not shutil.which(cmd[0]):
        raise SystemExit(f"{cmd[0]} not found in PATH")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout


def source_ss():
    for line in _run(["ss", "-Htun", "state", "established"]).splitlines():
        parts = line.split()
        if len(parts) >= 5:
            peer = parts[-1]
            yield peer.rsplit(":", 1)[0], None


_CT_DST = re.compile(r"\bdst=([0-9a-fA-F:.]+)")


def source_conntrack():
    # First dst= on each line is the original-direction destination.
    for line in _run(["conntrack", "-L", "-o", "extended"]).splitlines():
        m = _CT_DST.search(line)
        if m:
            yield m.group(1), None


def source_netstat():
    for line in _run(["netstat", "-an"]).splitlines():
        parts = line.split()
        if len(parts) < 5 or not parts[0].lower().startswith(("tcp", "udp")):
            continue
        if parts[0].lower().startswith("tcp") and not any(s in line.upper() for s in ("ESTABLISHED", "SYN_SENT")):
            continue
        foreign = parts[4] if len(parts) > 4 else ""
        # Linux/Windows "ip:port", BSD/macOS "ip.port"
        host = foreign.rsplit(":", 1)[0] if foreign.count(":") == 1 or foreign.startswith("[") else foreign.rsplit(".", 1)[0]
        yield host, None


def source_stdin():
    for line in sys.stdin:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            yield str(obj.get("destination_ip", "")), obj.get("domain")
        else:
            parts = line.split()
            yield parts[0], (parts[1] if len(parts) > 1 else None)


SOURCES = {"proc": source_proc, "ss": source_ss, "conntrack": source_conntrack,
           "netstat": source_netstat, "stdin": source_stdin}


# ----------------------------------------------------------------- sending --
class Sender:
    def __init__(self, endpoint: str, token: str | None, collector_id: str, batch: int, timeout: float):
        self.url = endpoint.rstrip("/") + "/v1/events"
        self.token = token
        self.collector_id = collector_id
        self.batch = batch
        self.timeout = timeout

    def send(self, events: list[dict]) -> None:
        for i in range(0, len(events), self.batch):
            self._post(events[i:i + self.batch])

    def _post(self, chunk: list[dict]) -> None:
        body = json.dumps({"collector_id": self.collector_id, "events": chunk}).encode()
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        delay = 1.0
        for attempt in range(1, 6):
            try:
                req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    result = json.loads(resp.read() or b"{}")
                    log.info("sent %d event(s): accepted=%s rejected=%s",
                             len(chunk), result.get("accepted"), result.get("rejected"))
                    return
            except urllib.error.HTTPError as exc:
                if 400 <= exc.code < 500 and exc.code != 429:
                    log.error("ingest rejected batch (%s): %s", exc.code, exc.read()[:300])
                    return
                log.warning("ingest HTTP %s (attempt %d)", exc.code, attempt)
            except (urllib.error.URLError, OSError) as exc:
                log.warning("ingest unreachable: %s (attempt %d)", exc, attempt)
            time.sleep(delay)
            delay = min(delay * 2, 30)
        log.error("dropping %d event(s) after retries", len(chunk))


def collect(source: str) -> list[dict]:
    """One pass: de-duplicated, public-only events."""
    now = datetime.now(timezone.utc).isoformat()
    seen: dict[str, dict] = {}
    for raw_ip, domain in SOURCES[source]():
        ip = public_ip(raw_ip)
        if ip is None:
            continue
        ev = seen.setdefault(ip, {"destination_ip": ip, "timestamp": now})
        if domain:
            ev["domain"] = domain
    return list(seen.values())


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--endpoint", default=os.environ.get("INGEST_ENDPOINT", "http://127.0.0.1:8080"))
    p.add_argument("--token", default=os.environ.get("INGEST_API_TOKEN"))
    p.add_argument("--source", choices=sorted(SOURCES), default=os.environ.get("COLLECTOR_SOURCE", "proc"))
    p.add_argument("--interval", type=float, default=float(os.environ.get("COLLECTOR_INTERVAL", 30)))
    p.add_argument("--collector-id", default=os.environ.get("COLLECTOR_ID", socket.gethostname()))
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument("--timeout", type=float, default=10)
    p.add_argument("--once", action="store_true", help="single pass then exit")
    p.add_argument("--dry-run", action="store_true", help="print events instead of sending")
    args = p.parse_args()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s collector: %(message)s")

    sender = Sender(args.endpoint, args.token, args.collector_id, args.batch_size, args.timeout)

    if args.source == "stdin":  # streaming: flush every --interval seconds or --batch-size events
        buf: dict[str, dict] = {}
        last = time.monotonic()
        for raw_ip, domain in source_stdin():
            ip = public_ip(raw_ip)
            if ip:
                ev = buf.setdefault(ip, {"destination_ip": ip})
                ev["timestamp"] = datetime.now(timezone.utc).isoformat()
                if domain:
                    ev["domain"] = domain
            if buf and (len(buf) >= args.batch_size or time.monotonic() - last >= args.interval):
                _emit(sender, list(buf.values()), args.dry_run)
                buf.clear()
                last = time.monotonic()
        if buf:
            _emit(sender, list(buf.values()), args.dry_run)
        return 0

    while True:
        events = collect(args.source)
        if events:
            _emit(sender, events, args.dry_run)
        else:
            log.debug("no public destinations observed")
        if args.once:
            return 0
        time.sleep(args.interval)


def _emit(sender: Sender, events: list[dict], dry_run: bool) -> None:
    if dry_run:
        for ev in events:
            print(json.dumps(ev))
    else:
        sender.send(events)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
