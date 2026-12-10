# AGENTS.md

## Tests
- Agent (all, real deps): `cd agent && uv run -p 3.12 --with-requirements requirements.txt --with pytest pytest -q tests`
- Most agent tests are stdlib-only: `cd agent && uv run -p 3.12 --with httpx python tests/test_russian.py`
- Voice service: `cd voice && python3 tests/test_split.py`
- System python is 3.9; use `uv run -p 3.12`. No Node toolchain.

## Layout notes
- Scheduled "special" jobs use sentinel prompts (`practice.SENTINEL`, `russian.SENTINEL`, `russian.GRADE`) handled in `scheduler._fire`.
- New tables: add `ensure_table` + DDL, call it in `core.build_app_context`, cover it in `tests/test_ddl.py`.
- Optional services use compose profiles (`qdrant`, `voice`); enable via `COMPOSE_PROFILES` in `.env`.
- Egress: `egress/` (enforcer proxy + edge forwarder, own image; tests `cd egress && uv run -p 3.12 --with pyyaml python tests/test_enforcer.py`), agent side in `agent/app/egress.py` (tables `egress_request`, `egress_rule`, `egress_alert`, `egress_heartbeat`, `egress_mode`; enforcer DB role via `ensure_role`). Open mode (`/egress open`, dashboard) allows anything not denied and logs hits as `status='seen'` for whitelisting. Outbound tool calls must append `egress.notes_since(...)`. Dashboard tests: `cd dashboard && uv run -p 3.12 --with-requirements requirements.txt --with httpx python tests/test_egress.py`.
- Reflection/feedback lives in `agent/app/reflect.py` (tables `turn_log`, `feedback`, `reflection_log`); `[[reflect]]` jobs run `reflect.run` directly (no agent turn). Tests: `tests/test_reflect.py`.
