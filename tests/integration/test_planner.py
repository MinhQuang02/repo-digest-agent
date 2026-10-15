from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.scheduler.planner import plan_digests, plan_syncs
from repo_digest.storage.models import Job, JobKind, Subscription, SubscriptionStatus
from tests.integration.conftest import Clock, add_subscription

HOUR = timedelta(hours=1)


async def test_due_digest_is_queued_and_next_run_advanced(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    # 08:00 Ho Chi Minh City = 01:00 UTC; the clock says 03:00 UTC.
    fired = datetime(2026, 10, 15, 1, 0, tzinfo=UTC)
    sub = await add_subscription(sessions, next_run_at=fired)

    async with sessions() as session, session.begin():
        assert await plan_digests(session, clock()) == [sub.id]
    async with sessions() as session:
        job = await session.scalar(select(Job))
        updated = await session.get(Subscription, sub.id)
    assert job is not None
    assert (job.kind, job.scheduled_at) == (JobKind.DIGEST, fired)
    assert updated is not None
    assert updated.last_digest_at == fired
    assert updated.next_run_at == datetime(2026, 10, 16, 1, 0, tzinfo=UTC)


async def test_missed_firings_collapse_into_one_digest(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    sub = await add_subscription(sessions, next_run_at=clock() - timedelta(days=3))

    async with sessions() as session, session.begin():
        await plan_digests(session, clock())
    async with sessions() as session, session.begin():
        assert await plan_digests(session, clock()) == []  # nothing more is due
        jobs = (await session.scalars(select(Job))).all()
        updated = await session.get(Subscription, sub.id)
    assert len(jobs) == 1
    assert updated is not None
    assert updated.next_run_at is not None
    assert updated.next_run_at > clock()


async def test_importing_and_paused_subscriptions_get_no_digest(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    past = clock() - HOUR
    await add_subscription(sessions, status=SubscriptionStatus.IMPORTING, next_run_at=past)
    await add_subscription(
        sessions, chat_id=-1002, status=SubscriptionStatus.PAUSED, next_run_at=past
    )

    async with sessions() as session, session.begin():
        assert await plan_digests(session, clock()) == []


async def test_syncs_for_stale_active_and_paused_subscriptions(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    never = await add_subscription(sessions)
    stale = await add_subscription(sessions, chat_id=-1002, last_sync_at=clock() - 2 * HOUR)
    paused = await add_subscription(
        sessions, chat_id=-1003, status=SubscriptionStatus.PAUSED, last_sync_at=clock() - 2 * HOUR
    )
    await add_subscription(sessions, chat_id=-1004, last_sync_at=clock() - timedelta(minutes=10))
    await add_subscription(sessions, chat_id=-1005, status=SubscriptionStatus.IMPORTING)

    async with sessions() as session, session.begin():
        queued = await plan_syncs(session, clock(), HOUR)
    async with sessions() as session, session.begin():
        assert await plan_syncs(session, clock(), HOUR) == []  # already queued

    assert sorted(queued) == sorted([never.id, stale.id, paused.id])
