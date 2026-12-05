"""Local GeoIP (.mmdb) lookups shared by the Enricher Worker and the Web UI."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import maxminddb

log = logging.getLogger("routing_common.geo")


@dataclass
class Geo:
    asn: int | None = None
    org: str | None = None
    country: str | None = None

    def merge(self, other: "Geo") -> "Geo":
        """Fill fields that are still empty from `other`."""
        return Geo(self.asn or other.asn, self.org or other.org, self.country or other.country)

    @property
    def complete(self) -> bool:
        return bool(self.asn and self.org and self.country)

    @property
    def network_known(self) -> bool:
        return bool(self.asn and self.org)


def parse_asn(value) -> int | None:
    if value is None:
        return None
    s = str(value).strip().upper().removeprefix("AS")
    return int(s) if s.isdigit() and 0 < int(s) < 2**31 else None


def parse_country(value) -> str | None:
    s = str(value or "").strip().upper()
    return s if len(s) == 2 and s.isalpha() else None


def extract(record: dict) -> Geo:
    """Pull asn / org / country out of the common mmdb layouts.

    Supports wp-statistics/geo GeoLite2-City and DB-IP City Lite, MaxMind
    GeoLite2/GeoIP2 ASN, ISP, Country, City and Enterprise (`traits`), DB-IP
    ASN Lite and IPinfo (lite/asn/country_asn).
    """
    if not isinstance(record, dict):
        return Geo()
    traits = record.get("traits") if isinstance(record.get("traits"), dict) else {}
    asn = parse_asn(record.get("autonomous_system_number")
                     or traits.get("autonomous_system_number")
                     or record.get("asn"))
    org = (record.get("autonomous_system_organization")
           or traits.get("autonomous_system_organization")
           or record.get("as_name")
           or record.get("organization") or traits.get("organization")
           or record.get("isp") or traits.get("isp")
           or (record.get("name") if record.get("asn") else None))
    country = None
    for key in ("country", "registered_country"):  # MaxMind / DB-IP city layout
        if isinstance(record.get(key), dict):
            country = parse_country(record[key].get("iso_code"))
            if country:
                break
    country = country or parse_country(record.get("country_code"))  # IPinfo layout
    org = str(org).strip() if org else None
    return Geo(asn, org or None, country)


class LocalDatabases:
    """All *.mmdb files under GEOIP_DIR, re-opened when files change."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._signature: tuple = ()
        self._readers: list[tuple[str, maxminddb.Reader]] = []
        self.newest: datetime | None = None  # mtime of the newest loaded file

    @property
    def loaded(self) -> bool:
        return bool(self._readers)

    def refresh(self) -> bool:
        """Reload if files changed. Returns True when a (re)load happened."""
        files = sorted(f for f in self.root.rglob("*.mmdb") if not f.name.startswith(".")) \
            if self.root.is_dir() else []
        try:
            signature = tuple((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in files)
        except FileNotFoundError:  # file swapped mid-scan; try next loop
            return False
        if signature == self._signature:
            return False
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
            meta = reader.metadata()
            log.info("loaded %s (%s, built %s)", f, meta.database_type,
                     datetime.fromtimestamp(meta.build_epoch, timezone.utc).date())
        # ASN/ISP-type databases first: they are authoritative for asn/org
        readers.sort(key=lambda nr: 0 if any(k in nr[1].metadata().database_type.lower()
                                               for k in ("asn", "isp")) else 1)
        self._readers = readers
        self._signature = signature
        self.newest = (datetime.fromtimestamp(max(s[1] for s in signature) / 1e9, timezone.utc)
                       if signature else None)
        if not readers:
            log.warning("no .mmdb databases found under %s", self.root)
        return True

    def lookup(self, ip: str) -> Geo:
        geo = Geo()
        for _name, reader in self._readers:
            try:
                rec = reader.get(ip)
            except ValueError:
                continue
            if rec:
                geo = geo.merge(extract(rec))
            if geo.complete:
                break
        return geo
