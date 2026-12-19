import asyncio

import pytest
from structlog.testing import capture_logs

from repo_digest.config import ConfigError
from repo_digest.startup import wait_for_config


async def test_waits_until_the_configuration_loads_and_logs_each_problem_once() -> None:
    problems = iter(["TELEGRAM_BOT_TOKEN (missing)"] * 3 + ["GLM_API_KEY (missing)"])

    async def load() -> str:
        if (problem := next(problems, None)) is not None:
            raise ConfigError(problem)
        return "config"

    with capture_logs() as logs:
        assert await wait_for_config(load, "worker", retry_seconds=0) == "config"

    events = [(log["event"], log.get("error")) for log in logs]
    assert events == [
        ("config.waiting", "TELEGRAM_BOT_TOKEN (missing)"),
        ("config.waiting", "GLM_API_KEY (missing)"),
        ("config.ready", None),
    ]


async def test_stops_waiting_when_the_service_is_stopped() -> None:
    stop = asyncio.Event()
    calls = 0

    async def load() -> str:
        nonlocal calls
        calls += 1
        stop.set()
        raise ConfigError("API_PASSWORD is not set")

    assert await wait_for_config(load, "chat", stop=stop, retry_seconds=60) is None
    assert calls == 1


async def test_other_errors_are_not_swallowed() -> None:
    async def load() -> str:
        raise RuntimeError("database down")

    with pytest.raises(RuntimeError, match="database down"):
        await wait_for_config(load, "api", retry_seconds=0)
