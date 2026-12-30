"""Egress enforcer: the only container with a route out of the stack.

Every other service sits on `internal: true` networks and reaches the internet
only through this HTTP proxy (CONNECT for TLS, absolute-URI forwarding for plain
HTTP). Each connection is attributed to a compose service by its source IP,
decided by `policy.decide`, and either tunneled or refused with a 403 whose body
names the request id a human can approve (over Telegram or the dashboard).

TLS is never decrypted: decisions are per host:port. Uploads to hosts approved
in the last 24h are capped so an approval can't be used for bulk exfiltration.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from collections import defaultdict
from urllib.parse import urlsplit

from policy import FilePolicy, Rule, decide, is_lan, target_allowed

log = logging.getLogger("egress.enforcer")

HEAD_TIMEOUT = 30
CONNECT_TIMEOUT = 15
IDLE_TIMEOUT = 300
RULE_CACHE_SECONDS = 3
SOURCE_REFRESH_SECONDS = 5
LAN_HINT = ("Approvals and open mode never reach private/LAN addresses; only an allow_private "
            "rule in egress/rules/policy.yaml on the server can. Tell the user.")
_STATUS = {400: "Bad Request", 403: "Forbidden", 429: "Too Many Requests", 502: "Bad Gateway"}


def parse_flag(raw: str) -> bool:
    v = raw.strip().lower()
    if v not in ("", "0", "false", "no", "off", "1", "true", "yes", "on"):
        raise ValueError(f"EGRESS_LOCKDOWN must be true or false, got {raw!r}")
    return v in ("1", "true", "yes", "on")


def _split_hostport(s: str) -> tuple[str, int] | None:
    if s.startswith("["):
        host, _, rest = s[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    else:
        host, _, port = s.rpartition(":")
    try:
        p = int(port)
    except ValueError:
        return None
    return (host.lower(), p) if host and 0 < p < 65536 else None


def parse_head(head: bytes):
    """(method, host, port, path, header_lines) for a CONNECT or absolute-URI
    HTTP request head, else None. Origin-form requests aren't proxy requests."""
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/"):
        return None
    method, target, _ = parts
    headers = [h for h in lines[1:] if h]
    if method == "CONNECT":
        hp = _split_hostport(target)
        return (method, hp[0], hp[1], "", headers) if hp else None
    if not target.lower().startswith("http://"):
        return None
    u = urlsplit(target)
    try:
        port = u.port or 80
    except ValueError:
        return None
    if not u.hostname:
        return None
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    return method, u.hostname.lower(), port, path, headers


def rewrite_http(method: str, path: str, headers: list[str]) -> bytes:
    kept = [h for h in headers if not h.lower().startswith(("proxy-", "connection:"))]
    return "\r\n".join([f"{method} {path} HTTP/1.1", *kept, "Connection: close", "", ""]).encode("latin-1")


async def _system_resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in infos))


class Enforcer:
    def __init__(self, *, policy, store, source_of, resolve=_system_resolve, guard=target_allowed,
                 upload_cap: int = 10 * 1024 * 1024, max_pending: int = 50, max_conns: int = 64,
                 now=time.time, refresh_sources=None, lockdown: bool = False):
        self.policy, self.store, self.source_of = policy, store, source_of
        self.lockdown = lockdown
        self.refresh_sources = refresh_sources
        self._refreshed_at = -1e9
        self.resolve, self.guard, self.now = resolve, guard, now
        self.upload_cap, self.max_pending, self.max_conns = upload_cap, max_pending, max_conns
        self.active: dict[str, int] = defaultdict(int)
        self._db_rules: list[Rule] = []
        self._open_until: float | None = None
        self._db_at = 0.0
        self._unknown_alerted: dict[str, float] = {}

    async def _rules(self) -> tuple[list[Rule], bool]:
        if time.monotonic() - self._db_at > RULE_CACHE_SECONDS:
            try:
                self._db_rules = await self.store.rules()
                self._open_until = await self.store.open_until_epoch()
                self._db_at = time.monotonic()
            except Exception as exc:  # noqa: BLE001 - DB down: keep the last rules, fail closed beyond them
                self._open_until = None
                log.warning("rule refresh failed: %s", exc)
        return self._db_rules, self._open_until is not None and self._open_until > self.now()

    async def _safe(self, coro, default=None):
        try:
            return await coro
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never open or crash a connection
            log.warning("store call failed: %s", exc)
            return default

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ip = (writer.get_extra_info("peername") or ("?",))[0]
        source = self.source_of(ip)
        try:
            # Read the head before any refusal: closing with unread input resets
            # the connection and the client never sees the 403 body.
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
            # A container that just (re)started has a new IP; look again before refusing.
            if (source is None and self.refresh_sources is not None
                    and time.monotonic() - self._refreshed_at > SOURCE_REFRESH_SECONDS):
                self._refreshed_at = time.monotonic()
                await self.refresh_sources()
                source = self.source_of(ip)
            if source is None:
                if time.monotonic() - self._unknown_alerted.get(ip, -1e9) > 300:
                    self._unknown_alerted[ip] = time.monotonic()
                    await self._safe(self.store.alert("unknown_client", f"refused proxy client {ip}"))
                log.warning("refused unknown client %s", ip)
                await self._reply(writer, 403, f"EGRESS_DENIED unknown client {ip}")
                return
            if self.active[source] >= self.max_conns:
                await self._reply(writer, 429, f"EGRESS_DENIED {source}: too many open connections")
                return
            self.active[source] += 1
            try:
                await self._serve(source, head, reader, writer)
            finally:
                self.active[source] -= 1
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                asyncio.TimeoutError):
            pass
        except Exception:  # noqa: BLE001 - one bad connection must not take the proxy down
            log.exception("connection from %s failed", ip)
        finally:
            writer.close()

    async def _serve(self, source, head, reader, writer) -> None:
        parsed = parse_head(head)
        if parsed is None:
            await self._reply(writer, 400, "EGRESS_DENIED: send a CONNECT or absolute-URI proxy request")
            return
        method, host, port, path, headers = parsed
        target = f"{host}:{port}"
        yaml_rules, feed = self.policy.current()
        db_rules, open_mode = await self._rules()
        d = decide(source, host, port, feed=feed, yaml_rules=yaml_rules,
                   db_rules=db_rules, now=self.now(), open_mode=open_mode, lockdown=self.lockdown)
        if not d.allowed:
            await self._deny(writer, source, host, port, d)
            return

        ips = await self._safe(self.resolve(host), [])
        ok, why = self.guard(ips, d.rule.allow_private)
        if ok and self.lockdown and d.rule.allow_private and not is_lan(ips):
            ok, why = False, f"lockdown: {', '.join(ips)} is not a LAN address"
        if not ok:
            log.info("deny %s %s: %s", source, target, why)
            rid = await self._safe(self.store.record(source, host, port, "blocked")) if ips else None
            hint = f" {LAN_HINT}" if "private address" in why else ""
            await self._reply(writer, 403, f"EGRESS_DENIED {source} {target}"
                                           f"{f' request=#{rid}' if rid else ''}: {why}.{hint}")
            return
        if d.reason == "open_mode":
            await self._safe(self.store.record(source, host, port, "seen"))
        try:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(ips[0], port), CONNECT_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as exc:
            await self._reply(writer, 502, f"EGRESS_ERROR {target}: {exc}")
            return
        log.info("allow %s %s %s (%s)", source, method, target, d.reason)
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:
            up_w.write(rewrite_http(method, path, headers))
        await self._relay(source, target, reader, writer, up_r, up_w,
                          self.upload_cap if d.first_contact else None)

    async def _deny(self, writer, source, host, port, d) -> None:
        target = f"{host}:{port}"
        log.info("deny %s %s: %s", source, target, d.reason)
        if d.approvable:
            if await self._safe(self.store.pending_count(source), 0) >= self.max_pending:
                await self._reply(writer, 429, f"EGRESS_DENIED {source} {target}: too many pending "
                                               "requests; wait for a human to decide the open ones")
                return
            rid = await self._safe(self.store.record(source, host, port, "pending"))
            body = (f"EGRESS_DENIED {source} {target} request=#{rid or '?'}: not approved. "
                    "Justify it with request_network_access; a human decides.")
        else:
            rid = await self._safe(self.store.record(source, host, port, "blocked"))
            hint = f" {LAN_HINT}" if d.reason == "private_address" else ""
            body = f"EGRESS_DENIED {source} {target} request=#{rid or '?'}: {d.reason}, cannot be approved.{hint}"
        await self._reply(writer, 403, body)

    async def _relay(self, source, target, reader, writer, up_r, up_w, cap: int | None) -> None:
        state = {"sent": 0, "capped": False}

        async def pump(src, dst, upload: bool):
            while True:
                data = await asyncio.wait_for(src.read(65536), IDLE_TIMEOUT)
                if not data:
                    break
                if upload and cap is not None:
                    state["sent"] += len(data)
                    if state["sent"] > cap:
                        state["capped"] = True
                        break
                dst.write(data)
                await dst.drain()

        up = asyncio.create_task(pump(reader, up_w, True))
        down = asyncio.create_task(pump(up_r, writer, False))
        try:
            done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
            if up in done and not state["capped"] and up.exception() is None and up_w.can_write_eof():
                up_w.write_eof()  # client finished sending; keep reading the response
                await asyncio.wait({down})
        finally:
            for t in (up, down):
                t.cancel()
            await asyncio.gather(up, down, return_exceptions=True)
            up_w.close()
        if state["capped"]:
            log.warning("upload cap hit: %s -> %s", source, target)
            await self._safe(self.store.alert(
                "upload_cap", f"{source} -> {target}: cut after {cap} bytes up to a newly approved host"))

    @staticmethod
    async def _reply(writer, code: int, body: str) -> None:
        data = body.encode() + b"\n"
        writer.write(
            f"HTTP/1.1 {code} {_STATUS[code]}\r\nContent-Type: text/plain\r\n"
            f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data
        )
        await writer.drain()


class DockerSources:
    """Source IP -> compose service, from Docker's embedded DNS. Services run
    with all capabilities dropped, so they can't spoof another's address."""

    def __init__(self, names: list[str], interval: float = 30):
        self.names, self.interval = names, interval
        self._map: dict[str, str] = {}

    def source_of(self, ip: str) -> str | None:
        return self._map.get(ip)

    async def refresh(self) -> None:
        found: dict[str, str] = {}
        for name in self.names:
            try:
                for ip in await _system_resolve(name):
                    found[ip] = name
            except OSError:
                pass
        if found != self._map:
            log.info("sources: %s", found)
        self._map = found

    async def loop(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self.interval)


class PgStore:
    """Least-privilege access (role `egress_enforcer`): read rules, log
    attempts and alerts. It cannot approve anything."""

    def __init__(self, url: str):
        from psycopg_pool import AsyncConnectionPool

        self.pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False,
                                        kwargs={"autocommit": True})

    async def open(self) -> None:
        await self.pool.open(wait=False)

    async def _query(self, sql, params=(), fetch=None):
        async with self.pool.connection(timeout=5) as conn:
            cur = await conn.execute(sql, params)
            if fetch == "all":
                return await cur.fetchall()
            if fetch == "one":
                return await cur.fetchone()

    async def rules(self) -> list[Rule]:
        # Approvals never open private addresses; only policy.yaml can (allow_private).
        rows = await self._query(
            "SELECT id, source, host, port, action, extract(epoch FROM expires_at),"
            " extract(epoch FROM created_at) FROM egress_rule"
            " WHERE expires_at IS NULL OR expires_at > now()", fetch="all")
        return [Rule(host=h, source=s, ports=(p,), action=a, rule_id=i,
                     expires_at=float(e) if e is not None else None, created_at=float(c))
                for i, s, h, p, a, e, c in rows]

    async def open_until_epoch(self) -> float | None:
        """When open mode ends (inf = until switched off), or None if enforcing."""
        row = await self._query("SELECT open, extract(epoch FROM open_until) FROM egress_mode",
                                fetch="one")
        if not row or not row[0]:
            return None
        return float(row[1]) if row[1] is not None else float("inf")

    async def record(self, source, host, port, status) -> int | None:
        # 'seen' rows (let through by open mode) have their own unique index.
        open_statuses = "status = 'seen'" if status == "seen" else "status IN ('pending','blocked')"
        row = await self._query(
            "INSERT INTO egress_request (source, host, port, status) VALUES (%s,%s,%s,%s)"
            f" ON CONFLICT (source, host, port) WHERE {open_statuses}"
            " DO UPDATE SET attempts = egress_request.attempts + 1, last_attempt = now()"
            " RETURNING id", (source, host, port, status), fetch="one")
        return row[0] if row else None

    async def pending_count(self, source) -> int:
        row = await self._query("SELECT count(*) FROM egress_request WHERE source = %s"
                                " AND status = 'pending'", (source,), fetch="one")
        return row[0]

    async def alert(self, kind, detail) -> None:
        await self._query("INSERT INTO egress_alert (component, kind, detail) VALUES ('enforcer',%s,%s)",
                          (kind, detail))

    async def heartbeat(self, boot_id) -> None:
        await self._query(
            "INSERT INTO egress_heartbeat (component, boot_id) VALUES ('enforcer', %s)"
            " ON CONFLICT (component) DO UPDATE SET boot_id = EXCLUDED.boot_id, ts = now()",
            (boot_id,))


async def _heartbeat(store, boot_id: str) -> None:
    while True:
        try:
            await store.heartbeat(boot_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("heartbeat failed: %s", exc)
        await asyncio.sleep(30)


async def amain() -> None:
    store = PgStore(os.environ["DATABASE_URL"])
    await store.open()
    sources = DockerSources([s.strip() for s in os.environ.get(
        "EGRESS_SOURCES", "sandbox,agent,searxng,voice,tor").split(",") if s.strip()])
    await sources.refresh()
    enf = Enforcer(
        policy=FilePolicy(os.environ.get("EGRESS_POLICY", "/etc/egress/policy.yaml"),
                          os.environ.get("EGRESS_DENYFEED", "/app/denyfeed.yaml")),
        store=store, source_of=sources.source_of, refresh_sources=sources.refresh,
        upload_cap=int(os.environ.get("EGRESS_UPLOAD_CAP", str(10 * 1024 * 1024))),
        max_pending=int(os.environ.get("EGRESS_MAX_PENDING", "50")),
        max_conns=int(os.environ.get("EGRESS_MAX_CONNS", "64")),
        lockdown=parse_flag(os.environ.get("EGRESS_LOCKDOWN", "")),
    )
    if enf.lockdown:
        log.warning("lockdown: only allow_private rules and the agent's Telegram API are reachable")
    enf.policy.current()
    tasks = [asyncio.create_task(sources.loop()), asyncio.create_task(_heartbeat(store, uuid.uuid4().hex))]
    server = await asyncio.start_server(enf.handle, "0.0.0.0", int(os.environ.get("EGRESS_PORT", "3128")))
    log.info("egress enforcer listening on :%s", server.sockets[0].getsockname()[1])
    try:
        await server.serve_forever()
    finally:
        for t in tasks:
            t.cancel()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(amain())
