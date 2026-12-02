"""smb_save's proxy tunnel and path handling (stdlib-only; smbprotocol is
imported lazily, so it isn't needed here).

Run:  python3 tests/test_smb_save.py   (from sandbox/)
"""
from __future__ import annotations

import os
import socket
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import smb_save  # noqa: E402


def _fake_proxy(reply: bytes):
    """Proxy that records the CONNECT head, answers `reply`, then echoes."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = {}

    def run():
        conn, _ = srv.accept()
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(1)
        seen["head"] = head
        conn.sendall(reply)
        if reply.startswith(b"HTTP/1.1 200"):
            conn.sendall(conn.recv(100))
        conn.close()

    threading.Thread(target=run, daemon=True).start()
    return f"http://127.0.0.1:{srv.getsockname()[1]}", seen


def test_tunnel_connects_through_proxy():
    proxy, seen = _fake_proxy(b"HTTP/1.1 200 Connection established\r\n\r\n")
    sock = smb_save.tunnel(("192.168.2.114", 445), proxy=proxy, timeout=5)
    assert seen["head"].startswith(b"CONNECT 192.168.2.114:445 HTTP/1.1\r\n")
    sock.sendall(b"\x00smb")
    assert sock.recv(100) == b"\x00smb"
    sock.close()


def test_tunnel_surfaces_egress_denial():
    proxy, _ = _fake_proxy(b"HTTP/1.1 403 Forbidden\r\n\r\nEGRESS_DENIED sandbox 192.168.2.114:445: nope")
    try:
        smb_save.tunnel(("192.168.2.114", 445), proxy=proxy, timeout=5)
    except OSError as exc:
        assert "EGRESS_DENIED" in str(exc)
    else:
        raise AssertionError("expected OSError")


def test_unc_path():
    assert smb_save.unc("192.168.2.114", "docs", "inbox/2026", "a.pdf") == r"\\192.168.2.114\docs\inbox\2026\a.pdf"
    assert smb_save.unc("h", "s", "", "a.pdf") == r"\\h\s\a.pdf"
    assert smb_save.unc("h", "s", "/x//y/", "a.pdf") == r"\\h\s\x\y\a.pdf"


def test_unc_folder_without_name():
    assert smb_save.unc("h", "s", "scanned documents/cars") == r"\\h\s\scanned documents\cars"
    assert smb_save.unc("h", "s", "") == r"\\h\s"


def test_listing_puts_folders_first_and_hides_dotfiles():
    entries = [("b.pdf", False, 2048), ("taxes", True, 0), (".DS_Store", False, 6), ("A", True, 0),
               ("a.txt", False, 10)]
    assert smb_save.listing(entries) == "A/\ntaxes/\na.txt  (10 B)\nb.pdf  (2 KB)"
    assert smb_save.listing([]) == "(empty folder)"


def test_listing_is_capped():
    out = smb_save.listing([(f"f{i:03}", False, 1) for i in range(300)], limit=200)
    assert out.count("\n") == 200 and out.endswith("...and 100 more")


def test_folder_cannot_climb_out_of_base():
    for bad in ("..", "a/../../b", "../x"):
        try:
            smb_save.unc("h", "s", bad, "a.pdf")
        except ValueError:
            continue
        raise AssertionError(bad)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
