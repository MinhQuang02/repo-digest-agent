"""Bootstrap settings read from the environment (or a local ``.env`` file).

Only what a process needs before it can reach Postgres lives here. Application
secrets (GitHub, Telegram and LLM credentials) are stored in the
``configuration`` table and loaded at startup; see
``docs/adr/0005-secrets-in-configuration-table.md``.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["json", "console"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: SecretStr = Field(
        description="SQLAlchemy async URL, e.g. postgresql+asyncpg://user:pass@host:5432/db",
    )
    data_dir: Path = Field(
        default=Path("data"),
        description="Root of per-subscription data (git mirrors, guides, workspaces, reports)",
    )
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "json"
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)


@lru_cache
def get_settings() -> Settings:
    return Settings()
