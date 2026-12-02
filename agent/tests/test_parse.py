"""parse_document: sandbox file -> parse service -> Markdown saved back to the
sandbox, with only a preview returned to the model.

Run:  pytest tests/test_parse.py   (from agent/)
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app.tools import parse  # noqa: E402

PDF = b"%PDF-1.7 fake"


def _tools(monkeypatch, parse_url="http://parse:8000", **kw):
    cfg = dataclasses.replace(parse.settings, parse_url=parse_url, parse_token="tok", **kw)
    monkeypatch.setattr(parse, "settings", cfg)
    monkeypatch.setattr(parse.files, "settings", cfg)
    return {t.name: t for t in parse.build_parse_tools()}


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(parse.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def _writes(requests) -> list:
    return [r for r in requests if r.url.path == "/write"]


def _service(seen, pages):
    def handler(request):
        seen.append(request)
        if request.url.path == "/read":
            return httpx.Response(200, content=PDF)
        if request.url.path == "/parse":
            return httpx.Response(200, json={"page_count": 9, "pages": pages})
        return httpx.Response(200, json={"path": request.url.params["path"], "bytes": len(request.content)})
    return handler


def test_tool_only_with_parse_service(monkeypatch):
    assert _tools(monkeypatch, parse_url="") == {}
    assert "parse_document" in _tools(monkeypatch)


def test_parses_saves_and_previews(monkeypatch):
    seen = []
    pages = [{"page": 2, "markdown": "# Title\n\nHello"}, {"page": 3, "markdown": "| a |"}]
    _mock_http(monkeypatch, _service(seen, pages))
    out = asyncio.run(_tools(monkeypatch)["parse_document"].ainvoke(
        {"path": "/workspace/docs/report.pdf", "pages": "2-3"}))

    read, call = seen[0], seen[1]
    assert json.loads(read.content) == {"path": "/workspace/docs/report.pdf"}
    assert call.url.path == "/parse" and call.url.params["pages"] == "2-3"
    assert call.headers["X-Parse-Token"] == "tok" and call.content == PDF

    [write] = _writes(seen)
    assert write.url.params["path"] == "/workspace/docs/report.parsed.md"
    saved = write.content.decode()
    assert "<!-- page 2 -->\n# Title\n\nHello" in saved and "<!-- page 3 -->\n| a |" in saved
    assert "/workspace/docs/report.parsed.md" in out and "2 of 9 pages" in out
    assert "# Title" in out


def test_long_output_is_saved_whole_and_preview_clipped(monkeypatch):
    seen = []
    big = "x" * 300_000
    _mock_http(monkeypatch, _service(seen, [{"page": 1, "markdown": big}]))
    out = asyncio.run(_tools(monkeypatch, parse_preview_chars=1000)["parse_document"].ainvoke(
        {"path": "scan.png"}))
    [write] = _writes(seen)
    assert big in write.content.decode()
    assert "scan.parsed.md" in out and len(out) < 2000


def test_service_error_is_reported(monkeypatch):
    def handler(request):
        if request.url.path == "/read":
            return httpx.Response(200, content=PDF)
        return httpx.Response(400, json={"error": "page 12 out of range (document has 9)"})
    _mock_http(monkeypatch, handler)
    out = asyncio.run(_tools(monkeypatch)["parse_document"].ainvoke({"path": "a.pdf", "pages": "12"}))
    assert out == "PARSE_ERROR: page 12 out of range (document has 9)"


def test_missing_file_is_reported(monkeypatch):
    _mock_http(monkeypatch, lambda r: httpx.Response(404, json={"error": "file_not_found"}))
    out = asyncio.run(_tools(monkeypatch)["parse_document"].ainvoke({"path": "nope.pdf"}))
    assert out == "PARSE_ERROR: file_not_found"
