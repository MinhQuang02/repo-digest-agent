import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
import respx
from sqlalchemy import select

from repo_digest.jobs import handlers
from repo_digest.jobs.handlers import Outcome, Services
from repo_digest.scheduler import queue
from repo_digest.storage.models import (
    Configuration,
    Job,
    JobKind,
    JobState,
    Run,
    RunResult,
    Subscription,
    SubscriptionStatus,
)
from repo_digest.worker import Worker
from tests.agents import ScriptedGuideModel
from tests.integration.conftest import (
    ADMIN_CHAT,
    BOT_TOKEN,
    GITHUB_API,
    TELEGRAM,
    Clock,
    FakeGitHub,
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
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    async with services.sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.IMPORT, scheduled_at=clock())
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
    new = github.origin.commit("feat: overnight change", {"python/new.py": "n = 1\n"})
    github.pull_request(9, new)
    await drain(worker)

    async with services.sessions() as session:
        runs = (await session.scalars(select(Run).order_by(Run.id))).all()
        jobs = (await session.scalars(select(Job).order_by(Job.id))).all()
    assert [(r.kind, r.result) for r in runs] == [
        (JobKind.IMPORT, RunResult.OK),
        (JobKind.SYNC, RunResult.OK),
        (JobKind.DIGEST, RunResult.OK),
        (JobKind.SYNC, RunResult.OK),
        (JobKind.GUIDE_UPDATE, RunResult.OK),  # after the sync: background work comes last
    ]
    assert all(job.state == JobState.DONE for job in jobs)
    digest = next(job for job in jobs if job.kind == JobKind.DIGEST)
    assert digest.scheduled_at == active.next_run_at
    report = runs[2].details
    assert (report["kind"], report["analysed"]) == ("notable", 1)
    assert report["delivery"]["sha"] == new
    assert "#9</a>" in sent_texts(mock_http, -1001)[-1]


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


async def test_data_of_deleted_subscriptions_is_swept_on_the_second_pass(
    services: Services,
) -> None:
    kept = await add_subscription(services.sessions)
    root = services.data_dir / "subscriptions"
    for name in (str(kept.id), "999"):
        (root / name / "mirror.git").mkdir(parents=True)
    worker = Worker(services, "test-worker")

    await worker.sweep_data_dirs()
    assert (root / "999").exists()  # a job may still be finishing for it
    await worker.sweep_data_dirs()

    assert not (root / "999").exists()
    assert (root / str(kept.id) / "mirror.git").exists()


async def test_cron_ticks_during_an_import_are_skipped(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
    clock: Clock,
) -> None:
    clock.now = clock.now.replace(hour=0, minute=50)  # 07:50 in Ho Chi Minh City
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    async with services.sessions() as session, session.begin():
        await queue.enqueue(session, sub.id, JobKind.IMPORT, scheduled_at=clock())
    mock_http.post(f"{TELEGRAM}/getChatMember").respond(
        json={"ok": True, "result": {"status": "member"}}
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    guide_model.gate = asyncio.Event()  # the guide agents wait: the import stays running
    worker = Worker(services, "test-worker")

    await worker.tick()
    await worker.dispatch()
    for _ in range(200):  # until the agents are waiting on the model
        if guide_model.requests:
            break
        await asyncio.sleep(0.02)
    clock.now = clock.now.replace(hour=1, minute=5)  # 08:05: the cron time has passed
    await worker.tick()

    async with services.sessions() as session:
        kinds = [job.kind for job in await session.scalars(select(Job))]
    assert kinds == [JobKind.IMPORT]  # no digest was queued during the import

    guide_model.gate.set()
    await asyncio.gather(*worker.tasks)
    async with services.sessions() as session:
        active = await session.get(Subscription, sub.id)
    assert active is not None
    assert active.status == SubscriptionStatus.ACTIVE
    # The first digest is tomorrow's 08:00: the tick that fell inside the import is skipped.
    assert active.next_run_at == clock.now.replace(day=16, hour=1, minute=0)


async def test_a_failed_lease_renewal_keeps_renewing(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def flaky_renew(*args: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("database restarted")

    monkeypatch.setattr(queue, "renew_lease", flaky_renew)
    worker = Worker(services, "test-worker")
    worker.lease = timedelta(seconds=0.03)

    renewal = asyncio.create_task(worker._renew_lease(1))
    await asyncio.sleep(0.2)
    renewal.cancel()

    assert calls >= 3  # the first failure did not stop the renewals


async def test_guide_updates_leave_a_slot_for_digests_and_syncs(
    services: Services, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def held(_services: Services, job: Job) -> Outcome:
        await release.wait()
        return Outcome(RunResult.OK, {"kind": job.kind})

    monkeypatch.setattr(handlers, "run_guide_update", held)
    monkeypatch.setattr(handlers, "run_sync", held)
    subs = [await add_subscription(services.sessions, chat_id=-1000 - i) for i in range(3)]
    async with services.sessions() as session, session.begin():
        for sub in subs[:2]:
            await queue.enqueue(session, sub.id, JobKind.GUIDE_UPDATE, scheduled_at=clock())
    config = services.config.model_copy(update={"max_concurrent_jobs": 2})
    worker = Worker(replace(services, config=config), "test-worker")

    await worker.dispatch()
    assert list(worker.kinds.values()) == [JobKind.GUIDE_UPDATE]  # the other one waits

    async with services.sessions() as session, session.begin():
        await queue.enqueue(session, subs[2].id, JobKind.SYNC, scheduled_at=clock())
    await worker.dispatch()
    assert sorted(worker.kinds.values()) == [JobKind.GUIDE_UPDATE, JobKind.SYNC]

    release.set()
    await asyncio.gather(*worker.tasks)
    release.clear()
    await worker.dispatch()
    assert list(worker.kinds.values()) == [JobKind.GUIDE_UPDATE]  # now the second one
    release.set()
    await asyncio.gather(*worker.tasks)


async def test_the_worker_reloads_configuration_edited_while_it_runs(
    services: Services, mock_http: respx.MockRouter
) -> None:
    async def put(**values: str) -> None:
        async with services.sessions() as session, session.begin():
            for key, value in values.items():
                await session.merge(Configuration(key=key, value=value))

    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    await put(GITHUB_TOKEN="github_pat_test", TELEGRAM_BOT_TOKEN=BOT_TOKEN,
              TELEGRAM_ADMIN_CHAT_ID=str(ADMIN_CHAT))  # fmt: skip
    worker = Worker(services, "test-worker")
    await worker.tick()  # the table as the worker started with it
    assert worker.services.config.max_concurrent_jobs == 2

    await put(MAX_CONCURRENT_JOBS="3", SYNC_INTERVAL_MINUTES="30", GITHUB_CONCURRENCY="8")
    await worker.tick()

    assert worker.services.config.max_concurrent_jobs == 3
    assert worker.sync_interval == timedelta(minutes=30)
    assert services.config.max_concurrent_jobs == 2  # what running jobs hold is unchanged
    [note] = sent_texts(mock_http, ADMIN_CHAT)
    assert "GITHUB_CONCURRENCY chỉ áp dụng sau khi worker khởi động lại" in note

    await put(MAX_CONCURRENT_JOBS="lots")
    await worker.tick()

    assert worker.services.config.max_concurrent_jobs == 3  # an invalid table is ignored
    assert "MAX_CONCURRENT_JOBS" in sent_texts(mock_http, ADMIN_CHAT)[-1]
    await worker.tick()
    assert len(sent_texts(mock_http, ADMIN_CHAT)) == 2  # reported once

    await put(MAX_CONCURRENT_JOBS="4", HEARTBEAT_CRON="every morning")  # past check_value
    await worker.tick()  # the planning still runs

    assert worker.services.config.max_concurrent_jobs == 3
    assert "HEARTBEAT_* không hợp lệ" in sent_texts(mock_http, ADMIN_CHAT)[-1]
