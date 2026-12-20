"""Subscription endpoints.

The api only writes subscriptions and jobs. Its only outbound calls are the
synchronous checks: the repository on GitHub, and the bot's ability to post to the
chat (a confirmation message, sent inside the database transaction so a failure
leaves nothing behind).
"""

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.api.schemas import (
    CheckpointOut,
    ErrorOut,
    JobOut,
    RebaselineRequest,
    RunOut,
    SubscriptionCreate,
    SubscriptionOut,
    SubscriptionPatch,
    WatchRuleIn,
)
from repo_digest.api.services import ApiServices, get_services
from repo_digest.github.client import GitHubError, RepositoryNotFoundError, parse_repo_url
from repo_digest.monitor.settings import (
    ALERT_OPTIONS,
    SettingsError,
    checked_rules,
    merged,
    option,
)
from repo_digest.scheduler.cron import InvalidScheduleError, Schedule
from repo_digest.scheduler.queue import enqueue
from repo_digest.storage.models import (
    Checkpoint,
    Job,
    JobKind,
    JobState,
    Run,
    Subscription,
    SubscriptionStatus,
)
from repo_digest.telegram import messages
from repo_digest.telegram.client import ChatMigratedError, TelegramError

router = APIRouter(prefix="/subscriptions")
Services = Annotated[ApiServices, Depends(get_services)]


def _errors(codes: dict[int, str]) -> dict[int | str, dict[str, Any]]:
    """Documented error responses, all with an ``ErrorOut`` body."""
    return {code: {"model": ErrorOut, "description": text} for code, text in codes.items()}


NOT_FOUND = "No subscription with this id."
CREATE_EXAMPLES = {
    "daily": {
        "summary": "sglang every day at 08:00 Vietnam time",
        "value": {
            "repo_url": "https://github.com/sgl-project/sglang",
            "cron": "0 8 * * *",
            "timezone": "Asia/Ho_Chi_Minh",
            "telegram_chat_id": -1001234567890,
        },
    },
    "weekdays_topic": {
        "summary": "Weekdays at 17:30, into a forum topic",
        "value": {
            "repo_url": "pallets/flask",
            "cron": "30 17 * * 1-5",
            "timezone": "Asia/Ho_Chi_Minh",
            "telegram_chat_id": -1001234567890,
            "telegram_thread_id": 42,
        },
    },
    "opus": {
        "summary": "Guide written by Claude Opus instead of GLM",
        "value": {
            "repo_url": "https://github.com/astral-sh/uv",
            "cron": "0 9 * * *",
            "timezone": "Asia/Ho_Chi_Minh",
            "telegram_chat_id": -1001234567890,
            "import_model": "opus",
        },
    },
}
PATCH_EXAMPLES = {
    "schedule": {
        "summary": "Change the time",
        "value": {"cron": "0 15 * * *", "timezone": "Asia/Ho_Chi_Minh"},
    },
    "chat": {"summary": "Move to another group", "value": {"telegram_chat_id": -1009876543210}},
    "topic": {"summary": "Post into a forum topic", "value": {"telegram_thread_id": 42}},
    "no_topic": {"summary": "Leave the forum topic", "value": {"telegram_thread_id": None}},
    "alerts": {
        "summary": "Tell the group when CI breaks or recovers, and about new releases",
        "value": {"alerts": {"ci": "changes", "release": "stable"}},
    },
    "watch": {
        "summary": "Watch pull requests touching the auth code or labelled security",
        "value": {
            "alerts": {"watch": "on"},
            "watch": [
                {"type": "path", "value": "src/auth/**"},
                {"type": "label", "value": "security"},
            ],
        },
    },
}
REBASELINE_EXAMPLES = {
    "default": {"summary": "With the subscription's import model", "value": {}},
    "opus": {"summary": "With Claude Opus", "value": {"model": "opus"}},
}


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["subscriptions"],
    summary="Create a subscription",
    response_description="Created; the import has started (`status: importing`).",
    responses={
        200: {
            "model": SubscriptionOut,
            "description": "This repository already has a subscription for this chat; returned "
            "unchanged.",
        },
        **_errors(
            {
                422: "Invalid input, or a check failed: repository not found or not readable "
                "with the token, invalid cron or time zone, or the bot cannot post to the chat "
                "(the message says which).",
                502: "GitHub could not be reached.",
            }
        ),
    },
)
async def create_subscription(
    body: Annotated[SubscriptionCreate, Body(openapi_examples=CREATE_EXAMPLES)],
    services: Services,
    response: Response,
) -> SubscriptionOut:
    """Start watching a repository for a Telegram group.

    Checks, in order: the repository is public on GitHub; the cron expression and
    time zone are valid; the bot can post to the chat, which **sends a confirmation
    message to the group**. Nothing is stored if a check fails.

    Then the import runs in the background: the repository is mirrored and the LLM
    writes its project guide (10 to 30 minutes for a large repository). Poll
    `GET /subscriptions/{id}` until `status` is `active`; the group is told when the
    first digest comes. Cron times that fall during the import are skipped.
    """
    try:
        owner, name = parse_repo_url(body.repo_url)
    except ValueError as exc:
        raise _unprocessable(str(exc)) from None
    schedule = _schedule(body.cron, body.timezone)
    try:
        repo = await services.github.get_repository(owner, name)
    except RepositoryNotFoundError:
        raise _unprocessable(
            f"repository {owner}/{name} not found, or the GitHub token cannot read it"
        ) from None
    except GitHubError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"GitHub check failed: {exc}") from None

    async with services.sessions() as session:
        existing = await _find(session, repo.id, body.telegram_chat_id)
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            return await _out(session, existing)
        sub = Subscription(
            repo_owner=repo.owner,
            repo_name=repo.name,
            repo_id=repo.id,
            repo_node_id=repo.node_id,
            default_branch=repo.default_branch,
            chat_id=body.telegram_chat_id,
            thread_id=body.telegram_thread_id,
            cron=schedule.expression,
            timezone=body.timezone,
            import_model=body.import_model or services.config.import_model_default,
            status=SubscriptionStatus.IMPORTING,
            private=repo.private,
        )
        session.add(sub)
        try:
            await session.flush()
        except IntegrityError:  # created concurrently by another request
            await session.rollback()
            existing = await _find(session, repo.id, body.telegram_chat_id)
            if existing is None:
                raise
            response.status_code = status.HTTP_200_OK
            return await _out(session, existing)
        await enqueue(
            session,
            sub.id,
            JobKind.IMPORT,
            scheduled_at=services.clock(),
            payload={"model": sub.import_model},
        )
        text = messages.subscription_confirmed(
            repo.full_name,
            repo.default_branch,
            schedule.expression,
            body.timezone,
            private=repo.private,
        )
        await _confirm_chat(session, services, body.telegram_chat_id, body.telegram_thread_id, text)
        await session.commit()
        response.headers["Location"] = f"/subscriptions/{sub.id}"
        return await _out(session, sub)


@router.get("", tags=["subscriptions"], summary="List subscriptions")
async def list_subscriptions(services: Services) -> list[SubscriptionOut]:
    """Every subscription with its state, next digest, last checkpoint and last run."""
    async with services.sessions() as session:
        subs = await session.scalars(select(Subscription).order_by(Subscription.id))
        return [await _out(session, sub) for sub in subs.all()]


@router.get(
    "/{subscription_id}",
    tags=["subscriptions"],
    summary="Get a subscription",
    responses=_errors({404: NOT_FOUND}),
)
async def get_subscription(subscription_id: int, services: Services) -> SubscriptionOut:
    """State, next digest time, the last commit reported (`last_checkpoint`) and the
    latest job run (`last_run`: an import, sync, digest, rebaseline or guide update, with
    its error if it failed). Poll this after creating a subscription or running a digest."""
    async with services.sessions() as session:
        return await _out(session, await _get(session, subscription_id))


@router.patch(
    "/{subscription_id}",
    tags=["subscriptions"],
    summary="Change schedule, chat, alerts or watch rules",
    responses=_errors(
        {
            404: NOT_FOUND,
            409: "The new chat already has a subscription for this repository.",
            422: "Invalid cron, time zone, alert setting or watch rule, or the bot cannot "
            "post to the new chat.",
        }
    ),
)
async def update_subscription(
    subscription_id: int,
    body: Annotated[SubscriptionPatch, Body(openapi_examples=PATCH_EXAMPLES)],
    services: Services,
) -> SubscriptionOut:
    """Only the fields present change. A new schedule moves `next_run_at` (still at
    most one digest per local day). A new chat or topic must accept a confirmation
    message from the bot, which **is posted there**. `alerts` changes only the kinds
    it names; `watch` replaces the rules."""
    fields = body.model_fields_set
    try:
        if body.alerts is not None:
            merged({}, body.alerts)  # checked before anything is read
        rules = (
            checked_rules(r.model_dump() for r in body.watch) if body.watch is not None else None
        )
    except SettingsError as exc:
        raise _unprocessable(str(exc)) from None
    async with services.sessions() as session:
        sub = await _get(session, subscription_id, for_update=True)
        if body.alerts is not None:
            sub.alerts = merged(sub.alerts or {}, body.alerts)
        if rules is not None:
            sub.watch = rules
        cron = body.cron if body.cron is not None else sub.cron
        timezone = body.timezone if body.timezone is not None else sub.timezone
        schedule = _schedule(cron, timezone)
        if (schedule.expression, timezone) != (sub.cron, sub.timezone):
            sub.cron, sub.timezone = schedule.expression, timezone
            if sub.status == SubscriptionStatus.ACTIVE:
                sub.next_run_at = schedule.next_after(services.clock(), last_run=sub.last_digest_at)
        chat_id = body.telegram_chat_id if body.telegram_chat_id is not None else sub.chat_id
        thread_id = body.telegram_thread_id if "telegram_thread_id" in fields else sub.thread_id
        if (chat_id, thread_id) != (sub.chat_id, sub.thread_id):
            if chat_id != sub.chat_id and await _find(session, sub.repo_id, chat_id) is not None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"chat {chat_id} already has a subscription for {_repo(sub)}",
                )
            text = messages.chat_moved_here(_repo(sub), sub.cron, sub.timezone)
            await _confirm_chat(session, services, chat_id, thread_id, text)
            sub.chat_id, sub.thread_id = chat_id, thread_id
        await session.commit()
        return await _out(session, sub)


@router.delete(
    "/{subscription_id}",
    tags=["subscriptions"],
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a subscription",
    responses=_errors({404: NOT_FOUND}),
)
async def delete_subscription(subscription_id: int, services: Services) -> None:
    """Stop scheduling and delete the subscription's rows; the worker removes its files
    (mirror, guides) within two hours. Nothing is posted to the chat. Cannot be undone."""
    async with services.sessions() as session:
        await session.delete(await _get(session, subscription_id, for_update=True))
        await session.commit()


@router.post(
    "/{subscription_id}/run",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["actions"],
    summary="Run a digest now",
    response_description="The queued digest job (the one already queued, if any).",
    responses=_errors(
        {
            404: NOT_FOUND,
            409: "The subscription is not `active` (still importing, paused or failed).",
        }
    ),
)
async def run_digest_now(subscription_id: int, services: Services) -> JobOut:
    """For testing: queue a digest right away instead of waiting for the cron time.

    It covers everything since the last digest and **is posted to the group** like a
    scheduled one. The worker starts it within a minute; the LLM analysis takes a few
    minutes (more on a busy day). Follow it with `GET /subscriptions/{id}`
    (`last_run`, then `last_checkpoint`)."""
    return await _queue(services, subscription_id, JobKind.DIGEST, SubscriptionStatus.ACTIVE)


@router.post(
    "/{subscription_id}/rebaseline",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["actions"],
    summary="Rebuild the project guide",
    response_description="The queued rebaseline job.",
    responses=_errors({404: NOT_FOUND, 409: "The subscription is not `active`."}),
)
async def rebaseline(
    subscription_id: int,
    services: Services,
    body: Annotated[RebaselineRequest | None, Body(openapi_examples=REBASELINE_EXAMPLES)] = None,
) -> JobOut:
    """Write the project guide again from scratch, at the last reported commit, and
    switch to it in one step (10 to 30 minutes). Useful when the guide drifted after many
    updates, or to have it written by another model. Digests wait while it runs; the
    admin channel is told when it is done."""
    model = body.model if body else None
    return await _queue(
        services,
        subscription_id,
        JobKind.REBASELINE,
        SubscriptionStatus.ACTIVE,
        payload={"model": model} if model else None,
    )


@router.post(
    "/{subscription_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["actions"],
    summary="Retry a failed import",
    response_description="The queued import job; `status` is `importing` again.",
    responses=_errors({404: NOT_FOUND, 409: "The subscription is not `failed`."}),
)
async def retry_import(subscription_id: int, services: Services) -> JobOut:
    """Run the import again after it failed (`status: failed`, reason in
    `status_reason`). Work already done (the guide sections already written) is
    reused, not redone."""
    return await _queue(services, subscription_id, JobKind.IMPORT, SubscriptionStatus.FAILED)


async def _queue(
    services: ApiServices,
    subscription_id: int,
    kind: JobKind,
    required: SubscriptionStatus,
    payload: dict[str, str] | None = None,
) -> JobOut:
    async with services.sessions() as session:
        sub = await _get(session, subscription_id, for_update=True)
        if sub.status != required:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"subscription is {sub.status}; this action needs it to be {required}",
            )
        if kind == JobKind.IMPORT:
            sub.status, sub.status_reason = SubscriptionStatus.IMPORTING, None
            payload = {"model": sub.import_model}
        elif kind == JobKind.REBASELINE:
            payload = payload or {"model": sub.import_model}
        await enqueue(session, sub.id, kind, scheduled_at=services.clock(), payload=payload)
        job = await session.scalar(
            select(Job).where(
                Job.subscription_id == sub.id, Job.kind == kind, Job.state == JobState.QUEUED
            )
        )
        await session.commit()
        if job is None:  # pragma: no cover - the job was just queued in this transaction
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "job was not queued")
        return JobOut(id=job.id, kind=job.kind, state=job.state, scheduled_at=job.scheduled_at)


async def _confirm_chat(
    session: AsyncSession,
    services: ApiServices,
    chat_id: int,
    thread_id: int | None,
    text: str,
) -> None:
    try:
        await services.telegram.send_message(chat_id, text, thread_id=thread_id)
    except ChatMigratedError as exc:
        await session.rollback()
        raise _unprocessable(
            f"chat {chat_id} was upgraded to a supergroup; use telegram_chat_id {exc.new_chat_id}"
        ) from None
    except TelegramError as exc:
        await session.rollback()
        raise _unprocessable(f"the bot cannot post to chat {chat_id}: {exc.description}") from None


def _schedule(cron: str, timezone: str) -> Schedule:
    try:
        return Schedule.parse(cron, timezone)
    except InvalidScheduleError as exc:
        raise _unprocessable(str(exc)) from None


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail)


async def _find(session: AsyncSession, repo_id: int, chat_id: int) -> Subscription | None:
    return await session.scalar(
        select(Subscription).where(Subscription.repo_id == repo_id, Subscription.chat_id == chat_id)
    )


async def _get(
    session: AsyncSession, subscription_id: int, *, for_update: bool = False
) -> Subscription:
    sub = await session.get(Subscription, subscription_id, with_for_update=for_update)
    if sub is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"subscription {subscription_id} not found")
    return sub


def _repo(sub: Subscription) -> str:
    return f"{sub.repo_owner}/{sub.repo_name}"


async def _out(session: AsyncSession, sub: Subscription) -> SubscriptionOut:
    checkpoint = await session.scalar(
        select(Checkpoint)
        .where(Checkpoint.subscription_id == sub.id)
        .order_by(Checkpoint.seq.desc())
        .limit(1)
    )
    run = await session.scalar(
        select(Run)
        .where(Run.subscription_id == sub.id)
        .order_by(Run.started_at.desc(), Run.id.desc())
        .limit(1)
    )
    return SubscriptionOut(
        id=sub.id,
        repo=_repo(sub),
        repo_url=f"https://github.com/{_repo(sub)}",
        default_branch=sub.default_branch,
        telegram_chat_id=sub.chat_id,
        telegram_thread_id=sub.thread_id,
        cron=sub.cron,
        timezone=sub.timezone,
        import_model=sub.import_model,
        status=sub.status,
        status_reason=sub.status_reason,
        next_run_at=sub.next_run_at,
        last_checkpoint=(
            CheckpointOut(seq=checkpoint.seq, sha=checkpoint.sha, acked_at=checkpoint.acked_at)
            if checkpoint
            else None
        ),
        last_run=(
            RunOut(
                kind=run.kind,
                result=run.result,
                started_at=run.started_at,
                finished_at=run.finished_at,
                error=run.error,
            )
            if run
            else None
        ),
        private=sub.private,
        alerts={kind: option(sub.alerts or {}, kind) for kind in ALERT_OPTIONS},
        watch=[WatchRuleIn(**rule) for rule in sub.watch or []],
        ci=(sub.monitor or {}).get("ci"),
        security=(sub.monitor or {}).get("security"),
        created_at=sub.created_at,
    )
