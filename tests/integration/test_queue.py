import asyncio
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.scheduler import queue
from repo_digest.storage.models import Checkpoint, Job, JobKind, JobState
from tests.integration.conftest import Clock, add_subscription


async def test_enqueue_is_idempotent_per_kind(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    sub = await add_subscription(sessions)
    async with sessions() as session, session.begin():
        first = await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock())
        again = await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock())
        other_kind = await queue.enqueue(session, sub.id, JobKind.DIGEST, scheduled_at=clock())
    assert first is not None
    assert again is None
    assert other_kind is not None


async def test_claim_prefers_digests_and_skips_future_jobs(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    a = await add_subscription(sessions)
    b = await add_subscription(sessions, chat_id=-1002)
    c = await add_subscription(sessions, chat_id=-1003)
    async with sessions() as session, session.begin():
        await queue.enqueue(session, a.id, JobKind.SYNC, scheduled_at=clock() - timedelta(hours=1))
        await queue.enqueue(session, b.id, JobKind.DIGEST, scheduled_at=clock())
        await queue.enqueue(
            session, c.id, JobKind.DIGEST, scheduled_at=clock() + timedelta(hours=1)
        )
    async with sessions() as session, session.begin():
        first = await queue.claim(session, "w1", clock())
    async with sessions() as session, session.begin():
        second = await queue.claim(session, "w1", clock())
    async with sessions() as session, session.begin():
        third = await queue.claim(session, "w1", clock())

    assert first is not None
    assert (first.subscription_id, first.kind) == (b.id, JobKind.DIGEST)
    assert first.state == JobState.RUNNING
    assert first.attempt == 1
    assert second is not None
    assert (second.subscription_id, second.kind) == (a.id, JobKind.SYNC)
    assert third is None  # c's digest is not due yet


async def test_one_running_job_per_subscription(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    sub = await add_subscription(sessions)
    async with sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.DIGEST, scheduled_at=clock())
        await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock())
    async with sessions() as session, session.begin():
        running = await queue.claim(session, "w1", clock())
    async with sessions() as session, session.begin():
        blocked = await queue.claim(session, "w1", clock())
    assert running is not None
    assert blocked is None

    async with sessions() as session, session.begin():
        await queue.complete(session, running.id, clock())
    async with sessions() as session, session.begin():
        nxt = await queue.claim(session, "w1", clock())
    assert nxt is not None
    assert nxt.kind == JobKind.SYNC


async def test_concurrent_claims_take_different_jobs(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    subs = [await add_subscription(sessions, chat_id=-1000 - i) for i in range(4)]
    async with sessions() as session, session.begin():
        for sub in subs:
            await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock())

    async def claim(worker: str) -> int | None:
        async with sessions() as session, session.begin():
            job = await queue.claim(session, worker, clock())
            await asyncio.sleep(0.05)  # hold the row lock while the others claim
            return job.id if job else None

    claimed = await asyncio.gather(*(claim(f"w{i}") for i in range(4)))
    ids = [job_id for job_id in claimed if job_id is not None]
    assert len(ids) == len(set(ids)) == 4


async def test_failed_attempts_are_retried_then_marked_failed(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    sub = await add_subscription(sessions)
    async with sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock(), max_attempts=2)

    async with sessions() as session, session.begin():
        job = await queue.claim(session, "w1", clock())
        assert job is not None
        assert await queue.fail(session, job, "boom", clock()) is True
    async with sessions() as session:
        retried = await session.scalar(select(Job))
        assert retried is not None
        assert retried.state == JobState.QUEUED
        assert retried.scheduled_at == clock() + queue.RETRY_DELAYS[0]

    clock.advance(timedelta(minutes=2))
    async with sessions() as session, session.begin():
        job = await queue.claim(session, "w1", clock())
        assert job is not None
        assert job.attempt == 2
        assert await queue.fail(session, job, "boom again", clock()) is False
    async with sessions() as session:
        final = await session.scalar(select(Job))
        assert final is not None
        assert (final.state, final.last_error) == (JobState.FAILED, "boom again")


async def test_expired_leases_are_requeued(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    sub = await add_subscription(sessions)
    async with sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock())
    async with sessions() as session, session.begin():
        job = await queue.claim(session, "w1", clock())
        assert job is not None

    clock.advance(timedelta(minutes=10))
    async with sessions() as session, session.begin():
        assert await queue.requeue_expired(session, clock(), timedelta(minutes=30)) == []
        await queue.renew_lease(session, job.id, "w1", clock())
    clock.advance(timedelta(minutes=31))
    async with sessions() as session, session.begin():
        assert await queue.requeue_expired(session, clock(), timedelta(minutes=30)) == [job.id]
    async with sessions() as session:
        requeued = await session.get(Job, job.id)
        assert requeued is not None
        assert requeued.state == JobState.QUEUED


async def test_quiet_digests_go_before_the_ones_with_new_commits(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    busy = await add_subscription(sessions, head_sha="b" * 40)
    quiet = await add_subscription(sessions, chat_id=-1002, head_sha="c" * 40)
    never_synced = await add_subscription(sessions, chat_id=-1003)
    async with sessions() as session, session.begin():
        for sub, sha in ((busy, "a" * 40), (quiet, "c" * 40), (never_synced, "d" * 40)):
            session.add(Checkpoint(subscription_id=sub.id, seq=0, sha=sha, observed_at=clock()))
        await session.flush()
        session.add(Checkpoint(subscription_id=busy.id, seq=1, sha="b" * 39 + "0",
                               observed_at=clock()))  # fmt: skip
        for sub in (busy, never_synced, quiet):  # busy is the oldest job
            await queue.enqueue(session, sub.id, JobKind.DIGEST, scheduled_at=clock())

    order = []
    for _ in range(3):
        async with sessions() as session, session.begin():
            job = await queue.claim(session, "w1", clock())
        assert job is not None
        order.append(job.subscription_id)

    assert order == [quiet.id, busy.id, never_synced.id]


async def test_guide_updates_come_last_and_can_be_held_back(
    sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    a = await add_subscription(sessions)
    b = await add_subscription(sessions, chat_id=-1002)
    async with sessions() as session, session.begin():
        await queue.enqueue(session, a.id, JobKind.GUIDE_UPDATE, scheduled_at=clock())
        await queue.enqueue(
            session, b.id, JobKind.SYNC, scheduled_at=clock() + timedelta(seconds=1)
        )

    later = clock() + timedelta(seconds=1)
    async with sessions() as session, session.begin():
        first = await queue.claim(session, "w1", later)
    assert first is not None
    assert first.kind == JobKind.SYNC  # though the guide update was queued first
    async with sessions() as session, session.begin():
        assert await queue.claim(session, "w1", later, exclude=[JobKind.GUIDE_UPDATE]) is None
        update = await queue.claim(session, "w1", later)
    assert update is not None
    assert update.kind == JobKind.GUIDE_UPDATE
