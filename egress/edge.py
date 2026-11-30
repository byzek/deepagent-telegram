"""edge: publishes the dashboard and the SearXNG UI to the host.

Every other service sits on `internal: true` networks with no route out, so
Docker can't publish their ports. This forwarder is the one container on both
a publishable network and the internal one; it only pipes TCP inward
(EDGE_ROUTES="8899=dashboard:8000,8888=searxng:8080") and its nftables rules
stop it from opening anything else.
"""
from __future__ import annotations

import asyncio
import logging
import os

log = logging.getLogger("egress.edge")


def parse_routes(raw: str) -> dict[int, tuple[str, int]]:
    routes = {}
    for item in (x.strip() for x in raw.split(",")):
        if not item:
            continue
        try:
            listen, target = item.split("=")
            host, port = target.rsplit(":", 1)
            routes[int(listen)] = (host, int(port))
        except ValueError:
            raise ValueError(f"bad EDGE_ROUTES entry {item!r} (want LISTEN=HOST:PORT)") from None
    if not routes:
        raise ValueError("EDGE_ROUTES is empty")
    return routes


async def _pump(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
        if w.can_write_eof():
            w.write_eof()
    except (ConnectionError, OSError):
        pass


def forwarder(host: str, port: int):
    async def handle(cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        try:
            ur, uw = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
        except (OSError, asyncio.TimeoutError) as exc:
            log.warning("edge: %s:%s unreachable: %s", host, port, exc)
            cw.close()
            return
        try:
            await asyncio.gather(_pump(cr, uw), _pump(ur, cw))
        finally:
            uw.close()
            cw.close()

    return handle


async def amain() -> None:
    servers = []
    for listen, (host, port) in parse_routes(os.environ.get("EDGE_ROUTES", "")).items():
        servers.append(await asyncio.start_server(forwarder(host, port), "0.0.0.0", listen))
        log.info("edge :%s -> %s:%s", listen, host, port)
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(amain())
