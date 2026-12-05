from routing_common.resolver import Rule, RuleSet

RULES = [
    Rule(1, "default", "*", "isp1", 1000),
    Rule(2, "org", "Google", "isp2"),
    Rule(3, "asn", "AS15169", "isp3"),
    Rule(4, "domain", "google.com", "isp4"),
    Rule(5, "ip", "8.8.8.0/24", "isp5"),
    Rule(6, "category", "Streaming", "isp6"),
    Rule(7, "ip", "8.8.8.8", "isp7"),
    Rule(8, "domain", "mail.google.com", "isp8"),
    Rule(9, "org", "Google Cloud", "isp9"),
    Rule(10, "country", "us", "isp10"),
]
rs = RuleSet.build(RULES)


def isp(ip, domain=None, asn=None, org=None, category=None, country=None):
    return rs.resolve(ip, domain, asn, org, category, country).target_isp


def test_strict_type_precedence():
    full = dict(domain="www.google.com", asn=15169, org="Google LLC", category="streaming", country="US")
    assert isp("8.8.8.8", **full) == "isp7"            # ip beats everything
    assert isp("8.8.4.4", **full) == "isp4"            # domain
    assert isp("8.8.4.4", asn=15169, org="Google LLC", category="streaming") == "isp3"
    assert isp("8.8.4.4", org="Google LLC", category="streaming") == "isp2"
    assert isp("8.8.4.4", category="STREAMING", country="US") == "isp6"
    assert isp("8.8.4.4", country="us") == "isp10"     # country below category
    assert isp("8.8.4.4", country="DE") == "isp1"
    assert isp("8.8.4.4") == "isp1"


def test_most_specific_within_type_at_equal_priority():
    assert isp("8.8.8.9") == "isp5"                     # /24 when /32 does not match
    assert isp("1.2.3.4", domain="mail.google.com") == "isp8"
    assert isp("1.2.3.4", domain="smtp.mail.google.com") == "isp8"
    assert isp("1.2.3.4", domain="notgoogle.com") == "isp1"   # label boundary
    assert isp("1.2.3.4", org="Google Cloud Platform") == "isp9"


def test_priority_beats_specificity_within_type():
    r = RuleSet.build([Rule(1, "ip", "10.0.0.0/8", "wide", 10), Rule(2, "ip", "10.1.1.1", "narrow", 100)])
    assert r.resolve("10.1.1.1", None, None, None, None).target_isp == "wide"


def test_ipv6_and_family_mismatch():
    r = RuleSet.build([Rule(1, "ip", "2001:db8::/32", "v6")], fallback_isp="dflt")
    assert r.resolve("2001:db8::1", None, None, None, None).target_isp == "v6"
    assert r.resolve("8.8.8.8", None, None, None, None).target_isp == "dflt"


def test_invalid_rules_are_skipped_and_no_default():
    r = RuleSet.build([Rule(1, "ip", "not-an-ip", "x"), Rule(2, "asn", "ASxyz", "y"), Rule(3, "bogus", "v", "z"),
                       Rule(4, "country", "USA", "w")])
    assert len(r.invalid) == 4
    assert r.resolve("8.8.8.8", None, None, None, None).target_isp is None


def test_explain_agrees_with_resolve():
    from routing_common.resolver import PRECEDENCE
    cases = [
        dict(ip="8.8.8.8", domain="www.google.com", asn=15169, org_name="Google LLC", category="streaming", country_code="US"),
        dict(ip="8.8.4.4", domain=None, asn=15169, org_name="Google Cloud LLC", category=None, country_code="US"),
        dict(ip="1.2.3.4", domain="smtp.mail.google.com", asn=None, org_name=None, category=None, country_code=None),
        dict(ip="1.2.3.4", domain=None, asn=None, org_name=None, category=None, country_code="us"),
        dict(ip="1.2.3.4", domain=None, asn=None, org_name=None, category=None, country_code=None),
    ]
    for c in cases:
        trace = rs.explain(**c)
        assert [t for t, _ in trace] == list(PRECEDENCE)
        first = next((rules[0] for _t, rules in trace if rules), None)
        assert (first.target_isp if first else None) == rs.resolve(**c).target_isp
    trace = dict(rs.explain(**cases[0]))
    assert [r.id for r in trace["ip"]] == [7, 5] and [r.id for r in trace["org"]] == [2]


def test_validate_rule():
    import pytest
    from routing_common.resolver import validate_rule
    assert validate_rule("ip", "198.51.100.7/24") == "198.51.100.0/24"
    assert validate_rule("domain", "*.Example.COM.") == "example.com"
    assert validate_rule("asn", "as15169") == "15169"
    assert validate_rule("country", "de") == "DE"
    assert validate_rule("default", "anything") == "*"
    assert validate_rule("org", " Google ") == "Google"
    for t, v in [("ip", "nope"), ("domain", "localhost"), ("asn", "x1"), ("country", "DEU"), ("bogus", "x"), ("org", "")]:
        with pytest.raises(ValueError):
            validate_rule(t, v)


def test_routes_digest_changes_only_with_routing():
    exporter = __import__("exporter")
    a = [{"destination_ip": "1.1.1.1", "target_isp": "isp1", "matched_rule_id": 1, "hit_count": 5},
         {"destination_ip": "8.8.8.8", "target_isp": "isp2", "matched_rule_id": 2, "hit_count": 9}]
    same_routing = [dict(r, hit_count=r["hit_count"] + 100) for r in a]   # only traffic changed
    moved = [a[0], dict(a[1], target_isp="isp1", matched_rule_id=5)]      # e.g. category changed
    assert exporter.routes_digest(a) == exporter.routes_digest(same_routing)
    assert exporter.routes_digest(a) != exporter.routes_digest(moved)
