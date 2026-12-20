"""Job handlers.

- import: records ``base_sha``, clones the mirror, takes the tag and release
  baselines, builds the project guide at ``base_sha`` in staging (resumable), then
  activates the subscription in one transaction (guide pointer + checkpoint #0 +
  state + ``next_run_at``);
- sync: checks that the repository and the chat are still reachable (pausing and
  resuming the subscription), then runs the LLM-free collection
  (``tracking.collect.sync_repository``) and refreshes the live snapshot of the
  synced HEAD that the chat agent reads (``jobs.live``, ADR 0017);
- digest: collection, group analyses, composition, delivery and ack, which queues
  the guide update (``digest.pipeline``);
- guide_update: the guide catches up with the acknowledged digests, after the due
  digests (ADR 0009, ADR 0018);
- rebaseline: builds a new guide at the checkpoint SHA in staging (ADR 0009) and
  swaps it in with one transaction.

A handler raising an exception fails the attempt; the worker retries the job and
calls ``on_final_failure`` once no attempts are left.
"""

import asyncio
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.agent.models import build_model
from repo_digest.config import WorkerConfig
from repo_digest.github.client import GitHubClient, Repository, RepositoryNotFoundError
from repo_digest.gitmirror.mirror import GitLimits, Mirror
from repo_digest.guide.builder import GuideRequest, GuideResult, ModelFactory, build_guide
from repo_digest.guide.store import write_version
from repo_digest.jobs.live import refresh_live_snapshot
from repo_digest.monitor.alerts import deliver as deliver_alerts
from repo_digest.monitor.alerts import run_monitors
from repo_digest.sandbox.client import SandboxClient
from repo_digest.scheduler.cron import Schedule
from repo_digest.storage.models import (
    Checkpoint,
    GuideVersion,
    Job,
    JobKind,
    Release,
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
from repo_digest.tracking.collect import (
    Position,
    ensure_mirror,
    latest_checkpoint,
    sync_repository,
)
from repo_digest.tracking.context import RepoContext
from repo_digest.tracking.refs import sync_releases, sync_tags

log = structlog.get_logger(__name__)


def utcnow() -> datetime:
    return datetime.now(UTC)


def github_git_url(owner: str, name: str) -> str:
    return f"https://github.com/{owner}/{name}.git"


@dataclass(frozen=True)
class Services:
    sessions: async_sessionmaker[AsyncSession]
    github: GitHubClient
    telegram: TelegramClient
    admin: AdminNotifier
    config: WorkerConfig
    clock: Callable[[], datetime] = utcnow
    data_dir: Path = Path("data")
    git_limits: GitLimits = field(default_factory=GitLimits)
    git_url: Callable[[str, str], str] = github_git_url
    git_protocols: str = "https"
    sandbox: SandboxClient | None = None
    workspaces_dir: Path = Path("data/workspaces")
    models: ModelFactory | None = None  # tests inject scripted models

    def subscription_dir(self, subscription_id: int) -> Path:
        return self.data_dir / "subscriptions" / str(subscription_id)

    def model_factory(self) -> ModelFactory:
        return self.models or (lambda kind: build_model(kind, self.config))

    def repo_context(self, sub: Subscription) -> RepoContext:
        mirror = Mirror(
            self.subscription_dir(sub.id) / "mirror.git",
            self.git_url(sub.repo_owner, sub.repo_name),
            self.git_limits,
            protocols=self.git_protocols,
            min_free_bytes=self.config.min_free_disk_mb * 2**20,
            token=self.config.github_token.get_secret_value(),
        )
        return RepoContext(
            subscription_id=sub.id,
            owner=sub.repo_owner,
            name=sub.repo_name,
            default_branch=sub.default_branch,
            mirror=mirror,
            github=self.github,
            sessions=self.sessions,
            config=self.config,
            clock=self.clock,
        )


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
            return await run_digest(services, job)
        case JobKind.REBASELINE:
            return await run_rebaseline(services, job)
        case JobKind.GUIDE_UPDATE:
            return await run_guide_update(services, job)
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
        services, job.subscription_id, chat_id, thread_id, messages.import_failed(repo, error[:300])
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

    # 2. Mirror pinned at the base, the tag and release baselines, then the project
    #    guide at base_sha, built in staging so a retry reuses everything already done.
    async with services.sessions() as session:
        sub = await session.get(Subscription, job.subscription_id)
        if sub is None or sub.status != SubscriptionStatus.IMPORTING:
            return skipped("subscription is not importing")
        assert sub.base_sha is not None  # noqa: S101
        assert sub.base_observed_at is not None  # noqa: S101
        ctx = services.repo_context(sub)
        base = Position(sub.base_sha, sub.base_observed_at, 0)
        base_observed_at, import_model = sub.base_observed_at, sub.import_model
    cloned = await ensure_mirror(ctx, base)
    await sync_tags(ctx, now=services.clock())
    await sync_releases(ctx, now=services.clock(), base_observed_at=base_observed_at)
    guide, staging = await _build_guide(services, ctx, base.sha, import_model, "import")
    path = await write_version(
        services.subscription_dir(ctx.subscription_id), base.sha, guide.markdown
    )

    # 3. Activation, in one transaction: guide pointer, checkpoint #0 = base_sha, state,
    #    next_run_at.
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
        version = _guide_version(sub.id, sub.base_sha, path, guide, "import", services.clock())
        session.add(version)
        await session.flush()
        sub.guide_version_id, sub.guide_sha = version.id, sub.base_sha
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
    await asyncio.to_thread(shutil.rmtree, staging, True)
    live = await refresh_live_snapshot(services, ctx, base_sha)
    await _notify_chat(
        services,
        job.subscription_id,
        chat_id,
        thread_id,
        messages.import_ready(repo_name, first_digest_at, timezone),
    )
    return Outcome(
        RunResult.OK,
        {
            "base_sha": base_sha,
            "cloned": cloned,
            "guide": guide.summary(),
            "guide_path": path,
            "live_snapshot": live,
        },
    )


async def run_rebaseline(services: Services, job: Job) -> Outcome:
    """A new guide at the checkpoint SHA, swapped in with one transaction (ADR 0009)."""
    async with services.sessions() as session:
        sub = await session.get(Subscription, job.subscription_id)
        if sub is None or sub.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED):
            return skipped("subscription is neither active nor paused")
        ctx = services.repo_context(sub)
        model = str(job.payload.get("model") or sub.import_model)
        repo_name = _repo_name(sub)
    checkpoint = await latest_checkpoint(ctx)
    await ensure_mirror(ctx, checkpoint)
    guide, staging = await _build_guide(services, ctx, checkpoint.sha, model, "rebaseline")
    path = await write_version(
        services.subscription_dir(ctx.subscription_id), checkpoint.sha, guide.markdown
    )
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, job.subscription_id, with_for_update=True)
        if sub is None:
            return skipped("subscription deleted")
        version = _guide_version(
            sub.id, checkpoint.sha, path, guide, "rebaseline", services.clock()
        )
        session.add(version)
        await session.flush()
        sub.guide_version_id, sub.guide_sha = version.id, checkpoint.sha
    await asyncio.to_thread(shutil.rmtree, staging, True)
    await services.admin.notify(
        messages.admin_note(
            f"#{job.subscription_id} {repo_name}: guide mới tại {checkpoint.sha[:12]} "
            f"({guide.tokens} token, {guide.model_label}, {round(guide.seconds)} s)"
        )
    )
    return Outcome(
        RunResult.OK, {"sha": checkpoint.sha, "guide": guide.summary(), "guide_path": path}
    )


async def _build_guide(
    services: Services, ctx: RepoContext, sha: str, model: str, kind: str
) -> tuple[GuideResult, Path]:
    if services.sandbox is None:
        raise RuntimeError("the sandbox service is not configured")
    async with services.sessions() as session:
        releases = [
            f"{tag} ({published:%Y-%m-%d})" if published else tag
            for tag, published in await session.execute(
                select(Release.tag_name, Release.published_at)
                .where(Release.subscription_id == ctx.subscription_id, Release.deleted_at.is_(None))
                .order_by(Release.published_at.desc().nulls_last())
                .limit(20)
            )
        ]
    staging = services.subscription_dir(ctx.subscription_id) / "staging" / f"{kind}-{sha[:12]}"
    request = GuideRequest(
        repo=ctx.full_name,
        sha=sha,
        model=model,
        staging=staging,
        workspace=services.workspaces_dir / f"{ctx.subscription_id}-{kind}-{sha[:12]}",
        mirror=ctx.mirror,
        releases=releases,
    )
    guide = await build_guide(
        request,
        sandbox=services.sandbox,
        models=services.model_factory(),
        config=services.config,
        clock=services.clock,
    )
    log.info(
        "guide.built",
        subscription_id=ctx.subscription_id,
        kind=kind,
        sha=sha,
        tokens=guide.tokens,
        seconds=round(guide.seconds),
    )
    return guide, staging


def _guide_version(
    subscription_id: int, sha: str, path: str, guide: GuideResult, kind: str, now: datetime
) -> GuideVersion:
    # created_at follows the worker's clock: digests acknowledged after it feed the
    # next guide update.
    return GuideVersion(
        created_at=now,
        subscription_id=subscription_id,
        sha=sha,
        path=path,
        model=guide.model_label,
        kind=kind,
        tokens=guide.tokens,
        details=guide.summary(),
    )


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
    except RepositoryNotFoundError:
        problem = "kho mã không còn đọc được bằng GitHub token (đã xóa hoặc token mất quyền)"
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
        ctx = services.repo_context(sub)

    for note in notes:
        await services.admin.notify(messages.admin_note(f"#{subscription_id} {repo_name}: {note}"))
    if transition == "paused":
        assert problem is not None  # noqa: S101
        await services.admin.notify(messages.admin_paused(subscription_id, repo_name, problem))
    elif transition == "resumed":
        await services.admin.notify(messages.admin_resumed(subscription_id, repo_name))
    details: dict[str, Any] = {"transition": transition, "problem": problem, "notes": notes}
    # A subscription paused only because of Telegram keeps collecting (architecture §3).
    if repository is not None:
        details["collection"] = collection = await sync_repository(ctx)
        details["live_snapshot"] = await refresh_live_snapshot(services, ctx, collection["head"])
        if limitations := collection["force_pushes"]["limitations"]:
            await services.admin.notify(
                messages.admin_limitations(subscription_id, repo_name, limitations)
            )
        details["monitors"] = await run_monitors(ctx)
        details["alerts"] = await deliver_alerts(
            services.sessions, services.telegram, subscription_id, now=services.clock()
        )
    return Outcome(RunResult.OK, details)


async def run_digest(services: Services, job: Job) -> Outcome:
    """The digest (``digest.pipeline``); ``from_sha`` in the payload starts it earlier."""
    from repo_digest.digest.pipeline import run_digest as pipeline

    start = None
    if from_sha := job.payload.get("from_sha"):
        async with services.sessions() as session:
            sub = await session.get(Subscription, job.subscription_id)
            if sub is None:
                return skipped("subscription deleted")
            ctx = services.repo_context(sub)
        start = await _position_of(ctx, str(from_sha))
    details = await pipeline(services, job, start)
    if details is None:
        return skipped("subscription is not active")
    return Outcome(RunResult.OK, details)


async def run_guide_update(services: Services, job: Job) -> Outcome:
    from repo_digest.digest.pipeline import run_guide_update as pipeline

    details = await pipeline(services, job)
    if details is None:
        return skipped("subscription is neither active nor paused")
    return Outcome(RunResult.OK, details)


async def _position_of(ctx: RepoContext, sha: str) -> Position:
    """A range start for testing: any commit, seen when it was committed."""
    await ensure_mirror(ctx, await latest_checkpoint(ctx))
    if not await ctx.mirror.has_commit(sha):
        await ctx.mirror.fetch(sha, "refs/digest/start")
    info = (await ctx.mirror.commits([sha]))[sha]
    return Position(sha, info.committed_at)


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
    if sub.private != repo.private:
        if sub.base_sha is not None:  # not on the import's first look
            notes.append("kho mã chuyển sang " + ("private" if repo.private else "public"))
        sub.private = repo.private
    return notes


def _repo_name(sub: Subscription) -> str:
    return f"{sub.repo_owner}/{sub.repo_name}"
