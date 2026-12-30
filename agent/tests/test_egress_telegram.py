"""Telegram approvals: request DMs with buttons, approver-only decisions, and
voice notes that fail because the voice service was blocked.

Run with pytest:      pytest tests/test_egress_telegram.py   (from agent/)
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import sys
from types import SimpleNamespace

import pytest
from telegram.error import Forbidden
from telegram.ext import ApplicationHandlerStop

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import egress  # noqa: E402
from app.messaging import telegram_adapter as tg  # noqa: E402

REQ = dict(id=7, source="sandbox", host="pypi.org", port=443, attempts=1,
           justification="Install requests for the user's script", context=None,
           provenance={"user_message": "install it", "trigger": "execute: pip install requests",
                       "untrusted": False})


def _settings(monkeypatch, **kw):
    s = dataclasses.replace(tg.settings, **kw)
    monkeypatch.setattr(tg, "settings", s)


def test_callback_data_roundtrip():
    rows = tg.approval_keyboard(7).inline_keyboard
    data = [b.callback_data for row in rows for b in row]
    assert data == ["egress:7:once", "egress:7:always", "egress:7:deny"]
    assert tg.parse_egress_callback("egress:7:always") == (7, "always")
    for bad in ("egress:x:once", "egress:7:everything", "other:7:once", "egress:7"):
        assert tg.parse_egress_callback(bad) is None


def test_notify_request_dms_every_approver(monkeypatch):
    _settings(monkeypatch, egress_approver_ids=frozenset({1, 2}))
    sent = []

    class Bot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.append((chat_id, text, reply_markup))

    asyncio.run(tg.notify_egress_request(SimpleNamespace(bot=Bot()), REQ))
    assert sorted(c for c, _, _ in sent) == [1, 2]
    assert all("pypi.org:443" in t and m is not None for _, t, m in sent)


class _Query:
    def __init__(self, uid, data):
        self.from_user = SimpleNamespace(id=uid)
        self.data = data
        self.message = SimpleNamespace(text="Egress request #7 ...")
        self.answers, self.edits = [], []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text):
        self.edits.append(text)


def _ctx():
    return SimpleNamespace(application=SimpleNamespace(bot_data={"ctx": SimpleNamespace(pool="P")}))


def test_callback_decides_for_approvers_only(monkeypatch):
    _settings(monkeypatch, egress_approver_ids=frozenset({1}))
    calls = []

    async def decide(pool, rid, action, who):
        calls.append((pool, rid, action, who))
        return dict(id=rid, source="sandbox", host="pypi.org", port=443, status="approved", action=action)

    monkeypatch.setattr(egress, "decide", decide)

    q = _Query(2, "egress:7:always")
    asyncio.run(tg._on_egress_callback(SimpleNamespace(callback_query=q), _ctx()))
    assert calls == [] and q.answers and q.edits == []

    q = _Query(1, "egress:7:always")
    asyncio.run(tg._on_egress_callback(SimpleNamespace(callback_query=q), _ctx()))
    assert calls == [("P", 7, "always", "telegram:1")]
    assert "always" in q.edits[0].lower() and "telegram:1" not in q.edits[0]


def test_callback_on_decided_request(monkeypatch):
    _settings(monkeypatch, egress_approver_ids=frozenset({1}))

    async def decide(pool, rid, action, who):
        return None

    monkeypatch.setattr(egress, "decide", decide)
    q = _Query(1, "egress:7:deny")
    asyncio.run(tg._on_egress_callback(SimpleNamespace(callback_query=q), _ctx()))
    assert "already decided" in q.edits[0]


def _cmd_update(uid, replies):
    async def reply_text(text, reply_markup=None):
        replies.append((text, reply_markup))

    return SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                           message=SimpleNamespace(reply_text=reply_text))


def test_egress_command_is_for_approvers_and_toggles_mode(monkeypatch):
    _settings(monkeypatch, egress_approver_ids=frozenset({1}))
    calls = []

    async def mode_command(pool, arg, who):
        calls.append((pool, arg, who))
        return "🔓 open"

    monkeypatch.setattr(egress, "mode_command", mode_command)
    replies = []
    ctx = _ctx()
    ctx.args = ["open", "2h"]
    asyncio.run(tg._egress(_cmd_update(2, replies), ctx))
    assert calls == [] and "approver" in replies[0][0].lower()
    replies.clear()
    asyncio.run(tg._egress(_cmd_update(1, replies), ctx))
    assert calls == [("P", "open 2h", "telegram:1")] and replies == [("🔓 open", None)]


def test_egress_review_sends_seen_hosts_with_buttons(monkeypatch):
    _settings(monkeypatch, egress_approver_ids=frozenset({1}))

    async def seen(pool, limit=20):
        return [dict(id=4, source="sandbox", host="crates.io", port=443, attempts=3)]

    monkeypatch.setattr(egress, "seen", seen)
    replies = []
    ctx = _ctx()
    ctx.args = ["review"]
    asyncio.run(tg._egress(_cmd_update(1, replies), ctx))
    [(text, kb)] = replies
    assert "crates.io:443" in text and "#4" in text
    assert [b.callback_data for b in kb.inline_keyboard[0]][1] == "egress:4:always"

    async def none(pool, limit=20):
        return []

    monkeypatch.setattr(egress, "seen", none)
    replies.clear()
    asyncio.run(tg._egress(_cmd_update(1, replies), ctx))
    assert "nothing" in replies[0][0].lower()


def test_voice_failure_from_blocked_model_download_goes_to_the_agent(monkeypatch):
    _settings(monkeypatch, allowed_telegram_user_ids=frozenset({1}), voice_url="http://voice:8000")
    monkeypatch.setattr(tg.voice, "enabled", lambda: True)

    async def transcribe(data):
        raise RuntimeError("500 Internal Server Error")

    async def blocked_since(pool, since, sources):
        assert tuple(sources) == ("voice",)
        return [dict(id=9, source="voice", host="huggingface.co", port=443, status="pending")]

    turns = []

    async def run_turn(update, context, text, images=(), *, spoken=False):
        turns.append((text, spoken))

    monkeypatch.setattr(tg.voice, "transcribe", transcribe)
    monkeypatch.setattr(egress, "blocked_since", blocked_since)
    monkeypatch.setattr(tg, "_run_turn", run_turn)

    class File:
        async def download_as_bytearray(self):
            return bytearray(b"ogg")

    async def get_file(file_id):
        return File()

    async def noop(*a, **kw):
        return None

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=5),
        message=SimpleNamespace(voice=SimpleNamespace(file_id="f"), audio=None, reply_text=noop))
    context = SimpleNamespace(bot=SimpleNamespace(get_file=get_file, send_chat_action=noop),
                              application=SimpleNamespace(bot_data={"ctx": SimpleNamespace(pool="P")}))
    asyncio.run(tg._on_voice(update, context))
    [(text, spoken)] = turns
    assert "huggingface.co:443" in text and "request_id=9" in text and spoken


def test_lockdown_request_only_reaches_approved_chats(monkeypatch):
    sent = []

    async def do_request(self, url, method, request_data=None, **kw):
        sent.append(url)
        return 200, b"{}"

    monkeypatch.setattr(tg.HTTPXRequest, "do_request", do_request)
    req = tg.ContactsOnlyRequest(frozenset({1}))

    def send(**params):
        return asyncio.run(req.do_request("https://api.telegram.org/botT/x", "POST",
                                          request_data=SimpleNamespace(parameters=params)))

    send(chat_id=1, text="hi")
    send(chat_id="1", text="hi")
    send(file_id="f")
    asyncio.run(req.do_request("https://api.telegram.org/botT/getMe", "POST"))
    assert len(sent) == 4
    for chat in (2, -100123, "@somechannel"):
        with pytest.raises(Forbidden):
            send(chat_id=chat, text="secret")
    assert len(sent) == 4


def test_lockdown_app_uses_the_guarded_request(monkeypatch):
    _settings(monkeypatch, telegram_bot_token="1:x", allowed_telegram_user_ids=frozenset({1}),
              egress_proxy="http://enforcer:3128", egress_lockdown=True)
    app = tg._build(SimpleNamespace())
    assert isinstance(app.bot.request, tg.ContactsOnlyRequest)
    assert min(app.handlers) == -1
    _settings(monkeypatch, egress_lockdown=False)
    app = tg._build(SimpleNamespace())
    assert not isinstance(app.bot.request, tg.ContactsOnlyRequest) and -1 not in app.handlers


def test_lockdown_drops_strangers_and_group_chats(monkeypatch):
    _settings(monkeypatch, allowed_telegram_user_ids=frozenset({1}), egress_lockdown=True)

    def update(uid, chat):
        return SimpleNamespace(effective_user=SimpleNamespace(id=uid) if uid else None,
                               effective_chat=SimpleNamespace(id=chat) if chat else None)

    asyncio.run(tg._contacts_only(update(1, 1), None))
    for uid, chat in ((2, 2), (1, -100123), (None, -100123), (1, None)):
        with pytest.raises(ApplicationHandlerStop):
            asyncio.run(tg._contacts_only(update(uid, chat), None))


def test_lockdown_refuses_allow_buttons_but_keeps_deny(monkeypatch):
    _settings(monkeypatch, egress_approver_ids=frozenset({1}), egress_lockdown=True)
    calls = []

    async def decide(pool, rid, action, who):
        calls.append(action)
        return dict(id=rid)

    monkeypatch.setattr(egress, "decide", decide)
    q = _Query(1, "egress:7:always")
    asyncio.run(tg._on_egress_callback(SimpleNamespace(callback_query=q), _ctx()))
    assert calls == [] and "lockdown" in q.answers[0].lower()
    q = _Query(1, "egress:7:deny")
    asyncio.run(tg._on_egress_callback(SimpleNamespace(callback_query=q), _ctx()))
    assert calls == ["deny"]
