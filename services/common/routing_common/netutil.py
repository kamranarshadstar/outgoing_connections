"""Address and domain normalisation shared by collectors, ingest and workers."""
from __future__ import annotations

import ipaddress
import re
from datetime import datetime, timezone

_LIMITED_BROADCAST = ipaddress.IPv4Address("255.255.255.255")
_LABEL_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def parse_public_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Return the address if it is a routable public (global unicast) IP, else None.

    Rejects private, loopback, link-local, multicast, broadcast, reserved,
    unspecified, CGNAT/shared, documentation and other non-global ranges.
    IPv4-mapped IPv6 addresses are unwrapped first.
    """
    try:
        ip = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.scope_id:
            return None
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip == _LIMITED_BROADCAST
        or not ip.is_global
    ):
        return None
    return ip


def normalize_domain(value: str | None) -> str | None:
    """Lower-case, strip trailing dot, IDNA-encode. Returns None if invalid/empty."""
    if value is None:
        return None
    d = str(value).strip().rstrip(".").lower()
    if not d:
        return None
    if d.startswith("*."):
        d = d[2:]
    try:
        d = d.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if len(d) > 253:
        return None
    labels = d.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.match(lbl) for lbl in labels):
        return None
    return d


def parse_timestamp(value) -> datetime:
    """Parse ISO-8601 / epoch seconds; default now; clamp future timestamps to now."""
    now = datetime.now(timezone.utc)
    if value is None or value == "":
        return now
    if isinstance(value, (int, float)):
        ts = datetime.fromtimestamp(float(value), tz=timezone.utc)
    else:
        s = str(value).strip()
        try:
            ts = datetime.fromtimestamp(float(s), tz=timezone.utc)
        except ValueError:
            ts = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
    if ts > now:  # clock-skewed collectors must not push last_seen into the future
        ts = now
    return ts.astimezone(timezone.utc)
