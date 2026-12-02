"""Browse the user's SMB share and copy sandbox files to it, on request.

Both run in the sandbox (`/app/smb_save.py`), which reads the share's username
and password from 1Password itself, so they never pass through the agent or
the model. Only paths and the share's location come from here.
"""
from __future__ import annotations

import logging
import posixpath
import shlex

import httpx
from langchain_core.tools import tool

from app import egress
from app.config import settings

log = logging.getLogger(__name__)


def build_share_tools(pool=None) -> list:
    if not (settings.smb_server and settings.smb_share and settings.smb_op_item):
        return []
    base = settings.smb_dir.strip("/")
    where = f"\\\\{settings.smb_server}\\{settings.smb_share}" + ("\\" + base.replace("/", "\\") if base else "")

    async def run(folder: str, *extra: str) -> str:
        cmd = ["python3", "/app/smb_save.py", "--server", settings.smb_server,
               "--share", settings.smb_share, "--op-item", settings.smb_op_item,
               "--dir", "/".join(p for p in (base, folder.strip("/")) if p), *extra]
        since = egress.now()
        try:
            async with httpx.AsyncClient(timeout=settings.sandbox_timeout + 15) as client:
                r = await client.post(
                    f"{settings.sandbox_url}/execute",
                    json={"command": shlex.join(cmd), "timeout": settings.sandbox_timeout},
                    headers={"X-Sandbox-Token": settings.sandbox_token},
                )
                r.raise_for_status()
                res = r.json()
        except Exception as exc:  # noqa: BLE001 - surface a usable message to the model
            log.warning("smb_save failed: %s", exc)
            res = {"exit_code": 1, "stderr": str(exc)}
        if res.get("exit_code") == 0:
            return res.get("stdout", "").strip()
        out = f"SHARE_ERROR: {(res.get('stderr') or res.get('stdout') or 'failed').strip()}"
        note = await egress.notes_since(pool, since, ("sandbox",))
        return out + (f"\n\n{note}" if note else "")

    async def list_share(folder: str = "") -> str:
        egress.mark("list_share")
        return await run(folder, "--list")

    async def save_to_share(path: str, folder: str = "", name: str = "") -> str:
        egress.mark("save_to_share")
        return await run(folder, *(["--name", posixpath.basename(name)] if name else []), path)

    list_share.__doc__ = (
        f"List a folder on the user's SMB file share {where} (subfolders first). "
        "`folder` is a path inside it like 'scanned documents/cars'; empty = the "
        "top. Read-only: fine to use without being asked, e.g. to find where a "
        "document belongs before save_to_share."
    )
    save_to_share.__doc__ = (
        f"Copy a file from the sandbox workspace (e.g. a document the user sent, "
        f"under /workspace/inbox/) to the user's SMB file share {where}. Only do "
        "this when the user asks. Put it where it belongs: browse with list_share "
        "and choose the existing folder that fits (e.g. 'taxes/2025', 'scanned "
        "documents/medical'), following the naming already there; create a new "
        "folder only if nothing fits. `folder` is that path (created if missing); "
        "`name` renames the copy. Never overwrites: if the name is taken, pick "
        "another or ask. Tell the user where it went. Returns the saved path or "
        "SHARE_ERROR."
    )
    return [tool(list_share), tool(save_to_share)]
