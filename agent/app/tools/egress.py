"""`request_network_access`: the agent's only way to get a blocked connection
opened. A human decides; see `app.egress`."""
from __future__ import annotations

from langchain_core.tools import tool

from app import egress

# The agent's own outbound hosts are configured in policy.yaml, not requested.
_PROACTIVE_SOURCES = ("sandbox", "voice")


def build_egress_tools(pool) -> list:
    @tool
    async def request_network_access(justification: str, request_id: int | None = None,
                                     host: str | None = None, port: int = 443,
                                     source: str = "sandbox") -> str:
        """Ask a human to open a blocked network connection. Outbound traffic is
        denied by default; every refusal shows up as an `[egress] BLOCKED ...
        (request #N)` note, and you MUST call this with that `request_id` and a
        specific justification: what the user asked for and why this host is
        needed for it (20+ characters). You may also ask ahead of time with
        `host` (+ `port`, `source` = sandbox or voice).

        Waits up to 2 minutes. APPROVED: retry now. DENIED: don't retry or work
        around it; tell the user. PENDING: tell the user it needs approval in
        Telegram or the dashboard and carry on without it; if it's approved
        later you get a new turn in this conversation to retry."""
        if request_id is None and source not in _PROACTIVE_SOURCES:
            return f"REJECTED: source must be one of {', '.join(_PROACTIVE_SOURCES)}"
        return await egress.request_access(pool, justification, request_id,
                                           source=source, host=host, port=port)

    return [request_network_access]
