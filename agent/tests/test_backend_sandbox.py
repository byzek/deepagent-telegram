"""SandboxBackend moves file bytes over the sandbox's raw /write and /read
endpoints, so large files (e.g. offloaded conversation history) neither hit the
shell's argument-length limit nor get clipped like /execute output.

Run:  pytest tests/test_backend_sandbox.py   (from agent/)
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app import backend_sandbox  # noqa: E402

BIG = os.urandom(600_000)


def _mock(monkeypatch, handler):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    transport = httpx.MockTransport(record)
    real_async, real_sync = httpx.AsyncClient, httpx.Client
    monkeypatch.setattr(backend_sandbox.httpx, "AsyncClient", lambda **kw: real_async(transport=transport, **kw))
    monkeypatch.setattr(backend_sandbox.httpx, "Client", lambda **kw: real_sync(transport=transport, **kw))
    return seen


def _store():
    files = {}

    def handler(request):
        if request.url.path == "/write":
            path = request.url.params["path"]
            if path.startswith("/etc"):
                return httpx.Response(400, json={"error": "path outside workspace"})
            files[path] = request.content
            return httpx.Response(200, json={"path": path, "bytes": len(request.content)})
        if request.url.path == "/read":
            path = json.loads(request.content)["path"]
            if path.endswith("/dir"):
                return httpx.Response(400, json={"error": "[Errno 21] Is a directory: '/workspace/dir'"})
            if path not in files:
                return httpx.Response(404, json={"error": "file_not_found"})
            return httpx.Response(200, content=files[path])
        raise AssertionError(f"unexpected {request.url.path}")

    return files, handler


def test_async_upload_and_download_large_file(monkeypatch):
    files, handler = _store()
    seen = _mock(monkeypatch, handler)
    b = backend_sandbox.SandboxBackend()
    [up] = asyncio.run(b.aupload_files([("/workspace/conversation_history/s.md", BIG)]))
    assert up.error is None and files["/workspace/conversation_history/s.md"] == BIG
    [down] = asyncio.run(b.adownload_files(["/workspace/conversation_history/s.md"]))
    assert down.error is None and down.content == BIG
    assert [r.url.path for r in seen] == ["/write", "/read"]
    assert all(r.headers["X-Sandbox-Token"] == backend_sandbox.settings.sandbox_token for r in seen)


def test_sync_upload_and_download(monkeypatch):
    files, handler = _store()
    _mock(monkeypatch, handler)
    b = backend_sandbox.SandboxBackend()
    assert b.upload_files([("/workspace/a.bin", BIG)])[0].error is None
    assert b.download_files(["/workspace/a.bin"])[0].content == BIG


def test_errors_map_to_file_operation_codes(monkeypatch):
    _, handler = _store()
    _mock(monkeypatch, handler)
    b = backend_sandbox.SandboxBackend()
    [missing, isdir] = asyncio.run(b.adownload_files(["/workspace/nope", "/workspace/dir"]))
    assert (missing.content, missing.error) == (None, "file_not_found")
    assert isdir.error == "is_directory"
    [bad] = asyncio.run(b.aupload_files([("/etc/passwd", b"x")]))
    assert bad.error == "path outside workspace"


def test_transport_failure_is_an_error_not_a_crash(monkeypatch):
    def boom(request):
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    _mock(monkeypatch, boom)
    [up] = asyncio.run(backend_sandbox.SandboxBackend().aupload_files([("/workspace/x", b"x")]))
    assert "disconnected" in up.error
