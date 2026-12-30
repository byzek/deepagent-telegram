"""Every outbound path reports enforcer refusals back to the agent, with the
right source and provenance, and the turn records what the user asked.

Run with pytest:      pytest tests/test_egress_wiring.py   (from agent/)
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import backend_sandbox, egress  # noqa: E402
from app.messaging import dispatch  # noqa: E402
from app.tools import egress as egress_tools  # noqa: E402
from app.tools import search  # noqa: E402

POOL = object()


def _fake_notes(monkeypatch, note="[egress] BLOCKED sandbox pypi.org:443 (request #1)"):
    calls = []

    async def notes_since(pool, since, sources, context=None):
        calls.append(dict(pool=pool, sources=tuple(sources), context=context, prov=egress.snapshot()))
        return note

    monkeypatch.setattr(egress, "notes_since", notes_since)
    return calls


def _mock_http(monkeypatch, module, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_sandbox_execute_appends_note_and_marks_untrusted(monkeypatch):
    calls = _fake_notes(monkeypatch)
    _mock_http(monkeypatch, backend_sandbox, lambda req: httpx.Response(
        200, json={"stdout": "ERROR: could not fetch", "stderr": "", "exit_code": 1}))

    async def go():
        tok = egress.begin_turn("install requests")
        try:
            return await backend_sandbox.SandboxBackend(POOL).aexecute("pip install requests")
        finally:
            egress.end_turn(tok)

    out = asyncio.run(go())
    assert out.output.endswith("[egress] BLOCKED sandbox pypi.org:443 (request #1)")
    assert out.output.startswith("ERROR: could not fetch")
    [c] = calls
    assert c["pool"] is POOL and c["sources"] == ("sandbox",)
    assert c["prov"]["trigger"] == "execute: pip install requests" and c["prov"]["untrusted"]


def test_sandbox_without_pool_skips_notes(monkeypatch):
    calls = _fake_notes(monkeypatch)
    _mock_http(monkeypatch, backend_sandbox, lambda req: httpx.Response(
        200, json={"stdout": "hi", "stderr": "", "exit_code": 0}))
    out = asyncio.run(backend_sandbox.SandboxBackend().aexecute("echo hi"))
    assert out.output == "hi" and calls == []


def test_web_search_notes_searxng_refusals_with_query(monkeypatch):
    calls = _fake_notes(monkeypatch, note="[egress] BLOCKED searxng www.bing.com:443 (request #2)")
    _mock_http(monkeypatch, search, lambda req: httpx.Response(200, json={"results": []}))
    [web_search] = [t for t in search.build_search_tools(POOL) if t.name == "web_search"]

    async def go():
        tok = egress.begin_turn("find cats")
        try:
            return await web_search.ainvoke({"query": "cats"})
        finally:
            egress.end_turn(tok)

    out = asyncio.run(go())
    assert out.startswith("NO_RESULTS") and "www.bing.com" in out
    [c] = calls
    assert c["sources"] == ("searxng",) and c["context"] == 'searching "cats"'
    assert c["prov"]["untrusted"], "search results are untrusted content"


def test_request_network_access_tool_passes_through(monkeypatch):
    seen = {}

    async def request_access(pool, justification, request_id=None, **kw):
        seen.update(pool=pool, justification=justification, request_id=request_id, **kw)
        return "PENDING: ..."

    monkeypatch.setattr(egress, "request_access", request_access)
    [tool] = egress_tools.build_egress_tools(POOL)
    out = asyncio.run(tool.ainvoke({"justification": "Install requests for the user's script",
                                    "request_id": 4}))
    assert out == "PENDING: ..."
    assert seen["pool"] is POOL and seen["request_id"] == 4
    out = asyncio.run(tool.ainvoke({"justification": "Need the docs for the user's question",
                                    "host": "docs.python.org", "source": "sandbox"}))
    assert seen["host"] == "docs.python.org" and seen["source"] == "sandbox" and seen["port"] == 443
    assert asyncio.run(tool.ainvoke({"justification": "Need it for the user's thing really",
                                     "host": "x.com", "source": "agent"})).startswith("REJECTED")


def test_handle_turn_records_the_users_message(monkeypatch):
    async def thread_id(pool, platform, chat_id):
        return "t1"

    async def write_turn(*a, **kw):
        return None

    monkeypatch.setattr(dispatch.threads, "thread_id", thread_id)
    monkeypatch.setattr(dispatch, "write_turn", write_turn)
    seen = {}

    async def ainvoke(state, config, context):
        seen.update(egress.snapshot(), origin=egress.origin())
        return {"messages": [SimpleNamespace(content="done")]}

    ctx = SimpleNamespace(agent=SimpleNamespace(ainvoke=ainvoke), pool=None, memory_backend="x")
    asyncio.run(dispatch.handle_turn(ctx, "telegram", 1, 2, "install requests"))
    assert seen["user_message"] == "install requests"
    assert seen["origin"] == dict(platform="telegram", user_id="1", chat_id="2", thread="t1")
    assert egress.snapshot() == {} and egress.origin() is None


def test_settings_egress_defaults(monkeypatch):
    from app.config import Settings
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "11,22")
    monkeypatch.delenv("EGRESS_APPROVER_IDS", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://enforcer:3128")
    s = Settings()
    assert s.egress_approver_ids == frozenset({11, 22})
    assert s.egress_proxy == "http://enforcer:3128"
    monkeypatch.setenv("EGRESS_APPROVER_IDS", "22")
    assert Settings().egress_approver_ids == frozenset({22})
    monkeypatch.delenv("HTTPS_PROXY")
    assert Settings().egress_proxy == ""


def test_settings_lockdown_flag_and_discord_conflict(monkeypatch):
    from app.config import Settings
    monkeypatch.setenv("EGRESS_LOCKDOWN", "true")
    assert Settings().egress_lockdown
    monkeypatch.setenv("EGRESS_LOCKDOWN", "ture")
    with pytest.raises(ValueError):
        Settings()
    monkeypatch.delenv("EGRESS_LOCKDOWN")
    assert not Settings().egress_lockdown

    kw = dict(database_url="x", sandbox_token="x", telegram_bot_token="x", voice_url="", parse_url="",
              allowed_telegram_user_ids=frozenset({1}), messaging_platforms=("telegram", "discord"),
              discord_bot_token="x", allowed_discord_user_ids=frozenset({1}), memory_backend="pgvector")
    Settings(**kw).validate()
    with pytest.raises(RuntimeError, match="EGRESS_LOCKDOWN"):
        Settings(**kw, egress_lockdown=True).validate()
