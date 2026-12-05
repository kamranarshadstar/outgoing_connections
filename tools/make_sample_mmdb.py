#!/usr/bin/env python3
"""Generate tiny *sample* .mmdb files for an end-to-end test without a
MaxMind/DB-IP/IPinfo licence. NOT for production routing decisions.

    pip install mmdb-writer==0.2.7 netaddr==1.3.0
    python tools/make_sample_mmdb.py ./data/geoip

Writes:
    <dir>/asn/Sample-ASN.mmdb                    (GeoLite2-ASN layout)
    <dir>/wp-statistics/geo/Sample-City.mmdb     (GeoLite2-City layout, no ASN)
"""
import sys
from pathlib import Path

from mmdb_writer import MMDBWriter
from netaddr import IPSet

ASN = {
    "8.8.8.0/24": (15169, "Google LLC"),
    "142.250.0.0/15": (15169, "Google LLC"),
    "1.1.1.0/24": (13335, "Cloudflare, Inc."),
    "20.0.0.0/11": (8075, "Microsoft Corporation"),
    "2001:4860::/32": (15169, "Google LLC"),
}
CITY = {
    "8.8.8.0/24": "US",
    "1.1.1.0/24": "AU",
    "20.0.0.0/11": "US",
}


def main(root: Path) -> None:
    (root / "asn").mkdir(parents=True, exist_ok=True)
    (root / "wp-statistics" / "geo").mkdir(parents=True, exist_ok=True)

    w = MMDBWriter(ip_version=6, database_type="GeoLite2-ASN", ipv4_compatible=True)
    for net, (asn, org) in ASN.items():
        w.insert_network(IPSet([net]), {"autonomous_system_number": asn,
                                        "autonomous_system_organization": org})
    w.to_db_file(str(root / "asn" / "Sample-ASN.mmdb"))

    w = MMDBWriter(ip_version=6, database_type="GeoLite2-City", ipv4_compatible=True)
    for net, cc in CITY.items():
        w.insert_network(IPSet([net]), {"country": {"iso_code": cc}})
    w.to_db_file(str(root / "wp-statistics" / "geo" / "Sample-City.mmdb"))
    print(f"sample databases written under {root}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "./data/geoip"))
