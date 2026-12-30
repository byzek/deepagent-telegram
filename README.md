# deepagent-telegram

A self-hosted [Deep Agent](https://docs.langchain.com/oss/python/deepagents/going-to-production)
you talk to over **Telegram and/or Discord**, running entirely in Docker Compose
against your **private OpenAI-compatible LLM**. It has persistent per-user memory
and skills with **semantic (vector) recall**, a **swappable memory backend**
(pgvector / Qdrant / in-memory), private web search via **SearXNG** (with a
**Brave Search API** fallback), an isolated **sandbox** for running code, and a
**local metrics dashboard**.

No LangSmith cloud, no public inbound ports, no Node.js.

---

## Why this shape (and one honest caveat)

The linked LangChain doc pushes their **managed cloud** (LangSmith Deployments)
as the "recommended path" — it hands you threads, a checkpointer, and a store for
free. This project deliberately does **not** use it: everything is self-hosted so
your data and your private model never leave your box. The trade-off is that the
persistence, messaging, search, and sandbox glue that the cloud would provide is
implemented here as ~500 lines of code and a compose file. It's straightforward,
but it's yours to run and maintain.

Design decisions baked in (and why):

| Area | Choice | Rationale |
|---|---|---|
| Messaging | **Telegram + Discord**, long-polling / gateway | Free, no business account, pure-Python, no public HTTPS/TLS needed on day one. Each platform is one swappable module; run either or both. |
| LLM | OpenAI-compatible at `host.docker.internal:8080` | Your private deployment. (`host.docker.local`, which you wrote, isn't a real Docker DNS name.) |
| Persistence | **Postgres** checkpointer + store | Durable conversations + cross-thread memory/skills that survive restarts. |
| Semantic memory | **pgvector** default (swappable) | Vector recall of memories/skills. pgvector reuses Postgres you already run; see [Memory backends](#memory-backends--semantic-search). |
| Memory scope | **Per user, platform-qualified**, allowlist-gated | Each authorized user gets private memory/skills (`telegram:123` ≠ `discord:123`); everyone else is ignored. |
| Observability | **Local dashboard** on `127.0.0.1:8899` | Per-user / per-backend prompts, tokens, tokens/sec + container network. |
| Search | **SearXNG** primary, **Brave API** fallback | SearXNG is private but gets rate-limited/CAPTCHA'd upstream; the Brave API is CAPTCHA-proof. |
| CAPTCHA | Brave API + optional Tor | See [CAPTCHA / rate-limit handling](#captcha--rate-limit-handling). |
| Code exec | Isolated **sandbox** container | Non-root, no host access, resource-limited; the agent never runs code in its own process. |

---

## Architecture

```
                     ┌──────────────┐
   Telegram  <──────►│    agent     │  Deep Agent + Telegram bot (long-polling)
   (you)             │  (no ports)  │
                     └──┬───┬───┬───┘
                        │   │   │
   your private LLM ◄───┘   │   │        (http://host.docker.internal:8080/v1)
                            │   │
              ┌─────────────┘   └─────────────┐
              ▼                               ▼
       ┌────────────┐                  ┌────────────┐
       │  postgres  │  checkpointer    │  sandbox   │  isolated shell/code exec
       │            │  + store (memory)│            │  (/workspace persists)
       └────────────┘                  └────────────┘
              ▲
        ┌─────┴─────┐        ┌────────┐        ┌──────┐
        │  searxng  │◄──────►│ valkey │        │ tor  │ (optional SOCKS proxy)
        │  (search) │        │(cache) │        └──────┘
        └───────────┘        └────────┘
```

Every service network is `internal` (no route out). Outbound traffic from the
agent, sandbox, SearXNG and voice goes through the **`enforcer`** egress proxy,
which denies by default; see [Egress](#egress-deny-by-default-human-approval).
The `edge` forwarder publishes the dashboard (`127.0.0.1:8899`) and the SearXNG
debug UI (`127.0.0.1:8888`); nothing else has host ports. The agent has **no
inbound ports**: it reaches Telegram outbound via long-polling.

---

## Repository layout

```
deepagent-telegram/
├── docker-compose.yml          # the whole stack
├── .env.example                # copy to .env and fill in
├── Makefile                    # make up / logs / secrets / ...
├── README.md
├── agent/                      # the brain
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── seed/                   # starter skills + memories (copied into image)
│   │   ├── memories/instructions.md
│   │   └── skills/*.md
│   └── app/
│       ├── main.py             # entrypoint: builds runtime, starts adapters
│       ├── core.py             # assembles persistence + memory + agent + metrics
│       ├── config.py           # all env vars resolved here
│       ├── persistence.py      # Postgres pool + checkpointer
│       ├── embeddings.py       # OpenAI-compatible embeddings client
│       ├── memory/             # SWAPPABLE memory backend
│       │   ├── __init__.py     #   factory: pgvector | qdrant | inmemory
│       │   └── qdrant_store.py #   custom LangGraph BaseStore for Qdrant
│       ├── agent.py            # Deep Agent construction (model, backend, tools)
│       ├── prompt.py           # system prompt
│       ├── seed.py             # idempotent per-user seeding
│       ├── threads.py          # per-chat conversation tracking (Postgres)
│       ├── metrics.py          # LLM token/speed callback + network sampler
│       ├── tools/
│       │   ├── search.py       # web_search (SearXNG) + brave_search
│       │   ├── sandbox.py      # execute -> sandbox service
│       │   └── memory.py       # search_memory / search_skills (semantic)
│       └── messaging/
│           ├── dispatch.py     # transport-agnostic turn handling + metrics
│           ├── telegram_adapter.py
│           └── discord_adapter.py    # add/replace adapters here
├── dashboard/                  # local metrics UI (FastAPI, no Node)
│   ├── Dockerfile
│   ├── requirements.txt
│   └── app.py
├── voice/                      # optional STT (faster-whisper) + TTS (Piper)
├── sandbox/                    # isolated code execution
│   ├── Dockerfile
│   └── exec_server.py          # tiny token-gated exec service (stdlib only)
└── searxng/
    └── settings.yml            # SearXNG config
```

---

## Prerequisites

- Docker + Docker Compose v2 (`docker compose`, not `docker-compose`).
- Your private LLM reachable from the host at `http://host.docker.internal:8080/v1`
  (OpenAI-compatible: `GET /v1/models`, `POST /v1/chat/completions`).
- A Telegram account.

---

## Setup (first run)

### 1. Create a Telegram bot
1. Open Telegram, talk to [`@BotFather`](https://t.me/BotFather).
2. `/newbot`, follow prompts, copy the **bot token**.
3. Get your **numeric user id** from [`@userinfobot`](https://t.me/userinfobot).

### 2. Configure `.env`
```bash
cd deepagent-telegram
cp .env.example .env
make secrets   # prints fresh SEARXNG_SECRET + SANDBOX_TOKEN to paste in
```
Now edit `.env` and set at minimum:

| Variable | What to put |
|---|---|
| `LLM_MODEL` | **The model id your endpoint serves** (you didn't specify one). Check `GET /v1/models`. |
| `LLM_API_KEY` | Your endpoint's key, or leave blank if it needs none. |
| `EMBEDDINGS_MODEL` | **The embedding model your endpoint serves** (for semantic memory). |
| `EMBEDDINGS_DIMS` | That model's output dimension (e.g. 1536). Must match exactly. |
| `TELEGRAM_BOT_TOKEN` | From BotFather. |
| `ALLOWED_TELEGRAM_USER_IDS` | Your numeric id(s), comma-separated. |
| `POSTGRES_PASSWORD` | A strong password. |
| `SEARXNG_SECRET` | From `make secrets`. |
| `SANDBOX_TOKEN` | From `make secrets`. |
| `BRAVE_API_KEY` | Optional but recommended — enables the CAPTCHA-proof fallback. |
| Discord (optional) | See [Discord setup](#discord-setup) for `DISCORD_BOT_TOKEN` + `ALLOWED_DISCORD_USER_IDS`. |

### 3. Verify (recommended)
Before wiring a bot, run the readiness self-check. It boots Postgres + sandbox +
SearXNG and exercises the real dependencies — DB/tables, the memory store, an
**embeddings + semantic-recall round-trip**, sandbox exec, and LLM reachability —
without needing any messaging token:
```bash
make smoke
```
Every row should read `PASS` (the LLM row is a `WARN`-only reachability probe).
Fix any `FAIL` before continuing. The check starts its dependencies and leaves
them running — `make down` to stop, or just continue to `make up`. The Makefile
reads `MEMORY_BACKEND` from your `.env` and auto-handles the rest: if you set
`MEMORY_BACKEND=qdrant`, `make smoke`/`make up` enable the Qdrant profile and
start the container for you (and tell you they're doing it). If Qdrant is ever
unreachable, the failing row prints the exact command to fix it.

### 4. Launch
```bash
make up          # builds images and starts everything
make logs-agent  # watch it come online
```
When you see `Started adapters: [...]`, message your bot. Try: `/start`, then
"search the web for the latest on X and summarize." Open the metrics dashboard at
**http://127.0.0.1:8899**.

---

## Everyday use

Send the bot normal messages. Built-in commands:

- `/start` — greeting
- `/help` — capabilities
- `/whoami` — shows your Telegram id and whether you're authorized
- `/reset` — start a fresh conversation (clears short-term context; your
  long-term memory and skills are kept)
- `deliberate <question>` (or `/deliberate`, Discord `!deliberate`): best-of-N
  answer. The agent gathers facts with its tools, then generates `DELIBERATE_N`
  (default 5) independent answers in parallel at `DELIBERATE_TEMPERATURE` and a
  judge call picks the best. Costs about N+1 generations, which is free on your
  own GPU.
- `/practice on|off|now|status` (Discord `!practice ...`): practice mode. When
  on, the agent runs daily at `PRACTICE_AT` (every `PRACTICE_EVERY_MINUTES`). It
  picks its least-recently practiced skill, invents a realistic task, does it in
  `/workspace/practice/`, fixes the skill if it was wrong or vague, logs to
  `/workspace/practice/log.md`, and sends you a short report. Each run uses its
  own thread, so your chat history stays clean.
- **Voice notes** (needs the [voice service](#voice-notes--russian-practice)):
  send a voice note and the bot transcribes it locally, answers, and replies
  with a voice note (plus the text, unless `VOICE_TRANSCRIPTS=false`).
- `/russian on|off|now|stop|status`: spoken Russian practice. See
  [Voice notes & Russian practice](#voice-notes--russian-practice).

Make targets:

```bash
make up          # start / update
make logs        # tail all logs
make logs-agent  # tail agent only
make restart     # rebuild + restart agent after editing code or the prompt
make ps          # status
make down        # stop (keeps data)
make nuke        # DESTRUCTIVE: stop + delete all volumes/data
make psql        # open a psql shell on the store
make search-test # verify SearXNG returns JSON
make stats       # curl the dashboard stats JSON
make up-qdrant   # start using the Qdrant memory backend
make smoke       # readiness self-check (no bot needed)
```

Backend images are built with **[uv](https://docs.astral.sh/uv/)** (fast,
reproducible, Node-free) — no manual venv or pip steps required.

Dashboard: **http://127.0.0.1:8899** (also `make dashboard`).

---

## Voice notes & Russian practice

An optional `voice` container (compose profile `voice`) adds local speech:
**faster-whisper** (`large-v3-turbo`, handles Russian/English code-switching)
for speech-to-text and **Piper** (one Russian + one English voice) for
text-to-speech. Audio never leaves your box. Telegram bots can't place or take
calls, so the conversation happens over **voice notes**.

Enable it in `.env`, then `make up`:

```bash
COMPOSE_PROFILES=voice
VOICE_URL=http://voice:8000
VOICE_TOKEN=<make secrets>
```

First boot downloads the Whisper model (~1.6 GB) into the `voice_models`
volume; watch `make logs-voice`. Budget ~3 GB RAM. On a slow CPU set
`WHISPER_MODEL=small`.

**`/russian`** (Telegram):

- `on` schedules a daily session at `RUSSIAN_AT`; `now` starts one right away;
  `off` cancels the schedule; `status` shows the schedule and flashcard counts.
- The bot opens with a voice note: a quick quiz on due flashcards, then a
  short roleplay (topic rotates daily). Reply with voice notes (typing works
  too). While a session is active every reply is spoken, at `RUSSIAN_SPEED`.
- Switch to English any time ("how do I say *I'm hedging my bets*?"): it
  explains, drills it, and saves a flashcard.
- `stop` (or `RUSSIAN_IDLE_MINUTES` of silence, then your next message) ends
  the session. A background job grades the transcript, reschedules the quizzed
  cards (SM-2 spaced repetition), adds cards for your mistakes, and sends a
  short text summary.

Sessions run in their own thread, so your normal chat history stays clean.
Cards live in the `russian_cards` table (`make psql`). Grading is based on the
Whisper transcript, so it judges words and grammar, not accent.

---

## How persistence works (memory & skills)

Two Postgres-backed layers, both created automatically on first boot:

1. **Checkpointer** — conversation state per `thread_id` (`tg:<chat>:<epoch>`).
   Follow-ups continue the same thread; `/reset` rotates the epoch.
2. **Store** — cross-thread long-term data, namespaced **per user**:
   - `/memories/` → store namespace `("memories", <user_id>)`
   - `/skills/`   → store namespace `("skills", <user_id>)`

The agent reads `/memories/instructions.md` at the start of each conversation and
can write updates back. Skills are reusable playbooks under `/skills/`. On
startup, the files in `agent/seed/` are seeded into **each allowed user's**
namespace **idempotently** — existing files are never overwritten, so user edits
persist across restarts and image rebuilds.

Data lives in the `pgdata` Docker volume. It survives `make down`; only `make
nuke` deletes it.

To add or change starter skills, edit files under `agent/seed/skills/`, then
`make restart`. (New seed files appear for users who don't already have one with
that name.)

---

## CAPTCHA / rate-limit handling

You asked for "both" — here's what's wired and why.

**1. Brave Search API (the real answer).** Set `BRAVE_API_KEY` and the agent gets
a `brave_search` tool. It's a proper API, so it never sees a CAPTCHA. The system
prompt tells the agent to try SearXNG first and fall back to Brave when SearXNG is
empty or rate-limited. This is the reliable path — prefer it.

**2. Tor proxy (situational, off by default).** A `tor` container is included
behind the `tor` compose profile. It needs raw connections to Tor relays, which
the egress enforcer doesn't carry, so it can't reach the network in this setup;
SearXNG's `outgoing.proxies` points at the enforcer instead.

> Honest caveat: routing **all** engines through Tor usually makes things *worse*
> — Google/Bing actively block Tor exit nodes, producing more CAPTCHAs and fewer
> results. Tor only helps when **your own IP** is what's blocked. For everyday
> CAPTCHA avoidance, use the Brave fallback. Tor is there for the specific case
> where you need to change your apparent source IP.

Other levers in `searxng/settings.yml`: enable/disable specific engines, and
`server.limiter: false` (already set) so the instance never throttles the agent.

---

## Sandbox (code execution)

The `execute` tool runs shell commands in the `sandbox` container, working
directory `/workspace` (persisted in the `sandbox_workspace` volume). It's
locked down: non-root, `cap_drop: ALL`, `no-new-privileges`, read-only root
filesystem (writable `/workspace` + tmpfs `/tmp`), and CPU/memory/pids limits.

- Python package installs: `pip install --user <pkg>` (unprivileged; no apt at
  runtime). `git`, `curl`, `jq` are preinstalled.
- To add system packages, edit `sandbox/Dockerfile` and rebuild.
- The exec service is gated by `SANDBOX_TOKEN`, so only the agent can call it.

This is by design an execution endpoint — the *container* is the security
boundary. Keep it on the internal network (it is) and keep the token secret.

The sandbox sits on its own network with only the agent and the enforcer, so it
can't reach Postgres or the other services. Its network access needs approval
(next section).

---

## Egress: deny by default, human approval

Nothing in the stack can open a connection to the internet or your LAN except
the `enforcer` container, an HTTP proxy that every other service is pointed at
(`HTTPS_PROXY`, SearXNG's `outgoing.proxies`). Every service network is
`internal: true`, so a tool that ignores the proxy (or raw TCP/UDP, DNS, ssh)
just fails: there's no route.

For each connection the enforcer checks, in order:

1. `egress/denyfeed.yaml` (baked into the image): paste sites, file drops,
   webhook catchers, tunnels, OAST hosts, `.onion`. Can never be approved.
2. `deny:` rules in `egress/rules/policy.yaml`, then human denials.
3. `allow:` rules in `policy.yaml` (reloaded on save). Kept to what approvals
   can't do: the Telegram API approvals arrive through, the host LLM
   (`allow_private`), and hard denies.
4. Human approvals: "Allow 15 min" or "Allow always". Everything else lives
   here, including SearXNG's engines.
5. Anything else is refused and logged as a pending request.

When a sandbox command, search or outbound tool hits a refusal, the agent sees
an `[egress] BLOCKED <source> <host>:<port> (request #N)` note and must call
`request_network_access` with a justification. You get a Telegram DM (to
`EGRESS_APPROVER_IDS`, default: everyone in `ALLOWED_TELEGRAM_USER_IDS`) with
the justification, your last message, the command that triggered it, and a
warning when untrusted content (search results, downloads) entered the turn
first. Buttons: Allow 15 min / Allow always / Deny. Requests nobody justified
(service-originated, e.g. SearXNG engines or the voice model download) are
sent after 90 seconds. A voice note that fails because the voice service was
blocked is handed to the agent to justify.

The dashboard's **Egress** tab shows the same requests, approvals (with
revoke), the `policy.yaml` rules, enforcer health, and a searchable history
where expired or revoked decisions can be made again. Acting there needs
`DASHBOARD_TOKEN` entered in the tab.

Approve ahead of time (bootstrap or `allow_private` only) by adding a rule to
`egress/rules/policy.yaml`:

```yaml
allow:
  - {source: sandbox, host: nas.lan, ports: [445], allow_private: true}
deny:
  - {source: "*", host: "*.doubleclick.net"}
```

**Lockdown** (`EGRESS_LOCKDOWN=true` in `.env`, then `make up`): the only
destinations left are the `allow_private` hosts in `policy.yaml` (which must
resolve to private addresses) and, for the agent alone, `api.telegram.org`.
Approvals, "Allow always" rules and open mode are ignored, and the bot only
talks in private chats with `ALLOWED_TELEGRAM_USER_IDS`: no groups, and no
`/whoami` for strangers. Web search, 1Password lookups (so `save_to_share`),
skill installs, image generation and model downloads stop working.

Setup: `make secrets` prints `EGRESS_ENFORCER_DB_PASSWORD` (required; the agent
creates the enforcer's Postgres role with it) and `DASHBOARD_TOKEN`.

Limits worth knowing:

- Decisions are per host and port, not per URL: HTTPS is tunneled, so the
  enforcer sees the host name, not the path.
- An approved host can still be used to send data out. Uploads to a host
  approved in the last 24 hours are cut off after `EGRESS_UPLOAD_CAP` bytes (10
  MB), and approvals never reach private/LAN addresses (only YAML
  `allow_private` rules do).
- Services are identified by their Docker DNS name. One-off containers
  (`docker compose run`) aren't recognized and are refused.
- Docker's embedded DNS on internal networks doesn't forward external lookups
  (verified with a packet capture on Docker 29), so DNS isn't a side channel.
- The enforcer's DB role can log attempts and read rules, but can't approve
  anything or read other tables.
- Changing a `*_SUBNET` setting needs `make down && make up`.

---

## Memory backends & semantic search

Every conversation can recall relevant past memories/skills **by meaning**, not
just by filename. The agent gets two extra tools — `search_memory(query)` and
`search_skills(query)` — that run a vector similarity search over the current
user's namespace. Writes to `/memories/` and `/skills/` are embedded
automatically; retrieval is ranked by cosine similarity.

Embeddings come from your private endpoint's `/v1/embeddings` by default. Set
these in `.env`:

- `EMBEDDINGS_MODEL` — the embedding model your endpoint serves.
- `EMBEDDINGS_DIMS` — its output dimensionality (must match exactly:
  `text-embedding-3-small`=1536, `bge-base`=768, `e5-large`=1024, …).

### Choosing a backend (and why pgvector is the default)

Set `MEMORY_BACKEND` in `.env`. Options:

| Backend | Persistent | Extra infra | Best for |
|---|---|---|---|
| `pgvector` **(default)** | Yes | None (reuses Postgres) | Almost everyone. |
| `qdrant` | Yes | +1 container | Heavy metadata-filtered / very large ANN workloads. |
| `inmemory` | **No** | None | Local dev / testing only. |

The 2026 consensus (and the benchmarks) landed on **pgvector as the default**
for self-hosted agent memory: you already run Postgres here, so it adds *zero*
new infrastructure, keeps embeddings transactionally consistent with the rest of
your data, uses the same backups/monitoring/credentials, and comfortably handles
tens of millions of vectors — which is orders of magnitude beyond what per-user
agent memory needs. Qdrant (Rust, dedicated) wins when filtered search or
horizontal sharding at 1M+ vectors is the *core* workload, at the cost of running
and syncing a second datastore. Chroma is prototyping-only and deliberately not
included. Rule of thumb: **stay on pgvector until a filtering/scale requirement
forces you off it.**

### Swapping

```bash
# pgvector (default) — nothing special
MEMORY_BACKEND=pgvector    # in .env
make restart

# Qdrant — the Makefile starts the optional container for you
MEMORY_BACKEND=qdrant      # in .env
make restart               # detects qdrant, enables its profile, starts it

# InMemory (dev)
MEMORY_BACKEND=inmemory    # in .env
make restart
```

Backends are independent stores. Switching backends does **not** migrate
existing memories — each backend holds its own copy (seeds are re-created on
first boot of a new backend). The dashboard's "per memory backend" panel lets you
compare them (e.g. how much a backend inflates prompt tokens via retrieved
context).

## Discord setup

1. [Discord Developer Portal](https://discord.com/developers/applications) → New
   Application → Bot → copy the **token** → `DISCORD_BOT_TOKEN`.
2. Under the bot settings, enable the **Message Content Intent** (privileged) —
   required for the bot to read message text.
3. Invite the bot to your server (OAuth2 URL, `bot` scope) **or** just DM it.
4. Put your numeric Discord user id(s) in `ALLOWED_DISCORD_USER_IDS` (enable
   Developer Mode in Discord → right-click yourself → Copy User ID).
5. `make restart`.

Behavior: the bot replies to allowlisted users in **DMs**, and in servers only
when **@mentioned**. Commands: `!reset`, `!whoami`, `!help`.

Run one or both platforms via `MESSAGING_PLATFORMS` (blank = auto-enable any
platform whose token is set). User memory is platform-qualified, so the same
person on Telegram and Discord has separate memory unless you deliberately share.

## Dashboard

A metrics UI at **http://127.0.0.1:8899** (published by `edge`; set
`DASHBOARD_BIND=0.0.0.0` for LAN access, plain HTTP). It's read-only except for
egress approvals, which need `DASHBOARD_TOKEN`. It shows:

- **Savings vs cloud**: prices your actual local token volume against a cloud
  model you'd otherwise pay for, and reports the cost you avoided. Tune the
  comparison with `CLOUD_COMPARE_MODEL`, `CLOUD_INPUT_PER_1M`,
  `CLOUD_OUTPUT_PER_1M` (defaults track a GPT-4o-class model). Honest framing:
  local compute is treated as ~free (electricity you're already paying), so
  "savings" = the cloud bill you didn't get.
- **Usage over time**: a 30-day chart of daily prompt/completion tokens (stacked
  bars) and prompts/day, so you can see trends, not just lifetime totals.
- **Per user** and **per memory backend** and **per model**: prompt count,
  prompt/completion/total tokens, average tokens/sec, avg tokens/prompt, and the
  cloud cost that volume would have incurred.
- **Network**: the agent container's bytes + packets rx/tx, both totals (since
  container start) and current per-second rates, with a live sparkline.

Honest limitation you accepted: network is **container-level, not per-user**.
Packets aren't tagged with which user caused them, and attributing them would
require mounting the Docker socket (a security no-go, per the project rules). So
token/prompt/speed metrics are per-user and per-backend; network is a single
whole-container panel. The agent samples `/proc/net/dev` every
`NET_SAMPLE_INTERVAL` seconds into Postgres; the dashboard only reads the DB (no
privileged access).

How tokens/sec is measured: a per-turn callback sums *pure generation time* and
completion tokens across every model call in the turn (main agent, tool loop, and
subagents), so the rate reflects generation speed, not wall-clock including tool
time. Requires your endpoint to return `usage` (most OpenAI-compatible servers
do); if it doesn't, token counts read as 0 but everything else still works.

### Connections panel

Every `NET_SAMPLE_INTERVAL` seconds the agent reads the kernel socket tables
(`/proc/net/tcp*`, `/proc/net/udp*`) of its own container and of the sandbox
(via the exec API, with no Docker socket and no extra privileges). As in
ntopng's service map, raw connections are folded into services (source,
direction, peer, port), and each is upserted with first/last seen, samples,
peak concurrency and open-now count. Storage grows with distinct peers, not with
traffic. Peers are named from compose service names, then reverse DNS.

The panel draws a Hubble-style graph: sources on the left, peers on the right,
line width = how often it was seen, bright = open now, colored internal / host
(LLM) / external. Hover a node to isolate its edges. Below the graph is an
ntopng-style table. Switch between 1h/24h/72h and filter by kind.
The agent can query the same data with its `network_connections` tool (see the
`network-audit` skill).

Limits: very short-lived connections can be missed between samples, though
closed TCP sockets linger in TIME_WAIT for ~60s, so most are caught. SearXNG's
upstream engine traffic happens in its own container and isn't tracked.

### Tools & skills panels

The dashboard also lists every tool and skill, split by where it came from:

- **Baked-in tools**: the deepagents harness built-ins plus the Python tools in
  `agent/app/tools/`.
- **Developed tools**: runnable scripts the agent has installed or written in the
  sandbox under `/workspace/skills/<name>/` and `/workspace/tools/`.
- **Skills** (per user): `baked` (shipped in `agent/seed/skills/`, unchanged),
  `modified` (seed the agent edited), `learned` (acquired since start),
  `deleted` (seed the agent removed).

The agent snapshots this into Postgres every `CATALOG_INTERVAL` seconds, so it
works with every memory backend and the dashboard stays read-only.

## New instance: keep skills, wipe memory

Use this to deploy the agent for someone else. They get every skill (playbooks
and sandbox code), but none of your memories, conversations, or metrics.

1. Clone this repo into a new directory, e.g. `../deepagent-alice`.
2. From **this** (running) instance, export a user's skills into it:
   ```bash
   make export-skills USER_ID=telegram:123456 DEST=../deepagent-alice
   ```
   This writes `skills/*.md` and `workspace/...` (sandbox code) into
   `../deepagent-alice/agent/seed/`. `memories/instructions.md` stays the stock
   one, so nothing personal is copied.
3. In the new directory, `cp .env.example .env`, then set a **new bot token**
   (a bot can only long-poll from one process), the new person's
   `ALLOWED_*_USER_IDS`, and fresh secrets from `make secrets`. If it runs on the
   same host as yours, also set `COMPOSE_PROJECT_NAME`, `DASHBOARD_PORT`, and
   `SEARXNG_PORT` to new values so containers and volumes don't collide.
4. `make up`. On first boot the exported skills are seeded for every allowed
   user and the code is restored into the sandbox. Seeding never overwrites
   existing files.

Notes: skills you deleted from the original seed set are still present in the
new checkout's seed directory, so delete them there if you don't want them.
Memory is wiped because the new instance starts with new volumes. Don't copy
`pgdata`.

## Swapping the messaging platform

Everything except `agent/app/messaging/telegram_adapter.py` is
transport-agnostic. To move to Signal, Discord, or Slack, write a replacement
adapter that:
1. Authorizes senders against `settings.allowed_user_ids`.
2. Derives a stable `thread_id` per conversation and a `user_id` per person.
3. Calls `agent.ainvoke({"messages": [...]}, config=..., context=Context(user_id=...))`.
4. Sends `result["messages"][-1].content` back (chunked to the platform limit).

Pure-Python options that respect the no-Node constraint: Signal via `signal-cli`
(JVM daemon), Discord via `discord.py`, Slack via `slack_bolt` (Socket Mode, no
public URL). Ask and I'll generate the adapter + compose changes.

---

## Configuration reference

All variables live in `.env` (see `.env.example` for the annotated list).
Highlights:

- **LLM**: `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_TEMPERATURE`,
  `LLM_MAX_TOKENS`, `LLM_STREAM_IDLE_TIMEOUT`, `LLM_HARD_TIMEOUT`.
- **Telegram**: `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_IDS`.
- **Postgres**: `POSTGRES_HOST/PORT/DB/USER/PASSWORD` (compose derives
  `DATABASE_URL`).
- **Search**: `SEARXNG_URL`, `SEARXNG_SECRET`, `BRAVE_API_KEY`.
- **Sandbox**: `SANDBOX_URL`, `SANDBOX_TOKEN`, `SANDBOX_TIMEOUT`.
- **Voice**: `COMPOSE_PROFILES=voice`, `VOICE_URL`, `VOICE_TOKEN`,
  `WHISPER_MODEL`, `TTS_VOICE_RU/EN`, `VOICE_TRANSCRIPTS`.
- **Russian practice**: `RUSSIAN_AT`, `RUSSIAN_IDLE_MINUTES`,
  `RUSSIAN_REVIEW_CARDS`, `RUSSIAN_SPEED`.
- **Prompt**: `AGENT_SYSTEM_PROMPT` (optional full override), `AGENT_NAME`.

---

## Troubleshooting

**Agent exits with "Missing required configuration".** Fill in the required
`.env` values (bot token, allowed users, DB password, sandbox token).

**Bot doesn't respond.** Check `make logs-agent`. Confirm your id is in
`ALLOWED_TELEGRAM_USER_IDS` (`/whoami` shows it). Unauthorized users are silently
ignored by design.

**LLM connection errors.** From the host, `curl http://localhost:8080/v1/models`.
Inside the agent it's `host.docker.internal:8080`. On Linux this resolves via the
`host-gateway` mapping already in the compose file. If your server binds only to
`127.0.0.1`, make it listen on `0.0.0.0` so containers can reach it.

**`create_deep_agent() got an unexpected keyword argument 'checkpointer'`.**
Your installed `deepagents` is older than this code expects. `docker compose
build --no-cache agent` to pull the pinned range in `requirements.txt`, or bump
the pin. As a fallback, persistence can be attached at compile time instead —
open an issue/ask and I'll adjust `agent/app/agent.py`.

**SearXNG returns HTML, not JSON / 403.** Ensure `search.formats` includes
`json` (it does) and `server.limiter: false` (it is). `make search-test` should
print JSON.

**SearXNG secret not injected.** If your image build doesn't replace
`ultrasecretkey`, set `server.secret_key` in `searxng/settings.yml` directly to a
random 64-hex string and `make restart`.

**Sandbox "unauthorized".** `SANDBOX_TOKEN` must match between the `.env` (agent)
and the sandbox service — they read the same value, so just don't leave it blank.

**pgvector / "type vector does not exist".** The Postgres image must ship
pgvector — this stack uses `pgvector/pgvector:pg16` for that reason. If you
pointed it at a plain `postgres` image, semantic search will fail on setup.

**Embeddings errors / dimension mismatch.** `EMBEDDINGS_MODEL` must be a model
your endpoint actually serves at `/v1/embeddings`, and `EMBEDDINGS_DIMS` must
equal its output size. A wrong dimension surfaces as an insert/search error from
the vector store.

**Qdrant backend won't connect.** Start it: `docker compose --profile qdrant up
-d` (or `make up-qdrant`). It's not launched by default.

**Discord bot silent.** Enable the **Message Content Intent** in the Developer
Portal, confirm your id is in `ALLOWED_DISCORD_USER_IDS` (`!whoami`), and remember
it only replies in DMs or when @mentioned in servers.

**`ImportError: cannot import name 'ToolRuntime'`.** The semantic-search tools
import `ToolRuntime` from `langchain.tools` (per the deepagents docs). If your
installed versions moved it, `docker compose build --no-cache agent`; if it
persists, tell me your `deepagents`/`langchain` versions and I'll adjust the
import.

**Turns time out even though the model is still working.** Timeouts are
activity-based, not total-duration-based: the agent streams and only gives up if
the model goes *silent*. Two knobs, and you rarely touch either:
`LLM_STREAM_IDLE_TIMEOUT` (default 300s — max gap with no new output, which only
needs to cover time-to-first-token / prompt prefill, not total length) and
`LLM_HARD_TIMEOUT` (default 3600s — absolute per-turn ceiling). A slow box keeps
working as long as tokens flow; set either to `0` to disable it. The Telegram
adapter also keeps a live "typing…" indicator during long turns and retries
transient send failures, so slow-but-working turns no longer look dead.

**Dashboard empty.** It only has data after the agent has answered at least one
message (token rows) and run long enough to take two network samples.

---

## Security notes

- No secrets are committed; `.env` is gitignored. Rotate `SANDBOX_TOKEN`,
  `SEARXNG_SECRET`, and `POSTGRES_PASSWORD` before real use.
- The sandbox is a deliberate code-execution surface; it's unprivileged,
  network-internal, token-gated, and resource-capped. Don't publish its port.
- All outbound traffic is deny-by-default through the egress enforcer; see
  [Egress](#egress-deny-by-default-human-approval).
- Access is allowlist-only by Telegram user id. Long-polling means no inbound
  ports and no exposed webhook to secure.
- Per-user memory isolation prevents one user's stored notes from leaking into
  another's context.
