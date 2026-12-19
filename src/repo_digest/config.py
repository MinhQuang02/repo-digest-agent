"""Configuration in two layers (ADR 0005).

``Settings`` holds the bootstrap values read from the environment (or a local
``.env`` file): only what a process needs before it can reach Postgres.
Application secrets and tunables are rows of the ``configuration`` table, loaded
once at startup into ``ApiConfig`` (api) or ``WorkerConfig`` (worker). The api
reads them through the ``api_configuration`` view, which exposes only its keys,
among them the HTTP basic-auth credentials it checks (ADR 0019). The chat service
reads ``ChatConfig`` through the ``chat_configuration`` view (its ``CHAT_*`` keys
and ``CHAT_CONFIG_KEYS``) and re-reads it every minute.

Keys can also come from the environment of the one-off ``migrate`` service, which
writes them to the table at every start (``env_config``, ADR 0023): a published image
then runs with nothing but a ``.env`` file.
"""

import re
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, create_model
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.scheduler.cron import InvalidScheduleError, Schedule
from repo_digest.tracking.noise import DEFAULT_CI_GLOBS, DEFAULT_TEST_GLOBS

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["json", "console"]

# The HTTP API's basic-auth credentials (ADR 0019): the api checks them, the chat
# service sends them.
API_AUTH_KEYS = ("API_USERNAME", "API_PASSWORD")
# Keys the api may read: its two tokens and the Bot API endpoint, one non-secret
# default and its credentials.
API_CONFIG_KEYS = (
    "GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_API_URL", "IMPORT_MODEL_DEFAULT",
    *API_AUTH_KEYS,
)  # fmt: skip
# Keys the chat service may read besides its own CHAT_* keys (ADR 0016): no
# Anthropic key, since the chat agent uses GLM only.
CHAT_CONFIG_KEYS = (
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_API_URL", "TELEGRAM_ADMIN_CHAT_ID", "GITHUB_TOKEN",
    "GLM_BASE_URL", "GLM_API_KEY", "GLM_API_FORMAT", "GLM_MODEL_ID", "GLM_REASONING",
    "GLM_MAX_TOKENS", "AGENT_PLANNING_MAX_TOKENS", "LLM_IDLE_TIMEOUT_SECONDS",
    "MODEL_PROBE_ATTEMPTS", "MODEL_PROBE_PAUSE_SECONDS", *API_AUTH_KEYS,
)  # fmt: skip
# What an instance needs before it can do its job; `check-config` and `migrate` name
# the missing ones. (The services themselves need fewer: the worker starts without an
# LLM endpoint, but no guide, digest or answer can be written without one.)
REQUIRED_KEYS = (
    "GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_CHAT_ID", "API_PASSWORD",
    "GLM_BASE_URL", "GLM_API_KEY",
)  # fmt: skip
TELEGRAM_API_URL = "https://api.telegram.org"
# An http(s) origin with an optional path; the bot token is appended to it.
_ENDPOINT = r"^https?://[^\s/?#]+(/[^\s?#]*)?$"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: SecretStr = Field(
        description="SQLAlchemy async URL, e.g. postgresql+asyncpg://user:pass@host:5432/db",
    )
    data_dir: Path = Field(
        default=Path("data"),
        description="Root of per-subscription data (git mirrors, guides, staging, workspaces)",
    )
    sandbox_socket: Path = Field(
        default=Path("data/sandbox.sock"),
        description="Unix socket of the sandbox service (ADR 0004)",
    )
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "json"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    chat_api_url: str = Field(
        default="http://127.0.0.1:8000",
        description="The internal HTTP API that the chat service's management commands call",
    )
    chat_only_chats: str = Field(
        default="",
        description="Comma-separated chat ids; when set, the chat service ignores every other "
        "chat (local runs against the production bot)",
    )

    @property
    def only_chats(self) -> frozenset[int]:
        return frozenset(int(c) for c in self.chat_only_chats.replace(" ", "").split(",") if c)


@lru_cache
def get_settings() -> Settings:
    return Settings()


class ConfigError(RuntimeError):
    """Configuration rows are missing or invalid. Messages name keys, never values."""


class ApiCredentials(BaseModel):
    """HTTP basic auth of the api (ADR 0019). The api refuses to start without a
    password; nothing else needs one."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    api_username: str = Field(default="admin", min_length=1)
    api_password: SecretStr | None = None

    def required_password(self) -> SecretStr:
        if self.api_password is None or not self.api_password.get_secret_value():
            raise ConfigError("API_PASSWORD is not set: the api requires basic authentication")
        return self.api_password


class ApiConfig(ApiCredentials):
    """What the api needs: the tokens of the synchronous checks, the default import model
    and its credentials."""

    github_token: SecretStr
    telegram_bot_token: SecretStr
    # A local Bot API server (or a stand-in for tests) instead of Telegram's.
    telegram_api_url: str = Field(default=TELEGRAM_API_URL, pattern=_ENDPOINT)
    import_model_default: Literal["glm", "opus"] = "glm"


class LlmConfig(BaseModel):
    """Model endpoints and harness limits, shared by the worker and the chat service."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    anthropic_api_key: SecretStr | None = None
    opus_model_id: str = "claude-opus-5-5"
    glm_base_url: str | None = None
    glm_api_key: SecretStr | None = None
    glm_api_format: Literal["openai", "anthropic"] = "anthropic"  # ADR 0013
    glm_model_id: str = "z-ai/glm-5.3"
    # Agent runs (ADR 0010, P0 report §5)
    glm_reasoning: Literal["default", "low", "disabled"] = "low"
    glm_max_tokens: int = Field(default=16_000, ge=1024)
    agent_planning_max_tokens: int = Field(default=4096, ge=512)
    # Longest silence of a streamed response; GLM under load waits up to ~200 s
    # before its first chunk.
    llm_idle_timeout_seconds: float = Field(default=300.0, gt=0)
    # Health probe of the model before and during a digest: tries, each bounded by
    # the idle timeout, and the pause between them.
    model_probe_attempts: int = Field(default=2, ge=1)
    model_probe_pause_seconds: float = Field(default=15.0, ge=0)
    opus_effort: Literal["low", "medium", "high", "xhigh", "max"] = "xhigh"


class WorkerConfig(ApiConfig, LlmConfig):
    """Everything the worker needs. LLM keys are needed once a guide is built."""

    telegram_admin_chat_id: int
    guide_agent_concurrency: int = Field(default=3, ge=1, le=6)
    guide_agent_attempts: int = Field(default=3, ge=1, le=10)
    guide_tool_budget_per_section: int = Field(default=60, ge=5)
    # Digests (phase P4)
    analysis_concurrency: int = Field(default=4, ge=1, le=16)
    analysis_tool_budget: int = Field(default=20, ge=1)
    digest_held_notice_after: int = Field(default=3, ge=1)
    # A correct, well-analysed digest comes first, delivery time second: failed
    # analyses and composition are retried, and only from this attempt (about four
    # hours after the cron time), or on the last attempt before the next run, does
    # the digest go out without them.
    digest_fallback_from_attempt: int = Field(default=5, ge=1)
    # Optional limit for the guide update (it runs after the ack); none by default.
    guide_update_timeout_seconds: float | None = Field(default=None, gt=0)
    agent_request_limit: int = Field(default=250, ge=10)
    agent_tool_call_limit: int = Field(default=500, ge=10)
    # Tunables
    max_concurrent_jobs: int = Field(default=2, ge=1, le=32)
    poll_interval_seconds: float = Field(default=30.0, gt=0)
    sync_interval_minutes: int = Field(default=60, ge=5)
    job_lease_minutes: int = Field(default=30, ge=1)
    heartbeat_cron: str = "0 9 * * *"
    heartbeat_timezone: str = "Asia/Ho_Chi_Minh"
    # Collection (phase P2)
    github_concurrency: int = Field(default=4, ge=1, le=16)
    max_concurrent_clones: int = Field(default=1, ge=1, le=8)
    max_concurrent_fetches: int = Field(default=2, ge=1, le=16)
    min_free_disk_mb: int = Field(default=5120, ge=0)
    noise_max_file_kb: int = Field(default=1024, ge=1)
    activity_overlap_minutes: int = Field(default=10, ge=0)
    ci_globs: str = ",".join(DEFAULT_CI_GLOBS)
    test_globs: str = ",".join(DEFAULT_TEST_GLOBS)


class ChatConfig(LlmConfig, ApiCredentials):
    """The chat service (phase C): Telegram questions and commands, GLM only (ADR 0014);
    the api credentials for the management commands."""

    telegram_bot_token: SecretStr
    telegram_api_url: str = Field(default=TELEGRAM_API_URL, pattern=_ENDPOINT)
    telegram_admin_chat_id: int
    github_token: SecretStr | None = None
    # A token of its own for questions; GITHUB_TOKEN when unset (same account: same quota).
    chat_github_token: SecretStr | None = None
    # Master switch: off, addressed messages are dropped unanswered.
    chat_enabled: bool = True
    # From the question's arrival to its answer; past it the asker is told.
    chat_answer_timeout_seconds: float = Field(default=600.0, gt=0)
    chat_concurrency: int = Field(default=3, ge=1, le=16)
    # Waiting questions per group before "busy" replies; 0 means no cap.
    chat_max_queued_per_chat: int = Field(default=20, ge=0)
    # Older questions (after an outage) get an apology instead of an answer.
    chat_stale_question_minutes: float = Field(default=30.0, gt=0)
    chat_tool_budget: int = Field(default=15, ge=1)
    # Rounds of tool calls (model requests that call tools) after which the tools close.
    chat_tool_rounds: int = Field(default=6, ge=1)
    chat_github_requests_per_question: int = Field(default=30, ge=0)
    # Below this many core requests left this hour, live GitHub tools refuse.
    chat_github_quota_reserve: int = Field(default=1000, ge=0)
    chat_history_max_tokens: int = Field(default=16_000, ge=1000)
    chat_history_keep_tokens: int = Field(default=6000, ge=0)
    # Past the history budget, the memory is compacted once the group has been quiet this
    # long (or at once past 1.25 times the budget), beside its questions, never before
    # them: compaction moves the cached prefix, and the gateway keeps one 20-30 minutes.
    chat_compact_idle_minutes: float = Field(default=30.0, ge=0)
    chat_summary_max_tokens: int = Field(default=2000, ge=200)
    chat_profile_max_tokens: int = Field(default=300, ge=50)
    chat_max_answer_chars: int = Field(default=3500, ge=500)
    # Old tool outputs of a question are stubbed only past this size (estimated
    # tokens), all at once, so the prompt stays on the provider's cache; 0 stubs them
    # at every request as the digest agents do (ADR 0015 amendment).
    chat_trim_above_tokens: int = Field(default=60_000, ge=0)
    # A budget sends `thinking`, which the endpoint treats as almost no reasoning whatever
    # its size: answers about five times faster, a little less thorough. 0 leaves GLM's own
    # long reasoning on (Anthropic format, ADR 0013 amendment). Memory compaction follows it.
    chat_thinking_budget: int = Field(default=1024, ge=0)
    chat_default_cron: str = "0 8 * * *"
    chat_default_timezone: str = "Asia/Ho_Chi_Minh"
    chat_retention_days: int = Field(default=90, ge=1)

    @property
    def question_github_token(self) -> SecretStr | None:
        return self.chat_github_token or self.github_token


CONFIG_MODELS: dict[str, type[BaseModel]] = {
    "worker": WorkerConfig,
    "chat": ChatConfig,
    "api": ApiConfig,
}
KNOWN_KEYS = frozenset(
    field.upper() for model in CONFIG_MODELS.values() for field in model.model_fields
)
# Keys the admin group can neither read nor set (ADR 0020): credentials, the endpoints
# they are sent to, and who the operators are. The database functions the chat service
# writes through enforce the same rule.
PROTECTED_KEY = re.compile(
    r"(TOKEN|_KEY|PASSWORD|SECRET|_URL)$|^(TELEGRAM_ADMIN_CHAT_ID|API_USERNAME)$"
)
# What the worker reads only at startup; it reloads every other key while running.
WORKER_STARTUP_KEYS = frozenset(
    {"GITHUB_TOKEN", "GITHUB_CONCURRENCY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_API_URL",
     "TELEGRAM_ADMIN_CHAT_ID", "MAX_CONCURRENT_CLONES", "MAX_CONCURRENT_FETCHES"}
)  # fmt: skip


def is_protected(key: str) -> bool:
    return bool(PROTECTED_KEY.search(key.upper()))


def readers(key: str) -> list[str]:
    """The services that read ``key``: worker, chat, api (the last two through views)."""
    key = key.upper()
    visible = {
        "worker": True,
        "chat": key.startswith("CHAT_") or key in CHAT_CONFIG_KEYS,
        "api": key in API_CONFIG_KEYS,
    }
    return [
        service
        for service, model in CONFIG_MODELS.items()
        if key.lower() in model.model_fields and visible[service]
    ]


def default_of(key: str) -> object:
    """The value a key has when the configuration table has no row for it."""
    name = key.lower()
    for model in CONFIG_MODELS.values():
        if name in model.model_fields:
            return model.model_fields[name].get_default(call_default_factory=True)
    raise ConfigError(f"unknown configuration key {key.upper()}")


def check_value(key: str, value: str) -> None:
    """Raise ``ConfigError`` unless ``value`` is valid for ``key`` in every service that
    reads it, as ``config_from_rows`` would parse it. The message never shows the value."""
    name = key.lower()
    fields = [m.model_fields[name] for m in CONFIG_MODELS.values() if name in m.model_fields]
    if not fields:
        raise ConfigError(f"unknown configuration key {key.upper()}")
    for field in fields:
        if field.annotation is None:  # every configuration field is annotated
            continue
        try:
            create_model("Value", value=(field.annotation, field)).model_validate({"value": value})
        except ValidationError as exc:
            problems = "; ".join(err["msg"] for err in exc.errors(include_input=False))
            raise ConfigError(f"invalid value for {key.upper()}: {problems}") from None
    # Schedules are plain strings to the models; the worker and /subscribe parse them.
    try:
        if name.endswith("_cron"):
            Schedule.parse(value, "UTC")
        elif name.endswith("_timezone"):
            Schedule.parse("0 0 * * *", value)
    except InvalidScheduleError as exc:
        raise ConfigError(f"invalid value for {key.upper()}: {exc}") from None


def env_config(environ: Mapping[str, str]) -> dict[str, str]:
    """The configuration keys set (non-empty) in ``environ``, each checked as the services
    read it (ADR 0023). Raises ``ConfigError`` naming every invalid key, never a value."""
    found = {
        key: value.strip()
        for key in sorted(KNOWN_KEYS)
        if (value := environ.get(key)) is not None and value.strip()
    }
    problems = []
    for key, value in found.items():
        try:
            check_value(key, value)
        except ConfigError as exc:
            problems.append(str(exc))
    if problems:
        raise ConfigError("; ".join(problems))
    return found


def missing_required(keys: Iterable[str]) -> list[str]:
    present = {key.upper() for key in keys}
    return [key for key in REQUIRED_KEYS if key not in present]


def require_llm(config: LlmConfig) -> None:
    """Every guide, digest and chat answer needs the GLM endpoint (ADR 0013)."""
    if not config.glm_base_url or config.glm_api_key is None:
        raise ConfigError(
            "GLM_BASE_URL and GLM_API_KEY are not set: guides, digests and chat answers "
            "need an LLM endpoint"
        )


def config_from_rows[T: BaseModel](model: type[T], rows: Mapping[str, str]) -> T:
    """Build a config model from ``configuration`` rows; keys are case-insensitive."""
    data = {key.lower(): value for key, value in rows.items() if key.lower() in model.model_fields}
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        problems = sorted(
            f"{str(err['loc'][0]).upper()} ({err['type']})"
            for err in exc.errors(include_input=False, include_url=False)
        )
        raise ConfigError("invalid or missing configuration keys: " + ", ".join(problems)) from None


async def load_api_config(session: AsyncSession) -> ApiConfig:
    rows = await session.execute(text("SELECT key, value FROM api_configuration"))
    return config_from_rows(ApiConfig, {str(key): str(value) for key, value in rows})


async def load_worker_config(session: AsyncSession) -> WorkerConfig:
    rows = await session.execute(text("SELECT key, value FROM configuration"))
    return config_from_rows(WorkerConfig, {str(key): str(value) for key, value in rows})


async def load_chat_config(
    session: AsyncSession, *, view: str = "chat_configuration"
) -> ChatConfig:
    """``view`` is ``configuration`` for operators checking the whole table."""
    if view not in ("chat_configuration", "configuration"):
        raise ValueError(f"unknown configuration source {view!r}")
    rows = await session.execute(text(f"SELECT key, value FROM {view}"))  # noqa: S608
    return config_from_rows(ChatConfig, {str(key): str(value) for key, value in rows})
