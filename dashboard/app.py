"""Local metrics dashboard.

A view over the agent's Postgres tables. No privileged access: it never touches
the Docker socket or other containers' /proc — the agent writes network samples
into the DB and this just visualizes them. The only writes are egress
approvals/revocations, which require the `X-Dashboard-Token` header.

Served on the internal port 8000; the `edge` service publishes it to 127.0.0.1.
"""
from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field
import yaml

DATABASE_URL = os.environ["DATABASE_URL"]
MEMORY_BACKEND = os.environ.get("MEMORY_BACKEND", "pgvector")
# Required for approving/revoking egress; empty = the egress panel is read-only.
DASHBOARD_TOKEN = os.environ.get("DASHBOARD_TOKEN", "")
EGRESS_POLICY = os.environ.get("EGRESS_POLICY", "/etc/egress/policy.yaml")
# The enforcer applies this; here it only stops the UI from offering what it would ignore.
EGRESS_LOCKDOWN = os.environ.get("EGRESS_LOCKDOWN", "").strip().lower() in ("1", "true", "yes", "on")

# --- Cost comparison (self-hosted vs cloud) ---------------------------------
# The whole point of running your own model is not paying per token. To make
# that legible, we price the exact token volume you've spent locally against a
# representative cloud model and call the difference your savings (local compute
# is treated as ~free — it's electricity you're already paying for). All three
# knobs are configurable so you can compare against whatever cloud model you'd
# otherwise use. Defaults track a GPT-4o-class model ($/1M tokens).
CLOUD_MODEL = os.environ.get("CLOUD_COMPARE_MODEL", "gpt-4o")
CLOUD_INPUT_PER_1M = float(os.environ.get("CLOUD_INPUT_PER_1M", "2.50"))
CLOUD_OUTPUT_PER_1M = float(os.environ.get("CLOUD_OUTPUT_PER_1M", "10.00"))

_pool: AsyncConnectionPool | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool
    _pool = AsyncConnectionPool(
        conninfo=DATABASE_URL,
        min_size=1,
        max_size=4,
        open=False,
        kwargs={"row_factory": dict_row, "autocommit": True},
    )
    await _pool.open()
    yield
    await _pool.close()


app = FastAPI(title="deepagent dashboard", lifespan=lifespan)

_AGG = """
    count(*)                        AS prompts,
    coalesce(sum(prompt_tokens),0)  AS prompt_tokens,
    coalesce(sum(completion_tokens),0) AS completion_tokens,
    coalesce(sum(total_tokens),0)   AS total_tokens,
    coalesce(sum(llm_seconds),0)    AS llm_seconds,
    coalesce(avg(nullif(tokens_per_sec,0)),0) AS avg_tokens_per_sec
"""


async def _rows(sql: str, params=()):
    async with _pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


def _num(v):
    return float(v) if v is not None else 0.0


def _cloud_cost(prompt_tokens, completion_tokens) -> float:
    """What this token volume would have cost on the configured cloud model."""
    return (
        _num(prompt_tokens) / 1_000_000 * CLOUD_INPUT_PER_1M
        + _num(completion_tokens) / 1_000_000 * CLOUD_OUTPUT_PER_1M
    )


def _augment(row: dict) -> dict:
    """Add derived cost/usage fields to an aggregate row (in place)."""
    prompts = _num(row.get("prompts"))
    row["cloud_cost"] = _cloud_cost(row.get("prompt_tokens"), row.get("completion_tokens"))
    row["avg_tokens_per_prompt"] = _num(row.get("total_tokens")) / prompts if prompts else 0.0
    return row


async def _network():
    rows = await _rows(
        "SELECT ts, rx_bytes, tx_bytes, rx_packets, tx_packets "
        "FROM metrics_net ORDER BY ts DESC LIMIT 120"
    )
    rows = list(reversed(rows))  # ascending
    history = []
    for prev, cur in zip(rows, rows[1:]):
        dt = (cur["ts"] - prev["ts"]).total_seconds()
        if dt <= 0:
            continue

        def rate(a, b):
            d = b - a
            return d / dt if d >= 0 else 0.0  # ignore counter resets

        history.append(
            {
                "t": cur["ts"].isoformat(),
                "rx_bps": rate(prev["rx_bytes"], cur["rx_bytes"]),
                "tx_bps": rate(prev["tx_bytes"], cur["tx_bytes"]),
                "rx_pps": rate(prev["rx_packets"], cur["rx_packets"]),
                "tx_pps": rate(prev["tx_packets"], cur["tx_packets"]),
            }
        )
    latest = rows[-1] if rows else None
    last = history[-1] if history else {"rx_bps": 0, "tx_bps": 0, "rx_pps": 0, "tx_pps": 0}
    return {
        "since_start": {
            "rx_bytes": latest["rx_bytes"] if latest else 0,
            "tx_bytes": latest["tx_bytes"] if latest else 0,
            "rx_packets": latest["rx_packets"] if latest else 0,
            "tx_packets": latest["tx_packets"] if latest else 0,
        },
        "rate": {
            "rx_bps": last["rx_bps"],
            "tx_bps": last["tx_bps"],
            "rx_pps": last["rx_pps"],
            "tx_pps": last["tx_pps"],
        },
        "history": history,
    }


async def _daily():
    rows = await _rows(
        f"""
        SELECT date_trunc('day', ts) AS day, {_AGG}
        FROM metrics_llm
        WHERE ts > now() - interval '30 days'
        GROUP BY 1 ORDER BY 1
        """
    )
    out = []
    for r in rows:
        r = _augment(r)
        r["day"] = r["day"].date().isoformat()
        out.append(r)
    return out


@app.get("/api/stats")
async def stats():
    totals = _augment((await _rows(f"SELECT {_AGG} FROM metrics_llm"))[0])
    per_user = [
        _augment(r)
        for r in await _rows(
            f"SELECT user_id, {_AGG} FROM metrics_llm GROUP BY user_id ORDER BY total_tokens DESC"
        )
    ]
    per_backend = [
        _augment(r)
        for r in await _rows(
            f"SELECT memory_backend, {_AGG} FROM metrics_llm GROUP BY memory_backend ORDER BY total_tokens DESC"
        )
    ]
    per_model = [
        _augment(r)
        for r in await _rows(
            f"SELECT model, {_AGG} FROM metrics_llm GROUP BY model ORDER BY total_tokens DESC"
        )
    ]
    return JSONResponse(
        {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "memory_backend_current": MEMORY_BACKEND,
            "pricing": {
                "cloud_model": CLOUD_MODEL,
                "input_per_1m": CLOUD_INPUT_PER_1M,
                "output_per_1m": CLOUD_OUTPUT_PER_1M,
            },
            "totals": totals,
            "per_user": per_user,
            "per_backend": per_backend,
            "per_model": per_model,
            "daily": await _daily(),
            "network": await _network(),
        }
    )


@app.get("/api/connections")
async def connections(hours: int = Query(24, ge=1, le=24 * 30)):
    try:
        rows = await _rows(
            "SELECT source, proto, direction, ip, port, name, kind, first_seen, last_seen,"
            " samples, peak, open_now, (last_seen > now() - interval '30 seconds') AS active"
            " FROM net_conn WHERE last_seen > now() - make_interval(hours => %s)"
            " ORDER BY samples DESC LIMIT 1000",
            (hours,),
        )
    except Exception:  # table not created yet (agent hasn't booted)
        rows = []
    for r in rows:
        r["first_seen"] = r["first_seen"].isoformat()
        r["last_seen"] = r["last_seen"].isoformat()
    return JSONResponse({"hours": hours, "connections": rows})


@app.get("/api/catalog")
async def catalog():
    try:
        rows = await _rows("SELECT ts, data FROM agent_catalog WHERE id = 1")
    except Exception:  # table not created yet (agent hasn't booted)
        rows = []
    if not rows:
        return JSONResponse({"ts": None, "tools": {"baked": [], "developed": []}, "skills": {}})
    return JSONResponse({"ts": rows[0]["ts"].isoformat(), **rows[0]["data"]})


_ONCE = timedelta(minutes=15)
_DECISIONS = {"once": ("allow", "approved"), "always": ("allow", "approved"), "deny": ("deny", "denied")}


def _require_token(token: str | None) -> None:
    if not DASHBOARD_TOKEN:
        raise HTTPException(403, "approvals disabled: set DASHBOARD_TOKEN")
    if not token or not hmac.compare_digest(token.encode(), DASHBOARD_TOKEN.encode()):
        raise HTTPException(401, "bad X-Dashboard-Token")


async def _safe_rows(sql: str, params=()):
    try:
        return await _rows(sql, params)
    except Exception:  # table not created yet (agent hasn't booted)
        return []


def _policy_rules() -> list[dict]:
    """Standing rules from egress/rules/policy.yaml (mounted read-only)."""
    try:
        with open(EGRESS_POLICY) as f:
            data = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return []
    return [{"action": action, "source": str(e.get("source", "*")), "host": str(e["host"]),
             "ports": [int(p) for p in e.get("ports") or []],
             "allow_private": bool(e.get("allow_private", False))}
            for action in ("deny", "allow") for e in data.get(action) or [] if isinstance(e, dict)]


@app.get("/api/egress")
async def egress():
    cols = ("id, source, host, port, status, attempts, first_attempt, last_attempt, justification,"
            " provenance, context, model_justification, decided_by, decided_at")
    pending = await _safe_rows(f"SELECT {cols} FROM egress_request WHERE status = 'pending'"
                               " ORDER BY id DESC LIMIT 100")
    rules = await _safe_rows("SELECT id, source, host, port, action, expires_at, created_at, created_by"
                             " FROM egress_rule WHERE expires_at IS NULL OR expires_at > now()"
                             " ORDER BY id DESC LIMIT 200")
    health = await _safe_rows("SELECT component, boot_id, extract(epoch FROM now() - ts) AS age"
                              " FROM egress_heartbeat")
    alerts = await _safe_rows("SELECT component, kind, detail, ts FROM egress_alert"
                              " ORDER BY id DESC LIMIT 20")
    mode = await _safe_rows("SELECT open_until, set_by, set_at,"
                            " (open AND (open_until IS NULL OR open_until > now())) AS active FROM egress_mode")
    seen = await _safe_rows(f"SELECT {cols} FROM egress_request WHERE status = 'seen'"
                            " ORDER BY last_attempt DESC LIMIT 200")
    for r in [*pending, *rules, *alerts, *mode, *seen]:
        for k, v in r.items():
            if isinstance(v, datetime):
                r[k] = v.isoformat()
    return JSONResponse({"pending": pending, "rules": rules, "policy_rules": _policy_rules(),
                         "mode": mode[0] if mode else {"active": False}, "seen": seen,
                         "health": [{**h, "age": float(h["age"])} for h in health],
                         "alerts": alerts, "can_decide": bool(DASHBOARD_TOKEN),
                         "lockdown": EGRESS_LOCKDOWN})


@app.get("/api/egress/history")
async def egress_history(
    status: Literal["pending", "blocked", "approved", "denied", "seen"] | None = None,
    source: str | None = Query(None, max_length=64),
    q: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    where, params = [], []
    if status:
        where.append("q.status = %s")
        params.append(status)
    if source:
        where.append("q.source = %s")
        params.append(source)
    if q:
        where.append("(q.host ILIKE %s OR q.justification ILIKE %s OR q.model_justification ILIKE %s"
                     " OR q.context ILIKE %s OR q.provenance::text ILIKE %s)")
        params += [f"%{q}%"] * 5
    cond = f"WHERE {' AND '.join(where)}" if where else ""
    rows = await _safe_rows(
        "SELECT q.id, q.source, q.host, q.port, q.status, q.attempts, q.first_attempt, q.last_attempt,"
        " q.justification, q.model_justification, q.provenance, q.context, q.decided_by, q.decided_at,"
        " r.action AS rule_action, r.expires_at AS rule_expires_at,"
        " (r.id IS NOT NULL AND (r.expires_at IS NULL OR r.expires_at > now())) AS rule_active,"
        " EXISTS (SELECT 1 FROM egress_rule d WHERE d.action = 'deny' AND d.source = q.source"
        "  AND d.host = q.host AND d.port = q.port"
        "  AND (d.expires_at IS NULL OR d.expires_at > now())) AS denied_by_rule"
        f" FROM egress_request q LEFT JOIN egress_rule r ON r.request_id = q.id {cond}"
        " ORDER BY q.last_attempt DESC, q.id DESC LIMIT %s OFFSET %s",
        (*params, limit, offset),
    )
    total = await _safe_rows(f"SELECT count(*) AS n FROM egress_request q {cond}", tuple(params))
    for r in rows:
        for k, v in r.items():
            if isinstance(v, datetime):
                r[k] = v.isoformat()
    return JSONResponse({"rows": rows, "total": total[0]["n"] if total else 0,
                         "limit": limit, "offset": offset})


@app.get("/api/egress/auth")
async def egress_auth(x_dashboard_token: str | None = Header(default=None)):
    _require_token(x_dashboard_token)
    return JSONResponse({"ok": True})


class Decision(BaseModel):
    action: Literal["once", "always", "deny"]


@app.post("/api/egress/{request_id}/decide")
async def egress_decide(request_id: int, body: Decision,
                        x_dashboard_token: str | None = Header(default=None)):
    _require_token(x_dashboard_token)
    if EGRESS_LOCKDOWN and body.action != "deny":
        raise HTTPException(409, "egress is in lockdown (EGRESS_LOCKDOWN); nothing can be approved")
    rule_action, status = _DECISIONS[body.action]
    expires = datetime.now(timezone.utc) + _ONCE if body.action == "once" else None
    async with _pool.connection() as conn:
        async with conn.transaction():
            # Pending, let through by open mode ('seen'), or decided earlier whose rule
            # has since expired/been revoked. 'blocked' is a hard policy deny that DB
            # rules can't override.
            row = await (await conn.execute(
                "SELECT source, host, port FROM egress_request q WHERE id = %s"
                " AND status IN ('pending', 'approved', 'denied', 'seen') AND NOT EXISTS ("
                "  SELECT 1 FROM egress_rule r WHERE r.request_id = q.id"
                "  AND (r.expires_at IS NULL OR r.expires_at > now()))"
                " FOR UPDATE", (request_id,))).fetchone()
            if row is None:
                raise HTTPException(409, "already decided and rule still active (revoke it first)")
            await conn.execute(
                "INSERT INTO egress_rule (source, host, port, action, expires_at, created_by, request_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (row["source"], row["host"], row["port"], rule_action, expires, "dashboard", request_id),
            )
            await conn.execute(
                "UPDATE egress_request SET status = %s, decided_by = %s, decided_at = now() WHERE id = %s",
                (status, "dashboard", request_id),
            )
    return JSONResponse({"id": request_id, "status": status, "action": body.action})


class Mode(BaseModel):
    open: bool
    minutes: int | None = Field(None, ge=1)


@app.post("/api/egress/mode")
async def egress_mode(body: Mode, x_dashboard_token: str | None = Header(default=None)):
    """Open mode: the enforcer allows anything not explicitly denied (and not a
    private address), logging new destinations as 'seen'. No minutes = until closed."""
    _require_token(x_dashboard_token)
    if EGRESS_LOCKDOWN and body.open:
        raise HTTPException(409, "egress is in lockdown (EGRESS_LOCKDOWN); it can't be opened")
    until = datetime.now(timezone.utc) + timedelta(minutes=body.minutes) if body.open and body.minutes else None
    detail = (f"open mode turned ON from the dashboard, until {until:%Y-%m-%d %H:%M} UTC" if until
              else "open mode turned ON from the dashboard, until someone closes it" if body.open
              else "open mode turned off from the dashboard; enforcing again")
    async with _pool.connection() as conn:
        await conn.execute(
            "INSERT INTO egress_mode (id, open, open_until, set_by, set_at) VALUES (TRUE, %s, %s, %s, now())"
            " ON CONFLICT (id) DO UPDATE SET open = EXCLUDED.open, open_until = EXCLUDED.open_until,"
            " set_by = EXCLUDED.set_by, set_at = now()", (body.open, until, "dashboard"))
        await conn.execute("INSERT INTO egress_alert (component, kind, detail) VALUES ('dashboard', 'open_mode', %s)",
                           (detail,))
    return JSONResponse({"open": body.open, "open_until": until.isoformat() if until else None})


@app.post("/api/egress/rules/{rule_id}/revoke")
async def egress_revoke(rule_id: int, x_dashboard_token: str | None = Header(default=None)):
    _require_token(x_dashboard_token)
    async with _pool.connection() as conn:
        row = await (await conn.execute(
            "UPDATE egress_rule SET expires_at = now() WHERE id = %s"
            " AND (expires_at IS NULL OR expires_at > now()) RETURNING id", (rule_id,))).fetchone()
    if row is None:
        raise HTTPException(404, "no active rule")
    return JSONResponse({"id": rule_id, "revoked": True})


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(_HTML)


_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>deepagent dashboard</title>
<style>
  :root{--bg:#0a0e14;--panel:#121821;--panel2:#18202b;--line:#253041;--fg:#e6edf3;--mut:#8b98a9;
    --acc:#6cb6ff;--acc2:#3fb950;--warn:#d29922;--bad:#f85149}
  *{box-sizing:border-box}
  body{margin:0;background:radial-gradient(1200px 600px at 10% -10%,#132036 0,transparent 60%),var(--bg);
    color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;min-height:100vh}
  header{position:sticky;top:0;z-index:10;padding:14px 28px 0;background:rgba(10,14,20,.82);
    backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
  .bar{display:flex;gap:18px;align-items:baseline;flex-wrap:wrap}
  header h1{font-size:17px;margin:0;letter-spacing:-.01em}
  header h1 b{color:var(--acc)}
  header .mut{color:var(--mut);font-size:12px}
  nav.tabs{display:flex;gap:4px;margin-top:10px}
  nav.tabs a{color:var(--mut);text-decoration:none;padding:9px 14px;border-bottom:2px solid transparent;font-weight:600;font-size:13px}
  nav.tabs a:hover{color:var(--fg)}
  nav.tabs a.on{color:var(--fg);border-bottom-color:var(--acc)}
  .badge{display:inline-block;min-width:18px;padding:0 6px;margin-left:6px;border-radius:9px;background:var(--warn);
    color:#111;font-size:11px;line-height:18px;text-align:center}
  .badge:empty{display:none}
  main{padding:24px 28px;display:grid;gap:20px;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));max-width:1500px;margin:0 auto}
  main[hidden]{display:none}
  .panel{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:12px;
    padding:18px 20px;box-shadow:0 1px 0 rgba(255,255,255,.03) inset,0 8px 24px rgba(0,0,0,.25)}
  .panel h2{margin:0 0 14px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--mut);font-weight:700}
  .panel h2 .mut{text-transform:none;letter-spacing:0;font-weight:400}
  .hint{color:var(--mut);font-size:12px;margin:-8px 0 12px}
  table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
  th,td{text-align:right;padding:8px 10px;border-bottom:1px solid var(--line)}
  th:first-child,td:first-child{text-align:left}
  th{color:var(--mut);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.05em}
  tbody tr:hover td,table tr:hover td{background:rgba(108,182,255,.04)}
  table.eg td{vertical-align:top}
  td.l,th.l{text-align:left}
  td.why{text-align:left;max-width:560px;color:#c9d4e0}
  .kpis{display:flex;gap:28px;flex-wrap:wrap}
  .kpi{min-width:120px}
  .kpi .v{font-size:24px;font-weight:700;letter-spacing:-.02em}
  .kpi .l{color:var(--mut);font-size:12px}
  .full{grid-column:1/-1}
  .hero{background:linear-gradient(135deg,#0f2a1a,#121821 70%);border-color:#2a6b3a}
  .hero .save{font-size:46px;font-weight:800;color:var(--acc2);line-height:1.1;letter-spacing:-.02em}
  svg{width:100%;height:80px;display:block}
  #usage{height:140px}
  .lg{display:flex;gap:16px;font-size:12px;color:var(--mut);margin-top:6px;flex-wrap:wrap;align-items:center}
  .lg a{color:var(--acc)}
  .sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:middle}
  code{color:var(--acc);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
  .pill{display:inline-block;padding:1px 9px;border-radius:999px;font-size:11.5px;font-weight:600;border:1px solid}
  .pill.approved,.pill.allow,.pill.up{color:var(--acc2);border-color:#2a6b3a;background:rgba(63,185,80,.1)}
  .pill.denied,.pill.deny,.pill.blocked,.pill.down{color:var(--bad);border-color:#7a2d2a;background:rgba(248,81,73,.1)}
  .pill.pending{color:var(--warn);border-color:#6b5420;background:rgba(210,153,34,.1)}
  .pill.yaml{color:var(--mut);border-color:var(--line)}
  button,.btn{font:inherit;font-size:12px;font-weight:600;padding:5px 11px;border-radius:7px;cursor:pointer;
    border:1px solid var(--line);background:#1d2633;color:var(--fg);white-space:nowrap}
  button:hover{border-color:#3a4a60;background:#232e3d}
  button.ok{background:#1b4527;border-color:#2a6b3a;color:#aff5b4}
  button.ok:hover{background:#215531}
  button.bad{background:#4a1f1d;border-color:#7a2d2a;color:#ffc1bc}
  button.bad:hover{background:#5a2522}
  button:disabled{opacity:.4;cursor:not-allowed}
  .acts{display:flex;gap:6px;justify-content:flex-end;flex-wrap:wrap}
  input,select{font:inherit;font-size:13px;background:#0d131b;color:var(--fg);border:1px solid var(--line);
    border-radius:7px;padding:6px 10px}
  input:focus,select:focus{outline:none;border-color:var(--acc)}
  .lock{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  .msg{font-size:12px}
  .msg.err{color:var(--bad)}
  .empty{color:var(--mut);text-align:center!important;padding:22px!important}
  .alert{color:#ffc1bc;background:rgba(248,81,73,.08);border:1px solid #7a2d2a;border-radius:8px;padding:8px 12px;margin-top:8px;font-size:12px}
  .pager{margin-left:auto;display:flex;gap:10px;align-items:center}
  .split{display:grid;gap:20px;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);align-items:start}
  @media (max-width:900px){.split{grid-template-columns:1fr}}
  main.cat th,main.cat td{text-align:left;vertical-align:top}
  td code+.mut,td .mut{word-break:break-word}
</style></head>
<body>
<header>
  <div class="bar">
    <h1><b>deep</b>agent</h1>
    <span class="mut">memory backend: <code id="backend">…</code></span>
    <span class="mut">updated <span id="updated">…</span></span>
    <span class="mut" id="eg_health"></span>
  </div>
  <nav class="tabs">
    <a href="#overview" data-tab="overview">Overview</a>
    <a href="#egress" data-tab="egress">Egress<span class="badge" id="eg_badge"></span></a>
    <a href="#network" data-tab="network">Network</a>
    <a href="#catalog" data-tab="catalog">Tools &amp; skills</a>
  </nav>
</header>

<main data-tab="egress" hidden>
  <div class="panel full">
    <h2>Approvals</h2>
    <div class="lock" id="eg_lock"></div>
  </div>

  <div class="panel full">
    <h2>Sandbox mode</h2>
    <p class="hint">Enforcing: only allow-listed destinations get out; anything else asks first. Open: anything not explicitly denied gets out (private addresses stay closed), and each new destination is listed below so you can whitelist it. Also <code>/egress</code> in Telegram.</p>
    <div class="lock" id="eg_mode"></div>
  </div>

  <div class="panel full" id="eg_seen_panel" hidden>
    <h2>Let through while open</h2>
    <p class="hint">Not on any allow-list yet. Allow always to keep it working once you lock again; Deny blocks it even in open mode.</p>
    <table id="eg_seen" class="eg"></table>
  </div>

  <div class="panel full">
    <h2>Waiting for a decision</h2>
    <p class="hint">Blocked connections the agent or a service tried. They also go to Telegram; decide in either place.</p>
    <table id="eg_pending" class="eg"></table>
  </div>

  <div class="full split">
  <div class="panel">
    <h2>Approved here or in Telegram</h2>
    <p class="hint">Revoke to cut access immediately.</p>
    <table id="eg_rules"></table>
  </div>
  <div class="panel">
    <h2>Standing policy <span class="mut">egress/rules/policy.yaml</span></h2>
    <p class="hint">Edit the file to change these; the enforcer reloads it.</p>
    <table id="eg_policy"></table>
  </div>
  </div>
  <div class="full" id="eg_alerts"></div>

  <div class="panel full" id="eg_history">
    <h2>History <span class="mut">every request, justification and decision</span></h2>
    <div class="lg" style="margin:0 0 10px">
      <select id="eh_status"><option value="">any status</option><option>approved</option><option>denied</option><option>pending</option><option>blocked</option><option>seen</option></select>
      <select id="eh_source"><option value="">any source</option><option>sandbox</option><option>agent</option><option>searxng</option><option>voice</option></select>
      <input id="eh_q" size="32" placeholder="search host, justification, message">
      <span class="pager"><button id="eh_prev">‹ newer</button> <span id="eh_page"></span> <button id="eh_next">older ›</button></span>
    </div>
    <table id="eh_table" class="eg"></table>
  </div>
</main>

<main data-tab="overview" hidden>
  <div class="panel full hero">
    <h2>Estimated savings vs cloud</h2>
    <div class="save"><span id="savings">$0.00</span></div>
    <div class="mut" id="savings_sub">…</div>
    <div class="kpis" id="costkpis" style="margin-top:14px"></div>
  </div>

  <div class="panel full">
    <h2>Totals</h2>
    <div class="kpis" id="totals"></div>
  </div>

  <div class="panel full">
    <h2>Usage over time (last 30 days)</h2>
    <svg id="usage" viewBox="0 0 600 140" preserveAspectRatio="none"></svg>
    <div class="lg">
      <span><span class="sw" style="background:#58a6ff"></span>prompt tokens</span>
      <span><span class="sw" style="background:#3fb950"></span>completion tokens</span>
      <span><span class="sw" style="background:#d29922"></span>prompts/day</span>
    </div>
  </div>

  <div class="panel full"><h2>Per user</h2><table id="per_user"></table></div>
  <div class="panel full"><h2>Per memory backend</h2><table id="per_backend"></table></div>
  <div class="panel full"><h2>Per model</h2><table id="per_model"></table></div>
</main>

<main data-tab="network" hidden>
  <div class="panel full">
    <h2>Agent-container network (whole container — not per user; see README)</h2>
    <div class="kpis" id="netkpis"></div>
    <svg id="spark" viewBox="0 0 600 80" preserveAspectRatio="none"></svg>
    <div class="lg">
      <span><span class="sw" style="background:#58a6ff"></span>rx (down)</span>
      <span><span class="sw" style="background:#3fb950"></span>tx (up)</span>
    </div>
  </div>

  <div class="panel full">
    <h2>Connections (agent + sandbox)</h2>
    <div class="lg" id="connctl">
      window: <a href="#" data-h="1">1h</a> <a href="#" data-h="24">24h</a> <a href="#" data-h="72">72h</a>
      · show: <a href="#" data-k="all">all</a> <a href="#" data-k="external">external</a> <a href="#" data-k="internal">internal</a> <a href="#" data-k="host">host</a>
      · <span id="connsum"></span>
    </div>
    <svg id="conngraph" viewBox="0 0 900 200" style="height:auto"></svg>
    <div class="lg">
      <span><span class="sw" style="background:#58a6ff"></span>internal</span>
      <span><span class="sw" style="background:#d29922"></span>host (LLM)</span>
      <span><span class="sw" style="background:#f85149"></span>external</span>
      <span>line width = samples seen · bright = open now · hover a node to isolate it</span>
    </div>
    <table id="conntable" style="margin-top:10px"></table>
  </div>
</main>

<main data-tab="catalog" class="cat" hidden>
  <div class="full split">
  <div class="panel"><h2>Baked-in tools</h2><table id="tools_baked"></table></div>
  <div class="panel"><h2>Developed tools (sandbox code)</h2><table id="tools_dev"></table></div>
  </div>
  <div class="panel full"><h2>Skills <span class="mut" id="cat_ts"></span></h2>
    <div class="lg">baked = shipped seed, unchanged · modified = seed the agent edited · learned = acquired since start · deleted = seed removed</div>
    <div id="skills"></div></div>
</main>

<script>
const fmtInt = n => Math.round(n).toLocaleString();
const fmtF = n => (Math.round(n*10)/10).toLocaleString();
function fmtUsd(n){n=+n||0;if(n>0&&n<0.01)return '<$0.01';return '$'+n.toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});}
function bytes(n){const u=['B','KB','MB','GB','TB'];let i=0;n=+n||0;while(n>=1024&&i<u.length-1){n/=1024;i++}return (Math.round(n*10)/10)+' '+u[i];}
function kpi(label,val){return `<div class="kpi"><div class="v">${val}</div><div class="l">${label}</div></div>`;}

function usageChart(daily){
  const svg=document.getElementById('usage');
  const W=600,H=140,pad=6,axis=16;
  if(!daily.length){svg.innerHTML='';return;}
  const maxTok=Math.max(1,...daily.map(d=>+d.total_tokens));
  const maxP=Math.max(1,...daily.map(d=>+d.prompts));
  const n=daily.length, bw=(W-2*pad)/n;
  const yTok=v=>(H-axis)-(v/maxTok)*(H-axis-pad);
  const yP=v=>(H-axis)-(v/maxP)*(H-axis-pad);
  let s='';
  daily.forEach((d,i)=>{
    const x=pad+i*bw, w=Math.max(1,bw*0.72);
    const pt=+d.prompt_tokens, ct=+d.completion_tokens, tt=pt+ct||1;
    const ph=((H-axis)-yTok(tt)), hp=ph*(pt/tt), hc=ph*(ct/tt);
    s+=`<rect x="${x.toFixed(1)}" y="${yTok(tt).toFixed(1)}" width="${w.toFixed(1)}" height="${hp.toFixed(1)}" fill="#58a6ff"/>`;
    s+=`<rect x="${x.toFixed(1)}" y="${(yTok(tt)+hp).toFixed(1)}" width="${w.toFixed(1)}" height="${hc.toFixed(1)}" fill="#3fb950"/>`;
  });
  const px=i=>pad+i*bw+bw*0.36;
  s+='<path d="'+daily.map((d,i)=>(i?'L':'M')+px(i).toFixed(1)+' '+yP(+d.prompts).toFixed(1)).join(' ')+'" fill="none" stroke="#d29922" stroke-width="1.5"/>';
  if(daily.length){
    s+=`<text x="${pad}" y="${H-4}" fill="#8b949e" font-size="9">${daily[0].day}</text>`;
    s+=`<text x="${W-pad}" y="${H-4}" fill="#8b949e" font-size="9" text-anchor="end">${daily[daily.length-1].day}</text>`;
  }
  svg.innerHTML=s;
}

function table(el, rows, cols){
  const head = '<tr>'+cols.map(c=>`<th>${c.h}</th>`).join('')+'</tr>';
  const body = rows.map(r=>'<tr>'+cols.map(c=>`<td>${c.f(r[c.k])}</td>`).join('')+'</tr>').join('');
  el.innerHTML = head+body;
}

function spark(hist){
  const svg=document.getElementById('spark');
  const W=600,H=80,pad=4;
  if(!hist.length){svg.innerHTML='';return;}
  const max=Math.max(1,...hist.map(h=>Math.max(h.rx_bps,h.tx_bps)));
  const x=i=>pad+i*(W-2*pad)/Math.max(1,hist.length-1);
  const y=v=>H-pad-(v/max)*(H-2*pad);
  const path=k=>hist.map((h,i)=>(i?'L':'M')+x(i).toFixed(1)+' '+y(h[k]).toFixed(1)).join(' ');
  svg.innerHTML=`<path d="${path('rx_bps')}" fill="none" stroke="#58a6ff" stroke-width="1.5"/>`
              +`<path d="${path('tx_bps')}" fill="none" stroke="#3fb950" stroke-width="1.5"/>`;
}

async function refresh(){
  try{
    const s = await (await fetch('/api/stats')).json();
    document.getElementById('backend').textContent = s.memory_backend_current;
    document.getElementById('updated').textContent = new Date(s.generated_at).toLocaleTimeString();
    const t=s.totals, p=s.pricing;

    // Savings hero: cloud cost avoided by running your own model.
    document.getElementById('savings').textContent = fmtUsd(t.cloud_cost);
    document.getElementById('savings_sub').innerHTML =
      `vs <code>${p.cloud_model}</code> at $${fmtF(p.input_per_1m)}/1M in · $${fmtF(p.output_per_1m)}/1M out — `
      +`your ${fmtInt(t.total_tokens)} tokens would have cost that on cloud. Local compute treated as ~free; edit CLOUD_* env to retune.`;
    document.getElementById('costkpis').innerHTML =
      kpi('est. cloud cost',fmtUsd(t.cloud_cost))
      +kpi('cost / prompt',fmtUsd(t.prompts?t.cloud_cost/t.prompts:0))
      +kpi('avg tokens/prompt',fmtInt(t.avg_tokens_per_prompt))
      +kpi('LLM hours',fmtF(t.llm_seconds/3600));

    document.getElementById('totals').innerHTML =
      kpi('prompts',fmtInt(t.prompts))+kpi('prompt tokens',fmtInt(t.prompt_tokens))
      +kpi('completion tokens',fmtInt(t.completion_tokens))+kpi('total tokens',fmtInt(t.total_tokens))
      +kpi('avg tokens/sec',fmtF(t.avg_tokens_per_sec));

    usageChart(s.daily||[]);
    const n=s.network;
    document.getElementById('netkpis').innerHTML =
      kpi('down / s',bytes(n.rate.rx_bps))+kpi('up / s',bytes(n.rate.tx_bps))
      +kpi('pkts down/s',fmtInt(n.rate.rx_pps))+kpi('pkts up/s',fmtInt(n.rate.tx_pps))
      +kpi('rx total',bytes(n.since_start.rx_bytes))+kpi('tx total',bytes(n.since_start.tx_bytes))
      +kpi('pkts rx',fmtInt(n.since_start.rx_packets))+kpi('pkts tx',fmtInt(n.since_start.tx_packets));
    spark(n.history);

    const cols=[{h:'',k:'__k',f:v=>v??'—'},{h:'prompts',k:'prompts',f:fmtInt},
      {h:'prompt tok',k:'prompt_tokens',f:fmtInt},{h:'compl tok',k:'completion_tokens',f:fmtInt},
      {h:'total tok',k:'total_tokens',f:fmtInt},{h:'avg tok/s',k:'avg_tokens_per_sec',f:fmtF},
      {h:'saved',k:'cloud_cost',f:fmtUsd}];
    const withKey=(rows,key)=>rows.map(r=>({...r,__k:r[key]}));
    table(document.getElementById('per_user'), withKey(s.per_user,'user_id'), cols);
    table(document.getElementById('per_backend'), withKey(s.per_backend,'memory_backend'), cols);
    table(document.getElementById('per_model'), withKey(s.per_model,'model'), cols);
  }catch(e){console.error(e);}
}
const esc=v=>String(v??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function refreshCatalog(){
  try{
    const c=await (await fetch('/api/catalog')).json();
    document.getElementById('cat_ts').textContent=c.ts?'snapshot '+new Date(c.ts).toLocaleTimeString():'(no snapshot yet)';
    table(document.getElementById('tools_baked'),c.tools.baked,[{h:'tool',k:'name',f:esc},{h:'description',k:'description',f:esc}]);
    const dev=c.tools.developed;
    document.getElementById('tools_dev').innerHTML=dev.length?'':'<tr><td>none yet</td></tr>';
    if(dev.length)table(document.getElementById('tools_dev'),dev,[{h:'group',k:'name',f:esc},{h:'files',k:'files',f:f=>esc(f.join(', '))}]);
    const order={learned:0,modified:1,baked:2,deleted:3};
    document.getElementById('skills').innerHTML=Object.entries(c.skills).map(([u,sk])=>{
      sk=[...sk].sort((a,b)=>order[a.origin]-order[b.origin]||a.name.localeCompare(b.name));
      const n=o=>sk.filter(s=>s.origin===o).length;
      return `<h3 style="font-size:13px;margin:12px 0 4px"><code>${esc(u)}</code> <span class="mut">${n('learned')} learned · ${n('modified')} modified · ${n('baked')} baked</span></h3>`
        +'<table>'+sk.map(s=>`<tr><td>${esc(s.name)}</td><td>${s.origin}</td></tr>`).join('')+'</table>';
    }).join('')||'<span class="mut">no users</span>';
  }catch(e){console.error(e);}
}
refresh(); setInterval(refresh, 3000);
refreshCatalog(); setInterval(refreshCatalog, 15000);

const KC={internal:'#58a6ff',host:'#d29922',external:'#f85149'};
let connH=24, connK='all';
function ago(t){const s=(Date.now()-new Date(t))/1000;return s<60?Math.round(s)+'s':s<3600?Math.round(s/60)+'m':Math.round(s/3600)+'h';}
function connGraph(groups){
  const svg=document.getElementById('conngraph');
  const srcs=[...new Set(groups.flatMap(g=>g.edges.map(e=>e.source)))].sort();
  const rowH=22, H=Math.max(srcs.length,groups.length)*rowH+20, W=900, xl=150, xr=560;
  svg.setAttribute('viewBox',`0 0 ${W} ${H}`); svg.style.height=H+'px';
  const ys=i=>10+rowH/2+i*rowH*Math.max(1,groups.length/Math.max(1,srcs.length));
  const yd=i=>10+rowH/2+i*rowH;
  const maxS=Math.max(1,...groups.flatMap(g=>g.edges.map(e=>e.samples)));
  let s='';
  groups.forEach((g,i)=>g.edges.forEach(e=>{
    const y1=ys(srcs.indexOf(e.source)), y2=yd(i), w=1+4*Math.log1p(e.samples)/Math.log1p(maxS);
    s+=`<path class="ce" data-a="${esc(e.source)}" data-b="${i}" d="M${xl} ${y1} C${(xl+xr)/2} ${y1},${(xl+xr)/2} ${y2},${xr} ${y2}" fill="none" stroke="${KC[g.kind]}" stroke-width="${w.toFixed(1)}" stroke-opacity="${e.open?0.95:0.3}"><title>${esc(e.source)} ${e.dir} ${esc(g.label)} :${e.ports.join(',')} · ${e.samples} samples</title></path>`;
  }));
  srcs.forEach((n,i)=>{s+=`<g class="cn" data-a="${esc(n)}"><rect x="20" y="${ys(i)-9}" width="${xl-20}" height="18" rx="4" fill="#21262d" stroke="#30363d"/><text x="${xl-8}" y="${ys(i)+4}" fill="#e6edf3" font-size="12" text-anchor="end">${esc(n)}</text></g>`;});
  groups.forEach((g,i)=>{s+=`<g class="cn" data-b="${i}"><circle cx="${xr+8}" cy="${yd(i)}" r="5" fill="${KC[g.kind]}" ${g.active?'':'fill-opacity="0.35"'}/><text x="${xr+20}" y="${yd(i)+4}" fill="#e6edf3" font-size="12">${esc(g.label)} <tspan fill="#8b949e">:${g.ports.slice(0,6).join(',')}${g.ports.length>6?'…':''}</tspan></text></g>`;});
  svg.innerHTML=s;
  svg.querySelectorAll('.cn').forEach(n=>{
    n.onmouseenter=()=>svg.querySelectorAll('.ce').forEach(e=>{
      const hit=(n.dataset.a&&e.dataset.a===n.dataset.a)||(n.dataset.b&&e.dataset.b===n.dataset.b);
      e.style.opacity=hit?1:0.05;});
    n.onmouseleave=()=>svg.querySelectorAll('.ce').forEach(e=>e.style.opacity='');
  });
}
async function refreshConns(){
  try{
    const d=await (await fetch('/api/connections?hours='+connH)).json();
    const rows=d.connections.filter(r=>connK==='all'||r.kind===connK);
    const by={};
    for(const r of rows){
      const label=r.name||r.ip, k=label+'|'+r.kind;
      const g=by[k]??={label,kind:r.kind,ports:new Set(),samples:0,active:false,edges:{}};
      g.ports.add(r.port); g.samples+=+r.samples; g.active||=r.active&&r.open_now>0;
      const e=g.edges[r.source+r.direction]??={source:r.source,dir:r.direction,ports:new Set(),samples:0,open:0};
      e.ports.add(r.port); e.samples+=+r.samples; e.open+=r.active?r.open_now:0;
    }
    const groups=Object.values(by).sort((a,b)=>b.samples-a.samples).slice(0,40).map(g=>({...g,
      ports:[...g.ports].sort((a,b)=>a-b),edges:Object.values(g.edges).map(e=>({...e,ports:[...e.ports].sort((a,b)=>a-b)}))}));
    connGraph(groups);
    const ext=new Set(d.connections.filter(r=>r.kind==='external').map(r=>r.name||r.ip)).size;
    document.getElementById('connsum').textContent=`${Object.keys(by).length} peers · ${ext} external · last ${connH}h`;
    table(document.getElementById('conntable'),rows.slice(0,100),[
      {h:'peer',k:'__p',f:v=>v},{h:'port',k:'port',f:v=>v},{h:'src',k:'source',f:esc},{h:'dir',k:'direction',f:v=>v},
      {h:'proto',k:'proto',f:v=>v},{h:'samples',k:'samples',f:fmtInt},{h:'peak',k:'peak',f:fmtInt},
      {h:'open',k:'__o',f:v=>v},{h:'first',k:'first_seen',f:ago},{h:'last',k:'last_seen',f:ago}]);
    document.querySelectorAll('#conntable tr').forEach((tr,i)=>{if(!i)return;const r=rows[i-1];
      tr.cells[0].innerHTML=`<span class="sw" style="background:${KC[r.kind]}"></span>${esc(r.name||r.ip)}${r.name?` <span class="mut">${esc(r.ip)}</span>`:''}`;
      tr.cells[7].textContent=r.active?r.open_now:'–';});
  }catch(e){console.error(e);}
}
document.getElementById('connctl').onclick=e=>{const a=e.target.closest('a');if(!a)return;e.preventDefault();
  if(a.dataset.h)connH=+a.dataset.h; if(a.dataset.k)connK=a.dataset.k; refreshConns();};
refreshConns(); setInterval(refreshConns, 5000);

let tok=localStorage.getItem('dashboard_token')||'', unlocked=false, canDecide=null, lockMsg='';
const H=()=>({'Content-Type':'application/json','X-Dashboard-Token':tok});
function renderLock(){
  const el=document.getElementById('eg_lock');
  if(canDecide===false){el.innerHTML='<span class="pill denied">read-only</span><span class="mut">DASHBOARD_TOKEN is not set on the server, so approvals only work from Telegram.</span>';return;}
  el.innerHTML=unlocked
    ?'<span class="pill approved">unlocked</span><span class="mut">You can approve, deny and revoke from this browser.</span><button id="eg_lockbtn">Lock</button>'
    :'<span class="pill pending">locked</span><input id="eg_token" type="password" size="30" placeholder="DASHBOARD_TOKEN from .env" autocomplete="current-password">'
     +'<button class="ok" id="eg_unlock">Unlock</button><span class="msg err">'+esc(lockMsg)+'</span>'
     +'<span class="mut">Find it with <code>grep DASHBOARD_TOKEN .env</code> on the server.</span>';
  if(unlocked){document.getElementById('eg_lockbtn').onclick=()=>{tok='';localStorage.removeItem('dashboard_token');setUnlocked(false,'');};return;}
  const inp=document.getElementById('eg_token'), go=()=>tryUnlock(inp.value.trim());
  document.getElementById('eg_unlock').onclick=go; inp.onkeydown=e=>{if(e.key==='Enter')go();};
}
function setUnlocked(v,msg){unlocked=v;lockMsg=msg||'';renderLock();refreshEgress();refreshHistory();}
async function tryUnlock(t){
  if(!t){setUnlocked(false,'');return;}
  const r=await fetch('/api/egress/auth',{headers:{'X-Dashboard-Token':t}});
  if(r.ok){tok=t;localStorage.setItem('dashboard_token',t);setUnlocked(true);}
  else{localStorage.removeItem('dashboard_token');setUnlocked(false,r.status===401?'Wrong token.':'Approvals are disabled on the server.');}
}
async function egPost(url,body){
  const r=await fetch(url,{method:'POST',headers:H(),body:JSON.stringify(body||{})});
  const d=await r.json().catch(()=>({}));
  if(r.status===401){setUnlocked(false,'Token rejected; unlock again.');return;}
  if(!r.ok)alert(d.detail||('HTTP '+r.status));
  refreshEgress(); refreshHistory();
}
const DECIDE=[['once','Allow 15 min',''],['always','Allow always','ok'],['deny','Deny','bad']];
function decideBtns(id){
  return '<div class="acts">'+DECIDE.map(([a,l,c])=>`<button class="${c}" data-decide="${id}" data-a="${a}" ${unlocked?'':'disabled title="Unlock above first"'}>${l}</button>`).join('')+'</div>';
}
function wire(el){
  el.querySelectorAll('[data-decide]').forEach(b=>b.onclick=()=>egPost(`/api/egress/${b.dataset.decide}/decide`,{action:b.dataset.a}));
  el.querySelectorAll('[data-revoke]').forEach(b=>b.onclick=()=>{if(confirm('Revoke this rule now?'))egPost(`/api/egress/rules/${b.dataset.revoke}/revoke`);});
}
const dest=r=>`<code>${esc(r.source)}</code> <span class="mut">→</span> ${esc(r.host)}<span class="mut">:${r.port??(r.ports&&r.ports.length?r.ports.join(','):'any')}</span>`;
const pill=s=>`<span class="pill ${esc(s)}">${esc(s)}</span>`;
function egProv(r){
  const p=r.provenance||{}, out=[];
  if(p.untrusted)out.push('<b style="color:var(--bad)">untrusted content entered this turn</b>');
  out.push(r.justification?esc(r.justification)
    :r.model_justification?'<span class="mut">model&rsquo;s explanation (no conversation asked for this):</span> '+esc(r.model_justification)
    :'<span class="mut">no justification yet</span>');
  if(r.context)out.push('<span class="mut">context:</span> '+esc(r.context));
  if(p.user_message)out.push('<span class="mut">user:</span> '+esc(p.user_message));
  if(p.trigger)out.push('<span class="mut">trigger:</span> <code>'+esc(p.trigger)+'</code>');
  return out.join('<br>');
}
const MODE_OPEN=[[60,'Open 1 h'],[480,'Open 8 h'],['','Open until closed']];
function renderMode(m,lockdown){
  const el=document.getElementById('eg_mode'), dis=unlocked?'':'disabled title="Unlock above first"';
  if(lockdown){el.innerHTML='<span class="pill approved">lockdown</span><span class="mut">LAN hosts in policy.yaml and Telegram only; approvals and open mode are ignored</span>';return;}
  el.innerHTML=(m.active
      ?'<span class="pill denied">open</span><span class="mut">'+(m.open_until?'until '+new Date(m.open_until).toLocaleString():'until someone locks it')+' · set by '+esc(m.set_by)+'</span>'
        +`<button class="ok" data-mode="close" ${dis}>Lock now</button>`
      :'<span class="pill approved">enforcing</span>')
    +MODE_OPEN.map(([n,l])=>`<button class="bad" data-mode="${n}" ${dis}>${l}</button>`).join('');
  el.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>{
    const v=b.dataset.mode;
    if(v==='close')return egPost('/api/egress/mode',{open:false});
    if(!v&&!confirm('Open egress with no expiry? It stays open until someone locks it.'))return;
    egPost('/api/egress/mode',{open:true,minutes:v?+v:null});
  });
}
async function refreshEgress(){
  try{
    const d=await (await fetch('/api/egress')).json();
    if(canDecide!==d.can_decide){canDecide=d.can_decide;renderLock();}
    document.getElementById('eg_health').innerHTML=(d.health.map(h=>`${esc(h.component)} ${h.age<120?pill('up'):pill('down')}`).join(' ')||'enforcer '+pill('down'))
      +(d.mode.active&&!d.lockdown?' <span class="pill denied">egress open</span>':'');
    renderMode(d.mode,d.lockdown);
    document.getElementById('eg_seen_panel').hidden=!d.seen.length;
    const seen=document.getElementById('eg_seen');
    seen.innerHTML='<tr><th>#</th><th class="l">connection</th><th>connections</th><th>last</th><th></th></tr>'
      +d.seen.map(r=>`<tr><td>${r.id}</td><td class="l">${dest(r)}</td><td>${r.attempts}</td><td>${ago(r.last_attempt)}</td><td>${decideBtns(r.id)}</td></tr>`).join('');
    wire(seen);
    document.getElementById('eg_badge').textContent=d.pending.length||'';
    const pend=document.getElementById('eg_pending');
    pend.innerHTML='<tr><th>#</th><th class="l">connection</th><th class="l">why</th><th>tries</th><th>last</th><th></th></tr>'
      +(d.pending.map(r=>`<tr><td>${r.id}</td><td class="l">${dest(r)}</td><td class="why">${egProv(r)}</td>`
        +`<td>${r.attempts}</td><td>${ago(r.last_attempt)}</td><td>${decideBtns(r.id)}</td></tr>`).join('')
      ||'<tr><td colspan="6" class="empty">Nothing waiting. New requests show up here and in Telegram.</td></tr>');
    wire(pend);
    const rules=document.getElementById('eg_rules');
    rules.innerHTML='<tr><th class="l">connection</th><th>rule</th><th>expires</th><th>by</th><th></th></tr>'
      +(d.rules.map(r=>`<tr><td>${dest(r)}</td><td>${pill(r.action)}</td>`
        +`<td>${r.expires_at?new Date(r.expires_at).toLocaleTimeString():'never'}</td><td class="mut">${esc(r.created_by)}</td>`
        +`<td><button class="bad" data-revoke="${r.id}" ${unlocked?'':'disabled title="Unlock above first"'}>Revoke</button></td></tr>`).join('')
      ||'<tr><td colspan="5" class="empty">None active. 15-minute approvals drop off when they expire; renew them from History.</td></tr>');
    wire(rules);
    document.getElementById('eg_policy').innerHTML='<tr><th class="l">connection</th><th>rule</th></tr>'
      +(d.policy_rules.map(r=>`<tr><td>${dest(r)}${r.allow_private?' <span class="mut">(private ok)</span>':''}</td><td>${pill(r.action)}</td></tr>`).join('')
      ||'<tr><td colspan="2" class="empty">No rules in policy.yaml.</td></tr>');
    document.getElementById('eg_alerts').innerHTML=d.alerts.map(a=>`<div class="alert">${esc(a.component)} ${esc(a.kind)}: ${esc(a.detail)} <span class="mut">(${ago(a.ts)} ago)</span></div>`).join('');
  }catch(e){console.error(e);}
}

const EH_LIMIT=50; let ehOffset=0;
function ehDecision(r){
  if(r.status==='blocked')return r.denied_by_rule
    ?'<span class="mut">denied by an approver (revoke it above)</span>'
    :'<span class="mut">hard-blocked by the deny feed, a policy.yaml deny, or because it&rsquo;s a LAN address (only an allow_private rule in policy.yaml opens those); no approval can lift it</span>';
  if(r.status==='pending')return decideBtns(r.id);
  let s='<span class="mut">'+esc(r.decided_by||'')+(r.decided_at?' · '+new Date(r.decided_at).toLocaleString():'')+'</span>';
  if(r.rule_action)s+='<br>'+pill(r.rule_action)+' '+(r.rule_expires_at?'until '+new Date(r.rule_expires_at).toLocaleString():'always')+(r.rule_active?'':' <span class="mut">(expired)</span>');
  if(!r.rule_active)s+='<div style="margin-top:6px">'+decideBtns(r.id)+'</div>';
  return s;
}
async function refreshHistory(){
  try{
    const p=new URLSearchParams({limit:EH_LIMIT,offset:ehOffset});
    for(const [k,id] of [['status','eh_status'],['source','eh_source'],['q','eh_q']]){const v=document.getElementById(id).value.trim();if(v)p.set(k,v);}
    const d=await (await fetch('/api/egress/history?'+p)).json();
    document.getElementById('eh_page').textContent=d.total?`${d.offset+1}–${d.offset+d.rows.length} of ${d.total}`:'none';
    const t=document.getElementById('eh_table');
    t.innerHTML='<tr><th>#</th><th>last attempt</th><th class="l">connection</th><th>status</th><th class="l">justification &amp; context</th><th class="l">decision</th><th>tries</th></tr>'
      +(d.rows.map(r=>`<tr><td>${r.id}</td><td class="mut">${new Date(r.last_attempt).toLocaleString()}</td>`
        +`<td class="l">${dest(r)}</td><td>${pill(r.status)}</td>`
        +`<td class="why">${egProv(r)}</td><td class="l">${ehDecision(r)}</td><td>${r.attempts}</td></tr>`).join('')
      ||'<tr><td colspan="7" class="empty">No matching requests.</td></tr>');
    wire(t);
  }catch(e){console.error(e);}
}
document.getElementById('eh_prev').onclick=()=>{ehOffset=Math.max(0,ehOffset-EH_LIMIT);refreshHistory();};
document.getElementById('eh_next').onclick=()=>{ehOffset+=EH_LIMIT;refreshHistory();};
for(const id of ['eh_status','eh_source'])document.getElementById(id).onchange=()=>{ehOffset=0;refreshHistory();};
let ehT; document.getElementById('eh_q').oninput=()=>{clearTimeout(ehT);ehT=setTimeout(()=>{ehOffset=0;refreshHistory();},300);};

function showTab(){
  const want=location.hash.slice(1), tabs=[...document.querySelectorAll('nav.tabs a')].map(a=>a.dataset.tab);
  const t=tabs.includes(want)?want:'overview';
  document.querySelectorAll('main[data-tab]').forEach(m=>m.hidden=m.dataset.tab!==t);
  document.querySelectorAll('nav.tabs a').forEach(a=>a.classList.toggle('on',a.dataset.tab===t));
}
window.addEventListener('hashchange',showTab); showTab();
renderLock(); tryUnlock(tok);
setInterval(refreshEgress, 3000); setInterval(refreshHistory, 10000);
</script>
</body></html>
"""
