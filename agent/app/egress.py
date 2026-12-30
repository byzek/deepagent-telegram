"""Agent side of egress control.

The `enforcer` container (egress/enforcer.py) is the only way out of the stack.
It refuses anything no rule allows and logs the attempt in `egress_request`.
This module turns those refusals into something the agent must act on and a
human can decide:

- after a sandbox command, search, or outbound tool call, `notes_since` appends
  a `[egress] BLOCKED ...` note naming each new refusal, tagged with the turn's
  provenance (the user's message, what triggered it, and whether untrusted
  content had entered the turn);
- the agent must explain itself with `request_access` (the
  `request_network_access` tool), which writes only the justification and waits
  for a decision;
- `Notifier` sends requests and health alerts to Telegram approvers, and
  `decide` turns a button press (or a dashboard click) into a rule the enforcer
  picks up within seconds.

Tables: `egress_request`, `egress_rule`, `egress_alert`, `egress_heartbeat`. The
enforcer connects as `egress_enforcer`, which can log attempts but not decide.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import time
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

from app.config import settings

log = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS egress_request (
    id            BIGSERIAL PRIMARY KEY,
    source        TEXT NOT NULL,
    host          TEXT NOT NULL,
    port          INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    attempts      INTEGER NOT NULL DEFAULT 1,
    first_attempt TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_attempt  TIMESTAMPTZ NOT NULL DEFAULT now(),
    justification TEXT,
    provenance    JSONB,
    context       TEXT,
    decided_by    TEXT,
    decided_at    TIMESTAMPTZ,
    notified_at   TIMESTAMPTZ
);
ALTER TABLE egress_request ADD COLUMN IF NOT EXISTS model_justification TEXT;
ALTER TABLE egress_request ADD COLUMN IF NOT EXISTS resume JSONB;
ALTER TABLE egress_request ADD COLUMN IF NOT EXISTS resumed_at TIMESTAMPTZ;
CREATE UNIQUE INDEX IF NOT EXISTS egress_request_open_idx
    ON egress_request (source, host, port) WHERE status IN ('pending', 'blocked');
CREATE INDEX IF NOT EXISTS egress_request_last_idx ON egress_request (last_attempt);
CREATE TABLE IF NOT EXISTS egress_rule (
    id          BIGSERIAL PRIMARY KEY,
    source      TEXT NOT NULL,
    host        TEXT NOT NULL,
    port        INTEGER NOT NULL,
    action      TEXT NOT NULL,
    expires_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by  TEXT NOT NULL,
    request_id  BIGINT REFERENCES egress_request(id)
);
CREATE TABLE IF NOT EXISTS egress_alert (
    id          BIGSERIAL PRIMARY KEY,
    component   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    notified_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS egress_heartbeat (
    component TEXT PRIMARY KEY,
    boot_id   TEXT NOT NULL,
    ts        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS egress_mode (
    id         BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    open       BOOLEAN NOT NULL DEFAULT FALSE,
    open_until TIMESTAMPTZ,
    set_by     TEXT NOT NULL,
    set_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS egress_request_seen_idx
    ON egress_request (source, host, port) WHERE status = 'seen';
"""

ROLE = "egress_enforcer"
_PASSWORD = re.compile(r"[A-Za-z0-9_\-]{16,}")


async def ensure_table(pool) -> None:
    async with pool.connection() as conn:
        await conn.execute(DDL, prepare=False)


def role_sql(password: str) -> str:
    """Create/refresh the enforcer's login role with only what it needs: read
    rules and the mode, log attempts (status 'pending'/'blocked'/'seen', attempt
    counters), raise alerts, write its heartbeat. It can't approve or read
    anything else."""
    if not _PASSWORD.fullmatch(password):
        raise ValueError("EGRESS_ENFORCER_DB_PASSWORD must be 16+ chars of [A-Za-z0-9_-] (openssl rand -hex 32)")
    return f"""
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') THEN
        CREATE ROLE {ROLE} LOGIN PASSWORD '{password}';
    ELSE
        ALTER ROLE {ROLE} LOGIN PASSWORD '{password}';
    END IF;
END $$;
REVOKE ALL ON egress_request, egress_rule, egress_alert, egress_heartbeat, egress_mode FROM {ROLE};
GRANT SELECT (id, source, host, port, action, expires_at, created_at) ON egress_rule TO {ROLE};
GRANT SELECT (open, open_until) ON egress_mode TO {ROLE};
GRANT SELECT (id, source, host, port, status, attempts) ON egress_request TO {ROLE};
GRANT INSERT (source, host, port, status) ON egress_request TO {ROLE};
GRANT UPDATE (attempts, last_attempt) ON egress_request TO {ROLE};
GRANT INSERT (component, kind, detail) ON egress_alert TO {ROLE};
GRANT SELECT, INSERT, UPDATE ON egress_heartbeat TO {ROLE};
GRANT USAGE ON SEQUENCE egress_request_id_seq, egress_alert_id_seq TO {ROLE};
"""


async def ensure_role(pool, password: str) -> None:
    async with pool.connection() as conn:
        await conn.execute(role_sql(password), prepare=False)


# --- Provenance -------------------------------------------------------------
# One dict per turn, mutated in place so tool calls (which run in copied
# contexts) still update the turn they belong to.
_turn: ContextVar[dict | None] = ContextVar("egress_turn", default=None)

_UNTRUSTED = re.compile(r"\b(curl|wget|pip3?|git|npm|uv|apt)\b|https?://", re.I)
# Conversations with a turn in progress; their resumes wait until it ends.
_active: Counter[str] = Counter()


def _key(origin: dict) -> str:
    return json.dumps(origin, sort_keys=True)


def begin_turn(user_message: str, origin: dict | None = None):
    """`origin` (platform, user_id, chat_id, thread) is where a late approval resumes."""
    if origin:
        _active[_key(origin)] += 1
    return _turn.set({"user_message": (user_message or "")[:500], "trigger": None, "untrusted": False,
                      "origin": origin})


def end_turn(token) -> None:
    if (where := origin()) and _active[_key(where)] > 0:
        _active[_key(where)] -= 1
        if not _active[_key(where)]:
            del _active[_key(where)]
    _turn.reset(token)


def mark(trigger: str | None = None, untrusted: bool = False) -> None:
    t = _turn.get()
    if t is None:
        return
    if trigger:
        t["trigger"] = trigger[:300]
    t["untrusted"] = t["untrusted"] or untrusted


def snapshot() -> dict:
    t = _turn.get()
    return {k: v for k, v in t.items() if k != "origin"} if t else {}


def origin() -> dict | None:
    t = _turn.get()
    return t["origin"] if t else None


def command_is_untrusted(command: str) -> bool:
    """Commands that likely pull outside content (downloads, installs, fetches)."""
    return bool(_UNTRUSTED.search(command or ""))


# --- Blocked notes ----------------------------------------------------------
def now() -> datetime:
    # Slack for the enforcer writing `last_attempt` with the DB's clock.
    return datetime.now(timezone.utc) - timedelta(seconds=2)


def _row(r) -> dict:
    return dict(id=r[0], source=r[1], host=r[2], port=r[3], status=r[4])


async def blocked_since(pool, since: datetime, sources) -> list[dict]:
    async with pool.connection() as conn:
        rows = await (await conn.execute(
            "SELECT id, source, host, port, status FROM egress_request WHERE last_attempt >= %s"
            " AND source = ANY(%s) AND (status = 'blocked' OR (status = 'pending'"
            " AND justification IS NULL)) ORDER BY id",
            (since, list(sources)),
        )).fetchall()
    return [_row(r) for r in rows]


LAN_HINT = ("Approvals and open mode never reach private/LAN addresses; only an allow_private "
            "rule in egress/rules/policy.yaml on the server can. Tell the user that.")


LOCKDOWN = ("Egress is in lockdown: only the LAN hosts in egress/rules/policy.yaml and Telegram are "
            "reachable, and nothing can be approved. Only EGRESS_LOCKDOWN in .env on the server changes that.")


def is_lan(host: str) -> bool:
    """A private/loopback/link-local IP literal (the enforcer never opens these from approvals)."""
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return not ip.is_global


def blocked_note(rows: list[dict], context: str | None = None) -> str:
    lines = []
    where = f" while {context}" if context else ""
    for r in rows:
        dest = f"{r['source']} {r['host']}:{r['port']} (request #{r['id']})"
        if is_lan(r["host"]):
            lines.append(f"[egress] BLOCKED {dest}{where}: LAN address. {LAN_HINT} Don't retry it.")
        elif r["status"] == "blocked" or settings.egress_lockdown:
            lines.append(f"[egress] BLOCKED {dest}{where}: blocked by policy, cannot be approved. "
                         "Don't retry it or try another route; tell the user if the task needs it.")
        else:
            lines.append(f"[egress] BLOCKED {dest}{where}: not approved. You must call "
                         f"request_network_access(request_id={r['id']}, justification=...) explaining "
                         "why this task needs it; a human decides.")
    return "\n".join(lines)


async def notes_since(pool, since: datetime, sources, context: str | None = None) -> str:
    """Note for refusals of `sources` since `since`, tagging them with the
    current turn's provenance. Never raises: a note is advisory."""
    if pool is None:
        return ""
    try:
        rows = await blocked_since(pool, since, sources)
        if rows:
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE egress_request SET provenance = COALESCE(provenance, %s::jsonb),"
                    " context = COALESCE(context, %s) WHERE id = ANY(%s)",
                    (json.dumps(snapshot()), context, [r["id"] for r in rows]),
                )
                if (where := origin()) is not None:
                    await conn.execute(
                        "UPDATE egress_request SET resume = %s::jsonb WHERE id = ANY(%s)"
                        " AND status = 'pending' AND resumed_at IS NULL",
                        (json.dumps(where), [r["id"] for r in rows]),
                    )
    except Exception:  # noqa: BLE001 - egress bookkeeping must never break a tool call
        log.exception("egress note lookup failed")
        return ""
    return blocked_note(rows, context)


def voice_blocked_prompt(rows: list[dict]) -> str:
    dests = ", ".join(f"{r['host']}:{r['port']} (request_id={r['id']})" for r in rows)
    return ("[egress] The user sent a voice note, but the voice service was blocked from reaching "
            f"{dests} while loading its speech model, so it couldn't be transcribed. Call "
            "request_network_access for each with a justification, then tell the user whether "
            "voice notes will work.")


# --- Justification + decisions ------------------------------------------------
MIN_JUSTIFICATION = 20


def justification_error(text: str) -> str | None:
    if len((text or "").strip()) < MIN_JUSTIFICATION:
        return (f"justification must be at least {MIN_JUSTIFICATION} characters: say what the user "
                "asked for and why this destination is needed for it")
    return None


async def _fetch(conn, sql, params):
    return await (await conn.execute(sql, params)).fetchall()


async def request_access(pool, justification: str, request_id: int | None = None, *,
                         source: str = "sandbox", host: str | None = None, port: int = 443,
                         wait_seconds: float = 120, poll: float = 2.0) -> str:
    if err := justification_error(justification):
        return f"REJECTED: {err}"
    if settings.egress_lockdown:
        return f"DENIED: {LOCKDOWN} Don't retry it; tell the user."
    async with pool.connection() as conn:
        if request_id is not None:
            rows = await _fetch(conn, "SELECT id, source, host, port, status FROM egress_request"
                                      " WHERE id = %s", (request_id,))
            if not rows:
                return f"REJECTED: no request #{request_id}"
            req = _row(rows[0])
        elif host:
            host = host.strip().lower()
            if is_lan(host):
                return f"DENIED: {host}:{port} is a LAN address. {LAN_HINT}"
            rules = await _fetch(conn, "SELECT action FROM egress_rule WHERE source = %s AND host = %s"
                                       " AND port = %s AND (expires_at IS NULL OR expires_at > now())",
                                 (source, host, port))
            if any(a == "deny" for (a,) in rules):
                return f"DENIED: {host}:{port} was denied by a human. Don't retry it; tell the user."
            if rules:
                return f"APPROVED: {host}:{port} is already allowed for {source}."
            rows = await _fetch(conn, "SELECT id, source, host, port, status FROM egress_request"
                                      " WHERE source = %s AND host = %s AND port = %s"
                                      " AND status IN ('pending', 'blocked')", (source, host, port))
            if rows:
                req = _row(rows[0])
            else:
                (rid,) = (await (await conn.execute(
                    "INSERT INTO egress_request (source, host, port, attempts) VALUES (%s, %s, %s, 0)"
                    " RETURNING id", (source, host, port))).fetchone())
                req = dict(id=rid, source=source, host=host, port=port, status="pending")
        else:
            return "REJECTED: pass the request_id from the [egress] note, or a host to ask ahead of time"

        dest = f"{req['host']}:{req['port']}"
        if is_lan(req["host"]):
            return f"DENIED: {dest} is a LAN address. {LAN_HINT}"
        if req["status"] == "blocked":
            return f"DENIED: {dest} is blocked by policy and cannot be approved. Tell the user."
        if req["status"] != "pending":
            return f"{req['status'].upper()}: request #{req['id']} for {dest} was already decided."
        await conn.execute(
            "UPDATE egress_request SET justification = %s, provenance = COALESCE(provenance, %s::jsonb),"
            " notified_at = NULL WHERE id = %s AND status = 'pending'",
            (justification.strip()[:2000], json.dumps(snapshot()), req["id"]),
        )

    deadline = time.monotonic() + wait_seconds
    while True:
        async with pool.connection() as conn:
            (status,) = (await (await conn.execute(
                "SELECT status FROM egress_request WHERE id = %s", (req["id"],))).fetchone())
        if status == "approved":
            async with pool.connection() as conn:
                await conn.execute("UPDATE egress_request SET resumed_at = COALESCE(resumed_at, now())"
                                   " WHERE id = %s", (req["id"],))
            return f"APPROVED: {dest} is open for {req['source']}. Retry now."
        if status == "denied":
            return f"DENIED: a human refused {dest}. Don't retry it or work around it; tell the user."
        if time.monotonic() >= deadline:
            if (where := origin()) is None:
                return (f"PENDING: request #{req['id']} for {dest} is waiting for a human. Tell the user "
                        "it needs approval (Telegram or the dashboard) and continue without it.")
            # No status check: an approval landing right now must still resume.
            async with pool.connection() as conn:
                await conn.execute("UPDATE egress_request SET resume = %s::jsonb WHERE id = %s",
                                   (json.dumps(where), req["id"]))
            return (f"PENDING: request #{req['id']} for {dest} is waiting for a human. Tell the user "
                    "it needs approval (Telegram or the dashboard) and continue without it. If it's "
                    "approved later you'll be woken automatically in this conversation to retry.")
        await asyncio.sleep(poll)


ONCE_MINUTES = 15
_ACTIONS = {"once": ("allow", "approved"), "always": ("allow", "approved"), "deny": ("deny", "denied")}


async def decide(pool, request_id: int, action: str, who: str) -> dict | None:
    """Approve (`once` = 15 minutes, `always`) or `deny` a pending request, or
    one open mode let through ('seen'). Returns the decided request, or None if
    it was already decided."""
    if action not in _ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    rule_action, status = _ACTIONS[action]
    expires = datetime.now(timezone.utc) + timedelta(minutes=ONCE_MINUTES) if action == "once" else None
    async with pool.connection() as conn:
        async with conn.transaction():
            row = await (await conn.execute(
                "SELECT source, host, port FROM egress_request WHERE id = %s AND status IN ('pending', 'seen')"
                " FOR UPDATE", (request_id,))).fetchone()
            if row is None:
                return None
            source, host, port = row
            await conn.execute(
                "INSERT INTO egress_rule (source, host, port, action, expires_at, created_by, request_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (source, host, port, rule_action, expires, who, request_id),
            )
            await conn.execute(
                "UPDATE egress_request SET status = %s, decided_by = %s, decided_at = now() WHERE id = %s",
                (status, who, request_id),
            )
    log.info("egress #%s %s:%s for %s -> %s by %s", request_id, host, port, source, action, who)
    return dict(id=request_id, source=source, host=host, port=port, status=status, action=action)


# --- Open mode ------------------------------------------------------------------
# While open, the enforcer allows anything no deny rule (feed, policy.yaml, an
# approver) refuses, and logs each new destination as a 'seen' request so it
# can be promoted to a standing rule later. Private addresses stay closed.
DEFAULT_OPEN_MINUTES = 60
_DURATION = re.compile(r"(\d+)\s*([mhd]?)")
_UNIT_MINUTES = {"": 1, "m": 1, "h": 60, "d": 1440}


def parse_duration(text: str) -> int | None:
    """Minutes for `30m`/`2h`/`1d`/`45` (empty = the default); None = no expiry."""
    text = (text or "").strip().lower()
    if not text:
        return DEFAULT_OPEN_MINUTES
    if text in ("forever", "indefinitely", "always"):
        return None
    m = _DURATION.fullmatch(text)
    if not m or int(m[1]) <= 0:
        raise ValueError(f"can't read {text!r} as a duration; try 30m, 2h, 1d or forever")
    return int(m[1]) * _UNIT_MINUTES[m[2]]


async def set_mode(pool, open_: bool, minutes: int | None, who: str, *, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    until = now + timedelta(minutes=minutes) if open_ and minutes else None
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO egress_mode (id, open, open_until, set_by, set_at) VALUES (TRUE, %s, %s, %s, now())"
            " ON CONFLICT (id) DO UPDATE SET open = EXCLUDED.open, open_until = EXCLUDED.open_until,"
            " set_by = EXCLUDED.set_by, set_at = now()", (open_, until, who))
    log.warning("egress open mode %s by %s", f"ON until {until or 'closed'}" if open_ else "OFF", who)


async def get_mode(pool, now: datetime | None = None) -> dict:
    """`open` is the effective state: an expired window reads as closed."""
    now = now or datetime.now(timezone.utc)
    async with pool.connection() as conn:
        rows = await _fetch(conn, "SELECT open, open_until, set_by, set_at FROM egress_mode", ())
        (seen_count,) = (await _fetch(conn, "SELECT count(*) FROM egress_request WHERE status = 'seen'",
                                      ()))[0]
    if not rows:
        return dict(open=False, flag=False, until=None, set_by=None, set_at=None, seen=seen_count)
    flag, until, who, at = rows[0]
    return dict(open=bool(flag) and (until is None or until > now), flag=bool(flag), until=until,
                set_by=who, set_at=at, seen=seen_count)


async def seen(pool, limit: int = 20) -> list[dict]:
    async with pool.connection() as conn:
        rows = await _fetch(conn, "SELECT id, source, host, port, attempts FROM egress_request"
                                  " WHERE status = 'seen' ORDER BY last_attempt DESC LIMIT %s", (limit,))
    return [dict(zip(("id", "source", "host", "port", "attempts"), r)) for r in rows]


def _seen_line(n: int) -> str:
    if not n:
        return "Nothing new has been let through."
    return (f"{n} new destination{'s' if n != 1 else ''} let through and not yet whitelisted: "
            "/egress review to allow or deny them (or use the dashboard).")


def _when(until: datetime) -> str:
    tz = settings.scheduler_tz()
    return f"{until.astimezone(tz):%a %H:%M} ({tz.key})"


async def mode_command(pool, arg: str, who: str, *, now: datetime | None = None) -> str:
    """Handle `/egress [status | open [duration] | close]`."""
    now = now or datetime.now(timezone.utc)
    verb, _, rest = (arg or "status").strip().lower().partition(" ")
    if settings.egress_lockdown and verb not in ("close", "lock"):
        return f"🔒 {LOCKDOWN}"
    if verb == "open":
        try:
            minutes = parse_duration(rest)
        except ValueError as exc:
            return f"{exc}."
        await set_mode(pool, True, minutes, who, now=now)
    elif verb in ("close", "lock"):
        await set_mode(pool, False, None, who, now=now)
        m = await get_mode(pool, now)
        return f"🔒 Egress is enforcing again (allow-list only). {_seen_line(m['seen'])}"
    elif verb not in ("", "status"):
        return "Usage: /egress [status | open [30m|2h|1d|forever] | close | review]"
    m = await get_mode(pool, now)
    if not m["open"]:
        return ("🔒 Egress is enforcing: only allow-listed destinations, everything else asks you first. "
                f"/egress open [30m|2h|1d|forever] to open it up. {_seen_line(m['seen'])}")
    until = f"until {_when(m['until'])}" if m["until"] else "until you close it"
    return (f"🔓 Egress is OPEN {until} (set by {m['set_by']}): anything not explicitly denied gets "
            f"through, except private addresses. /egress close to lock it. {_seen_line(m['seen'])}")


# --- Resume after a late approval -------------------------------------------
def resume_prompt(reqs: list[dict]) -> str:
    dests = "; ".join(f"{r['source']} → {r['host']}:{r['port']} (request #{r['id']}, approved by "
                      f"{r['decided_by']})" for r in reqs)
    asked = next((r["provenance"]["user_message"] for r in reqs
                  if (r["provenance"] or {}).get("user_message")), "")
    return ("[egress] Network access you were waiting on has been approved: "
            f"{dests}. This was triggered automatically, not typed by the user. Retry the step that "
            "needed it and finish that task now; your reply is sent to the user."
            + (f"\nThe user's message that started it: {asked}" if asked else ""))


async def resume_once(pool, run) -> None:
    """Claim approved requests an earlier turn gave up waiting on and call
    `run(origin, prompt)` once per conversation. Claiming first means a failed
    or crashed turn never resumes twice. A conversation whose turn is still
    running waits: that turn may yet retry on its own."""
    async with pool.connection() as conn:
        due = await _fetch(conn,
            "SELECT id, resume FROM egress_request WHERE status = 'approved'"
            " AND resume IS NOT NULL AND resumed_at IS NULL", ())
        ids = [i for i, where in due
               if _key(json.loads(where) if isinstance(where, str) else where) not in _active]
        if not ids:
            return
        rows = await _fetch(conn,
            "UPDATE egress_request SET resumed_at = now() WHERE id = ANY(%s) AND resumed_at IS NULL"
            " RETURNING id, source, host, port, decided_by, resume, provenance", (ids,))
    groups: dict[str, list[dict]] = {}
    for r in rows:
        req = dict(zip(("id", "source", "host", "port", "decided_by", "resume", "provenance"), r))
        for k in ("resume", "provenance"):
            if isinstance(req[k], str):
                req[k] = json.loads(req[k])
        groups.setdefault(_key(req["resume"]), []).append(req)

    async def one(reqs):
        try:
            await run(reqs[0]["resume"], resume_prompt(sorted(reqs, key=lambda r: r["id"])))
        except Exception:  # noqa: BLE001 - one failed resume mustn't stop the others
            log.exception("egress resume for #%s failed", ", #".join(str(r["id"]) for r in reqs))

    await asyncio.gather(*(one(reqs) for reqs in groups.values()))


async def resume_loop(pool, run, interval: float = 5) -> None:
    while True:
        try:
            await resume_once(pool, run)
        except Exception:  # noqa: BLE001 - a DB blip must not kill the loop
            log.exception("egress resume poll failed")
        await asyncio.sleep(interval)


# --- Notifier -----------------------------------------------------------------
def format_request(req: dict) -> str:
    prov = req.get("provenance") or {}
    lines = []
    if prov.get("untrusted"):
        lines.append("⚠️ Untrusted content entered this turn (search results, downloads or fetched "
                     "pages) before this request.")
    lines.append(f"Egress request #{req['id']}: {req['source']} → {req['host']}:{req['port']} "
                 f"({req['attempts']} attempt{'s' if req['attempts'] != 1 else ''})")
    if req.get("justification"):
        lines.append(f"Justification: {req['justification']}")
    elif req.get("model_justification"):
        lines.append(f"Model's explanation (no conversation asked for this): {req['model_justification']}")
    else:
        lines.append("No justification (service-originated, or the agent didn't explain).")
    if req.get("context"):
        lines.append(f"Context: {req['context']}")
    if prov.get("user_message"):
        lines.append(f"Your last message: {prov['user_message']}")
    if prov.get("trigger"):
        lines.append(f"Triggered by: {prov['trigger']}")
    return "\n".join(lines)


SERVICES = {
    "searxng": "SearXNG, the private metasearch engine; it queries search engines' sites to answer "
               "the agent's web_search calls",
    "voice": "the speech service (Whisper speech-to-text, Piper text-to-speech); it may download "
             "speech models",
    "sandbox": "the sandbox where the agent runs shell commands and code",
    "agent": "the chat bot itself (Telegram, LLM and cloud API calls)",
}


async def explain_request(llm, req: dict) -> str:
    """The model's best explanation for a request no conversation justified
    (e.g. a service contacting a host on its own)."""
    system = ("You review outbound network requests for a self-hosted AI assistant whose network is "
              "deny-by-default. In 1-3 plain sentences: what this host most likely is, why this "
              "service contacted it, and whether the service needs it to work. Say so plainly if it "
              "looks like telemetry, tracking or ads, or if you can't tell. No preamble.")
    lines = [f"Service: {req['source']} ({SERVICES.get(req['source'], 'unknown service')})",
             f"Destination: {req['host']}:{req['port']}",
             f"Attempts: {req['attempts']}",
             "No agent turn asked for this connection."]
    if req.get("context"):
        lines.append(f"Context: {req['context']}")
    msg = await llm.ainvoke([("system", system), ("user", "\n".join(lines))])
    return str(msg.content).strip()[:1000]


class RateLimit:
    def __init__(self, n: int, per_seconds: float):
        self.n, self.per = n, per_seconds
        self.stamps: list[float] = []

    def take(self, now: float) -> bool:
        self.stamps = [t for t in self.stamps if now - t < self.per]
        if len(self.stamps) >= self.n:
            return False
        self.stamps.append(now)
        return True


class HealthWatch:
    """Turns heartbeat rows (component, boot_id, age_seconds) into alerts: a new
    boot id means the component restarted; a stale beat means it's down."""

    def __init__(self, stale_after: float = 120):
        self.stale_after = stale_after
        self.boot: dict[str, str] = {}
        self.down: set[str] = set()

    def check(self, rows) -> list[str]:
        out = []
        for component, boot_id, age in rows:
            if component in self.boot and self.boot[component] != boot_id:
                out.append(f"⚠️ egress {component} restarted (unexpected restarts are worth a look).")
            self.boot[component] = boot_id
            if float(age) > self.stale_after:
                if component not in self.down:
                    self.down.add(component)
                    out.append(f"⚠️ egress {component} has not responded for {int(float(age))}s; "
                               "outbound traffic is likely failing.")
            elif component in self.down:
                self.down.discard(component)
                out.append(f"✅ egress {component} is back.")
        return out


class Notifier:
    def __init__(self, pool, send_request, send_text, *, grace: float = 90, per_minute: int = 10,
                 explain=None):
        self.pool, self.send_request, self.send_text = pool, send_request, send_text
        self.explain = explain
        self.grace = grace
        self.limit = RateLimit(per_minute, 60)
        self.health = HealthWatch()
        self.was_open: bool | None = None

    async def once(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        async with self.pool.connection() as conn:
            rows = await _fetch(conn,
                "SELECT id, source, host, port, attempts, justification, provenance, context,"
                " model_justification FROM egress_request WHERE status = 'pending' AND notified_at IS NULL"
                " AND (justification IS NOT NULL OR first_attempt < %s) ORDER BY id LIMIT 50",
                (now - timedelta(seconds=self.grace),))
            alerts = await _fetch(conn, "SELECT id, component, kind, detail FROM egress_alert"
                                        " WHERE notified_at IS NULL ORDER BY id LIMIT 50", ())
            beats = await _fetch(conn, "SELECT component, boot_id, extract(epoch FROM now() - ts)"
                                       " FROM egress_heartbeat", ())

        keys = ("id", "source", "host", "port", "attempts", "justification", "provenance", "context",
                "model_justification")
        sent, digest = [], []
        for r in rows:
            req = dict(zip(keys, r))
            if isinstance(req["provenance"], str):
                req["provenance"] = json.loads(req["provenance"])
            if self.explain and not req["justification"] and not req["model_justification"]:
                await self._explain(req)
            if self.limit.take(time.monotonic()):
                await self.send_request(req)
                sent.append(req["id"])
            else:
                digest.append(req)
        if digest:
            await self.send_text(f"{len(digest)} more egress request(s) pending "
                                 f"(#{', #'.join(str(d['id']) for d in digest)}): see the dashboard.")
        for a in alerts:
            await self.send_text(f"⚠️ egress {a[1]} alert ({a[2]}): {a[3]}")
        for text in self.health.check(beats):
            await self.send_text(text)
        # Manual closes are answered where they happen; only an expired window is news.
        mode = await get_mode(self.pool, now)
        if self.was_open and not mode["open"] and mode["flag"]:
            await self.send_text(f"🔒 Open mode expired; egress is enforcing again. {_seen_line(mode['seen'])}")
        self.was_open = mode["open"]

        async with self.pool.connection() as conn:
            if sent or digest:
                await conn.execute("UPDATE egress_request SET notified_at = now() WHERE id = ANY(%s)",
                                   ([*sent, *(d["id"] for d in digest)],))
            if alerts:
                await conn.execute("UPDATE egress_alert SET notified_at = now() WHERE id = ANY(%s)",
                                   ([a[0] for a in alerts],))

    async def _explain(self, req: dict) -> None:
        try:
            req["model_justification"] = await self.explain(req) or None
        except Exception:  # noqa: BLE001 - send the request unexplained rather than not at all
            log.exception("egress #%s: model explanation failed", req["id"])
            return
        async with self.pool.connection() as conn:
            await conn.execute("UPDATE egress_request SET model_justification = %s WHERE id = %s",
                               (req["model_justification"], req["id"]))

    async def loop(self, interval: float = 5) -> None:
        while True:
            try:
                await self.once()
            except Exception:  # noqa: BLE001 - keep notifying after transient failures
                log.exception("egress notifier error")
            await asyncio.sleep(interval)
