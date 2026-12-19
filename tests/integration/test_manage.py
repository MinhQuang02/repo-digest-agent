import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from repo_digest.config import ConfigError
from repo_digest.manage import UsageError, apply_env_config, run_digest, set_config, summarize
from repo_digest.storage.models import Configuration, Job, JobKind, SubscriptionStatus
from tests.integration.conftest import add_subscription


async def stored(sessions: async_sessionmaker[AsyncSession]) -> dict[str, tuple[str, object]]:
    async with sessions() as session:
        rows = await session.execute(
            select(Configuration.key, Configuration.value, Configuration.updated_at)
        )
        return {key: (value, updated) for key, value, updated in rows}


async def test_environment_keys_replace_stored_ones_and_leave_the_rest(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await set_config(engine, "TELEGRAM_BOT_TOKEN", "old-token")
    await set_config(engine, "CHAT_TOOL_BUDGET", "9")  # set from the admin group, say
    await set_config(engine, "GITHUB_TOKEN", "same")
    before = await stored(sessions)
    environ = {
        "TELEGRAM_BOT_TOKEN": "new-token",
        "GITHUB_TOKEN": "same",
        "TELEGRAM_ADMIN_CHAT_ID": "-1001",
        "GLM_API_KEY": "",
        "POSTGRES_PASSWORD": "not a key",
    }

    written, missing = await apply_env_config(engine, environ)

    assert written == ["TELEGRAM_ADMIN_CHAT_ID", "TELEGRAM_BOT_TOKEN"]
    assert missing == ["API_PASSWORD", "GLM_BASE_URL", "GLM_API_KEY"]
    after = await stored(sessions)
    assert after["TELEGRAM_BOT_TOKEN"][0] == "new-token"
    assert after["TELEGRAM_ADMIN_CHAT_ID"][0] == "-1001"
    assert after["CHAT_TOOL_BUDGET"] == before["CHAT_TOOL_BUDGET"]
    # Unchanged values keep their time, so the worker does not reload for nothing.
    assert after["GITHUB_TOKEN"] == before["GITHUB_TOKEN"]
    assert await apply_env_config(engine, environ) == ([], missing)


async def test_an_invalid_environment_key_writes_nothing(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    environ = {"TELEGRAM_BOT_TOKEN": "token", "CHAT_TOOL_BUDGET": "zero"}

    with pytest.raises(ConfigError, match="CHAT_TOOL_BUDGET"):
        await apply_env_config(engine, environ)

    assert "TELEGRAM_BOT_TOKEN" not in await stored(sessions)


async def test_run_digest_queues_a_digest_with_its_start(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    sub = await add_subscription(sessions)

    job_id = await run_digest(engine, sub.id, "f" * 40)

    async with sessions() as session:
        job = await session.scalar(select(Job).where(Job.id == job_id))
    assert job is not None
    assert (job.kind, job.payload) == (JobKind.DIGEST, {"from_sha": "f" * 40})
    with pytest.raises(UsageError, match="already queued"):
        await run_digest(engine, sub.id, None)


async def test_run_digest_validates_its_input(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    importing = await add_subscription(sessions, status=SubscriptionStatus.IMPORTING)

    with pytest.raises(UsageError, match="40-character"):
        await run_digest(engine, importing.id, "abc")
    with pytest.raises(UsageError, match="not active"):
        await run_digest(engine, importing.id, None)
    with pytest.raises(UsageError, match="not found"):
        await run_digest(engine, 424242, None)


def test_summary_keeps_the_report_short() -> None:
    report = {
        "result": "ok",
        "error": None,
        "details": {"kind": "notable", "groups": 250, "analysed": 200, "messages": 2},
        "digest": {
            "status": "acked",
            "from_sha": "a" * 40,
            "pending_sha": "b" * 40,
            "report": {
                "verdict": "ok",
                "added": 300,
                "checks": {"diff_stats": {"checked": 300, "mismatches": [{"sha": "x"}] * 40}},
            },
        },
        "messages": ["📰 …"],
    }

    summary = summarize(report)

    assert (summary["kind"], summary["groups"], summary["verdict"]) == ("notable", 250, "ok")
    assert summary["range"] == f"{'a' * 12}..{'b' * 12}"
    assert len(summary["checks"]["diff_stats"]["mismatches"]) == 10
    assert summary["texts"] == ["📰 …"]
