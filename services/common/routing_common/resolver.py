"""Routing Rules resolution (pure, no I/O).

Strict precedence by match_type:
    ip > domain > asn > org > category > country > default
(country sits below category: an operator-assigned category is more specific
than the geography of the destination).
Within one match_type: lowest priority value, then most specific match
(longest CIDR prefix / longest domain suffix / longest org substring), then
lowest rule id.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field

PRECEDENCE = ("ip", "domain", "asn", "org", "category", "country", "default")


@dataclass(frozen=True)
class Rule:
    id: int
    match_type: str
    match_value: str
    target_isp: str
    priority: int = 100


@dataclass(frozen=True)
class Decision:
    target_isp: str | None
    rule_id: int | None
    match_type: str | None
    match_value: str | None


@dataclass
class RuleSet:
    ip: list[tuple[tuple, ipaddress._BaseNetwork, Rule]] = field(default_factory=list)
    domain: dict[str, list[tuple[tuple, Rule]]] = field(default_factory=dict)
    asn: dict[int, list[tuple[tuple, Rule]]] = field(default_factory=dict)
    org: list[tuple[tuple, str, Rule]] = field(default_factory=list)
    category: dict[str, list[tuple[tuple, Rule]]] = field(default_factory=dict)
    country: dict[str, list[tuple[tuple, Rule]]] = field(default_factory=dict)
    default: Rule | None = None
    invalid: list[Rule] = field(default_factory=list)

    @classmethod
    def build(cls, rules: list[Rule], fallback_isp: str | None = None) -> "RuleSet":
        rs = cls()
        for r in rules:
            v = r.match_value.strip()
            t = r.match_type
            try:
                if t == "ip":
                    net = ipaddress.ip_network(v, strict=False)
                    rs.ip.append(((r.priority, -net.prefixlen, r.id), net, r))
                elif t == "domain":
                    d = v.lower().rstrip(".").removeprefix("*.").lstrip(".")
                    rs.domain.setdefault(d, []).append(((r.priority, -len(d), r.id), r))
                elif t == "asn":
                    rs.asn.setdefault(int(v.upper().removeprefix("AS")), []).append(((r.priority, r.id), r))
                elif t == "org":
                    rs.org.append(((r.priority, -len(v), r.id), v.casefold(), r))
                elif t == "category":
                    rs.category.setdefault(v.casefold(), []).append(((r.priority, r.id), r))
                elif t == "country":
                    cc = v.upper()
                    if len(cc) != 2 or not cc.isalpha():
                        raise ValueError(v)
                    rs.country.setdefault(cc, []).append(((r.priority, r.id), r))
                elif t == "default":
                    if rs.default is None or (r.priority, r.id) < (rs.default.priority, rs.default.id):
                        rs.default = r
                else:
                    rs.invalid.append(r)
            except ValueError:
                rs.invalid.append(r)
        rs.ip.sort(key=lambda x: x[0])
        rs.org.sort(key=lambda x: x[0])
        if rs.default is None and fallback_isp:
            rs.default = Rule(0, "default", "*", fallback_isp, 2**31 - 1)
        return rs

    def resolve(self, ip: str, domain: str | None, asn: int | None,
                org_name: str | None, category: str | None,
                country_code: str | None = None) -> Decision:
        addr = ipaddress.ip_address(ip)
        for _key, net, r in self.ip:  # already ordered by (priority, specificity, id)
            if addr.version == net.version and addr in net:
                return _d(r)

        if domain:
            d = domain.lower().rstrip(".")
            labels = d.split(".")
            cands = []
            for i in range(len(labels)):
                cands.extend(self.domain.get(".".join(labels[i:]), ()))
            if cands:
                return _d(min(cands, key=lambda x: x[0])[1])

        if asn is not None and asn in self.asn:
            return _d(min(self.asn[asn], key=lambda x: x[0])[1])

        if org_name:
            o = org_name.casefold()
            for _key, needle, r in self.org:
                if needle in o:
                    return _d(r)

        if category and category.casefold() in self.category:
            return _d(min(self.category[category.casefold()], key=lambda x: x[0])[1])

        if country_code and country_code.upper() in self.country:
            return _d(min(self.country[country_code.upper()], key=lambda x: x[0])[1])

        if self.default is not None:
            return _d(self.default)
        return Decision(None, None, None, None)


    def explain(self, ip: str, domain: str | None, asn: int | None,
                org_name: str | None, category: str | None,
                country_code: str | None = None) -> list[tuple[str, list[Rule]]]:
        """Every matching rule per match_type, in precedence order.

        Within each type the rules are ordered best-first, so the decision is
        the first rule of the first non-empty type (same result as resolve()).
        Used by the Web UI's rule tester; resolve() stays the fast path.
        """
        addr = ipaddress.ip_address(ip)
        out: dict[str, list[Rule]] = {t: [] for t in PRECEDENCE}
        out["ip"] = [r for _k, net, r in self.ip if addr.version == net.version and addr in net]
        if domain:
            labels = domain.lower().rstrip(".").split(".")
            cands = [c for i in range(len(labels)) for c in self.domain.get(".".join(labels[i:]), ())]
            out["domain"] = [r for _k, r in sorted(cands, key=lambda x: x[0])]
        if asn is not None:
            out["asn"] = [r for _k, r in sorted(self.asn.get(asn, ()), key=lambda x: x[0])]
        if org_name:
            o = org_name.casefold()
            out["org"] = [r for _k, needle, r in self.org if needle in o]
        if category:
            out["category"] = [r for _k, r in sorted(self.category.get(category.casefold(), ()), key=lambda x: x[0])]
        if country_code:
            out["country"] = [r for _k, r in sorted(self.country.get(country_code.upper(), ()), key=lambda x: x[0])]
        if self.default is not None:
            out["default"] = [self.default]
        return [(t, out[t]) for t in PRECEDENCE]


def _d(r: Rule) -> Decision:
    return Decision(r.target_isp, r.id or None, r.match_type, r.match_value)


def validate_rule(match_type: str, match_value: str) -> str:
    """Validate and normalise a rule value; raises ValueError with a message."""
    t = (match_type or "").strip().lower()
    v = (match_value or "").strip()
    if t not in PRECEDENCE:
        raise ValueError(f"unknown match type {match_type!r}")
    if not v:
        raise ValueError("match value is required")
    if t == "ip":
        try:
            return str(ipaddress.ip_network(v, strict=False))
        except ValueError:
            raise ValueError("must be an IP address or CIDR, e.g. 203.0.113.7 or 198.51.100.0/24") from None
    if t == "domain":
        d = v.lower().rstrip(".").removeprefix("*.").lstrip(".")
        labels = d.split(".")
        if len(labels) < 2 or not all(lbl and len(lbl) <= 63 and all(c.isalnum() or c == "-" for c in lbl)
                                      for lbl in labels):
            raise ValueError("must be a domain such as example.com (sub-domains match too)")
        return d
    if t == "asn":
        n = v.upper().removeprefix("AS")
        if not n.isdigit() or not 0 < int(n) < 2**32:
            raise ValueError("must be an AS number such as 15169 or AS15169")
        return n
    if t == "country":
        if len(v) != 2 or not v.isalpha():
            raise ValueError("must be a 2-letter ISO country code such as DE")
        return v.upper()
    if t == "default":
        return "*"
    if len(v) > 200:
        raise ValueError("value is too long")
    return v  # org / category: free text
