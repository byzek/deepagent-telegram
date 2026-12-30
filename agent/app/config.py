"""Centralized configuration read from environment variables.

Everything the app needs is resolved here once at import time so the rest of
the codebase never touches os.environ directly.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _split_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for chunk in raw.replace(" ", "").split(","):
        if not chunk:
            continue
        try:
            ids.add(int(chunk))
        except ValueError:
            raise ValueError(f"Expected numeric user id, got: {chunk!r}")
    return frozenset(ids)


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in raw.split(",") if x.strip())


def _flag(name: str) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if v not in ("", "0", "false", "no", "off", "1", "true", "yes", "on"):
        raise ValueError(f"{name} must be true or false, got {v!r}")
    return v in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # --- LLM -----------------------------------------------------------------
    llm_base_url: str = os.environ.get("LLM_BASE_URL", "http://host.docker.internal:8080/v1")
    llm_model: str = os.environ.get("LLM_MODEL", "local-model")
    llm_api_key: str = os.environ.get("LLM_API_KEY", "") or "not-needed"
    llm_temperature: float = float(os.environ.get("LLM_TEMPERATURE", "0.2"))
    llm_max_tokens: int = int(os.environ.get("LLM_MAX_TOKENS", "4096"))
    # Whether the model accepts image input. Off by default: a text-only server
    # 500s on image blocks (e.g. `read_file` on a .png), so they're replaced with
    # a text placeholder instead.
    llm_vision: bool = os.environ.get("LLM_VISION", "false").lower() in ("1", "true", "yes")
    # Timeouts are activity-based, not total-duration-based: the model streams,
    # and we only give up if it goes SILENT for too long. That way a slow box
    # keeps working as long as tokens (or prompt-prefill) are actually flowing,
    # and you don't have to retune a total timer per model / context size.
    #
    # llm_stream_idle_timeout: max seconds with NO new output before we bail.
    #   Only needs to cover the longest single silent gap (usually prompt
    #   prefill / time-to-first-token), NOT total generation length.
    # llm_hard_timeout: absolute ceiling for one whole turn, as a safety net.
    #   Set either to 0 to disable that limit.
    llm_stream_idle_timeout: float = float(os.environ.get("LLM_STREAM_IDLE_TIMEOUT", "300"))
    llm_hard_timeout: float = float(os.environ.get("LLM_HARD_TIMEOUT", "3600"))

    # --- Decider (small model that picks tools before each main-model call) --
    # Empty = disabled: the main model sees every tool. Endpoint/key default to
    # the main LLM's.
    llm_decider_model: str = os.environ.get("LLM_DECIDER_MODEL", "")
    llm_decider_base_url: str = (
        os.environ.get("LLM_DECIDER_BASE_URL")
        or os.environ.get("LLM_BASE_URL", "http://host.docker.internal:8080/v1")
    )
    llm_decider_api_key: str = (
        os.environ.get("LLM_DECIDER_API_KEY")
        or os.environ.get("LLM_API_KEY", "")
        or "not-needed"
    )
    # Total seconds per decision. Keep it short: on timeout the turn just
    # proceeds with every tool.
    llm_decider_timeout: float = float(os.environ.get("LLM_DECIDER_TIMEOUT", "30"))

    # --- Embeddings (for semantic memory) ------------------------------------
    # Default to the same private endpoint as the chat model.
    embeddings_base_url: str = (
        os.environ.get("EMBEDDINGS_BASE_URL")
        or os.environ.get("LLM_BASE_URL", "http://host.docker.internal:8080/v1")
    )
    embeddings_model: str = os.environ.get("EMBEDDINGS_MODEL", "text-embedding-3-small")
    embeddings_api_key: str = (
        os.environ.get("EMBEDDINGS_API_KEY")
        or os.environ.get("LLM_API_KEY", "")
        or "not-needed"
    )
    embeddings_dims: int = int(os.environ.get("EMBEDDINGS_DIMS", "1536"))

    # --- Memory backend ------------------------------------------------------
    # pgvector (default) | qdrant | inmemory
    memory_backend: str = os.environ.get("MEMORY_BACKEND", "pgvector").strip().lower()
    memory_search_limit: int = int(os.environ.get("MEMORY_SEARCH_LIMIT", "5"))
    qdrant_url: str = os.environ.get("QDRANT_URL", "http://qdrant:6333").rstrip("/")
    qdrant_collection: str = os.environ.get("QDRANT_COLLECTION", "agent_memory")

    # --- Messaging -----------------------------------------------------------
    # Comma list; empty = auto-enable any platform whose token is present.
    messaging_platforms: tuple[str, ...] = field(
        default_factory=lambda: _split_csv(os.environ.get("MESSAGING_PLATFORMS", ""))
    )
    telegram_bot_token: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    allowed_telegram_user_ids: frozenset[int] = field(
        default_factory=lambda: _split_ids(os.environ.get("ALLOWED_TELEGRAM_USER_IDS", ""))
    )
    discord_bot_token: str = os.environ.get("DISCORD_BOT_TOKEN", "")
    allowed_discord_user_ids: frozenset[int] = field(
        default_factory=lambda: _split_ids(os.environ.get("ALLOWED_DISCORD_USER_IDS", ""))
    )

    # --- Persistence ---------------------------------------------------------
    database_url: str = os.environ.get("DATABASE_URL", "")

    # --- Search --------------------------------------------------------------
    searxng_url: str = os.environ.get("SEARXNG_URL", "http://searxng:8080").rstrip("/")
    brave_api_key: str = os.environ.get("BRAVE_API_KEY", "")

    # --- Skills --------------------------------------------------------------
    # Optional: raises GitHub API rate limits (60->5000/hr) when installing
    # skills from repos. Not required for public repos at low volume.
    github_token: str = os.environ.get("GITHUB_TOKEN", "")

    # --- Image generation (Cloudflare Workers AI) ----------------------------
    # Both set => the `generate_image` tool is enabled. Free tier: 10k
    # neurons/day, resetting 00:00 UTC.
    cloudflare_account_id: str = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    cloudflare_api_token: str = os.environ.get("CLOUDFLARE_API_TOKEN", "")

    # --- Sandbox -------------------------------------------------------------
    sandbox_url: str = os.environ.get("SANDBOX_URL", "http://sandbox:8000").rstrip("/")
    sandbox_token: str = os.environ.get("SANDBOX_TOKEN", "")
    sandbox_timeout: int = int(os.environ.get("SANDBOX_TIMEOUT", "120"))

    # --- Egress (the `enforcer` proxy is the only way out) ------------------------
    # Set by compose on agent/sandbox/voice; empty = no proxy (local dev).
    egress_proxy: str = field(default_factory=lambda: os.environ.get("HTTPS_PROXY", ""))
    # Telegram users who get approval requests; default: everyone allowed to chat.
    egress_approver_ids: frozenset[int] = field(
        default_factory=lambda: _split_ids(
            os.environ.get("EGRESS_APPROVER_IDS") or os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "")
        )
    )
    # LAN + approved Telegram contacts only. The enforcer applies the network half;
    # the Telegram adapter refuses every other chat.
    egress_lockdown: bool = field(default_factory=lambda: _flag("EGRESS_LOCKDOWN"))
    # The agent creates the enforcer's least-privilege DB role with this password.
    egress_enforcer_db_password: str = os.environ.get("EGRESS_ENFORCER_DB_PASSWORD", "")

    # --- Metrics -------------------------------------------------------------
    net_sample_interval: float = float(os.environ.get("NET_SAMPLE_INTERVAL", "5"))
    catalog_interval: float = float(os.environ.get("CATALOG_INTERVAL", "60"))
    net_metrics_retention_hours: int = int(os.environ.get("NET_METRICS_RETENTION_HOURS", "72"))

    # --- Deliberate mode (best-of-N) ------------------------------------------
    deliberate_n: int = int(os.environ.get("DELIBERATE_N", "5"))
    deliberate_temperature: float = float(os.environ.get("DELIBERATE_TEMPERATURE", "0.9"))

    # --- Practice (nightly skill drills) -----------------------------------------
    practice_every_minutes: int = int(os.environ.get("PRACTICE_EVERY_MINUTES", "1440"))
    practice_at: str = os.environ.get("PRACTICE_AT", "03:00")

    # --- Reflection (learn from feedback, /reflect) ------------------------------
    reflect_every_minutes: int = int(os.environ.get("REFLECT_EVERY_MINUTES", "1440"))
    reflect_at: str = os.environ.get("REFLECT_AT", "04:00")
    reflect_recent_turns: int = int(os.environ.get("REFLECT_RECENT_TURNS", "20"))
    reflect_max_chars: int = int(os.environ.get("REFLECT_MAX_CHARS", "8000"))

    # --- Voice (optional `voice` service: Whisper STT + Piper TTS) ------------
    # Empty VOICE_URL = voice notes are politely declined and replies stay text.
    voice_url: str = os.environ.get("VOICE_URL", "").rstrip("/")
    voice_token: str = os.environ.get("VOICE_TOKEN", "")
    voice_timeout: float = float(os.environ.get("VOICE_TIMEOUT", "180"))
    # Also send the reply as text after the voice note (handy for reading along).
    voice_transcripts: bool = os.environ.get("VOICE_TRANSCRIPTS", "true").lower() in ("1", "true", "yes")
    # Telegram voice notes are capped here; longer replies go out as text only.
    voice_max_chars: int = int(os.environ.get("VOICE_MAX_CHARS", "1200"))

    # --- Document parsing (optional `parse` service: Nemotron 3.5 Parse) -------
    # Empty PARSE_URL = no parse_document tool.
    parse_url: str = os.environ.get("PARSE_URL", "").rstrip("/")
    parse_token: str = os.environ.get("PARSE_TOKEN", "")
    # One call parses up to 50 pages on CPU, so allow a long wait.
    parse_timeout: float = float(os.environ.get("PARSE_TIMEOUT", "3600"))
    parse_preview_chars: int = int(os.environ.get("PARSE_PREVIEW_CHARS", "6000"))

    # --- SMB share (save_to_share) -------------------------------------------
    # All three set = the tool exists. Credentials come from the 1Password item
    # (its `username` and `password` fields), read inside the sandbox.
    smb_server: str = os.environ.get("SMB_SERVER", "")
    smb_share: str = os.environ.get("SMB_SHARE", "")
    smb_dir: str = os.environ.get("SMB_DIR", "")
    smb_op_item: str = os.environ.get("SMB_OP_ITEM", "")

    # --- Russian conversation practice (/russian) --------------------------------
    russian_at: str = os.environ.get("RUSSIAN_AT", "08:00")
    russian_every_minutes: int = int(os.environ.get("RUSSIAN_EVERY_MINUTES", "1440"))
    # A session with no messages for this long ends (and gets graded) on the next message.
    russian_idle_minutes: int = int(os.environ.get("RUSSIAN_IDLE_MINUTES", "30"))
    russian_review_cards: int = int(os.environ.get("RUSSIAN_REVIEW_CARDS", "8"))
    # Speech speed for Russian sessions (1.0 = normal; 0.85 is easier to follow).
    russian_speed: float = float(os.environ.get("RUSSIAN_SPEED", "0.9"))

    # --- Scheduler -----------------------------------------------------------
    # IANA zone used for naive times the agent schedules ("08:00") and for
    # stepping recurring jobs in wall-clock time.
    scheduler_timezone: str = os.environ.get("SCHEDULER_TIMEZONE", "UTC")

    # --- Misc ----------------------------------------------------------------
    log_level: str = os.environ.get("LOG_LEVEL", "INFO").upper()
    agent_name: str = os.environ.get("AGENT_NAME", "deepagent")

    # --- Derived helpers -----------------------------------------------------
    def scheduler_tz(self) -> ZoneInfo:
        return ZoneInfo(self.scheduler_timezone)

    def enabled_platforms(self) -> list[str]:
        """Which chat platforms to start. Explicit list wins; otherwise any
        platform with a token configured is auto-enabled."""
        if self.messaging_platforms:
            return [p.lower() for p in self.messaging_platforms]
        auto: list[str] = []
        if self.telegram_bot_token:
            auto.append("telegram")
        if self.discord_bot_token:
            auto.append("discord")
        return auto

    def allowed_user_ids(self, platform: str) -> frozenset[int]:
        return {
            "telegram": self.allowed_telegram_user_ids,
            "discord": self.allowed_discord_user_ids,
        }.get(platform, frozenset())

    def validate(self) -> None:
        missing: list[str] = []
        if not self.database_url:
            missing.append("DATABASE_URL")
        if not self.sandbox_token:
            missing.append("SANDBOX_TOKEN")

        platforms = self.enabled_platforms()
        if not platforms:
            missing.append("a messaging token (TELEGRAM_BOT_TOKEN or DISCORD_BOT_TOKEN)")
        if "telegram" in platforms:
            if not self.telegram_bot_token:
                missing.append("TELEGRAM_BOT_TOKEN")
            if not self.allowed_telegram_user_ids:
                missing.append("ALLOWED_TELEGRAM_USER_IDS")
        if "discord" in platforms:
            if not self.discord_bot_token:
                missing.append("DISCORD_BOT_TOKEN")
            if not self.allowed_discord_user_ids:
                missing.append("ALLOWED_DISCORD_USER_IDS")
            if self.egress_lockdown:
                raise RuntimeError("EGRESS_LOCKDOWN only allows Telegram; unset DISCORD_BOT_TOKEN"
                                   " or set MESSAGING_PLATFORMS=telegram")

        if self.voice_url and not self.voice_token:
            missing.append("VOICE_TOKEN (required when VOICE_URL is set)")
        if self.parse_url and not self.parse_token:
            missing.append("PARSE_TOKEN (required when PARSE_URL is set)")

        if self.memory_backend not in {"pgvector", "qdrant", "inmemory"}:
            raise RuntimeError(
                f"MEMORY_BACKEND must be pgvector|qdrant|inmemory, got {self.memory_backend!r}"
            )
        if missing:
            raise RuntimeError("Missing required configuration: " + ", ".join(missing))


settings = Settings()
