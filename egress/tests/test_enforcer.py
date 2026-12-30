"""Egress enforcer proxy behaviour over real localhost sockets (stdlib-only).

Run without pytest:   python3 tests/test_enforcer.py   (from egress/)
Run with pytest:      pytest tests/test_enforcer.py
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import enforcer  # noqa: E402
from policy import Rule, parse_feed, parse_rules  # noqa: E402


class MemStore:
    def __init__(self, db_rules=(), pending=0, open_until=None):
        self.db_rules = list(db_rules)
        self.records: list[tuple] = []
        self.alerts: list[tuple] = []
        self.pending = pending
        self.open_until = open_until

    async def rules(self):
        return self.db_rules

    async def open_until_epoch(self):
        return self.open_until

    async def record(self, source, host, port, status):
        self.records.append((source, host, port, status))
        return len(self.records)

    async def pending_count(self, source):
        return self.pending

    async def alert(self, kind, detail):
        self.alerts.append((kind, detail))

    async def heartbeat(self, boot_id):
        pass


class StaticPolicy:
    def __init__(self, allow=(), deny=(), feed=()):
        self.rules = parse_rules({"allow": list(allow), "deny": list(deny)})
        self.feed = parse_feed({"hosts": list(feed)})

    def current(self):
        return self.rules, self.feed


async def _echo_server():
    received = bytearray()

    async def handle(reader, writer):
        while data := await reader.read(65536):
            received.extend(data)
            writer.write(data)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], received


async def _start(store, pol, sources=None, **kw):
    async def resolve(host):
        return ["127.0.0.1"] if host.endswith(".test") else []

    sources = {"127.0.0.1": "sandbox"} if sources is None else sources
    enf = enforcer.Enforcer(
        policy=pol, store=store,
        source_of=sources.get,
        resolve=resolve, guard=lambda ips, allow_private: (bool(ips), "ok"),
        **kw,
    )
    server = await asyncio.start_server(enf.handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def _request(port, head: bytes):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head)
    await writer.drain()
    return reader, writer


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def test_parse_head():
    assert enforcer.parse_head(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443\r\n\r\n")[:3] == (
        "CONNECT", "pypi.org", 443)
    m, h, p, path, _ = enforcer.parse_head(b"GET http://example.com/a?b=1 HTTP/1.1\r\nHost: x\r\n\r\n")
    assert (m, h, p, path) == ("GET", "example.com", 80, "/a?b=1")
    assert enforcer.parse_head(b"GET http://example.com:8080 HTTP/1.1\r\n\r\n")[2:4] == (8080, "/")
    assert enforcer.parse_head(b"CONNECT [2001:db8::1]:443 HTTP/1.1\r\n\r\n")[1:3] == ("2001:db8::1", 443)
    assert enforcer.parse_head(b"GET /relative HTTP/1.1\r\n\r\n") is None
    assert enforcer.parse_head(b"garbage") is None
    assert enforcer.parse_head(b"CONNECT host:notaport HTTP/1.1\r\n\r\n") is None


def test_connect_allowed_tunnels_bytes():
    async def go():
        up, up_port, received = await _echo_server()
        store = MemStore()
        srv, port = await _start(store, StaticPolicy(allow=[{"source": "sandbox", "host": "ok.test",
                                                             "ports": [up_port]}]))
        r, w = await _request(port, f"CONNECT ok.test:{up_port} HTTP/1.1\r\n\r\n".encode())
        assert (await r.readline()).startswith(b"HTTP/1.1 200")
        await r.readline()
        w.write(b"ping")
        await w.drain()
        assert await r.readexactly(4) == b"ping"
        w.close()
        srv.close(); up.close()
        assert store.records == []
    run(go())


def test_unknown_destination_is_denied_and_recorded():
    async def go():
        store = MemStore()
        srv, port = await _start(store, StaticPolicy())
        r, w = await _request(port, b"CONNECT new.test:443 HTTP/1.1\r\n\r\n")
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 403")
        assert b"EGRESS_DENIED sandbox new.test:443 request=#1" in resp
        assert store.records == [("sandbox", "new.test", 443, "pending")]
        srv.close()
    run(go())


def test_feed_hit_is_blocked_not_pending():
    async def go():
        store = MemStore()
        srv, port = await _start(store, StaticPolicy(allow=[{"source": "*", "host": "paste.test"}],
                                                      feed=["paste.test"]))
        r, w = await _request(port, b"CONNECT paste.test:443 HTTP/1.1\r\n\r\n")
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 403") and b"cannot be approved" in resp
        assert store.records == [("sandbox", "paste.test", 443, "blocked")]
        srv.close()
    run(go())


def test_unknown_client_is_refused_with_alert():
    async def go():
        store = MemStore()
        srv, port = await _start(store, StaticPolicy(allow=[{"source": "*", "host": "ok.test"}]),
                                 sources={})
        r, w = await _request(port, b"CONNECT ok.test:443 HTTP/1.1\r\n\r\n")
        assert (await r.read()).startswith(b"HTTP/1.1 403")
        assert store.alerts and store.alerts[0][0] == "unknown_client"
        srv.close()
    run(go())


def test_unknown_client_triggers_a_source_refresh_first():
    async def go():
        store, sources, refreshes = MemStore(), {}, []

        async def refresh():
            refreshes.append(1)
            sources["127.0.0.1"] = "sandbox"

        up, up_port, _ = await _echo_server()
        srv, port = await _start(store, StaticPolicy(allow=[{"source": "sandbox", "host": "ok.test",
                                                             "ports": [up_port]}]),
                                 sources=sources, refresh_sources=refresh)
        r, w = await _request(port, f"CONNECT ok.test:{up_port} HTTP/1.1\r\n\r\n".encode())
        assert (await r.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        w.close()
        sources.clear()
        r, w = await _request(port, b"CONNECT ok.test:443 HTTP/1.1\r\n\r\n")
        assert (await r.read()).startswith(b"HTTP/1.1 403")
        assert len(refreshes) == 1, "refreshes are rate limited"
        srv.close()
        up.close()
    run(go())


def test_plain_http_is_rewritten_to_origin_form():
    async def go():
        up, up_port, received = await _echo_server()
        store = MemStore()
        srv, port = await _start(store, StaticPolicy(allow=[{"source": "sandbox", "host": "ok.test",
                                                             "ports": [up_port]}]))
        head = (f"GET http://ok.test:{up_port}/p?q=1 HTTP/1.1\r\nHost: ok.test\r\n"
                "Proxy-Authorization: Basic secret\r\nProxy-Connection: keep-alive\r\n\r\n").encode()
        r, w = await _request(port, head)
        echoed = await r.readuntil(b"\r\n\r\n")
        assert echoed.startswith(b"GET /p?q=1 HTTP/1.1\r\n")
        assert b"Proxy-" not in echoed and b"Connection: close" in echoed
        w.close()
        srv.close(); up.close()
    run(go())


def test_upload_cap_cuts_first_contact_tunnel():
    async def go():
        up, up_port, received = await _echo_server()
        store = MemStore(db_rules=[Rule(host="new.test", source="sandbox", ports=(up_port,), rule_id=9,
                                        created_at=enforcer.time.time())])
        srv, port = await _start(store, StaticPolicy(), upload_cap=1000)
        r, w = await _request(port, f"CONNECT new.test:{up_port} HTTP/1.1\r\n\r\n".encode())
        assert (await r.readline()).startswith(b"HTTP/1.1 200")
        await r.readline()
        w.write(b"x" * 5000)
        await w.drain()
        await r.read()  # tunnel closes
        assert len(received) <= 1000
        assert any(k == "upload_cap" for k, _ in store.alerts)
        srv.close(); up.close()
    run(go())


def test_open_mode_tunnels_unlisted_hosts_and_logs_them_as_seen():
    async def go():
        up, up_port, received = await _echo_server()
        store = MemStore(open_until=float("inf"))
        srv, port = await _start(store, StaticPolicy(feed=["paste.test"]), upload_cap=1000)
        r, w = await _request(port, f"CONNECT new.test:{up_port} HTTP/1.1\r\n\r\n".encode())
        assert (await r.readline()).startswith(b"HTTP/1.1 200")
        await r.readline()
        w.write(b"x" * 5000)
        await w.drain()
        assert await r.readexactly(5000) == b"x" * 5000, "open mode doesn't cap uploads"
        w.close()
        assert store.records == [("sandbox", "new.test", up_port, "seen")]
        r, w = await _request(port, b"CONNECT paste.test:443 HTTP/1.1\r\n\r\n")
        assert (await r.read()).startswith(b"HTTP/1.1 403")
        srv.close(); up.close()
    run(go())


def test_open_mode_never_reaches_the_lan_and_says_how_to_allow_it():
    async def go():
        store = MemStore(open_until=float("inf"))
        srv, port = await _start(store, StaticPolicy())
        r, w = await _request(port, b"CONNECT 192.168.2.1:443 HTTP/1.1\r\n\r\n")
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 403") and b"allow_private" in resp and b"policy.yaml" in resp
        assert store.records == [("sandbox", "192.168.2.1", 443, "blocked")]
        srv.close()

        # A name that resolves to the LAN is caught by the guard: blocked, not 'seen'.
        store = MemStore(open_until=float("inf"))
        enf = enforcer.Enforcer(policy=StaticPolicy(), store=store, source_of=lambda ip: "sandbox",
                                resolve=lambda host: asyncio.sleep(0, ["192.168.2.1"]))
        srv = await asyncio.start_server(enf.handle, "127.0.0.1", 0)
        r, w = await _request(srv.sockets[0].getsockname()[1], b"CONNECT udm.lan:443 HTTP/1.1\r\n\r\n")
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 403") and b"allow_private" in resp
        assert store.records == [("sandbox", "udm.lan", 443, "blocked")]
        srv.close()
    run(go())


def test_expired_or_unreadable_open_mode_enforces():
    async def go():
        store = MemStore(open_until=enforcer.time.time() - 1)
        srv, port = await _start(store, StaticPolicy())
        r, w = await _request(port, b"CONNECT new.test:443 HTTP/1.1\r\n\r\n")
        assert (await r.read()).startswith(b"HTTP/1.1 403")
        srv.close()

        class Down(MemStore):
            async def open_until_epoch(self):
                raise OSError("db down")

        store = Down()
        srv, port = await _start(store, StaticPolicy())
        r, w = await _request(port, b"CONNECT new.test:443 HTTP/1.1\r\n\r\n")
        assert (await r.read()).startswith(b"HTTP/1.1 403")
        srv.close()
    run(go())


def test_pending_quota_denies_without_new_row():
    async def go():
        store = MemStore(pending=5)
        srv, port = await _start(store, StaticPolicy(), max_pending=5)
        r, w = await _request(port, b"CONNECT new.test:443 HTTP/1.1\r\n\r\n")
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 429") and store.records == []
        srv.close()
    run(go())


def test_concurrent_connection_quota():
    async def go():
        up, up_port, _ = await _echo_server()
        store = MemStore()
        srv, port = await _start(store, StaticPolicy(allow=[{"source": "sandbox", "host": "ok.test",
                                                             "ports": [up_port]}]), max_conns=1)
        r1, w1 = await _request(port, f"CONNECT ok.test:{up_port} HTTP/1.1\r\n\r\n".encode())
        assert (await r1.readline()).startswith(b"HTTP/1.1 200")
        r2, w2 = await _request(port, f"CONNECT ok.test:{up_port} HTTP/1.1\r\n\r\n".encode())
        assert (await r2.read()).startswith(b"HTTP/1.1 429")
        w1.close()
        srv.close(); up.close()
    run(go())


def test_guard_refusal_blocks_connection():
    async def go():
        store = MemStore()

        async def resolve(host):
            return ["127.0.0.1"]

        enf = enforcer.Enforcer(
            policy=StaticPolicy(allow=[{"source": "sandbox", "host": "ok.test"}]), store=store,
            source_of=lambda ip: "sandbox", resolve=resolve,
            guard=lambda ips, allow_private: (False, "loopback"),
        )
        srv = await asyncio.start_server(enf.handle, "127.0.0.1", 0)
        r, w = await _request(srv.sockets[0].getsockname()[1], b"CONNECT ok.test:443 HTTP/1.1\r\n\r\n")
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 403") and b"loopback" in resp
        srv.close()
    run(go())


def test_lockdown_ignores_approvals_and_open_mode():
    async def go():
        up, up_port, received = await _echo_server()
        store = MemStore(open_until=float("inf"),
                         db_rules=[Rule(host="ok.test", source="sandbox", ports=(up_port,), rule_id=1)])
        srv, port = await _start(store, StaticPolicy(), lockdown=True)
        r, w = await _request(port, f"CONNECT ok.test:{up_port} HTTP/1.1\r\n\r\n".encode())
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 403") and b"lockdown, cannot be approved" in resp
        assert store.records == [("sandbox", "ok.test", up_port, "blocked")] and not received
        srv.close(); up.close()
    run(go())


def test_lockdown_refuses_a_lan_rule_that_resolves_to_the_internet():
    async def go():
        store = MemStore()
        enf = enforcer.Enforcer(
            policy=StaticPolicy(allow=[{"source": "sandbox", "host": "nas.lan", "allow_private": True}]),
            store=store, source_of=lambda ip: "sandbox", lockdown=True,
            resolve=lambda host: asyncio.sleep(0, ["93.184.216.34"]))
        srv = await asyncio.start_server(enf.handle, "127.0.0.1", 0)
        r, w = await _request(srv.sockets[0].getsockname()[1], b"CONNECT nas.lan:443 HTTP/1.1\r\n\r\n")
        resp = await r.read()
        assert resp.startswith(b"HTTP/1.1 403") and b"not a LAN address" in resp
        assert store.records == [("sandbox", "nas.lan", 443, "blocked")]
        srv.close()
    run(go())


def test_lockdown_flag_rejects_typos():
    assert enforcer.parse_flag("true") and enforcer.parse_flag("On") and enforcer.parse_flag("1")
    assert not enforcer.parse_flag("") and not enforcer.parse_flag("false")
    try:
        enforcer.parse_flag("ture")
    except ValueError:
        pass
    else:
        raise AssertionError("a typo must not silently disable lockdown")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
