"""Local document parsing: Nemotron 3.5 Parse behind a token-gated HTTP API.

POST /parse?pages=1-3,7   body = a PDF or a page image (PNG/JPEG/WebP/TIFF...)
            -> {"page_count": 9, "pages": [{"page": 1, "markdown": "...",
                "complete": true}, ...]}
GET  /healthz

PDF pages are rendered at PARSE_DPI and parsed one at a time (single pass:
text, tables, charts and reading order as Markdown). Only callers presenting
`X-Parse-Token` are served.
"""
from __future__ import annotations

import hmac
import io
import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
log = logging.getLogger("parse")

TOKEN = os.environ.get("PARSE_TOKEN", "")
MODEL_DIR = os.environ.get("PARSE_MODEL_DIR", "/opt/parse35")
DEVICE = os.environ.get("PARSE_DEVICE", "cpu")
DTYPE = os.environ.get("PARSE_DTYPE", "float32")
THREADS = int(os.environ.get("PARSE_THREADS", "0"))
DPI = int(os.environ.get("PARSE_DPI", "150"))
MAX_PAGES = int(os.environ.get("PARSE_MAX_PAGES", "50"))
MAX_NEW_TOKENS = int(os.environ.get("PARSE_MAX_NEW_TOKENS", "8744"))
MAX_BODY = 50 * 1024 * 1024
PROMPT = "</s><s><predict_bbox><predict_classes><output_markdown><predict_text_in_pic>"


def select_pages(spec: str, count: int, limit: int) -> list[int]:
    """0-based page indexes for a 1-based spec like "1-3,7,9-" (empty = all)."""
    picked: list[int] = []
    for part in filter(None, (p.strip() for p in (spec or f"1-{count}").split(","))):
        lo, sep, hi = part.partition("-")
        try:
            a = int(lo)
            b = (int(hi) if hi.strip() else count) if sep else a
        except ValueError:
            raise ValueError(f"bad page spec {part!r}; use e.g. 1-3,7") from None
        if not 1 <= a <= b <= count:
            raise ValueError(f"pages {part!r} out of range (document has {count})")
        picked.extend(i for i in range(a - 1, b) if i not in picked)
    if len(picked) > limit:
        raise ValueError(f"{len(picked)} pages requested; at most {limit} per call, pass `pages`")
    return picked


def load_pages(data: bytes, spec: str) -> tuple[int, list[tuple[int, object]]]:
    """(page_count, [(1-based page, RGB PIL image), ...]) for the selected pages."""
    from PIL import Image

    if data[:5] == b"%PDF-":
        import pymupdf

        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            count = pdf.page_count
            pages = []
            for i in select_pages(spec, count, MAX_PAGES):
                pix = pdf[i].get_pixmap(dpi=DPI, colorspace=pymupdf.csRGB, alpha=False)
                pages.append((i + 1, Image.frombytes("RGB", (pix.width, pix.height), pix.samples)))
            return count, pages
    try:
        img = Image.open(io.BytesIO(data))
    except Exception:
        raise ValueError("not a PDF or an image Pillow can open") from None
    count = getattr(img, "n_frames", 1)  # multi-page TIFF
    pages = []
    for i in select_pages(spec, count, MAX_PAGES):
        img.seek(i)
        pages.append((i + 1, img.convert("RGB")))
    return count, pages


class Engine:
    """Lazy-loaded model; one lock since generate() isn't safe to share."""

    def __init__(self):
        self._model = None
        self._lock = threading.Lock()

    def load(self):
        with self._lock:
            if self._model is None:
                self._load()

    def _load(self):
        import torch
        from transformers import AutoModel, AutoProcessor, GenerationConfig

        if THREADS:
            torch.set_num_threads(THREADS)
        log.info("loading Nemotron Parse from %s (%s/%s, %d threads)",
                 MODEL_DIR, DEVICE, DTYPE, torch.get_num_threads())
        self._model = AutoModel.from_pretrained(
            MODEL_DIR, trust_remote_code=True, local_files_only=True, dtype=getattr(torch, DTYPE),
        ).to(DEVICE).eval()
        self._processor = AutoProcessor.from_pretrained(MODEL_DIR, trust_remote_code=True, local_files_only=True)
        self._gen = GenerationConfig.from_pretrained(MODEL_DIR, local_files_only=True)
        self._gen.max_new_tokens = MAX_NEW_TOKENS
        self._gen.do_sample = False
        self._gen.num_beams = 1

    def parse(self, image) -> dict:
        import torch

        sys.path.insert(0, MODEL_DIR)
        from nemotron_parse import postprocess_document

        with self._lock:
            if self._model is None:
                self._load()
            inputs = self._processor(
                images=[image], text=PROMPT, return_tensors="pt", add_special_tokens=False,
            ).to(DEVICE)
            with torch.inference_mode():
                out = self._model.generate(**inputs, generation_config=self._gen)
            raw = self._processor.batch_decode(out, skip_special_tokens=False)[0]
            complete = out.shape[-1] - 1 < MAX_NEW_TOKENS
        doc = postprocess_document(raw, image_size=image.size)
        return {"markdown": doc["markdown"], "complete": complete}


ENGINE = Engine()


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            return self._json(200, {"ok": True})
        self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if not TOKEN or not hmac.compare_digest(self.headers.get("X-Parse-Token", ""), TOKEN):
            return self._json(401, {"error": "unauthorized"})
        url = urlsplit(self.path)
        if url.path != "/parse":
            return self._json(404, {"error": "not found"})
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_BODY:
            return self._json(413, {"error": "empty or too large"})
        body = self.rfile.read(size)
        spec = parse_qs(url.query).get("pages", [""])[0]
        try:
            count, pages = load_pages(body, spec)
            results = []
            for number, image in pages:
                log.info("parsing page %d/%d (%dx%d)", number, count, *image.size)
                results.append({"page": number, **ENGINE.parse(image)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            log.exception("parse failed")
            return self._json(500, {"error": str(exc)})
        self._json(200, {"page_count": count, "pages": results})

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)


def main() -> None:
    if not TOKEN:
        raise SystemExit("PARSE_TOKEN is required")
    if os.environ.get("PARSE_PRELOAD", "true").lower() in ("1", "true", "yes"):
        # Load only: a warm-up generation on a blank page can run to the token
        # limit and hold the lock for minutes.
        threading.Thread(target=ENGINE.load, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()


if __name__ == "__main__":
    main()
