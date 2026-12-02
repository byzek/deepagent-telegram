"""POST /write stores raw bytes inside the workspace (stdlib-only).

Run:  python3 tests/test_write.py   (from sandbox/)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SANDBOX_WORKDIR"] = tempfile.mkdtemp()
os.environ["SANDBOX_TOKEN"] = "tok"

import exec_server  # noqa: E402

_srv = ThreadingHTTPServer(("127.0.0.1", 0), exec_server.Handler)
threading.Thread(target=_srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{_srv.server_address[1]}"


def _post(path, body, token="tok"):
    req = urllib.request.Request(BASE + path, data=body, method="POST",
                                 headers={"X-Sandbox-Token": token})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_write_creates_parents_and_stores_bytes():
    data = bytes(range(256)) * 1000
    code, res = _post("/write?path=inbox/2026-12-01/a%20b.pdf", data)
    assert (code, res["bytes"]) == (200, len(data))
    with open(os.path.join(exec_server.WORKDIR, "inbox/2026-12-01/a b.pdf"), "rb") as f:
        assert f.read() == data
    assert res["path"] == os.path.join(os.path.realpath(exec_server.WORKDIR), "inbox/2026-12-01/a b.pdf")


def test_write_absolute_workspace_path():
    full = os.path.join(exec_server.WORKDIR, "abs.txt")
    assert _post(f"/write?path={full}", b"hi")[0] == 200


def test_write_refuses_escape_and_bad_token():
    assert _post("/write?path=../evil", b"x")[0] == 400
    assert _post("/write?path=x", b"x", token="nope")[0] == 401
    assert _post("/write", b"x")[0] == 400


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
