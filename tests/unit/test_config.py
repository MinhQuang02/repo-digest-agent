from pathlib import Path

import pytest
from pydantic import ValidationError

from repo_digest.config import Settings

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
