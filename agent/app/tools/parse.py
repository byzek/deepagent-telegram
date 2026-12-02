"""Document parsing via the optional `parse` service (Nemotron 3.5 Parse).

The file is read from the sandbox, parsed to Markdown, and the full result is
written back next to it as `<name>.parsed.md`; only a preview returns to the
model, so a long PDF doesn't flood the context.
"""
from __future__ import annotations

import base64
import logging
import posixpath
import shlex

import httpx
from langchain_core.tools import tool

from app.config import settings
from app.tools import files

log = logging.getLogger(__name__)

# Raw bytes per /execute write; the base64 of this must stay well under the
# kernel's 128 KiB single-argument limit for `sh -c`.
_WRITE_CHUNK = 48 * 1024


async def _write_sandbox_file(client: httpx.AsyncClient, path: str, data: bytes) -> None:
    parent = posixpath.dirname(path) or "."
    for i in range(0, max(len(data), 1), _WRITE_CHUNK):
        blob = base64.b64encode(data[i:i + _WRITE_CHUNK]).decode("ascii")
        redirect = ">" if i == 0 else ">>"
        cmd = f"printf %s {shlex.quote(blob)} | base64 -d {redirect} {shlex.quote(path)}"
        if i == 0:
            cmd = f"mkdir -p {shlex.quote(parent)} && {cmd}"
        r = await client.post(
            f"{settings.sandbox_url}/execute",
            json={"command": cmd},
            headers={"X-Sandbox-Token": settings.sandbox_token},
        )
        r.raise_for_status()
        res = r.json()
        if res.get("exit_code"):
            raise RuntimeError(f"writing {path}: {(res.get('stderr') or res.get('stdout')).strip()}")


def build_parse_tools() -> list:
    if not settings.parse_url:
        return []

    @tool
    async def parse_document(path: str, pages: str = "") -> str:
        """Extract the text, tables, charts and reading order of a PDF or a
        page image (scan, photo of a page, slide, form) in the sandbox
        workspace as Markdown, using a local document-parsing model. Prefer
        this over pdftotext/OCR for scans, tables and multi-column layouts.
        `pages` selects 1-based pages like "1-3,7" (default all, max 50 per
        call). Slow: tens of seconds per page, so pick pages for long
        documents. The full Markdown is saved as <name>.parsed.md next to the
        file; you get its path and a preview. Read or grep that file for more."""
        try:
            data = await files.read_sandbox_file(path)
        except Exception as exc:  # noqa: BLE001 - surface a usable message to the model
            return f"PARSE_ERROR: {exc}"
        try:
            async with httpx.AsyncClient(timeout=settings.parse_timeout) as client:
                r = await client.post(
                    f"{settings.parse_url}/parse",
                    params={"pages": pages} if pages else None,
                    content=data,
                    headers={"X-Parse-Token": settings.parse_token},
                )
                if r.status_code != 200:
                    return f"PARSE_ERROR: {r.json().get('error', f'HTTP {r.status_code}')}"
                result = r.json()
                text = "\n\n".join(f"<!-- page {p['page']} -->\n{p['markdown']}" for p in result["pages"])
                out_path = posixpath.splitext(path)[0] + ".parsed.md"
                await _write_sandbox_file(client, out_path, text.encode())
        except Exception as exc:  # noqa: BLE001
            log.warning("parse_document failed: %s", exc)
            return f"PARSE_ERROR: {exc}"

        done = result["pages"]
        cut = [str(p["page"]) for p in done if not p.get("complete", True)]
        head = f"Parsed {len(done)} of {result['page_count']} pages -> {out_path} ({len(text)} chars)."
        if cut:
            head += f" Output hit the token limit on page(s) {', '.join(cut)}; they may be cut off."
        preview = text[:settings.parse_preview_chars]
        if len(text) > len(preview):
            preview += f"\n...[preview truncated; full text in {out_path}]"
        return f"{head}\n\n{preview}"

    return [parse_document]
