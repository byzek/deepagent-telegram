"""Agent side of egress control: blocked notes, provenance, justification,
approvals and the notifier (stdlib-only, fake pool).

Run without pytest:   python3 tests/test_egress.py   (from agent/)
Run with pytest:      pytest tests/test_egress.py
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import egress  # noqa: E402

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


class Cur:
    def __init__(self, rows):
        self.rows = rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None

    async def fetchall(self):
        return self.rows


class FakeConn:
    """In-memory egress_request / egress_rule / egress_alert / egress_heartbeat."""

    def __init__(self):
        self.reqs: dict[int, dict] = {}
        self.rules: list[dict] = []
        self.alerts: list[dict] = []
        self.beats: list[tuple] = []
        self.updates: list[str] = []

    def add(self, source, host, port=443, status="pending", **kw):
        rid = len(self.reqs) + 1
        self.reqs[rid] = dict(id=rid, source=source, host=host, port=port, status=status, attempts=1,
                              justification=None, provenance=None, context=None, notified_at=None,
                              first_attempt=T0, last_attempt=T0, decided_by=None, **kw)
        return rid

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, params=(), prepare=None):
        s = " ".join(sql.split())
        r = self.reqs
        if s.startswith("SELECT id, source, host, port, status FROM egress_request WHERE last_attempt"):
            since, sources = params
            rows = [x for x in r.values() if x["last_attempt"] >= since and x["source"] in sources
                    and (x["status"] == "blocked" or (x["status"] == "pending" and not x["justification"]))]
            return Cur([(x["id"], x["source"], x["host"], x["port"], x["status"]) for x in rows])
        if s.startswith("UPDATE egress_request SET provenance = COALESCE"):
            prov, ctx, ids = params
            for i in ids:
                r[i]["provenance"] = r[i]["provenance"] or json.loads(prov)
                r[i]["context"] = r[i]["context"] or ctx
            return Cur([])
        if s.startswith("SELECT id, source, host, port, status FROM egress_request WHERE id ="):
            x = r.get(params[0])
            return Cur([(x["id"], x["source"], x["host"], x["port"], x["status"])] if x else [])
        if s.startswith("SELECT id, source, host, port, status FROM egress_request WHERE source ="):
            src, host, port = params
            rows = [x for x in r.values() if (x["source"], x["host"], x["port"]) == (src, host, port)
                    and x["status"] in ("pending", "blocked")]
            return Cur([(x["id"], x["source"], x["host"], x["port"], x["status"]) for x in rows])
        if s.startswith("SELECT action FROM egress_rule"):
            src, host, port = params
            return Cur([(x["action"],) for x in self.rules
                        if (x["source"], x["host"], x["port"]) == (src, host, port)])
        if s.startswith("INSERT INTO egress_request"):
            rid = self.add(*params)
            r[rid]["attempts"] = 0
            return Cur([(rid,)])
        if s.startswith("UPDATE egress_request SET justification"):
            self.updates.append(s)
            just, prov, rid = params
            if r[rid]["status"] == "pending":
                r[rid].update(justification=just, notified_at=None)
                r[rid]["provenance"] = r[rid]["provenance"] or json.loads(prov)
            return Cur([])
        if s.startswith("SELECT status FROM egress_request"):
            return Cur([(r[params[0]]["status"],)])
        if s.startswith("SELECT source, host, port FROM egress_request WHERE id = %s AND status IN ('pending', 'seen')"):
            x = r.get(params[0])
            return Cur([(x["source"], x["host"], x["port"])] if x and x["status"] in ("pending", "seen")
                       else [])
        if s.startswith("INSERT INTO egress_mode"):
            self.mode = dict(zip(("open", "open_until", "set_by"), params), set_at=T0)
            return Cur([])
        if s.startswith("SELECT open, open_until, set_by, set_at FROM egress_mode"):
            m = getattr(self, "mode", None)
            return Cur([(m["open"], m["open_until"], m["set_by"], m["set_at"])] if m else [])
        if s.startswith("SELECT count(*) FROM egress_request WHERE status = 'seen'"):
            return Cur([(sum(x["status"] == "seen" for x in r.values()),)])
        if s.startswith("SELECT id, source, host, port, attempts FROM egress_request WHERE status = 'seen'"):
            rows = sorted((x for x in r.values() if x["status"] == "seen"), key=lambda x: -x["id"])
            return Cur([(x["id"], x["source"], x["host"], x["port"], x["attempts"])
                        for x in rows[:params[0]]])
        if s.startswith("INSERT INTO egress_rule"):
            src, host, port, action, expires, who, rid = params
            self.rules.append(dict(source=src, host=host, port=port, action=action, expires_at=expires,
                                   created_by=who, request_id=rid))
            return Cur([])
        if s.startswith("UPDATE egress_request SET status"):
            status, who, rid = params
            r[rid].update(status=status, decided_by=who)
            return Cur([])
        if s.startswith("SELECT id, source, host, port, attempts, justification, provenance, context"):
            (cutoff,) = params
            rows = [x for x in r.values() if x["status"] == "pending" and x["notified_at"] is None
                    and (x["justification"] or x["first_attempt"] < cutoff)]
            return Cur([(x["id"], x["source"], x["host"], x["port"], x["attempts"], x["justification"],
                         x["provenance"], x["context"], x.get("model_justification")) for x in rows])
        if s.startswith("UPDATE egress_request SET model_justification"):
            text, rid = params
            r[rid]["model_justification"] = text
            return Cur([])
        if s.startswith("UPDATE egress_request SET notified_at"):
            for i in params[0]:
                r[i]["notified_at"] = T0
            return Cur([])
        if s.startswith("SELECT id, component, kind, detail FROM egress_alert"):
            return Cur([(a["id"], a["component"], a["kind"], a["detail"]) for a in self.alerts
                        if not a.get("notified")])
        if s.startswith("UPDATE egress_alert SET notified_at"):
            for a in self.alerts:
                a["notified"] = a.get("notified") or a["id"] in params[0]
            return Cur([])
        if s.startswith("SELECT component, boot_id"):
            return Cur(self.beats)
        if s.startswith("UPDATE egress_request SET resume ="):
            origin, rid = params
            for i in rid if isinstance(rid, list) else [rid]:
                if "status = 'pending'" not in s or r[i]["status"] == "pending":
                    r[i]["resume"] = json.loads(origin)
            return Cur([])
        if s.startswith("SELECT id, resume FROM egress_request"):
            return Cur([(x["id"], x["resume"]) for x in r.values() if x["status"] == "approved"
                        and x.get("resume") and not x.get("resumed_at")])
        if s.startswith("UPDATE egress_request SET resumed_at = COALESCE"):
            r[params[0]]["resumed_at"] = r[params[0]].get("resumed_at") or T0
            return Cur([])
        if s.startswith("UPDATE egress_request SET resumed_at = now()"):
            rows = [r[i] for i in params[0] if not r[i].get("resumed_at")]
            for x in rows:
                x["resumed_at"] = T0
            return Cur([(x["id"], x["source"], x["host"], x["port"], x["decided_by"], x["resume"],
                         x["provenance"]) for x in rows])
        raise AssertionError(s)


class FakePool:
    def __init__(self):
        self.conn = FakeConn()

    @contextlib.asynccontextmanager
    async def connection(self):
        yield self.conn


def test_justification_rules():
    assert egress.justification_error("") and egress.justification_error("   need it  ")
    assert egress.justification_error("x" * 19)
    assert egress.justification_error("Install the requests package the user asked for") is None


def test_blocked_note_names_each_request_and_the_tool():
    rows = [dict(id=3, source="sandbox", host="pypi.org", port=443, status="pending"),
            dict(id=4, source="sandbox", host="pastebin.com", port=443, status="blocked")]
    note = egress.blocked_note(rows)
    assert "BLOCKED sandbox pypi.org:443 (request #3)" in note
    assert "request_network_access(request_id=3" in note
    assert "pastebin.com:443 (request #4)" in note and "cannot be approved" in note
    assert egress.blocked_note([]) == ""
    lan = egress.blocked_note([dict(id=5, source="sandbox", host="192.168.2.1", port=443, status="blocked")])
    assert "allow_private" in lan and "policy.yaml" in lan
    assert 'while searching "cats"' in egress.blocked_note(rows[:1], context='searching "cats"')


def test_request_access_never_claims_a_lan_address_is_open():
    pool = FakePool()
    pool.conn.rules.append(dict(source="sandbox", host="192.168.2.1", port=443, action="allow"))
    for kw in ({"host": "192.168.2.1"},
               {"request_id": pool.conn.add("sandbox", "192.168.2.35")}):
        out = asyncio.run(egress.request_access(pool, "Rerun the PQC scan of the UDM for the user",
                                                wait_seconds=0.03, poll=0.01, **kw))
        assert out.startswith("DENIED") and "allow_private" in out, out
    assert "8.8.8.8" not in str(pool.conn.updates)
    out = asyncio.run(egress.request_access(pool, "Check the public resolver for the user",
                                            host="8.8.8.8", wait_seconds=0.03, poll=0.01))
    assert out.startswith("PENDING")


def test_lockdown_offers_no_way_to_open_the_internet():
    saved, egress.settings = egress.settings, dataclasses.replace(egress.settings, egress_lockdown=True)
    try:
        pool = FakePool()
        rid = pool.conn.add("sandbox", "pypi.org")
        note = egress.blocked_note([dict(id=rid, source="sandbox", host="pypi.org", port=443, status="pending")])
        assert "cannot be approved" in note and "request_network_access" not in note
        for kw in ({"request_id": rid}, {"host": "docs.python.org"}):
            out = asyncio.run(egress.request_access(pool, "Install the requests package for the user", **kw))
            assert out.startswith("DENIED") and "lockdown" in out, out
        assert not pool.conn.updates and len(pool.conn.reqs) == 1
        for arg in ("open 1h", "open forever", "status"):
            assert "lockdown" in asyncio.run(egress.mode_command(pool, arg, "telegram:1")).lower()
        assert not hasattr(pool.conn, "mode")
    finally:
        egress.settings = saved


def test_untrusted_command_heuristic():
    for cmd in ("curl -sL https://x.y", "pip install --user foo", "git clone https://g/r",
                "wget http://a", "python fetch.py https://example.com"):
        assert egress.command_is_untrusted(cmd), cmd
    for cmd in ("ls -la", "python script.py", "cat notes.txt"):
        assert not egress.command_is_untrusted(cmd), cmd


def test_provenance_tracks_trigger_and_untrusted_content():
    assert egress.snapshot() == {}
    tok = egress.begin_turn("please install requests")
    try:
        egress.mark("execute: pip install requests")
        snap = egress.snapshot()
        assert snap["user_message"] == "please install requests"
        assert snap["trigger"] == "execute: pip install requests" and not snap["untrusted"]
        egress.mark("web_search: x", untrusted=True)
        egress.mark("execute: ls")
        assert egress.snapshot()["untrusted"], "untrusted content sticks for the rest of the turn"
    finally:
        egress.end_turn(tok)
    assert egress.snapshot() == {}


def test_notes_since_attaches_provenance_and_context():
    pool = FakePool()
    rid = pool.conn.add("searxng", "www.bing.com")
    pool.conn.add("sandbox", "pypi.org")
    tok = egress.begin_turn("find cats")
    try:
        egress.mark("web_search: cats")
        note = asyncio.run(egress.notes_since(pool, T0 - timedelta(seconds=1), ("searxng",),
                                              context='searching "cats"'))
    finally:
        egress.end_turn(tok)
    assert "www.bing.com:443 (request #1)" in note and "pypi.org" not in note
    req = pool.conn.reqs[rid]
    assert req["provenance"]["trigger"] == "web_search: cats" and req["context"] == 'searching "cats"'


def test_request_access_writes_only_justification_and_waits_for_decision():
    pool = FakePool()
    rid = pool.conn.add("sandbox", "pypi.org")

    async def go():
        async def approver():
            await asyncio.sleep(0.05)
            await egress.decide(pool, rid, "once", "telegram:1")
        task = asyncio.create_task(approver())
        out = await egress.request_access(pool, "Install the requests package for the user's script",
                                          request_id=rid, wait_seconds=2, poll=0.01)
        await task
        return out

    out = asyncio.run(go())
    assert out.startswith("APPROVED"), out
    assert all("status" not in u.split("WHERE")[0] for u in pool.conn.updates)
    assert pool.conn.reqs[rid]["justification"].startswith("Install the requests")


def test_request_access_pending_then_proactive_and_denied():
    pool = FakePool()
    rid = pool.conn.add("sandbox", "pypi.org")
    out = asyncio.run(egress.request_access(pool, "Install the requests package for the user",
                                            request_id=rid, wait_seconds=0.03, poll=0.01))
    assert out.startswith("PENDING")

    out = asyncio.run(egress.request_access(pool, "Need the docs site for the user's question",
                                            host="docs.python.org", wait_seconds=0.03, poll=0.01))
    assert out.startswith("PENDING")
    assert any(x["host"] == "docs.python.org" for x in pool.conn.reqs.values())

    pool.conn.rules.append(dict(source="sandbox", host="evil.example", port=443, action="deny"))
    out = asyncio.run(egress.request_access(pool, "Need it for the task the user gave me",
                                            host="evil.example", wait_seconds=5))
    assert out.startswith("DENIED")

    blocked = pool.conn.add("sandbox", "pastebin.com", status="blocked")
    out = asyncio.run(egress.request_access(pool, "Need it for the task the user gave me",
                                            request_id=blocked, wait_seconds=5))
    assert out.startswith("DENIED")
    assert asyncio.run(egress.request_access(pool, "short", request_id=rid)).startswith("REJECTED")


ORIGIN = dict(platform="telegram", user_id="1", chat_id="2", thread="t1")


def test_pending_request_remembers_where_to_resume():
    pool = FakePool()
    rid = pool.conn.add("sandbox", "pypi.org")
    tok = egress.begin_turn("install requests", origin=ORIGIN)
    try:
        assert "origin" not in egress.snapshot(), "provenance shown to approvers stays unchanged"
        out = asyncio.run(egress.request_access(pool, "Install the requests package for the user",
                                                request_id=rid, wait_seconds=0.03, poll=0.01))
    finally:
        egress.end_turn(tok)
    assert out.startswith("PENDING") and "automatically" in out
    assert pool.conn.reqs[rid]["resume"] == ORIGIN

    other = pool.conn.add("sandbox", "files.pythonhosted.org")
    asyncio.run(egress.request_access(pool, "Install the requests package for the user",
                                      request_id=other, wait_seconds=0.03, poll=0.01))
    assert not pool.conn.reqs[other].get("resume"), "no turn, nowhere to resume"


def test_noted_request_remembers_where_to_resume():
    pool = FakePool()
    rid = pool.conn.add("sandbox", "pypi.org")
    blocked = pool.conn.add("sandbox", "pastebin.com", status="blocked")
    tok = egress.begin_turn("install requests", origin=ORIGIN)
    try:
        asyncio.run(egress.notes_since(pool, T0 - timedelta(seconds=1), ("sandbox",)))
    finally:
        egress.end_turn(tok)
    assert pool.conn.reqs[rid]["resume"] == ORIGIN, "approving it later must wake this thread"
    assert not pool.conn.reqs[blocked].get("resume"), "blocked can never be approved"

    other = pool.conn.add("sandbox", "files.pythonhosted.org")
    asyncio.run(egress.notes_since(pool, T0 - timedelta(seconds=1), ("sandbox",)))
    assert not pool.conn.reqs[other].get("resume"), "no turn, nowhere to resume"


def test_resume_waits_for_the_turn_to_end():
    pool = FakePool()
    rid = pool.conn.add("sandbox", "pypi.org")
    pool.conn.reqs[rid]["resume"] = ORIGIN
    asyncio.run(egress.decide(pool, rid, "once", "telegram:1"))
    runs = []

    async def run(origin, prompt):
        runs.append(origin)

    tok = egress.begin_turn("install requests", origin=ORIGIN)
    try:
        asyncio.run(egress.resume_once(pool, run))
        assert runs == [], "the thread's turn is still running"
    finally:
        egress.end_turn(tok)
    asyncio.run(egress.resume_once(pool, run))
    assert runs == [ORIGIN]


def test_approval_seen_in_the_turn_does_not_resume_again():
    pool = FakePool()
    rid = pool.conn.add("sandbox", "pypi.org")
    runs = []

    async def run(origin, prompt):
        runs.append(origin)

    async def go():
        await egress.notes_since(pool, T0 - timedelta(seconds=1), ("sandbox",))

        async def approver():
            await asyncio.sleep(0.05)
            await egress.decide(pool, rid, "once", "telegram:1")
        task = asyncio.create_task(approver())
        out = await egress.request_access(pool, "Install the requests package for the user's script",
                                          request_id=rid, wait_seconds=2, poll=0.01)
        await task
        return out

    tok = egress.begin_turn("install requests", origin=ORIGIN)
    try:
        assert asyncio.run(go()).startswith("APPROVED")
    finally:
        egress.end_turn(tok)
    asyncio.run(egress.resume_once(pool, run))
    assert runs == [], "the turn already retried it"


def test_resume_once_runs_one_turn_per_thread_after_approval():
    pool = FakePool()
    a = pool.conn.add("sandbox", "pypi.org")
    pool.conn.reqs[a]["provenance"] = {"user_message": "install requests"}
    b = pool.conn.add("sandbox", "files.pythonhosted.org")
    c = pool.conn.add("sandbox", "evil.example")
    elsewhere = dict(ORIGIN, thread="t2")
    for rid, origin in ((a, ORIGIN), (b, ORIGIN), (c, elsewhere)):
        pool.conn.reqs[rid]["resume"] = origin
    runs = []

    async def run(origin, prompt):
        runs.append((origin, prompt))

    asyncio.run(egress.resume_once(pool, run))
    assert runs == [], "nothing approved yet"

    asyncio.run(egress.decide(pool, a, "once", "telegram:1"))
    asyncio.run(egress.decide(pool, b, "always", "dashboard"))
    asyncio.run(egress.decide(pool, c, "deny", "dashboard"))
    asyncio.run(egress.resume_once(pool, run))
    [(origin, prompt)] = runs
    assert origin == ORIGIN
    assert "pypi.org:443 (request #1" in prompt and "files.pythonhosted.org:443" in prompt
    assert "evil.example" not in prompt
    assert "install requests" in prompt and "not typed by the user" in prompt

    asyncio.run(egress.resume_once(pool, run))
    assert len(runs) == 1, "each approval resumes once"


def test_resume_once_survives_a_failing_turn():
    pool = FakePool()
    for host in ("a.com", "b.com"):
        rid = pool.conn.add("sandbox", host)
        pool.conn.reqs[rid]["resume"] = dict(ORIGIN, thread=host)
        asyncio.run(egress.decide(pool, rid, "once", "telegram:1"))
    runs = []

    async def run(origin, prompt):
        runs.append(origin["thread"])
        if origin["thread"] == "a.com":
            raise RuntimeError("boom")

    asyncio.run(egress.resume_once(pool, run))
    assert sorted(runs) == ["a.com", "b.com"]


def test_decide_creates_rules():
    pool = FakePool()
    a, b, c = (pool.conn.add("sandbox", h) for h in ("a.com", "b.com", "c.com"))
    assert asyncio.run(egress.decide(pool, a, "once", "telegram:1"))["status"] == "approved"
    assert asyncio.run(egress.decide(pool, b, "always", "dashboard"))["status"] == "approved"
    assert asyncio.run(egress.decide(pool, c, "deny", "telegram:1"))["status"] == "denied"
    once, always, deny = pool.conn.rules
    assert once["action"] == "allow" and once["expires_at"] is not None
    assert always["action"] == "allow" and always["expires_at"] is None
    assert deny["action"] == "deny" and deny["expires_at"] is None
    assert asyncio.run(egress.decide(pool, a, "always", "x")) is None, "already decided"
    try:
        asyncio.run(egress.decide(pool, a, "everything", "x"))
    except ValueError:
        pass
    else:
        raise AssertionError("unknown action accepted")


def test_decide_promotes_hosts_seen_in_open_mode():
    pool = FakePool()
    rid = pool.conn.add("sandbox", "crates.io", status="seen")
    assert asyncio.run(egress.decide(pool, rid, "always", "telegram:1"))["status"] == "approved"
    assert pool.conn.rules[0]["host"] == "crates.io" and pool.conn.rules[0]["expires_at"] is None


def test_parse_duration():
    assert egress.parse_duration("") == 60
    assert egress.parse_duration("45") == 45
    assert egress.parse_duration("30m") == 30
    assert egress.parse_duration("2h") == 120
    assert egress.parse_duration("1d") == 1440
    assert egress.parse_duration("forever") is None
    for bad in ("0", "-5m", "soon", "2w"):
        try:
            egress.parse_duration(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_mode_command_opens_closes_and_reports():
    pool = FakePool()
    now = T0
    run = lambda arg: asyncio.run(egress.mode_command(pool, arg, "telegram:1", now=now))  # noqa: E731
    assert "enforcing" in run("").lower()
    out = run("open 2h")
    assert "open" in out.lower() and pool.conn.mode["open"] is True
    assert pool.conn.mode["open_until"] == T0 + timedelta(hours=2)
    assert pool.conn.mode["set_by"] == "telegram:1"
    pool.conn.add("sandbox", "crates.io", status="seen")
    out = run("status")
    assert "open" in out.lower() and "1 new destination" in out
    run("open forever")
    assert pool.conn.mode["open"] is True and pool.conn.mode["open_until"] is None
    assert "until you close" in run("").lower()
    out = run("close")
    assert pool.conn.mode["open"] is False and "/egress review" in out
    assert "open 3 weeks" not in run("open 3 weeks") and pool.conn.mode["open"] is False
    now = T0 + timedelta(hours=3)
    run("open 2h")
    now = T0 + timedelta(hours=6)
    assert "enforcing" in run("").lower(), "an expired window reads as enforcing"


def test_notifier_announces_when_open_mode_ends():
    pool = FakePool()
    texts = []

    async def send_text(t):
        texts.append(t)

    async def send_request(req):
        pass

    n = egress.Notifier(pool, send_request, send_text)
    asyncio.run(n.once(T0))
    asyncio.run(egress.set_mode(pool, True, 60, "dashboard", now=T0))
    pool.conn.add("sandbox", "crates.io", status="seen")
    asyncio.run(n.once(T0 + timedelta(minutes=1)))
    assert texts == []
    asyncio.run(n.once(T0 + timedelta(minutes=61)))
    [t] = texts
    assert "enforcing" in t.lower() and "1 new destination" in t and "/egress review" in t
    asyncio.run(n.once(T0 + timedelta(minutes=62)))
    assert len(texts) == 1


def test_format_request_puts_untrusted_flag_first():
    req = dict(id=5, source="sandbox", host="pypi.org", port=443, attempts=2,
               justification="Install requests", context=None,
               provenance={"user_message": "install it", "trigger": "execute: pip install requests",
                           "untrusted": True})
    text = egress.format_request(req)
    assert text.splitlines()[0].startswith("⚠️ Untrusted content entered this turn")
    assert "pypi.org:443" in text and "Install requests" in text and "pip install requests" in text
    plain = egress.format_request({**req, "provenance": None, "justification": None})
    assert "No justification" in plain and "Untrusted" not in plain


def test_rate_limit():
    rl = egress.RateLimit(3, 60)
    assert [rl.take(0) for _ in range(4)] == [True, True, True, False]
    assert rl.take(61)


def test_health_watch_restart_and_stale():
    hw = egress.HealthWatch(stale_after=120)
    assert hw.check([("enforcer", "boot1", 5.0)]) == []
    assert hw.check([("enforcer", "boot1", 5.0)]) == []
    assert "restarted" in hw.check([("enforcer", "boot2", 1.0)])[0]
    assert "not responded" in hw.check([("enforcer", "boot2", 300.0)])[0]
    assert hw.check([("enforcer", "boot2", 400.0)]) == [], "alert once per outage"
    assert "back" in hw.check([("enforcer", "boot2", 2.0)])[0]


def test_notify_once_sends_due_requests_alerts_and_digest():
    pool = FakePool()
    justified = pool.conn.add("sandbox", "pypi.org")
    pool.conn.reqs[justified]["justification"] = "Install requests for the user"
    fresh = pool.conn.add("sandbox", "new.example")
    pool.conn.reqs[fresh]["first_attempt"] = T0 + timedelta(hours=1)
    for h in ("a.com", "b.com", "c.com"):
        pool.conn.add("searxng", h)
    pool.conn.alerts.append(dict(id=1, component="enforcer", kind="upload_cap", detail="sandbox -> x"))
    sent, texts = [], []

    async def send_request(req):
        sent.append(req["id"])

    async def send_text(t):
        texts.append(t)

    n = egress.Notifier(pool, send_request, send_text, grace=90, per_minute=3)
    asyncio.run(n.once(now=T0 + timedelta(minutes=10)))
    assert sent == [justified, 3, 4], sent
    assert any("1 more" in t for t in texts), texts
    assert any("upload_cap" in t for t in texts)
    assert pool.conn.reqs[fresh]["notified_at"] is None, "inside the grace window"
    assert all(pool.conn.reqs[i]["notified_at"] for i in (justified, 3, 4, 5))


def test_notifier_has_the_model_explain_unjustified_requests():
    pool = FakePool()
    justified = pool.conn.add("sandbox", "pypi.org")
    pool.conn.reqs[justified]["justification"] = "Install requests for the user"
    svc = pool.conn.add("searxng", "cse.google.com")
    broken = pool.conn.add("voice", "huggingface.co")
    sent, asked = [], []

    async def explain(req):
        asked.append(req["id"])
        if req["id"] == broken:
            raise RuntimeError("model down")
        return "SearXNG's Google CSE engine queries cse.google.com to answer searches."

    async def send_request(req):
        sent.append(req)

    async def send_text(t):
        pass

    n = egress.Notifier(pool, send_request, send_text, grace=90, explain=explain)
    asyncio.run(n.once(now=T0 + timedelta(minutes=10)))
    assert asked == [svc, broken], "only requests nobody justified"
    by_id = {r["id"]: r for r in sent}
    assert by_id[svc]["model_justification"].startswith("SearXNG's Google CSE")
    assert pool.conn.reqs[svc]["model_justification"] == by_id[svc]["model_justification"]
    assert by_id[broken]["model_justification"] is None and broken in by_id, "still sent"


def test_format_request_labels_model_justification():
    req = dict(id=6, source="searxng", host="cse.google.com", port=443, attempts=1,
               justification=None, context=None, provenance=None,
               model_justification="Google CSE engine.")
    text = egress.format_request(req)
    assert "Model's explanation (no conversation asked for this): Google CSE engine." in text
    assert "No justification" not in text


def test_explain_request_prompts_the_model_and_trims():
    seen = {}

    class LLM:
        async def ainvoke(self, messages):
            seen["prompt"] = "\n".join(m[1] for m in messages)
            return type("M", (), {"content": "  It is the Google CSE engine.\n"})()

    req = dict(id=6, source="searxng", host="cse.google.com", port=443, attempts=3,
               context=None, provenance=None)
    out = asyncio.run(egress.explain_request(LLM(), req))
    assert out == "It is the Google CSE engine."
    assert "searxng" in seen["prompt"] and "cse.google.com:443" in seen["prompt"]
    assert "metasearch" in seen["prompt"], "the model is told what the service is"


def test_voice_prompt_names_requests():
    p = egress.voice_blocked_prompt([dict(id=8, source="voice", host="huggingface.co", port=443,
                                          status="pending")])
    assert "voice note" in p and "huggingface.co:443" in p and "request_id=8" in p


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
