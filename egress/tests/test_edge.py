"""edge: the only container that publishes host ports; it just pipes TCP to
internal services.

Run:  cd egress && uv run -p 3.12 python tests/test_edge.py
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import edge  # noqa: E402


def test_parse_routes():
    assert edge.parse_routes("8899=dashboard:8000, 8888=searxng:8080") == {
        8899: ("dashboard", 8000), 8888: ("searxng", 8080)}
    for bad in ("8899", "x=dashboard:8000", "8899=dashboard", ""):
        try:
            edge.parse_routes(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_forwards_both_ways():
    async def go():
        async def upstream(r, w):
            data = await r.read(100)
            w.write(b"echo:" + data)
            await w.drain()
            w.close()

        up = await asyncio.start_server(upstream, "127.0.0.1", 0)
        port = up.sockets[0].getsockname()[1]
        srv = await asyncio.start_server(edge.forwarder("127.0.0.1", port), "127.0.0.1", 0)
        r, w = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
        w.write(b"hello")
        await w.drain()
        w.write_eof()
        out = await asyncio.wait_for(r.read(), 5)
        w.close()
        srv.close()
        up.close()
        return out

    assert asyncio.run(go()) == b"echo:hello"


def test_unreachable_upstream_closes_client():
    async def go():
        srv = await asyncio.start_server(edge.forwarder("127.0.0.1", 1), "127.0.0.1", 0)
        r, w = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
        out = await asyncio.wait_for(r.read(), 5)
        w.close()
        srv.close()
        return out

    assert asyncio.run(go()) == b""


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
