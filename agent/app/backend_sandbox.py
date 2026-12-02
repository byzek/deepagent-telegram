"""Sandbox-backed backend: one real filesystem + shell execution, both in the
isolated `sandbox` container.

deepagents 0.7.x couples the filesystem and the `execute` tool into a single
"backend". `BaseSandbox` derives every file tool (`ls`/`read_file`/`write_file`/
`edit`/`grep`/`glob`) from two primitives — `execute()` and `upload_files()` —
so a backend that implements those over the sandbox gets a filesystem and the
`execute` tool that both point at the SAME place: the sandbox's `/workspace`.

That is the whole point of this backend. There is no separate in-graph scratch
space anymore: what `execute` writes, `read_file` reads, and vice-versa. Only
`/memories/` and `/skills/` are special — `agent.py` routes those to a
persistent, per-user `StoreBackend`, so genuinely durable data still lives in
Postgres while ephemeral compute scratch lives in the sandbox.

Everything goes over the sandbox's authenticated HTTP API: `execute()`/
`aexecute()` run shell commands via `/execute`, and `upload_files()`/
`download_files()` move raw bytes via `/write` and `/read`. Everything is
scoped to the hardened, non-root, network-isolated container.
"""
from __future__ import annotations

import logging

import httpx
from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from app import egress
from app.config import settings
from app.sandbox_fs import NO_OUTPUT, fs_error_code

log = logging.getLogger(__name__)


def _to_response(data: dict) -> ExecuteResponse:
    """Map the sandbox service's JSON into deepagents' ExecuteResponse."""
    stdout = data.get("stdout", "") or ""
    stderr = data.get("stderr", "") or ""
    code = data.get("exit_code")
    timed_out = data.get("timed_out", False)

    parts: list[str] = []
    if stdout:
        parts.append(stdout.rstrip("\n"))
    if stderr:
        parts.extend(f"[stderr] {line}" for line in stderr.rstrip("\n").split("\n"))
    output = "\n".join(parts) if parts else NO_OUTPUT
    if timed_out:
        output += "\n\nError: command timed out and was killed."
    return ExecuteResponse(output=output, exit_code=code, truncated=False)


def _url() -> str:
    return f"{settings.sandbox_url}/execute"


def _headers() -> dict:
    return {"X-Sandbox-Token": settings.sandbox_token}


def _client_timeout(timeout: int | None) -> float:
    # Give the HTTP call more slack than the in-sandbox command timeout so the
    # sandbox's own timeout (and a clean JSON error) wins the race.
    return (timeout or settings.sandbox_timeout) + 15


# File bytes go over the raw /write and /read endpoints, not shell commands:
# a command carrying the file hits the kernel's 128 KiB argument limit, and
# /execute output is clipped at 60k chars.
def _write_request(path: str, content: bytes) -> dict:
    return dict(url=f"{settings.sandbox_url}/write", params={"path": path}, content=content,
                headers=_headers())


def _read_request(path: str) -> dict:
    return dict(url=f"{settings.sandbox_url}/read", json={"path": path}, headers=_headers())


def _error(r: httpx.Response) -> str:
    try:
        return r.json().get("error") or f"HTTP {r.status_code}"
    except ValueError:
        return f"HTTP {r.status_code}"


def _upload_response(path: str, r: httpx.Response) -> FileUploadResponse:
    if r.status_code == 200:
        return FileUploadResponse(path=path)
    return FileUploadResponse(path=path, error=fs_error_code(_error(r)))


def _download_response(path: str, r: httpx.Response) -> FileDownloadResponse:
    if r.status_code == 200:
        return FileDownloadResponse(path=path, content=r.content)
    return FileDownloadResponse(path=path, content=None, error=fs_error_code(_error(r)))


class SandboxBackend(BaseSandbox):
    """Sandbox `execute` + a filesystem derived from it, both proxied to the
    isolated `sandbox` container. File tools and `execute` share one real
    `/workspace`; `/memories/` and `/skills/` are routed elsewhere in `agent.py`.

    With a `pool`, `aexecute` appends an `[egress]` note for every connection
    the enforcer refused while the command ran.
    """

    def __init__(self, pool=None):
        self.pool = pool

    @property
    def id(self) -> str:
        return settings.sandbox_url

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        if self.pool is None:
            return await self._aexecute(command, timeout)
        egress.mark(f"execute: {command}", untrusted=egress.command_is_untrusted(command))
        since = egress.now()
        resp = await self._aexecute(command, timeout)
        note = await egress.notes_since(self.pool, since, ("sandbox",))
        if note:
            resp = ExecuteResponse(output=f"{resp.output}\n\n{note}", exit_code=resp.exit_code,
                                   truncated=resp.truncated)
        return resp

    async def _aexecute(self, command: str, timeout: int | None) -> ExecuteResponse:
        try:
            async with httpx.AsyncClient(timeout=_client_timeout(timeout)) as client:
                resp = await client.post(
                    _url(), json={"command": command, "timeout": timeout}, headers=_headers()
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:  # noqa: BLE001 - surface as tool output, never crash the turn
            log.warning("Sandbox execute failed: %s", exc)
            return ExecuteResponse(output=f"SANDBOX_ERROR: {exc}", exit_code=1, truncated=False)
        return _to_response(data)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        try:
            with httpx.Client(timeout=_client_timeout(timeout)) as client:
                resp = client.post(
                    _url(), json={"command": command, "timeout": timeout}, headers=_headers()
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:  # noqa: BLE001
            log.warning("Sandbox execute failed: %s", exc)
            return ExecuteResponse(output=f"SANDBOX_ERROR: {exc}", exit_code=1, truncated=False)
        return _to_response(data)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        out: list[FileUploadResponse] = []
        with httpx.Client(timeout=_client_timeout(None)) as client:
            for path, content in files:
                try:
                    out.append(_upload_response(path, client.post(**_write_request(path, content))))
                except httpx.HTTPError as exc:
                    log.warning("Sandbox upload of %s failed: %s", path, exc)
                    out.append(FileUploadResponse(path=path, error=str(exc)))
        return out

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        out: list[FileUploadResponse] = []
        async with httpx.AsyncClient(timeout=_client_timeout(None)) as client:
            for path, content in files:
                try:
                    out.append(_upload_response(path, await client.post(**_write_request(path, content))))
                except httpx.HTTPError as exc:
                    log.warning("Sandbox upload of %s failed: %s", path, exc)
                    out.append(FileUploadResponse(path=path, error=str(exc)))
        return out

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        out: list[FileDownloadResponse] = []
        with httpx.Client(timeout=_client_timeout(None)) as client:
            for path in paths:
                try:
                    out.append(_download_response(path, client.post(**_read_request(path))))
                except httpx.HTTPError as exc:
                    log.warning("Sandbox download of %s failed: %s", path, exc)
                    out.append(FileDownloadResponse(path=path, content=None, error=str(exc)))
        return out

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        out: list[FileDownloadResponse] = []
        async with httpx.AsyncClient(timeout=_client_timeout(None)) as client:
            for path in paths:
                try:
                    out.append(_download_response(path, await client.post(**_read_request(path))))
                except httpx.HTTPError as exc:
                    log.warning("Sandbox download of %s failed: %s", path, exc)
                    out.append(FileDownloadResponse(path=path, content=None, error=str(exc)))
        return out
