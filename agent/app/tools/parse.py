"""Document parsing via the optional `parse` service (Nemotron 3.5 Parse).

The file is read from the sandbox, parsed to Markdown, and the full result is
written back next to it as `<name>.parsed.md`; only a preview returns to the
model, so a long PDF doesn't flood the context.
"""
from __future__ import annotations

import logging
import posixpath

import httpx
from langchain_core.tools import tool

from app.config import settings
from app.tools import files

log = logging.getLogger(__name__)


def build_parse_tools() -> list:
    if not settings.parse_url:
        return []

    @tool
    async def parse_document(path: str, pages: str = "") -> str:
        """Read a PDF or page image in the sandbox workspace with Nemotron
        Parse, a local document-understanding model: text, tables (as HTML),
        charts, reading order and headings, as Markdown.

        Which tool to use: a PDF with a real text layer (made on a computer,
        not scanned) gives its exact text instantly with pymupdf in the
        sandbox (`page.get_text()`); that's fine for a quick read, search or
        quoting prose. Use this tool instead when the page is a scan or photo
        (get_text returns little or nothing), or when layout matters: tables,
        forms, receipts, statements, charts, multi-column pages. It replaces
        OCR (RapidOCR, tesseract) for document pages. Check numbers you will
        act on (IDs, VINs, totals) against the source.

        `pages` selects 1-based pages like "1-3,7" (default all, max 50 per
        call). Slow: about 30 seconds per page, so pick pages for long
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
            await files.write_sandbox_file(out_path, text.encode())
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
