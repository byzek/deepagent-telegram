"""save_to_share runs the sandbox's smb_save.py, which reads the credentials
from 1Password itself; the agent only passes paths and config.

Run:  pytest tests/test_share.py   (from agent/)
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app.tools import share  # noqa: E402

CFG = dict(smb_server="192.168.2.114", smb_share="docs", smb_dir="Telegram",
           smb_op_item="op://Agents/SMB 192.168.2.114")


def _tools(monkeypatch, **kw):
    monkeypatch.setattr(share, "settings", dataclasses.replace(share.settings, **{**CFG, **kw}))
    return {t.name: t for t in share.build_share_tools()}


def _mock(monkeypatch, result):
    seen = []
    real = httpx.AsyncClient

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=result)

    monkeypatch.setattr(share.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen


def test_tool_only_when_configured(monkeypatch):
    assert _tools(monkeypatch, smb_share="") == {}
    assert "save_to_share" in _tools(monkeypatch)


def test_runs_smb_save_with_config(monkeypatch):
    seen = _mock(monkeypatch, {"exit_code": 0, "stdout": "saved \\\\192.168.2.114\\docs\\Telegram\\tax\\a b.pdf (8 bytes)\n",
                               "stderr": "", "timed_out": False})
    out = asyncio.run(_tools(monkeypatch)["save_to_share"].ainvoke(
        {"path": "/workspace/inbox/2026-12-01/a b.pdf", "folder": "tax"}))
    [req] = seen
    assert req.url.path == "/execute"
    argv = shlex.split(json.loads(req.content)["command"])
    assert argv[:2] == ["python3", "/app/smb_save.py"]
    assert argv[argv.index("--server") + 1] == "192.168.2.114"
    assert argv[argv.index("--share") + 1] == "docs"
    assert argv[argv.index("--dir") + 1] == "Telegram/tax"
    assert argv[argv.index("--op-item") + 1] == "op://Agents/SMB 192.168.2.114"
    assert argv[-1] == "/workspace/inbox/2026-12-01/a b.pdf"
    assert out.startswith("saved \\\\192.168.2.114\\docs\\Telegram\\tax\\a b.pdf")


def test_list_share_lists_a_folder(monkeypatch):
    seen = _mock(monkeypatch, {"exit_code": 0, "stdout": "\\\\192.168.2.114\\docs\\Telegram\\taxes\n2025/\n",
                               "stderr": "", "timed_out": False})
    out = asyncio.run(_tools(monkeypatch)["list_share"].ainvoke({"folder": "taxes"}))
    argv = shlex.split(json.loads(seen[0].content)["command"])
    assert "--list" in argv and argv[argv.index("--dir") + 1] == "Telegram/taxes"
    assert out.endswith("2025/")


def test_share_root_needs_no_dir(monkeypatch):
    seen = _mock(monkeypatch, {"exit_code": 0, "stdout": "ok\n", "stderr": "", "timed_out": False})
    tools = _tools(monkeypatch, smb_dir="")
    asyncio.run(tools["list_share"].ainvoke({}))
    argv = shlex.split(json.loads(seen[0].content)["command"])
    assert argv[argv.index("--dir") + 1] == ""
    assert "\\\\192.168.2.114\\docs." in tools["save_to_share"].description


def test_failure_is_reported(monkeypatch):
    _mock(monkeypatch, {"exit_code": 1, "stdout": "", "stderr": "SMB_ERROR: EGRESS_DENIED sandbox 192.168.2.114:445\n",
                        "timed_out": False})
    out = asyncio.run(_tools(monkeypatch)["save_to_share"].ainvoke({"path": "a.pdf"}))
    assert out.startswith("SHARE_ERROR: SMB_ERROR: EGRESS_DENIED")
