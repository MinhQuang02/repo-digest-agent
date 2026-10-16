import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from repo_digest.manage import UsageError, run_digest, summarize
from repo_digest.storage.models import Job, JobKind, SubscriptionStatus
from tests.integration.conftest import add_subscription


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
        "details": {
            "verdict": "warn",
            "added": 300,
            "removed": [],
            "groups": [{}] * 250,
            "checks": {"diff_stats": {"checked": 300, "mismatches": [{"sha": "x"}] * 40}},
        },
    }

    summary = summarize(report)

    assert (summary["verdict"], summary["groups"]) == ("warn", 250)
    assert len(summary["checks"]["diff_stats"]["mismatches"]) == 10
