"""Worker process: scheduler and job execution.

The worker owns the scheduler, every job (import, sync, digest, rebaseline) and
every outbound integration. One loop plans work from the schedules (digests on
cron, periodic syncs), claims due jobs up to a concurrency limit, and reports
system problems and a daily heartbeat to the admin channel. When the configuration
table changes (the admin group's /set, ADR 0020), the loop reloads it: jobs started
afterwards use the new values; ``WORKER_STARTUP_KEYS`` wait for a restart, and an
invalid configuration is reported and ignored.
"""

import asyncio
import dataclasses
import os
import shutil
import signal
import socket
import time
from datetime import datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import func, select

from repo_digest import __version__
from repo_digest.config import (
    WORKER_STARTUP_KEYS,
    ConfigError,
    WorkerConfig,
    get_settings,
    load_worker_config,
)
from repo_digest.github.client import GitHubClient
from repo_digest.gitmirror.mirror import GitLimits
from repo_digest.jobs.handlers import Outcome, Services, handle, on_final_failure
from repo_digest.jobs.live import GRACE_SECONDS, MARKER
from repo_digest.logs import configure_logging
from repo_digest.sandbox.client import SandboxClient
from repo_digest.scheduler import queue
from repo_digest.scheduler.cron import InvalidScheduleError, Schedule
from repo_digest.scheduler.planner import plan_digests, plan_syncs
from repo_digest.startup import wait_for_config
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.storage.models import (
    Configuration,
    Job,
    JobKind,
    JobState,
    Run,
    RunResult,
    Subscription,
)
from repo_digest.telegram import messages
from repo_digest.telegram.admin import AdminNotifier
from repo_digest.telegram.client import TelegramClient

log = structlog.get_logger("repo_digest.worker")


class Worker:
    def __init__(self, services: Services, worker_id: str) -> None:
        self.services = services
        self.worker_id = worker_id
        config = services.config
        self.lease = timedelta(minutes=config.job_lease_minutes)
        self.sync_interval = timedelta(minutes=config.sync_interval_minutes)
        self.heartbeat = Schedule.parse(config.heartbeat_cron, config.heartbeat_timezone)
        self.next_heartbeat = self.heartbeat.next_after(services.clock())
        self.tasks: set[asyncio.Task[None]] = set()
        self.kinds: dict[asyncio.Task[None], str] = {}
        self.wake = asyncio.Event()
        self.next_sweep = services.clock()
        self.orphans: set[Path] = set()
        # Rows and last change of the configuration table; None until the first tick.
        self.config_mark: tuple[int, datetime | None] | None = None

    async def run(self, stop: asyncio.Event) -> None:
        await self.recover()
        await self.services.admin.notify(messages.admin_note(f"worker {__version__} started"))
        log.info("worker.started", worker_id=self.worker_id)
        while not stop.is_set():
            try:
                await self.tick()
                await self.dispatch()
            except Exception:
                log.exception("worker.loop_error")
            self.wake.clear()
            stopper = asyncio.ensure_future(stop.wait())
            waker = asyncio.ensure_future(self.wake.wait())
            await asyncio.wait(
                {stopper, waker},
                timeout=self.services.config.poll_interval_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            stopper.cancel()
            waker.cancel()
        log.info("worker.stopping", running_jobs=len(self.tasks))
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=60)
        log.info("worker.stopped")

    async def recover(self) -> None:
        """Requeue jobs left running by a previous process (single-worker deployment)."""
        async with self.services.sessions() as session, session.begin():
            ids = await queue.requeue_running(session, self.services.clock())
        if ids:
            log.warning("worker.requeued_jobs", job_ids=ids)

    async def tick(self) -> None:
        await self.reload_config()
        now = self.services.clock()
        async with self.services.sessions() as session, session.begin():
            await plan_digests(session, now)
            await plan_syncs(session, now, self.sync_interval)
            expired = await queue.requeue_expired(session, now, self.lease)
        if expired:
            log.warning("worker.lease_expired", job_ids=expired)
        if now >= self.next_heartbeat:
            await self.send_heartbeat(now)
            self.next_heartbeat = self.heartbeat.next_after(now)
        if now >= self.next_sweep:
            await self.sweep_data_dirs()
            self.next_sweep = now + self.sync_interval

    async def reload_config(self) -> None:
        """Pick up configuration edited while the worker runs; running jobs keep theirs."""
        async with self.services.sessions() as session:
            rows, changed_at = (
                await session.execute(select(func.count(), func.max(Configuration.updated_at)))
            ).one()
        mark = (int(rows), changed_at)
        if self.config_mark is None or mark == self.config_mark:
            self.config_mark = mark  # the first tick: the startup configuration is current
            return
        self.config_mark = mark
        try:
            async with self.services.sessions() as session:
                fresh = await load_worker_config(session)
        except ConfigError as exc:
            log.warning("worker.config_invalid", error=str(exc))
            await self.services.admin.notify(
                messages.admin_note(f"worker: cấu hình mới không dùng được, giữ cấu hình cũ: {exc}")
            )
            return
        old = self.services.config
        changed = sorted(
            name.upper()
            for name in type(old).model_fields
            if getattr(old, name) != getattr(fresh, name)
        )
        if not changed:
            return
        heartbeat = self.heartbeat
        try:
            if (fresh.heartbeat_cron, fresh.heartbeat_timezone) != (
                old.heartbeat_cron, old.heartbeat_timezone,
            ):  # fmt: skip
                heartbeat = Schedule.parse(fresh.heartbeat_cron, fresh.heartbeat_timezone)
        except InvalidScheduleError as exc:  # a bad value must never stop the planning
            log.warning("worker.config_invalid", error=str(exc))
            await self.services.admin.notify(
                messages.admin_note(f"worker: HEARTBEAT_* không hợp lệ, giữ cấu hình cũ: {exc}")
            )
            return
        self.services = dataclasses.replace(self.services, config=fresh)
        self.lease = timedelta(minutes=fresh.job_lease_minutes)
        self.sync_interval = timedelta(minutes=fresh.sync_interval_minutes)
        if heartbeat is not self.heartbeat:
            self.heartbeat = heartbeat
            self.next_heartbeat = heartbeat.next_after(self.services.clock())
        later = [key for key in changed if key in WORKER_STARTUP_KEYS]
        log.info("worker.config_reloaded", keys=changed, needs_restart=later)
        if later:
            await self.services.admin.notify(
                messages.admin_note(
                    f"worker: {', '.join(later)} chỉ áp dụng sau khi worker khởi động lại"
                )
            )

    async def sweep_data_dirs(self) -> None:
        """Delete data directories of deleted subscriptions, and stale temporary clones.

        A directory is removed only when it was already orphaned at the previous
        sweep, so a job still finishing for a just-deleted subscription is left alone.
        """
        root = self.services.data_dir / "subscriptions"
        async with self.services.sessions() as session:
            rows = (
                await session.execute(select(Subscription.id, Subscription.live_snapshot))
            ).all()
        ids = {str(i) for i, _ in rows}
        live = {str(snapshot["name"]) for _, snapshot in rows if snapshot}
        orphans, removed = await asyncio.to_thread(
            _sweep, root, ids, self.orphans, self.services.workspaces_dir, live
        )
        self.orphans = orphans
        if removed:
            log.info("worker.data_dirs_removed", paths=removed)

    async def dispatch(self) -> None:
        slots = self.services.config.max_concurrent_jobs
        while len(self.tasks) < slots:
            # Guide updates leave a slot free for digests and syncs (ADR 0018).
            updates = sum(1 for kind in self.kinds.values() if kind == JobKind.GUIDE_UPDATE)
            exclude = (JobKind.GUIDE_UPDATE,) if updates >= max(1, slots - 1) else ()
            async with self.services.sessions() as session, session.begin():
                job = await queue.claim(
                    session, self.worker_id, self.services.clock(), exclude=exclude
                )
            if job is None:
                return
            task = asyncio.create_task(self.execute(job))
            self.tasks.add(task)
            self.kinds[task] = job.kind
            task.add_done_callback(self._job_done)

    def _job_done(self, task: asyncio.Task[None]) -> None:
        self.tasks.discard(task)
        self.kinds.pop(task, None)
        self.wake.set()  # a slot is free: claim the next job without waiting a full poll

    async def execute(self, job: Job) -> None:
        bound = log.bind(job_id=job.id, kind=job.kind, subscription_id=job.subscription_id)
        async with self.services.sessions() as session, session.begin():
            run = Run(subscription_id=job.subscription_id, job_id=job.id, kind=job.kind, details={})
            session.add(run)
            await session.flush()
            run_id = run.id
        renewal = asyncio.create_task(self._renew_lease(job.id))
        error: str | None = None
        outcome: Outcome | None = None
        try:
            outcome = await handle(self.services, job)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            bound.warning("job.failed", attempt=job.attempt, error=error)
        finally:
            renewal.cancel()
        now = self.services.clock()
        async with self.services.sessions() as session, session.begin():
            row = await session.get(Run, run_id)
            if row is not None:
                row.finished_at = now
                row.result = outcome.result if outcome else RunResult.FAILED
                row.details = outcome.details if outcome else {}
                row.error = error
            if outcome is not None:
                await queue.complete(session, job.id, now)
                retried = True
            else:
                assert error is not None  # noqa: S101
                retried = await queue.fail(session, job, error, now)
        if outcome is not None:
            bound.info("job.done", result=outcome.result)
        elif not retried:
            assert error is not None  # noqa: S101
            await on_final_failure(self.services, job, error)

    async def _renew_lease(self, job_id: int) -> None:
        # A failed renewal must not end the loop: the lease would expire and the job
        # would be claimed again while it is still running.
        while True:
            await asyncio.sleep(self.lease.total_seconds() / 3)
            try:
                async with self.services.sessions() as session, session.begin():
                    await queue.renew_lease(session, job_id, self.worker_id, self.services.clock())
            except Exception:
                log.exception("worker.lease_renewal_failed", job_id=job_id)

    async def send_heartbeat(self, now: datetime) -> None:
        since = now - timedelta(days=1)
        async with self.services.sessions() as session:
            counts = await session.execute(
                select(Subscription.status, func.count()).group_by(Subscription.status)
            )
            by_status = {str(status): int(count) for status, count in counts}
            failed = await session.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.state == JobState.FAILED, Job.finished_at >= since)
            )
            runs = await session.scalar(
                select(func.count()).select_from(Run).where(Run.started_at >= since)
            )
        await self.services.admin.notify(
            messages.admin_heartbeat(by_status, failed or 0, runs or 0)
        )
        log.info("worker.heartbeat", subscriptions=by_status, failed_jobs=failed, runs=runs)


async def _serve() -> None:
    settings = get_settings()
    engine = create_engine(settings)
    sessions = session_factory(engine)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def load() -> WorkerConfig:
        async with sessions() as session:
            return await load_worker_config(session)

    config = await wait_for_config(load, "worker", stop=stop)
    if config is None:
        await engine.dispose()
        return
    github = GitHubClient(
        config.github_token.get_secret_value(),
        max_wait=3600,
        concurrency=config.github_concurrency,
    )
    telegram = TelegramClient(
        config.telegram_bot_token.get_secret_value(), api_url=config.telegram_api_url
    )
    services = Services(
        sessions=sessions,
        github=github,
        telegram=telegram,
        admin=AdminNotifier(telegram, config.telegram_admin_chat_id),
        config=config,
        data_dir=settings.data_dir,
        git_limits=GitLimits(config.max_concurrent_clones, config.max_concurrent_fetches),
        sandbox=SandboxClient(settings.sandbox_socket),
        workspaces_dir=settings.data_dir / "workspaces",
    )
    try:
        await Worker(services, f"{socket.gethostname()}-{os.getpid()}").run(stop)
    finally:
        await github.aclose()
        await telegram.aclose()
        await engine.dispose()


def _sweep(
    root: Path,
    ids: set[str],
    previous: set[Path],
    workspaces: Path,
    live: frozenset[str] | set[str] = frozenset(),
) -> tuple[set[Path], list[str]]:
    removed = []
    # Workspaces left by a crash; one in use belongs to a run far shorter than this. The
    # chat agent's current live snapshots stay; retired ones go after their grace period.
    if workspaces.is_dir():
        for workspace in workspaces.iterdir():
            if workspace.name in live:
                continue
            limit = GRACE_SECONDS if MARKER in workspace.name else 12 * 3600
            if time.time() - workspace.stat().st_mtime > limit:
                shutil.rmtree(workspace, ignore_errors=True)
                removed.append(str(workspace))
    if not root.is_dir():
        return set(), removed
    orphans = {path for path in root.iterdir() if path.is_dir() and path.name not in ids}
    for path in orphans & previous:
        shutil.rmtree(path, ignore_errors=True)
        removed.append(str(path))
    # Clones interrupted by a crash; a live clone is younger than its one-hour limit.
    for tmp in root.glob("*/mirror.git.tmp-*"):
        if time.time() - tmp.stat().st_mtime > 2 * 3600:
            shutil.rmtree(tmp, ignore_errors=True)
            removed.append(str(tmp))
    return orphans - previous, removed


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
