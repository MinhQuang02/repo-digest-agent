"""Turns schedules into queued jobs: digests on cron, syncs every interval."""

from datetime import datetime, timedelta

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.scheduler.cron import Schedule
from repo_digest.scheduler.queue import enqueue
from repo_digest.storage.models import JobKind, Subscription, SubscriptionStatus

log = structlog.get_logger(__name__)


async def plan_digests(session: AsyncSession, now: datetime) -> list[int]:
    """Queue a digest for every active subscription whose cron time has come.

    Missed firings (worker down) collapse into one digest: everything since the
    last checkpoint is covered anyway. Subscriptions that are still importing have
    no ``next_run_at``, so their cron ticks are skipped (§3 of the architecture).
    """
    due = await session.scalars(
        select(Subscription)
        .where(Subscription.status == SubscriptionStatus.ACTIVE, Subscription.next_run_at <= now)
        .with_for_update(skip_locked=True)
    )
    queued = []
    for sub in due:
        fired_at = sub.next_run_at
        assert fired_at is not None  # noqa: S101 - guaranteed by the query
        await enqueue(session, sub.id, JobKind.DIGEST, scheduled_at=fired_at)
        schedule = Schedule.parse(sub.cron, sub.timezone)
        sub.last_digest_at = fired_at
        sub.next_run_at = schedule.next_after(now, last_run=fired_at)
        queued.append(sub.id)
        log.info("planner.digest_queued", subscription_id=sub.id, next_run_at=sub.next_run_at)
    return queued


async def plan_syncs(session: AsyncSession, now: datetime, interval: timedelta) -> list[int]:
    """Queue a sync for active and paused subscriptions not synced within `interval`.

    Paused subscriptions are synced too: their sync probes whether the cause is gone.
    The sync job stamps ``last_sync_at`` when it starts, so a failing sync is not
    re-queued before the next interval.
    """
    stale = await session.scalars(
        select(Subscription.id).where(
            Subscription.status.in_([SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED]),
            or_(Subscription.last_sync_at.is_(None), Subscription.last_sync_at <= now - interval),
        )
    )
    queued = []
    for subscription_id in stale:
        if await enqueue(session, subscription_id, JobKind.SYNC, scheduled_at=now):
            queued.append(subscription_id)
    return queued
