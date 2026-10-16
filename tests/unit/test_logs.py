import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
import structlog

from repo_digest.logs import REDACTED, configure_logging, redact_secrets


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    structlog.reset_defaults()


def test_redact_secrets_masks_credential_keys() -> None:
    event = {
        "event": "github.request",
        "github_token": "ghp_x",
        "Authorization": "Bearer y",
        "glm_api_key": "k",
        "password": "p",
        "repo": "sgl-project/sglang",
        "input_tokens": 1200,
        "secret": "s",
    }

    out = redact_secrets(None, "info", event)

    assert out["github_token"] == REDACTED
    assert out["Authorization"] == REDACTED
    assert out["glm_api_key"] == REDACTED
    assert out["password"] == REDACTED
    assert out["repo"] == "sgl-project/sglang"
    assert out["input_tokens"] == 1200
    assert out["secret"] == REDACTED
    assert out["event"] == "github.request"


@pytest.mark.usefixtures("restore_logging")
def test_json_logging_renders_one_object_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")

    structlog.get_logger("test").info("job.done", job_id=7, telegram_bot_token="123:abc")
    logging.getLogger("uvicorn.error").warning("stdlib message")
    structlog.get_logger("test").debug("hidden")

    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    first, second = (json.loads(line) for line in lines)
    assert first["event"] == "job.done"
    assert first["job_id"] == 7
    assert first["level"] == "info"
    assert first["telegram_bot_token"] == REDACTED
    assert first["timestamp"].endswith("Z")
    assert second == second | {"event": "stdlib message", "level": "warning"}
    assert second["logger"] == "uvicorn.error"


@pytest.mark.usefixtures("restore_logging")
def test_json_logging_renders_datetimes_as_iso(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")

    when = datetime(2026, 10, 16, 16, 6, tzinfo=UTC)
    structlog.get_logger("test").info("planner.digest_queued", next_run_at=when)

    line = json.loads(capsys.readouterr().out)
    assert line["next_run_at"] == "2026-10-16T16:06:00+00:00"
