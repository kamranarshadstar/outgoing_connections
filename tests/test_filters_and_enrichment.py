from datetime import datetime, timedelta, timezone

import httpx
import pytest

import collector
import enricher
from routing_common.netutil import normalize_domain, parse_public_ip, parse_timestamp
from routing_common.runtime import Stopper

NON_PUBLIC = ["10.1.2.3", "172.16.0.1", "192.168.1.1", "127.0.0.1", "169.254.10.10",
              "224.0.0.251", "239.255.255.250", "255.255.255.255", "0.0.0.0", "100.64.1.1",
              "192.0.2.10", "::1", "::", "fe80::1", "fc00::1", "ff02::1", "2001:db8::1", "garbage"]
PUBLIC = ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"]


@pytest.mark.parametrize("ip", NON_PUBLIC)
def test_non_public_rejected(ip):
    assert parse_public_ip(ip) is None
    assert collector.public_ip(ip) is None


@pytest.mark.parametrize("ip", PUBLIC)
def test_public_accepted(ip):
    assert str(parse_public_ip(ip)) == ip
    assert collector.public_ip(ip) == ip


def test_ipv4_mapped_unwrapped():
    assert str(parse_public_ip("::ffff:8.8.8.8")) == "8.8.8.8"
    assert parse_public_ip("::ffff:10.0.0.1") is None


def test_domain_normalisation():
    assert normalize_domain("WWW.Example.COM.") == "www.example.com"
    assert normalize_domain("bücher.de") == "xn--bcher-kva.de"
    assert normalize_domain("localhost") is None
    assert normalize_domain("bad_domain!.com") is None


def test_timestamp_clamped_to_now():
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert parse_timestamp(future) <= datetime.now(timezone.utc)
    assert parse_timestamp(0).year == 1970
    assert parse_timestamp("2025-01-01T00:00:00Z").tzinfo is not None


def test_proc_net_parsing():
    assert collector._proc_addr("0808080A") == "10.8.8.8"
    assert collector._proc_addr("B80D0120000000000000000001000000") == "2001:db8::1"


@pytest.mark.parametrize("record,expected", [
    ({"autonomous_system_number": 15169, "autonomous_system_organization": "Google LLC"}, (15169, "Google LLC", None)),
    ({"asn": "AS13335", "as_name": "Cloudflare, Inc.", "country_code": "AU"}, (13335, "Cloudflare, Inc.", "AU")),
    ({"asn": "AS8075", "name": "Microsoft Corporation", "domain": "microsoft.com"}, (8075, "Microsoft Corporation", None)),
    ({"traits": {"autonomous_system_number": 3356, "isp": "Lumen"}}, (3356, "Lumen", None)),
    # wp-statistics/geo GeoLite2-City / DB-IP City Lite layout
    ({"continent": {"code": "NA"}, "country": {"iso_code": "us", "names": {"en": "United States"}}}, (None, None, "US")),
    ({"registered_country": {"iso_code": "DE"}}, (None, None, "DE")),
    ({"country": {"iso_code": "EU-bogus"}}, (None, None, None)),
])
def test_mmdb_record_extraction(record, expected):
    g = enricher.extract(record)
    assert (g.asn, g.org, g.country) == expected


def test_geo_merge_keeps_first_values():
    g = enricher.Geo(15169, None, None).merge(enricher.Geo(1, "Google LLC", "US"))
    assert (g.asn, g.org, g.country) == (15169, "Google LLC", "US") and g.complete


def test_external_lookup_parsing_and_retry(monkeypatch):
    monkeypatch.setattr(enricher, "EXTERNAL_RETRIES", 3)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={"status": "success", "as": "AS15169 Google LLC", "countryCode": "US",
                                         "org": "Google Public DNS", "isp": "Google LLC"})

    ext = enricher.ExternalLookup(httpx.Client(transport=httpx.MockTransport(handler)))
    ext.min_interval = 0
    stopper = Stopper()
    monkeypatch.setattr(stopper, "wait", lambda s: False)
    g = ext.lookup("8.8.8.8", stopper)
    assert (g.asn, g.org, g.country) == (15169, "Google Public DNS", "US")
    assert calls["n"] == 2


def test_aggregate_batch():
    import consumer

    msgs = [("1-0", {"ip": "8.8.8.8", "ts": "2026-01-01T00:00:00+00:00"}),
            ("2-0", {"ip": "8.8.8.8", "ts": "2026-01-02T00:00:00+00:00", "domain": "dns.google"}),
            ("3-0", {"ip": "10.0.0.1", "ts": "2026-01-02T00:00:00+00:00"})]
    agg = consumer.aggregate(msgs)
    assert list(agg) == ["8.8.8.8"]
    a = agg["8.8.8.8"]
    assert a.hits == 2 and a.domain == "dns.google"
    assert a.first.day == 1 and a.last.day == 2
