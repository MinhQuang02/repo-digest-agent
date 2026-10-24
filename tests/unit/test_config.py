from pathlib import Path

import pytest
from pydantic import ValidationError

from repo_digest.config import (
    KNOWN_KEYS,
    WORKER_STARTUP_KEYS,
    ConfigError,
    Settings,
    check_value,
    default_of,
    is_protected,
    readers,
)

DB_URL = "postgresql+asyncpg://digest:s3cr3t-pw@localhost:5432/digest"


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Never pick up a developer's real .env or exported variables.
    monkeypatch.chdir(tmp_path)
    for name in ("DATABASE_URL", "DATA_DIR", "LOG_LEVEL", "LOG_FORMAT", "API_HOST", "API_PORT"):
        monkeypatch.delenv(name, raising=False)


def test_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("DATA_DIR", "/srv/repo-digest/data")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("API_PORT", "9000")

    settings = Settings()

    assert settings.database_url.get_secret_value() == DB_URL
    assert settings.data_dir == Path("/srv/repo-digest/data")
    assert settings.log_level == "DEBUG"
    assert settings.log_format == "json"
    assert settings.api_port == 9000


def test_reads_dotenv_file(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"DATABASE_URL={DB_URL}\nLOG_FORMAT=console\n")

    settings = Settings()

    assert settings.database_url.get_secret_value() == DB_URL
    assert settings.log_format == "console"


def test_database_url_is_required() -> None:
    with pytest.raises(ValidationError, match="database_url"):
        Settings()


def test_rejects_unknown_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")

    with pytest.raises(ValidationError, match="log_level"):
        Settings()


def test_database_password_not_exposed_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)

    settings = Settings()

    assert "s3cr3t-pw" not in repr(settings)
    assert "s3cr3t-pw" not in str(settings.model_dump())


def test_credentials_endpoints_and_operators_are_protected() -> None:
    protected = {key for key in KNOWN_KEYS if is_protected(key)}

    assert protected == {
        "ANTHROPIC_API_KEY", "API_PASSWORD", "API_USERNAME", "CHAT_GITHUB_TOKEN", "GITHUB_TOKEN",
        "GLM_API_KEY", "GLM_BASE_URL", "TELEGRAM_ADMIN_CHAT_ID", "TELEGRAM_BOT_TOKEN",
    }  # fmt: skip
    assert not is_protected("GLM_MAX_TOKENS")  # a limit, not a token
    assert is_protected("glm_api_key")
    assert WORKER_STARTUP_KEYS <= KNOWN_KEYS


def test_values_are_checked_as_each_service_reads_them() -> None:
    check_value("CHAT_TOOL_BUDGET", "7")
    check_value("chat_enabled", "false")
    check_value("HEARTBEAT_CRON", "0 10 * * *")
    with pytest.raises(ConfigError, match="CHAT_TOOL_BUDGET: Input should be greater"):
        check_value("CHAT_TOOL_BUDGET", "0")
    with pytest.raises(ConfigError, match="GLM_API_FORMAT: Input should be 'openai'"):
        check_value("GLM_API_FORMAT", "grpc")
    with pytest.raises(ConfigError, match="unknown configuration key NOPE"):
        check_value("NOPE", "1")
    with pytest.raises(ConfigError, match="HEARTBEAT_CRON"):
        check_value("HEARTBEAT_CRON", "every morning")
    with pytest.raises(ConfigError, match="CHAT_DEFAULT_TIMEZONE"):
        check_value("CHAT_DEFAULT_TIMEZONE", "Mars/Olympus")
    # The message names the key, never the value.
    with pytest.raises(ConfigError) as caught:
        check_value("AGENT_PLANNING_MAX_TOKENS", "s3cr3t")
    assert "s3cr3t" not in str(caught.value)


def test_readers_and_defaults() -> None:
    assert readers("GLM_MAX_TOKENS") == ["worker", "chat"]
    assert readers("CHAT_TOOL_BUDGET") == ["chat"]
    assert readers("IMPORT_MODEL_DEFAULT") == ["worker", "api"]
    assert readers("OPUS_EFFORT") == ["worker"]  # not in the chat's view of the table
    assert default_of("CHAT_TOOL_BUDGET") == 15
    with pytest.raises(ConfigError, match="unknown configuration key"):
        default_of("NOPE")
