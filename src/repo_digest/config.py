"""Configuration in two layers (ADR 0005).

``Settings`` holds the bootstrap values read from the environment (or a local
``.env`` file): only what a process needs before it can reach Postgres.
Application secrets and tunables are rows of the ``configuration`` table, loaded
once at startup into ``ApiConfig`` (api) or ``WorkerConfig`` (worker). The api
reads them through the ``api_configuration`` view, which exposes only its keys.
"""

from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.tracking.noise import DEFAULT_CI_GLOBS, DEFAULT_TEST_GLOBS

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["json", "console"]

# Keys the api may read: its two tokens and one non-secret default.
API_CONFIG_KEYS = ("GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "IMPORT_MODEL_DEFAULT")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: SecretStr = Field(
        description="SQLAlchemy async URL, e.g. postgresql+asyncpg://user:pass@host:5432/db",
    )
    data_dir: Path = Field(
        default=Path("data"),
        description="Root of per-subscription data (git mirrors, guides, workspaces, reports)",
    )
    sandbox_socket: Path = Field(
        default=Path("data/sandbox.sock"),
        description="Unix socket of the sandbox service (ADR 0004)",
    )
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "json"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)


@lru_cache
def get_settings() -> Settings:
    return Settings()


class ConfigError(RuntimeError):
    """Configuration rows are missing or invalid. Messages name keys, never values."""


class ApiConfig(BaseModel):
    """What the api needs: the tokens of the synchronous checks, the default import model."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    github_token: SecretStr
    telegram_bot_token: SecretStr
    import_model_default: Literal["glm", "opus"] = "glm"


class WorkerConfig(ApiConfig):
    """Everything the worker needs. LLM keys are needed once a guide is built."""

    telegram_admin_chat_id: int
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


def config_from_rows[T: ApiConfig](model: type[T], rows: Mapping[str, str]) -> T:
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
