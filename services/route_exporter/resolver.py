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


def _d(r: Rule) -> Decision:
    return Decision(r.target_isp, r.id or None, r.match_type, r.match_value)
