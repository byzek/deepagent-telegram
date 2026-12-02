"""Copy a workspace file to an SMB share, or list one of its folders.

    python3 /app/smb_save.py --server H --share S --dir D --op-item op://Vault/Item [--name N] PATH
    python3 /app/smb_save.py --server H --share S --dir D --op-item op://Vault/Item --list

The username and password are read from the 1Password item (`op read`) and
never printed. The sandbox has no route to the LAN, so SMB rides an HTTP
CONNECT tunnel through the egress proxy ($HTTPS_PROXY). Existing files on the
share are never overwritten. Prints one status line; errors go to stderr as
`SMB_ERROR: ...` with exit code 1.
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
from urllib.parse import urlsplit

_real_connect = socket.create_connection


def tunnel(addr, proxy: str, timeout=None) -> socket.socket:
    """Socket to `addr` (host, port) through an HTTP CONNECT proxy."""
    p = urlsplit(proxy)
    sock = _real_connect((p.hostname, p.port or 3128), timeout=timeout)
    host, port = addr[0], addr[1]
    sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(1)
        if not chunk:
            break
        head += chunk
    status = head.split(b"\r\n", 1)[0]
    if b" 200 " not in status + b" ":
        sock.settimeout(1)
        try:
            body = sock.recv(500)
        except OSError:
            body = b""
        sock.close()
        raise OSError(f"proxy refused {host}:{port}: {(status + b' ' + body).decode(errors='replace').strip()}")
    return sock


def unc(server: str, share: str, folder: str, name: str = "") -> str:
    parts = [p for p in folder.replace("\\", "/").split("/") if p]
    if ".." in parts:
        raise ValueError("folder may not contain '..'")
    return "\\".join(["\\\\" + server, share, *parts, *([name] if name else [])])


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "B" else f"{n:.0f} {unit}"
        n /= 1024


def listing(entries, limit: int = 200) -> str:
    """entries: (name, is_dir, size). Folders first, dotfiles hidden."""
    shown = sorted((e for e in entries if not e[0].startswith(".")),
                   key=lambda e: (not e[1], e[0].lower()))
    lines = [f"{n}/" if d else f"{n}  ({_size(s)})" for n, d, s in shown[:limit]]
    if len(shown) > limit:
        lines.append(f"...and {len(shown) - limit} more")
    return "\n".join(lines) or "(empty folder)"


def _op(ref: str) -> str:
    op = shutil.which("op") or "/workspace/bin/op"
    res = subprocess.run([op, "read", ref], capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"1Password read of {ref} failed: {res.stderr.strip()[:300]}")
    return res.stdout.strip()


def _session(args):
    import smbclient
    import smbprotocol.transport

    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if proxy:
        smbprotocol.transport.socket.create_connection = (
            lambda addr, timeout=None, *a, **k: tunnel(addr, proxy, timeout))
    smbclient.register_session(args.server, username=_op(f"{args.op_item}/username"),
                               password=_op(f"{args.op_item}/password"), connection_timeout=30)
    return smbclient


def list_folder(args) -> str:
    folder = unc(args.server, args.share, args.dir)
    smbclient = _session(args)
    entries = [(e.name, e.is_dir(), 0 if e.is_dir() else e.stat().st_size)
               for e in smbclient.scandir(folder)]
    return f"{folder}\n{listing(entries)}"


def save(args) -> str:
    name = args.name or os.path.basename(args.path)
    dest = unc(args.server, args.share, args.dir, name)
    with open(args.path, "rb") as src:
        smbclient = _session(args)
        smbclient.makedirs(dest.rsplit("\\", 1)[0], exist_ok=True)
        with smbclient.open_file(dest, mode="xb") as out:
            size = 0
            while chunk := src.read(1024 * 1024):
                out.write(chunk)
                size += len(chunk)
    return f"saved {dest} ({size} bytes)"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--share", required=True)
    ap.add_argument("--dir", default="")
    ap.add_argument("--op-item", required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--list", action="store_true", help="list --dir instead of saving")
    ap.add_argument("path", nargs="?")
    args = ap.parse_args()
    if not args.list and not args.path:
        ap.error("PATH is required unless --list")
    try:
        print(list_folder(args) if args.list else save(args))
    except Exception as exc:  # noqa: BLE001 - one line for the agent, no traceback
        msg = "file already exists on the share; pass another name or folder" \
            if type(exc).__name__ == "SMBOSError" and "exist" in str(exc).lower() else exc
        print(f"SMB_ERROR: {msg}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
