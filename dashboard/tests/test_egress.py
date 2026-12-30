"""Dashboard egress approvals: token-gated decisions, revocation, listing.

Run:  cd dashboard && uv run -p 3.12 --with-requirements requirements.txt --with httpx python tests/test_egress.py
"""
from __future__ import annotations

import contextlib
import os
import sys
from datetime import datetime, timezone

os.environ.setdefault("DATABASE_URL", "postgresql://unused")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

import app as dash  # noqa: E402

T = datetime(2026, 11, 29, tzinfo=timezone.utc)


class Cur:
    def __init__(self, rows):
        self.rows = rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None

    async def fetchall(self):
        return self.rows


class Conn:
    def __init__(self):
        self.requests = {7: dict(source="sandbox", host="pypi.org", port=443, status="pending"),
                         8: dict(source="searxng", host="cse.google.com", port=443, status="approved"),
                         9: dict(source="voice", host="tracker.example", port=443, status="blocked"),
                         10: dict(source="sandbox", host="crates.io", port=443, status="seen")}
        self.active = set()  # request ids with an unexpired rule
        self.sql: list[tuple[str, tuple]] = []

    @property
    def pending(self):
        return {k for k, r in self.requests.items() if r["status"] == "pending"}

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.sql.append((s, params))
        if s.startswith("SELECT source, host, port FROM egress_request"):
            r = self.requests.get(params[0])
            ok = (r and r["status"] in ("pending", "approved", "denied", "seen")
                  and "'seen'" in s and "NOT EXISTS" in s and params[0] not in self.active)
            return Cur([r] if ok else [])
        if s.startswith("INSERT INTO egress_rule"):
            self.active.add(params[6])
        if s.startswith("UPDATE egress_request SET status"):
            self.requests[params[2]]["status"] = params[0]
        if s.startswith("UPDATE egress_rule SET expires_at"):
            return Cur([{"id": params[0]}] if params[0] == 3 else [])
        if s.startswith("SELECT"):
            return Cur([])
        return Cur([])


class Pool:
    def __init__(self):
        self.conn = Conn()

    @contextlib.asynccontextmanager
    async def connection(self):
        yield self.conn


def _client(token="s3cret-token-value"):
    dash.DASHBOARD_TOKEN = token
    dash._pool = Pool()
    return TestClient(dash.app), dash._pool.conn


def test_decide_requires_token():
    c, conn = _client()
    assert c.post("/api/egress/7/decide", json={"action": "once"}).status_code == 401
    assert c.post("/api/egress/7/decide", json={"action": "once"},
                  headers={"X-Dashboard-Token": "wrong"}).status_code == 401
    assert 7 in conn.pending


def test_decide_disabled_without_configured_token():
    c, conn = _client(token="")
    r = c.post("/api/egress/7/decide", json={"action": "once"}, headers={"X-Dashboard-Token": ""})
    assert r.status_code == 403 and 7 in conn.pending


def test_decide_once_creates_expiring_rule():
    c, conn = _client()
    r = c.post("/api/egress/7/decide", json={"action": "once"},
               headers={"X-Dashboard-Token": "s3cret-token-value"})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    [ins] = [p for s, p in conn.sql if s.startswith("INSERT INTO egress_rule")]
    assert ins[:4] == ("sandbox", "pypi.org", 443, "allow") and ins[4] is not None
    assert ins[5] == "dashboard" and ins[6] == 7
    r = c.post("/api/egress/7/decide", json={"action": "deny"},
               headers={"X-Dashboard-Token": "s3cret-token-value"})
    assert r.status_code == 409


def test_expired_decision_can_be_redecided_but_not_while_rule_active():
    c, conn = _client()
    h = {"X-Dashboard-Token": "s3cret-token-value"}
    r = c.post("/api/egress/8/decide", json={"action": "always"}, headers=h)
    assert r.status_code == 200
    [ins] = [p for s, p in conn.sql if s.startswith("INSERT INTO egress_rule")]
    assert ins[:5] == ("searxng", "cse.google.com", 443, "allow", None)
    assert c.post("/api/egress/8/decide", json={"action": "deny"}, headers=h).status_code == 409


def test_blocked_requests_cannot_be_decided():
    c, conn = _client()
    r = c.post("/api/egress/9/decide", json={"action": "always"},
               headers={"X-Dashboard-Token": "s3cret-token-value"})
    assert r.status_code == 409 and conn.requests[9]["status"] == "blocked"


def test_auth_check_reports_token_validity():
    c, _ = _client()
    assert c.get("/api/egress/auth", headers={"X-Dashboard-Token": "s3cret-token-value"}).status_code == 200
    assert c.get("/api/egress/auth", headers={"X-Dashboard-Token": "nope"}).status_code == 401
    c, _ = _client(token="")
    assert c.get("/api/egress/auth", headers={"X-Dashboard-Token": ""}).status_code == 403


def test_decide_rejects_unknown_action():
    c, _ = _client()
    r = c.post("/api/egress/7/decide", json={"action": "everything"},
               headers={"X-Dashboard-Token": "s3cret-token-value"})
    assert r.status_code == 422


def test_revoke_expires_rule():
    c, conn = _client()
    h = {"X-Dashboard-Token": "s3cret-token-value"}
    assert c.post("/api/egress/rules/3/revoke", headers=h).status_code == 200
    assert c.post("/api/egress/rules/4/revoke", headers=h).status_code == 404
    assert c.post("/api/egress/rules/3/revoke").status_code == 401


def test_listing_is_read_only_and_survives_missing_tables():
    c, conn = _client()
    d = c.get("/api/egress").json()
    assert set(d) >= {"pending", "rules", "health", "alerts", "can_decide"}
    assert d["can_decide"] is True
    assert all(s.startswith("SELECT") for s, _ in conn.sql)


def test_listing_includes_policy_yaml_rules():
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "policy.yaml")
    with open(path, "w") as f:
        f.write("deny:\n  - {source: searxng, host: cdn.jsdelivr.net}\n"
                "allow:\n  - {source: searxng, host: cse.google.com, ports: [443]}\n"
                "  - {source: agent, host: host.docker.internal, ports: [8080], allow_private: true}\n")
    dash.EGRESS_POLICY = path
    c, _ = _client()
    rules = c.get("/api/egress").json()["policy_rules"]
    assert rules[0] == {"action": "deny", "source": "searxng", "host": "cdn.jsdelivr.net",
                        "ports": [], "allow_private": False}
    assert rules[1]["host"] == "cse.google.com" and rules[1]["ports"] == [443]
    assert rules[2]["allow_private"] is True

    dash.EGRESS_POLICY = os.path.join(d, "missing.yaml")
    assert c.get("/api/egress").json()["policy_rules"] == []
    with open(path, "w") as f:
        f.write("allow: [unclosed\n")
    dash.EGRESS_POLICY = path
    assert c.get("/api/egress").json()["policy_rules"] == []


def test_history_filters_and_pages():
    c, conn = _client()
    d = c.get("/api/egress/history", params={"status": "denied", "source": "voice", "q": "micro",
                                             "limit": 10, "offset": 20}).json()
    assert d["rows"] == [] and d["total"] == 0 and d["limit"] == 10 and d["offset"] == 20
    [(sel, params)] = [(s, p) for s, p in conn.sql if "FROM egress_request" in s and "LIMIT" in s]
    assert "q.status = %s" in sel and "q.source = %s" in sel and "ILIKE" in sel
    assert "justification" in sel and "model_justification" in sel and "LEFT JOIN egress_rule" in sel
    assert params[:2] == ("denied", "voice") and "%micro%" in params and params[-2:] == (10, 20)
    assert all(s.startswith("SELECT") for s, _ in conn.sql)


def test_history_tells_revocable_denies_from_hard_blocks():
    c, conn = _client()
    c.get("/api/egress/history")
    [sel] = [s for s, _ in conn.sql if "FROM egress_request" in s and "LIMIT" in s]
    assert "AS denied_by_rule" in sel and "d.action = 'deny'" in sel
    assert "revoke it above" in dash._HTML and "deny feed" in dash._HTML


def test_hosts_seen_in_open_mode_can_be_whitelisted():
    c, conn = _client()
    r = c.post("/api/egress/10/decide", json={"action": "always"},
               headers={"X-Dashboard-Token": "s3cret-token-value"})
    assert r.status_code == 200 and conn.requests[10]["status"] == "approved"
    assert c.get("/api/egress/history", params={"status": "seen"}).status_code == 200


def test_mode_toggle_requires_token_and_alerts_approvers():
    c, conn = _client()
    assert c.post("/api/egress/mode", json={"open": True, "minutes": 60}).status_code == 401
    assert not [s for s, _ in conn.sql if "egress_mode" in s]
    h = {"X-Dashboard-Token": "s3cret-token-value"}
    before = datetime.now(timezone.utc)
    r = c.post("/api/egress/mode", json={"open": True, "minutes": 60}, headers=h)
    assert r.status_code == 200
    [(ins, p)] = [(s, p) for s, p in conn.sql if s.startswith("INSERT INTO egress_mode")]
    assert p[0] is True and p[2] == "dashboard" and "ON CONFLICT (id)" in ins
    assert before.timestamp() + 3590 < p[1].timestamp() < before.timestamp() + 3610
    [(_, alert)] = [(s, p) for s, p in conn.sql if s.startswith("INSERT INTO egress_alert")]
    assert "open" in alert[0].lower()

    conn.sql.clear()
    assert c.post("/api/egress/mode", json={"open": True}, headers=h).status_code == 200
    [p] = [p for s, p in conn.sql if s.startswith("INSERT INTO egress_mode")]
    assert p[:2] == (True, None)
    conn.sql.clear()
    assert c.post("/api/egress/mode", json={"open": False, "minutes": 60}, headers=h).status_code == 200
    [p] = [p for s, p in conn.sql if s.startswith("INSERT INTO egress_mode")]
    assert p[:2] == (False, None)
    assert c.post("/api/egress/mode", json={"open": True, "minutes": 0}, headers=h).status_code == 422


def test_lockdown_refuses_approvals_and_open_mode():
    c, conn = _client()
    h = {"X-Dashboard-Token": "s3cret-token-value"}
    assert c.get("/api/egress").json()["lockdown"] is False
    dash.EGRESS_LOCKDOWN = True
    try:
        assert c.get("/api/egress").json()["lockdown"] is True
        for action in ("once", "always"):
            assert c.post("/api/egress/7/decide", json={"action": action}, headers=h).status_code == 409
        assert c.post("/api/egress/mode", json={"open": True, "minutes": 60}, headers=h).status_code == 409
        assert not [s for s, _ in conn.sql if s.startswith("INSERT")]
        assert c.post("/api/egress/mode", json={"open": False}, headers=h).status_code == 200
        assert c.post("/api/egress/7/decide", json={"action": "deny"}, headers=h).status_code == 200
    finally:
        dash.EGRESS_LOCKDOWN = False


def test_listing_includes_mode_and_seen():
    c, conn = _client()
    d = c.get("/api/egress").json()
    assert d["mode"] == {"active": False} and d["seen"] == []
    assert any("FROM egress_mode" in s for s, _ in conn.sql)
    assert any("status = 'seen'" in s for s, _ in conn.sql)


def test_history_rejects_bad_filters():
    c, _ = _client()
    assert c.get("/api/egress/history", params={"status": "everything"}).status_code == 422
    assert c.get("/api/egress/history", params={"limit": 100000}).status_code == 422


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
