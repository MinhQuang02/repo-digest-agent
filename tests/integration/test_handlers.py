from datetime import UTC, datetime, timedelta

import httpx
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.jobs.handlers import Services, handle, on_final_failure
from repo_digest.storage.models import (
    Checkpoint,
    Job,
    JobKind,
    RunResult,
    Subscription,
    SubscriptionStatus,
)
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


def job_for(sub: Subscription, kind: JobKind) -> Job:
    return Job(id=1, subscription_id=sub.id, kind=kind, attempt=1, max_attempts=3, payload={})


def mock_repo(router: respx.MockRouter, **changes: object) -> None:
    router.get(f"{GITHUB_API}/repositories/123").respond(json=REPO_JSON | changes)


async def test_import_records_base_and_activates_in_one_step(
    services: Services, mock_http: respx.MockRouter, clock: Clock
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    mock_repo(mock_http)
    mock_http.get(f"{GITHUB_API}/repos/sgl-project/sglang/commits/main").respond(text=HEAD)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    outcome = await handle(services, job_for(sub, JobKind.IMPORT))

    assert outcome.result == RunResult.OK
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
        checkpoint = await session.scalar(select(Checkpoint))
    assert updated is not None
    assert updated.status == SubscriptionStatus.ACTIVE
    assert updated.base_sha == HEAD
    assert updated.next_run_at == datetime(2026, 10, 16, 1, 0, tzinfo=UTC)  # tomorrow 08:00
    assert checkpoint is not None
    assert (checkpoint.seq, checkpoint.sha, checkpoint.observed_at) == (0, HEAD, clock())
    [ready] = sent_texts(mock_http, -1001)
    assert "đã sẵn sàng" in ready
    assert "08:00 16/10/2026" in ready


async def test_retried_import_keeps_its_original_base(
    services: Services, mock_http: respx.MockRouter, clock: Clock
) -> None:
    observed = clock() - timedelta(hours=2)
    sub = await add_subscription(
        services.sessions,
        status=SubscriptionStatus.IMPORTING,
        base_sha="b" * 40,
        base_observed_at=observed,
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    await handle(services, job_for(sub, JobKind.IMPORT))  # no GitHub route: not called

    async with services.sessions() as session:
        checkpoint = await session.scalar(select(Checkpoint))
    assert checkpoint is not None
    assert (checkpoint.sha, checkpoint.observed_at) == ("b" * 40, observed)


async def test_final_import_failure_marks_failed_and_tells_everyone(
    services: Services, mock_http: respx.MockRouter
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    await on_final_failure(services, job_for(sub, JobKind.IMPORT), "GitHubError: boom")

    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert (updated.status, updated.status_reason) == (
        SubscriptionStatus.FAILED,
        "GitHubError: boom",
    )
    assert "Import thất bại" in sent_texts(mock_http, ADMIN_CHAT)[0]
    assert "thất bại" in sent_texts(mock_http, -1001)[0]


async def test_import_pauses_when_the_bot_was_removed(
    services: Services, mock_http: respx.MockRouter
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    mock_repo(mock_http)
    mock_http.get(f"{GITHUB_API}/repos/sgl-project/sglang/commits/main").respond(text=HEAD)
    kicked = {"ok": False, "error_code": 403, "description": "Forbidden: bot was kicked"}
    mock_http.post(f"{TELEGRAM}/sendMessage").mock(
        side_effect=lambda request: httpx.Response(
            403 if b'"chat_id":-1001' in request.content else 200,
            json=kicked if b'"chat_id":-1001' in request.content else telegram_ok(),
        )
    )

    await handle(services, job_for(sub, JobKind.IMPORT))

    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert updated.status == SubscriptionStatus.PAUSED
    assert "Tạm dừng" in sent_texts(mock_http, ADMIN_CHAT)[0]


async def test_sync_pauses_when_the_repository_disappears(
    services: Services, mock_http: respx.MockRouter
) -> None:
    sub = await add_subscription(services.sessions)
    mock_http.get(f"{GITHUB_API}/repositories/123").respond(404, json={"message": "Not Found"})
    mock_http.post(f"{TELEGRAM}/getChatMember").respond(
        json={"ok": True, "result": {"status": "member"}}
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    outcome = await handle(services, job_for(sub, JobKind.SYNC))

    assert outcome.details["transition"] == "paused"
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert updated.status == SubscriptionStatus.PAUSED
    assert updated.last_sync_at is not None


async def test_sync_resumes_a_paused_subscription(
    services: Services, mock_http: respx.MockRouter, clock: Clock
) -> None:
    sub = await add_subscription(
        services.sessions, status=SubscriptionStatus.PAUSED, status_reason="bot removed"
    )
    mock_repo(mock_http)
    mock_http.post(f"{TELEGRAM}/getChatMember").respond(
        json={"ok": True, "result": {"status": "administrator"}}
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    outcome = await handle(services, job_for(sub, JobKind.SYNC))

    assert outcome.details["transition"] == "resumed"
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert (updated.status, updated.status_reason) == (SubscriptionStatus.ACTIVE, None)
    assert updated.next_run_at is not None
    assert updated.next_run_at > clock()
    assert "Đã tự bật lại" in sent_texts(mock_http, ADMIN_CHAT)[0]


async def test_sync_follows_renames_and_supergroup_upgrades(
    services: Services, mock_http: respx.MockRouter
) -> None:
    sub = await add_subscription(services.sessions)
    mock_repo(mock_http, name="sglang-new", default_branch="trunk")
    mock_http.post(f"{TELEGRAM}/getChatMember").respond(
        400,
        json={
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: group chat was upgraded to a supergroup chat",
            "parameters": {"migrate_to_chat_id": -1009999},
        },
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    outcome = await handle(services, job_for(sub, JobKind.SYNC))

    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert (updated.repo_name, updated.default_branch, updated.chat_id) == (
        "sglang-new",
        "trunk",
        -1009999,
    )
    assert updated.status == SubscriptionStatus.ACTIVE
    assert len(outcome.details["notes"]) == 3
    assert len(sent_texts(mock_http, ADMIN_CHAT)) == 3


async def test_digest_is_a_placeholder_until_p4(
    services: Services, sessions: async_sessionmaker[AsyncSession]
) -> None:
    sub = await add_subscription(sessions)

    outcome = await handle(services, job_for(sub, JobKind.DIGEST))

    assert outcome.result == RunResult.SKIPPED
    assert "P4" in outcome.details["note"]
