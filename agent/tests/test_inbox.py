"""Incoming Telegram documents land in the sandbox inbox and the agent is told
where.

Run:  pytest tests/test_inbox.py   (from agent/)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.messaging import telegram_adapter as tg  # noqa: E402

DAY = dt.date(2026, 12, 1)


def test_inbox_path_is_dated_and_safe():
    assert tg.inbox_path("Q3 report.pdf", DAY) == "/workspace/inbox/2026-12-01/Q3 report.pdf"
    assert tg.inbox_path("../../etc/passwd", DAY) == "/workspace/inbox/2026-12-01/passwd"
    assert tg.inbox_path('a<b>:"c|?*.pdf', DAY) == "/workspace/inbox/2026-12-01/a_b___c___.pdf"
    assert tg.inbox_path("", DAY) == "/workspace/inbox/2026-12-01/file"
    assert tg.inbox_path(None, DAY) == "/workspace/inbox/2026-12-01/file"


def test_document_note_mentions_path_and_caption():
    note = tg.document_note("/workspace/inbox/2026-12-01/a.pdf", 2_500_000, "application/pdf", "keep this")
    assert "/workspace/inbox/2026-12-01/a.pdf" in note and "2.4 MB" in note and "application/pdf" in note
    assert note.endswith("keep this")
    assert "keep this" not in tg.document_note("/x", 10, None, "")


def test_save_incoming_downloads_and_writes(monkeypatch):
    written = {}

    async def write(path, data):
        written[path] = data

    class File:
        async def download_as_bytearray(self):
            return bytearray(b"%PDF-1.7")

    async def get_file(file_id):
        assert file_id == "F1"
        return File()

    monkeypatch.setattr(tg.files, "write_sandbox_file", write)
    doc = SimpleNamespace(file_id="F1", file_name="r.pdf", file_size=8, mime_type="application/pdf")
    path = asyncio.run(tg.save_incoming(SimpleNamespace(get_file=get_file), doc, DAY))
    assert path == "/workspace/inbox/2026-12-01/r.pdf"
    assert written == {path: b"%PDF-1.7"}


def test_save_incoming_refuses_files_over_bot_limit():
    doc = SimpleNamespace(file_id="F", file_name="big.pdf", file_size=21 * 1024 * 1024, mime_type=None)
    try:
        asyncio.run(tg.save_incoming(SimpleNamespace(), doc, DAY))
    except ValueError as exc:
        assert "20 MB" in str(exc)
    else:
        raise AssertionError("expected ValueError")
