import asyncio
from datetime import timedelta

import respx
from sqlalchemy import select

from repo_digest.jobs.handlers import Services
from repo_digest.scheduler import queue
from repo_digest.storage.models import (
    Job,
    JobKind,
    JobState,
    Run,
    RunResult,
    Subscription,
    SubscriptionStatus,
)
from repo_digest.worker import Worker
from tests.integration.conftest import (
    ADMIN_CHAT,
    GITHUB_API,
    HEAD,
    REPO_JSON,
    TELEGRAM,
    Clock,
    add_subscription,
    sent_texts,
    telegram_ok,
)


async def drain(worker: Worker) -> None:
    """Plan, claim and finish everything that is due now."""
    for _ in range(10):
        await worker.tick()
        await worker.dispatch()
        if not worker.tasks:
            return
        await asyncio.gather(*worker.tasks)
    raise AssertionError("work did not settle")


async def test_import_then_digest_on_cron(
    services: Services, mock_http: respx.MockRouter, clock: Clock
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    async with services.sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.IMPORT, scheduled_at=clock())
    mock_http.get(f"{GITHUB_API}/repositories/123").respond(json=REPO_JSON)
    mock_http.get(f"{GITHUB_API}/repos/sgl-project/sglang/commits/main").respond(text=HEAD)
    mock_http.post(f"{TELEGRAM}/getChatMember").respond(
        json={"ok": True, "result": {"status": "member"}}
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    worker = Worker(services, "test-worker")

    await drain(worker)  # import activates the subscription, then a first sync runs

    async with services.sessions() as session:
        active = await session.get(Subscription, sub.id)
    assert active is not None
    assert active.status == SubscriptionStatus.ACTIVE
    assert active.next_run_at is not None

    clock.now = active.next_run_at + timedelta(minutes=1)  # cron time has come
    await drain(worker)

    async with services.sessions() as session:
        runs = (await session.scalars(select(Run).order_by(Run.id))).all()
        jobs = (await session.scalars(select(Job).order_by(Job.id))).all()
    assert [(r.kind, r.result) for r in runs] == [
        (JobKind.IMPORT, RunResult.OK),
        (JobKind.SYNC, RunResult.OK),
        (JobKind.DIGEST, RunResult.SKIPPED),
        (JobKind.SYNC, RunResult.OK),
    ]
    assert all(job.state == JobState.DONE for job in jobs)
    digest = next(job for job in jobs if job.kind == JobKind.DIGEST)
    assert digest.scheduled_at == active.next_run_at


async def test_failing_job_is_retried_then_reported(
    services: Services, mock_http: respx.MockRouter, clock: Clock
) -> None:
    sub = await add_subscription(services.sessions)
    async with services.sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock(), max_attempts=2)
    mock_http.get(f"{GITHUB_API}/repositories/123").respond(500)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    worker = Worker(services, "test-worker")

    await worker.dispatch()
    await asyncio.gather(*worker.tasks)
    clock.advance(timedelta(minutes=2))
    await worker.dispatch()
    await asyncio.gather(*worker.tasks)

    async with services.sessions() as session:
        job = await session.scalar(select(Job))
        runs = (await session.scalars(select(Run))).all()
    assert job is not None
    assert job.state == JobState.FAILED
    assert [run.result for run in runs] == [RunResult.FAILED, RunResult.FAILED]
    assert "thất bại sau các lần thử lại" in sent_texts(mock_http, ADMIN_CHAT)[0]


async def test_heartbeat_reports_to_the_admin_channel(
    services: Services, mock_http: respx.MockRouter, clock: Clock
) -> None:
    await add_subscription(services.sessions)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    worker = Worker(services, "test-worker")
    clock.now = worker.next_heartbeat

    await worker.tick()

    [heartbeat] = sent_texts(mock_http, ADMIN_CHAT)
    assert "active: 1" in heartbeat
    assert worker.next_heartbeat > clock()


async def test_restart_requeues_jobs_left_running(services: Services, clock: Clock) -> None:
    sub = await add_subscription(services.sessions)
    async with services.sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.SYNC, scheduled_at=clock())
    async with services.sessions() as session, session.begin():
        assert await queue.claim(session, "old-process", clock()) is not None

    await Worker(services, "new-process").recover()

    async with services.sessions() as session:
        job = await session.scalar(select(Job))
    assert job is not None
    assert job.state == JobState.QUEUED
