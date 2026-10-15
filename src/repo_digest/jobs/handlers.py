"""Job handlers.

Phase P1 scope:
- import: records ``base_sha`` and activates the subscription in one transaction
  (checkpoint #0 + state + ``next_run_at``); building the guide arrives in P3;
- sync: checks that the repository and the chat are still reachable, pauses the
  subscription when they are not and resumes it when they are again; collecting
  changes arrives in P2;
- digest and rebaseline: placeholders until P4 and P3.

A handler raising an exception fails the attempt; the worker retries the job and
calls ``on_final_failure`` once no attempts are left.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.config import WorkerConfig
from repo_digest.github.client import GitHubClient, Repository, RepositoryNotFoundError
from repo_digest.scheduler.cron import Schedule
from repo_digest.storage.models import (
    Checkpoint,
    Job,
    JobKind,
    RunResult,
    Subscription,
    SubscriptionStatus,
)
from repo_digest.telegram import messages
from repo_digest.telegram.admin import AdminNotifier
from repo_digest.telegram.client import (
    MEMBER_STATUSES,
    ChatMigratedError,
    ChatUnavailableError,
    TelegramClient,
)

log = structlog.get_logger(__name__)


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Services:
    sessions: async_sessionmaker[AsyncSession]
    github: GitHubClient
    telegram: TelegramClient
    admin: AdminNotifier
    config: WorkerConfig
    clock: Callable[[], datetime] = utcnow


@dataclass
class Outcome:
    result: RunResult
    details: dict[str, Any] = field(default_factory=dict)


def skipped(reason: str) -> Outcome:
    return Outcome(RunResult.SKIPPED, {"reason": reason})


async def handle(services: Services, job: Job) -> Outcome:
    match job.kind:
        case JobKind.IMPORT:
            return await run_import(services, job)
        case JobKind.SYNC:
            return await run_sync(services, job)
        case JobKind.DIGEST:
            return await run_placeholder(services, job, "digest generation arrives in phase P4")
        case JobKind.REBASELINE:
            return await run_placeholder(services, job, "guide rebuild arrives in phase P3")
        case _:
            raise ValueError(f"unknown job kind {job.kind!r}")


async def on_final_failure(services: Services, job: Job, error: str) -> None:
    """Called once a job has failed its last attempt."""
    if job.kind != JobKind.IMPORT:
        await services.admin.notify(messages.admin_job_failed(job.subscription_id, job.kind, error))
        return
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, job.subscription_id, with_for_update=True)
        if sub is None or sub.status != SubscriptionStatus.IMPORTING:
            return
        sub.status = SubscriptionStatus.FAILED
        sub.status_reason = error[:500]
        repo, chat_id, thread_id = _repo_name(sub), sub.chat_id, sub.thread_id
    await services.admin.notify(messages.admin_import_failed(job.subscription_id, repo, error))
    await _notify_chat(
        services, job.subscription_id, chat_id, thread_id, messages.import_failed(repo, error)
    )


async def run_import(services: Services, job: Job) -> Outcome:
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, job.subscription_id)
        if sub is None or sub.status != SubscriptionStatus.IMPORTING:
            return skipped("subscription is not importing")
        repo_id, has_base = sub.repo_id, sub.base_sha is not None

    # 1. Record base_sha first: HEAD as read when the import starts. A retried import
    #    keeps the original base, since staged work was built from it.
    if not has_base:
        repo = await services.github.get_repository_by_id(repo_id)
        observed_at = services.clock()  # taken before reading HEAD (§7, invariant 1)
        head = await services.github.get_branch_head(repo.owner, repo.name, repo.default_branch)
        async with services.sessions() as session, session.begin():
            sub = await session.get(Subscription, job.subscription_id, with_for_update=True)
            if sub is None or sub.status != SubscriptionStatus.IMPORTING:
                return skipped("subscription is not importing")
            _apply_repository(sub, repo)
            sub.base_sha, sub.base_observed_at = head, observed_at

    # 2. Phase P3 builds the project guide in staging here.

    # 3. Activation, in one transaction: checkpoint #0 = base_sha, state, next_run_at.
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, job.subscription_id, with_for_update=True)
        if sub is None or sub.status != SubscriptionStatus.IMPORTING:
            return skipped("subscription is not importing")
        assert sub.base_sha is not None  # noqa: S101
        assert sub.base_observed_at is not None  # noqa: S101
        schedule = Schedule.parse(sub.cron, sub.timezone)
        session.add(
            Checkpoint(
                subscription_id=sub.id, seq=0, sha=sub.base_sha, observed_at=sub.base_observed_at
            )
        )
        sub.status = SubscriptionStatus.ACTIVE
        sub.status_reason = None
        sub.next_run_at = schedule.next_after(services.clock())
        base_sha, first_digest_at = sub.base_sha, sub.next_run_at
        repo_name, timezone, chat_id, thread_id = (
            _repo_name(sub),
            sub.timezone,
            sub.chat_id,
            sub.thread_id,
        )
    log.info("import.activated", subscription_id=job.subscription_id, base_sha=base_sha)
    await _notify_chat(
        services,
        job.subscription_id,
        chat_id,
        thread_id,
        messages.import_ready(repo_name, first_digest_at, timezone),
    )
    return Outcome(RunResult.OK, {"base_sha": base_sha})


async def run_sync(services: Services, job: Job) -> Outcome:
    now = services.clock()
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, job.subscription_id, with_for_update=True)
        if sub is None or sub.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED):
            return skipped("subscription is neither active nor paused")
        sub.last_sync_at = now  # stamped first, so a failing sync waits a full interval
        repo_id, chat_id = sub.repo_id, sub.chat_id

    repository: Repository | None = None
    problem: str | None = None
    try:
        repository = await services.github.get_repository_by_id(repo_id)
        if repository.private:
            problem = "kho mã đã chuyển sang private"
    except RepositoryNotFoundError:
        problem = "kho mã không còn truy cập được (đã xóa, chuyển private hoặc đổi quyền)"
    new_chat_id: int | None = None
    try:
        status = await services.telegram.bot_status(chat_id)
        if status not in MEMBER_STATUSES:
            problem = problem or f"bot không còn trong nhóm chat (trạng thái {status})"
    except ChatMigratedError as exc:
        new_chat_id = exc.new_chat_id
    except ChatUnavailableError as exc:
        problem = problem or f"bot không gửi được tin vào nhóm chat ({exc.description})"

    notes: list[str] = []
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, job.subscription_id, with_for_update=True)
        if sub is None:
            return skipped("subscription deleted")
        if repository is not None:
            notes += _apply_repository(sub, repository)
        if new_chat_id is not None:
            notes.append(f"chat {sub.chat_id} đã nâng cấp thành supergroup {new_chat_id}")
            sub.chat_id = new_chat_id
        transition = _pause_or_resume(sub, problem, now)
        repo_name, subscription_id = _repo_name(sub), sub.id

    for note in notes:
        await services.admin.notify(messages.admin_note(f"#{subscription_id} {repo_name}: {note}"))
    if transition == "paused":
        assert problem is not None  # noqa: S101
        await services.admin.notify(messages.admin_paused(subscription_id, repo_name, problem))
    elif transition == "resumed":
        await services.admin.notify(messages.admin_resumed(subscription_id, repo_name))
    return Outcome(RunResult.OK, {"transition": transition, "problem": problem, "notes": notes})


async def run_placeholder(services: Services, job: Job, note: str) -> Outcome:
    async with services.sessions() as session:
        sub = await session.get(Subscription, job.subscription_id)
        if sub is None or sub.status != SubscriptionStatus.ACTIVE:
            return skipped("subscription is not active")
    return Outcome(RunResult.SKIPPED, {"note": note, "payload": job.payload})


async def pause(services: Services, subscription_id: int, reason: str) -> None:
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, subscription_id, with_for_update=True)
        if sub is None or _pause_or_resume(sub, reason, services.clock()) != "paused":
            return
        repo_name = _repo_name(sub)
    await services.admin.notify(messages.admin_paused(subscription_id, repo_name, reason))


def _pause_or_resume(sub: Subscription, problem: str | None, now: datetime) -> str | None:
    if sub.status == SubscriptionStatus.ACTIVE and problem:
        sub.status, sub.status_reason = SubscriptionStatus.PAUSED, problem
        return "paused"
    if sub.status == SubscriptionStatus.PAUSED and not problem:
        sub.status, sub.status_reason = SubscriptionStatus.ACTIVE, None
        schedule = Schedule.parse(sub.cron, sub.timezone)
        sub.next_run_at = schedule.next_after(now, last_run=sub.last_digest_at)
        return "resumed"
    return None


async def _notify_chat(
    services: Services, subscription_id: int, chat_id: int, thread_id: int | None, text: str
) -> None:
    """Post to a subscription's chat, following a supergroup upgrade once; pause on failure."""
    try:
        await services.telegram.send_message(chat_id, text, thread_id=thread_id)
    except ChatMigratedError as exc:
        async with services.sessions() as session, session.begin():
            sub = await session.get(Subscription, subscription_id, with_for_update=True)
            if sub is not None:
                sub.chat_id = exc.new_chat_id
        await _notify_chat(services, subscription_id, exc.new_chat_id, thread_id, text)
    except ChatUnavailableError as exc:
        await pause(services, subscription_id, f"bot không gửi được tin ({exc.description})")


def _apply_repository(sub: Subscription, repo: Repository) -> list[str]:
    """Follow renames and default-branch changes; returns notes for the admin."""
    notes = []
    if (sub.repo_owner, sub.repo_name) != (repo.owner, repo.name):
        notes.append(f"kho mã đổi tên thành {repo.full_name}")
        sub.repo_owner, sub.repo_name = repo.owner, repo.name
    if sub.default_branch != repo.default_branch:
        notes.append(f"nhánh mặc định đổi từ {sub.default_branch} sang {repo.default_branch}")
        sub.default_branch = repo.default_branch
    return notes


def _repo_name(sub: Subscription) -> str:
    return f"{sub.repo_owner}/{sub.repo_name}"
