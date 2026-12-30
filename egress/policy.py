"""Egress decisions: which (source service, host, port) may leave the stack.

Pure logic shared by the enforcer and its tests. Rules come from three places,
checked in this order (the first match decides):

1. the deny feed (paste sites, file drops, webhook catchers, tunnels) — hard,
   no approval can lift it;
2. `deny:` rules in policy.yaml — hard;
3. deny rules an approver created (DB) — hard until revoked;
4. `allow:` rules in policy.yaml;
5. a private/LAN address literal — hard, only a YAML `allow_private` rule (step 4)
   opens one;
6. allow rules an approver created (DB), `once` until they expire;
7. open mode (an approver switched it on, usually with an expiry): allow;
8. otherwise deny, and the attempt becomes a pending request a human can approve.

Lockdown (EGRESS_LOCKDOWN) shortens that: after the denies, only `allow_private`
YAML rules and the agent's Telegram API rule count, and nothing is approvable.

Names that resolve to private addresses are caught later by `target_allowed`.
"""
from __future__ import annotations

import ipaddress
import logging
import os
from dataclasses import dataclass

log = logging.getLogger("egress.policy")

WEB_PORTS = (80, 443)
# A host approved this recently is "first contact": uploads to it are capped.
FIRST_CONTACT_SECONDS = 24 * 3600
# The one internet destination lockdown keeps. Agent only: from the sandbox, code
# could post to Telegram with someone else's bot token.
TELEGRAM = ("agent", "api.telegram.org", 443)


@dataclass(frozen=True)
class Rule:
    host: str
    source: str = "*"
    ports: tuple[int, ...] = WEB_PORTS
    action: str = "allow"
    allow_private: bool = False
    expires_at: float | None = None
    rule_id: int | None = None
    created_at: float | None = None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    approvable: bool = False
    rule: Rule | None = None
    first_contact: bool = False


def _norm(host: str) -> str:
    return host.strip().lower().rstrip(".")


def host_matches(pattern: str, host: str) -> bool:
    """`*.example.com` matches any subdomain (not the apex); anything else is exact."""
    pattern, host = _norm(pattern), _norm(host)
    if pattern.startswith("*."):
        return host.endswith(pattern[1:])
    return pattern == host


def _matches(rule: Rule, source: str, host: str, port: int, now: float) -> bool:
    if rule.expires_at is not None and rule.expires_at <= now:
        return False
    return (rule.source in ("*", source) and (not rule.ports or port in rule.ports)
            and host_matches(rule.host, host))


def _rule(entry: dict, action: str) -> Rule:
    host = str(entry["host"])
    if action == "allow" and _norm(host) in ("*", "*."):
        raise ValueError("an allow-all rule defeats the policy; list hosts explicitly")
    ports = tuple(int(p) for p in entry.get("ports") or WEB_PORTS)
    return Rule(host=host, source=str(entry.get("source", "*")), ports=ports, action=action,
                allow_private=bool(entry.get("allow_private", False)))


def parse_rules(data: dict | None) -> list[Rule]:
    data = data or {}
    return ([_rule(e, "deny") for e in data.get("deny") or []]
            + [_rule(e, "allow") for e in data.get("allow") or []])


def parse_feed(data: dict | None) -> list[Rule]:
    return [Rule(host=str(h), ports=(), action="deny")
            for h in (data or {}).get("hosts") or []]


def decide(source: str, host: str, port: int, *, feed: list[Rule], yaml_rules: list[Rule],
           db_rules: list[Rule], now: float, open_mode: bool = False,
           lockdown: bool = False) -> Decision:
    hit = lambda rules, action: next(  # noqa: E731
        (r for r in rules if r.action == action and _matches(r, source, host, port, now)), None)
    if r := hit(feed, "deny"):
        return Decision(False, "deny_feed", rule=r)
    if r := hit(yaml_rules, "deny"):
        return Decision(False, "policy_deny", rule=r)
    if r := hit(db_rules, "deny"):
        return Decision(False, "denied_by_approver", rule=r)
    if lockdown and (source, _norm(host), port) != TELEGRAM:
        yaml_rules = [r for r in yaml_rules if r.allow_private]
    if r := hit(yaml_rules, "allow"):
        return Decision(True, "policy_allow", rule=r)
    if is_private_literal(host):
        return Decision(False, "private_address")
    if lockdown:
        return Decision(False, "lockdown")
    if r := hit(db_rules, "allow"):
        recent = r.created_at is not None and now - r.created_at < FIRST_CONTACT_SECONDS
        return Decision(True, "approved", rule=r, first_contact=recent)
    if open_mode:
        return Decision(True, "open_mode", rule=Rule(host=host, source=source, ports=(port,)))
    return Decision(False, "no_rule", approvable=True)


def is_private_literal(host: str) -> bool:
    """An IP literal that `target_allowed` would refuse without allow_private."""
    try:
        ipaddress.ip_address(_norm(host).strip("[]"))
    except ValueError:
        return False
    return not target_allowed([_norm(host).strip("[]")], allow_private=False)[0]


def target_allowed(ips: list[str], allow_private: bool) -> tuple[bool, str]:
    """SSRF guard over every address a name resolved to. Loopback, link-local
    (incl. cloud metadata), multicast and unspecified are never reachable;
    private and carrier-grade NAT ranges only when the rule allows it."""
    if not ips:
        return False, "name did not resolve"
    for raw in ips:
        ip = ipaddress.ip_address(raw)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            return False, f"{ip} is never reachable"
        if (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")) and not allow_private:
            return False, f"{ip} is a private address"
        if ip.is_reserved:
            return False, f"{ip} is reserved"
    return True, "ok"


def is_lan(ips: list[str]) -> bool:
    """Every address is off the public internet (lockdown's check on allow_private rules)."""
    addrs = [ipaddress.ip_address(raw) for raw in ips]
    return bool(addrs) and not any((getattr(ip, "ipv4_mapped", None) or ip).is_global for ip in addrs)


class FilePolicy:
    """policy.yaml + the deny feed, reloaded when either file changes."""

    def __init__(self, policy_path: str, feed_path: str):
        self.paths = (policy_path, feed_path)
        self._stamp: tuple | None = None
        self._rules: list[Rule] = []
        self._feed: list[Rule] = []

    def current(self) -> tuple[list[Rule], list[Rule]]:
        stamp = tuple(os.path.getmtime(p) if os.path.exists(p) else None for p in self.paths)
        if stamp != self._stamp:
            import yaml

            def load(p):
                if not os.path.exists(p):
                    return {}
                with open(p) as f:
                    return yaml.safe_load(f) or {}

            self._stamp = stamp
            try:
                rules, feed = parse_rules(load(self.paths[0])), parse_feed(load(self.paths[1]))
            except Exception:  # noqa: BLE001 - a bad edit keeps the last good policy
                log.exception("policy reload failed; keeping the previous rules")
            else:
                self._rules, self._feed = rules, feed
                log.info("policy loaded: %d rules, %d feed hosts", len(rules), len(feed))
        return self._rules, self._feed
