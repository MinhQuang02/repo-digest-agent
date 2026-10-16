"""Job queue on Postgres.

- Enqueueing is idempotent: at most one queued job per (subscription, kind).
- Workers claim jobs with ``SELECT … FOR UPDATE SKIP LOCKED``.
- At most one job runs per subscription; a partial unique index enforces it even
  if two claims race.
- A claimed job holds a lease (``locked_at``), renewed while it runs; jobs whose
  lease expired, e.g. after a crash, go back to the queue.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.storage.models import Job, JobKind, JobState, Subscription

# Lower runs first: a due digest should not wait behind background work.
_PRIORITY = case(
    {JobKind.DIGEST: 0, JobKind.IMPORT: 1, JobKind.REBASELINE: 2, JobKind.SYNC: 3},
    value=Job.kind,
    else_=9,
)
RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15))
# Digests are retried the same day, until an hour before the next cron run (ADR 0007).
DIGEST_RETRY_DELAYS = tuple(timedelta(minutes=m) for m in (15, 30, 60, 120, 240))
DIGEST_MAX_ATTEMPTS = 12
DIGEST_RETRY_MARGIN = timedelta(hours=1)


async def enqueue(
    session: AsyncSession,
    subscription_id: int,
    kind: JobKind,
    *,
    scheduled_at: datetime,
    payload: dict[str, Any] | None = None,
    max_attempts: int | None = None,
) -> int | None:
    """Queue a job; returns its id, or None if one of that kind is already queued."""
    if max_attempts is None:
        max_attempts = DIGEST_MAX_ATTEMPTS if kind == JobKind.DIGEST else 3
    stmt = (
        insert(Job)
        .values(
            subscription_id=subscription_id,
            kind=kind,
            state=JobState.QUEUED,
            scheduled_at=scheduled_at,
            attempt=0,
            max_attempts=max_attempts,
            payload=payload or {},
        )
        .on_conflict_do_nothing(
            index_elements=[Job.subscription_id, Job.kind],
            # Literal predicate: it must match the partial index's own predicate.
            index_where=text("state = 'queued'"),
        )
        .returning(Job.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def claim(session: AsyncSession, worker_id: str, now: datetime) -> Job | None:
    """Claim the most urgent due job of a subscription that has nothing running.

    Must run inside a transaction that the caller commits.
    """
    running = select(Job.subscription_id).where(Job.state == JobState.RUNNING)
    candidate = (
        select(Job)
        .where(
            Job.state == JobState.QUEUED,
            Job.scheduled_at <= now,
            Job.subscription_id.not_in(running),
        )
        .order_by(_PRIORITY, Job.scheduled_at, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = (await session.execute(candidate)).scalar_one_or_none()
    if job is None:
        return None
    job.state = JobState.RUNNING
    job.locked_by = worker_id
    job.locked_at = now
    job.started_at = now
    job.attempt += 1
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError:
        # Another claim started a job for this subscription in the meantime.
        await session.refresh(job)
        return None
    return job


async def renew_lease(session: AsyncSession, job_id: int, worker_id: str, now: datetime) -> None:
    await session.execute(
        update(Job)
        .where(Job.id == job_id, Job.locked_by == worker_id, Job.state == JobState.RUNNING)
        .values(locked_at=now)
    )


async def complete(session: AsyncSession, job_id: int, now: datetime) -> None:
    await session.execute(
        update(Job)
        .where(Job.id == job_id)
        .values(state=JobState.DONE, finished_at=now, locked_by=None, last_error=None)
    )


async def cancel(session: AsyncSession, job_id: int, now: datetime, reason: str) -> None:
    await session.execute(
        update(Job)
        .where(Job.id == job_id)
        .values(state=JobState.CANCELLED, finished_at=now, locked_by=None, last_error=reason)
    )


def retry_delay(job: Job) -> timedelta:
    delays = DIGEST_RETRY_DELAYS if job.kind == JobKind.DIGEST else RETRY_DELAYS
    return delays[min(job.attempt, len(delays)) - 1]


async def will_retry(session: AsyncSession, job: Job, now: datetime) -> bool:
    """Whether a failure of the job's current attempt would be retried."""
    if job.attempt >= job.max_attempts:
        return False
    if job.kind != JobKind.DIGEST:
        return True
    next_run = await session.scalar(
        select(Subscription.next_run_at).where(Subscription.id == job.subscription_id)
    )
    return next_run is None or now + retry_delay(job) <= next_run - DIGEST_RETRY_MARGIN


async def fail(session: AsyncSession, job: Job, error: str, now: datetime) -> bool:
    """Record a failed attempt. Returns True if the job will be retried."""
    delay = retry_delay(job)
    retry = await will_retry(session, job, now)
    values: dict[str, Any] = {"locked_by": None, "last_error": error[:2000]}
    if retry:
        values |= {"state": JobState.QUEUED, "scheduled_at": now + delay}
    else:
        values |= {"state": JobState.FAILED, "finished_at": now}
    try:
        async with session.begin_nested():
            await session.execute(update(Job).where(Job.id == job.id).values(**values))
    except IntegrityError:
        # A job of the same kind was queued meanwhile; that one carries on instead.
        await session.execute(
            update(Job)
            .where(Job.id == job.id)
            .values(state=JobState.CANCELLED, finished_at=now, locked_by=None, last_error=error)
        )
        return False
    return retry


async def requeue_expired(session: AsyncSession, now: datetime, lease: timedelta) -> list[int]:
    """Put back jobs whose worker stopped renewing the lease (crash, kill)."""
    result = await session.execute(
        update(Job)
        .where(Job.state == JobState.RUNNING, Job.locked_at < now - lease)
        .values(state=JobState.QUEUED, locked_by=None, scheduled_at=now)
        .returning(Job.id)
    )
    return list(result.scalars())


async def requeue_running(session: AsyncSession, now: datetime) -> list[int]:
    """At startup of the only worker: every job still marked running was orphaned."""
    result = await session.execute(
        update(Job)
        .where(Job.state == JobState.RUNNING)
        .values(state=JobState.QUEUED, locked_by=None, scheduled_at=now)
        .returning(Job.id)
    )
    return list(result.scalars())
