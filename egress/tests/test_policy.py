"""Egress policy decisions (stdlib-only).

Run without pytest:   python3 tests/test_policy.py   (from egress/)
Run with pytest:      pytest tests/test_policy.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import policy  # noqa: E402
from policy import Rule, decide, host_matches, parse_feed, parse_rules, target_allowed  # noqa: E402

NOW = 1_000_000.0


def _d(source, host, port=443, *, feed=(), yaml_rules=(), db_rules=()):
    return decide(source, host, port, feed=list(feed), yaml_rules=list(yaml_rules),
                  db_rules=list(db_rules), now=NOW)


def test_host_glob_matches_subdomains_only():
    assert host_matches("*.github.com", "api.github.com")
    assert host_matches("*.github.com", "a.b.github.com")
    assert not host_matches("*.github.com", "github.com")
    assert not host_matches("*.github.com", "evilgithub.com")
    assert host_matches("GitHub.com", "github.com.")
    assert not host_matches("github.com", "api.github.com")


def test_default_is_deny_and_approvable():
    d = _d("sandbox", "example.com")
    assert not d.allowed and d.approvable and d.reason == "no_rule"


def test_rules_are_source_scoped():
    rules = parse_rules({"allow": [{"source": "agent", "host": "api.telegram.org"}]})
    assert _d("agent", "api.telegram.org", yaml_rules=rules).allowed
    assert not _d("sandbox", "api.telegram.org", yaml_rules=rules).allowed
    star = parse_rules({"allow": [{"source": "*", "host": "pypi.org"}]})
    assert _d("voice", "pypi.org", yaml_rules=star).allowed


def test_ports_default_to_web_ports_and_are_enforced():
    rules = parse_rules({"allow": [{"source": "sandbox", "host": "pypi.org"}]})
    assert _d("sandbox", "pypi.org", 443, yaml_rules=rules).allowed
    assert _d("sandbox", "pypi.org", 80, yaml_rules=rules).allowed
    assert not _d("sandbox", "pypi.org", 22, yaml_rules=rules).allowed
    rules = parse_rules({"allow": [{"source": "agent", "host": "h", "ports": [8080]}]})
    assert _d("agent", "h", 8080, yaml_rules=rules).allowed
    assert not _d("agent", "h", 443, yaml_rules=rules).allowed


def test_deny_beats_allow_and_feed_is_not_approvable():
    allow = parse_rules({"allow": [{"source": "*", "host": "pastebin.com"}]})
    feed = parse_feed({"hosts": ["pastebin.com", "*.ngrok.io"]})
    d = _d("sandbox", "pastebin.com", feed=feed, yaml_rules=allow)
    assert not d.allowed and not d.approvable and d.reason == "deny_feed"
    db_allow = [Rule(host="x.ngrok.io", source="sandbox", ports=(443,), rule_id=1)]
    assert not _d("sandbox", "x.ngrok.io", feed=feed, db_rules=db_allow).allowed

    rules = parse_rules({"allow": [{"source": "*", "host": "*.example.com"}],
                         "deny": [{"source": "sandbox", "host": "bad.example.com"}]})
    d = _d("sandbox", "bad.example.com", yaml_rules=rules)
    assert not d.allowed and not d.approvable and d.reason == "policy_deny"
    assert _d("agent", "bad.example.com", yaml_rules=rules).allowed


def test_db_deny_beats_yaml_allow():
    allow = parse_rules({"allow": [{"source": "sandbox", "host": "example.com"}]})
    deny = [Rule(host="example.com", source="sandbox", ports=(443,), action="deny", rule_id=7)]
    d = _d("sandbox", "example.com", yaml_rules=allow, db_rules=deny)
    assert not d.allowed and not d.approvable and d.reason == "denied_by_approver"


def test_db_allow_and_once_expiry():
    live = Rule(host="example.com", source="sandbox", ports=(443,), expires_at=NOW + 60, rule_id=3)
    dead = Rule(host="example.com", source="sandbox", ports=(443,), expires_at=NOW - 1, rule_id=4)
    d = _d("sandbox", "example.com", db_rules=[live])
    assert d.allowed and d.rule.rule_id == 3
    assert not _d("sandbox", "example.com", db_rules=[dead]).allowed


def test_allow_star_host_is_refused():
    try:
        parse_rules({"allow": [{"source": "*", "host": "*"}]})
    except ValueError:
        pass
    else:
        raise AssertionError("allow-all rule should be refused")


def test_open_mode_allows_unlisted_but_denies_still_win():
    d = decide("sandbox", "new.example", 22, feed=[], yaml_rules=[], db_rules=[], now=NOW, open_mode=True)
    assert d.allowed and d.reason == "open_mode" and not d.first_contact
    assert not d.rule.allow_private
    feed = parse_feed({"hosts": ["pastebin.com"]})
    deny = parse_rules({"deny": [{"source": "*", "host": "bad.example"}]})
    db_deny = [Rule(host="nope.example", source="sandbox", ports=(443,), action="deny", rule_id=1)]
    for host in ("pastebin.com", "bad.example", "nope.example"):
        assert not decide("sandbox", host, 443, feed=feed, yaml_rules=deny, db_rules=db_deny,
                          now=NOW, open_mode=True).allowed, host
    allow = parse_rules({"allow": [{"source": "sandbox", "host": "pypi.org"}]})
    assert decide("sandbox", "pypi.org", 443, feed=[], yaml_rules=allow, db_rules=[], now=NOW,
                  open_mode=True).reason == "policy_allow", "listed hosts aren't logged as open-mode hits"


def test_private_literals_need_a_yaml_rule_not_approvals_or_open_mode():
    approved = [Rule(host="192.168.2.1", source="sandbox", ports=(443,), rule_id=5)]
    for kw in ({"db_rules": approved}, {"open_mode": True}, {}):
        d = decide("sandbox", "192.168.2.1", 443, feed=[], yaml_rules=[], now=NOW,
                   **{"db_rules": [], **kw})
        assert not d.allowed and not d.approvable and d.reason == "private_address", kw
    assert decide("sandbox", "[fd00::1]", 443, feed=[], yaml_rules=[], db_rules=[], now=NOW,
                  open_mode=True).reason == "private_address"
    yaml_lan = parse_rules({"allow": [{"source": "sandbox", "host": "192.168.2.1", "allow_private": True}]})
    assert _d("sandbox", "192.168.2.1", yaml_rules=yaml_lan).allowed
    assert _d("sandbox", "8.8.8.8", db_rules=[Rule(host="8.8.8.8", source="sandbox", ports=(443,))]).allowed


def test_first_contact_window_is_kept_on_db_rules():
    r = Rule(host="h", source="sandbox", ports=(443,), rule_id=1, created_at=NOW - 10)
    d = _d("sandbox", "h", db_rules=[r])
    assert d.first_contact
    old = Rule(host="h", source="sandbox", ports=(443,), rule_id=1,
               created_at=NOW - policy.FIRST_CONTACT_SECONDS - 1)
    assert not _d("sandbox", "h", db_rules=[old]).first_contact
    yaml_rule = parse_rules({"allow": [{"source": "sandbox", "host": "h"}]})
    assert not _d("sandbox", "h", yaml_rules=yaml_rule).first_contact


def test_ssrf_guard():
    assert target_allowed(["93.184.216.34"], allow_private=False)[0]
    for ip in ("127.0.0.1", "::1", "169.254.169.254", "0.0.0.0", "224.0.0.1", "fe80::1"):
        assert not target_allowed([ip], allow_private=True)[0], ip
    for ip in ("10.0.0.5", "192.168.2.115", "172.17.0.1", "100.64.0.1", "fd00::1"):
        assert not target_allowed([ip], allow_private=False)[0], ip
        assert target_allowed([ip], allow_private=True)[0], ip
    # Any bad address in the answer refuses the whole name (DNS rebinding).
    assert not target_allowed(["93.184.216.34", "127.0.0.1"], allow_private=False)[0]
    assert not target_allowed([], allow_private=False)[0]


def test_allow_private_flag_is_parsed():
    rules = parse_rules({"allow": [{"source": "agent", "host": "host.docker.internal",
                                    "ports": [8080], "allow_private": True}]})
    d = _d("agent", "host.docker.internal", 8080, yaml_rules=rules)
    assert d.allowed and d.rule.allow_private


def test_lockdown_leaves_only_lan_rules_and_the_agents_telegram():
    rules = parse_rules({"allow": [
        {"source": "*", "host": "api.telegram.org"},
        {"source": "sandbox", "host": "pypi.org"},
        {"source": "sandbox", "host": "192.168.2.114", "ports": [445], "allow_private": True}],
        "deny": [{"source": "sandbox", "host": "192.168.2.9"}]})
    approved = [Rule(host="github.com", source="sandbox", ports=(443,), rule_id=1)]

    def d(source, host, port=443):
        return decide(source, host, port, feed=[], yaml_rules=rules, db_rules=approved, now=NOW,
                      open_mode=True, lockdown=True)

    assert d("agent", "api.telegram.org").allowed
    assert d("sandbox", "192.168.2.114", 445).allowed
    for source, host, port in (("sandbox", "api.telegram.org", 443), ("agent", "api.telegram.org", 80),
                               ("sandbox", "pypi.org", 443), ("sandbox", "github.com", 443),
                               ("sandbox", "new.example", 443)):
        r = d(source, host, port)
        assert not r.allowed and not r.approvable and r.reason == "lockdown", (source, host, port)
    assert d("sandbox", "192.168.2.1").reason == "private_address"
    assert d("sandbox", "192.168.2.9").reason == "policy_deny"


def test_is_lan_needs_every_address_private():
    assert policy.is_lan(["192.168.2.114", "fd00::1", "100.64.0.1", "::ffff:10.0.0.5"])
    assert not policy.is_lan(["192.168.2.114", "93.184.216.34"])
    assert not policy.is_lan(["2606:4700::1111"])
    assert not policy.is_lan([])


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
