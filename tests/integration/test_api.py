from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.api.app import create_app
from repo_digest.api.services import ApiServices
from repo_digest.github.client import GitHubClient
from repo_digest.storage.models import Job, JobKind, JobState, Subscription, SubscriptionStatus
from repo_digest.telegram.client import TelegramClient
from tests.integration.conftest import (
    API_CONFIG,
    API_LOGIN,
    BOT_TOKEN,
    GITHUB_API,
    REPO_JSON,
    TELEGRAM,
    Clock,
    add_subscription,
    sent_texts,
    telegram_ok,
)

BODY: dict[str, Any] = {
    "repo_url": "https://github.com/sgl-project/sglang",
    "cron": "0 8 * * *",
    "timezone": "Asia/Ho_Chi_Minh",
    "telegram_chat_id": "-1001",
}


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
async def client(
    sessions: async_sessionmaker[AsyncSession], clock: Clock, mock_http: respx.MockRouter
) -> AsyncIterator[httpx.AsyncClient]:
    services = ApiServices(
        sessions=sessions,
        github=GitHubClient("github_pat_test", sleep=_no_sleep, max_wait=1),
        telegram=TelegramClient(BOT_TOKEN, sleep=_no_sleep, max_wait=1),
        config=API_CONFIG,
        clock=clock,
    )
    app = create_app(services)
    app.state.services = services  # ASGITransport does not run the lifespan
    mock_http.route(host="test").pass_through()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", auth=API_LOGIN
    ) as http:
        yield http
    await services.aclose()


@pytest.fixture
def github_ok(mock_http: respx.MockRouter) -> respx.Route:
    return mock_http.get(f"{GITHUB_API}/repos/sgl-project/sglang").respond(json=REPO_JSON)


@pytest.fixture
def telegram_send(mock_http: respx.MockRouter) -> respx.Route:
    return mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())


async def count(sessions: async_sessionmaker[AsyncSession], model: type[Any]) -> int:
    async with sessions() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


@pytest.mark.usefixtures("github_ok", "telegram_send")
async def test_create_subscription(
    client: httpx.AsyncClient,
    mock_http: respx.MockRouter,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    response = await client.post("/subscriptions", json=BODY)

    assert response.status_code == 202
    body = response.json()
    assert response.headers["location"] == f"/subscriptions/{body['id']}"
    assert body | {"id": 0, "created_at": ""} == {
        "id": 0,
        "repo": "sgl-project/sglang",
        "repo_url": "https://github.com/sgl-project/sglang",
        "default_branch": "main",
        "telegram_chat_id": -1001,
        "telegram_thread_id": None,
        "cron": "0 8 * * *",
        "timezone": "Asia/Ho_Chi_Minh",
        "import_model": "glm",
        "status": "importing",
        "status_reason": None,
        "next_run_at": None,
        "last_checkpoint": None,
        "last_run": None,
        "private": False,
        "alerts": dict.fromkeys(
            ("release", "tag", "force_push", "ci", "security", "watch"), "off"
        ),  # every instant alert is off until an admin turns it on (ADR 0025)
        "watch": [],
        "ci": None,
        "security": None,
        "created_at": "",
    }
    [confirmation] = sent_texts(mock_http, -1001)
    assert "Đã đăng ký theo dõi <b>sgl-project/sglang</b>" in confirmation
    assert "repo private" not in confirmation
    async with sessions() as session:
        job = await session.scalar(select(Job))
    assert job is not None
    assert (job.kind, job.state, job.payload) == (JobKind.IMPORT, JobState.QUEUED, {"model": "glm"})


@pytest.mark.usefixtures("github_ok", "telegram_send")
async def test_duplicate_returns_the_existing_subscription(
    client: httpx.AsyncClient, mock_http: respx.MockRouter
) -> None:
    first = await client.post("/subscriptions", json=BODY)
    again = await client.post("/subscriptions", json=BODY | {"cron": "0 9 * * *"})

    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["cron"] == "0 8 * * *"  # unchanged
    assert len(sent_texts(mock_http)) == 1


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"cron": "0 8,20 * * *"}, "hour field"),
        ({"timezone": "Mars/Base"}, "time zone"),
        ({"repo_url": "https://gitlab.com/a/b"}, "not a GitHub repository URL"),
    ],
)
async def test_invalid_input_is_rejected_before_any_call(
    client: httpx.AsyncClient, mock_http: respx.MockRouter, changes: dict[str, str], message: str
) -> None:
    response = await client.post("/subscriptions", json=BODY | changes)

    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert not [c for c in mock_http.calls if c.request.url.host != "test"]


async def test_a_missing_repository_is_refused_and_a_private_one_followed(
    client: httpx.AsyncClient, mock_http: respx.MockRouter
) -> None:
    route = mock_http.get(f"{GITHUB_API}/repos/sgl-project/sglang")
    route.respond(404, json={"message": "Not Found"})
    missing = await client.post("/subscriptions", json=BODY)
    assert missing.status_code == 422
    assert "token cannot read it" in missing.json()["detail"]

    route.respond(json=REPO_JSON | {"private": True})  # the token can read it (ADR 0024)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    response = await client.post("/subscriptions", json=BODY)
    assert response.status_code == 202
    assert response.json()["private"] is True
    [confirmation] = sent_texts(mock_http, -1001)
    assert "repo private" in confirmation


@pytest.mark.usefixtures("github_ok")
async def test_unreachable_chat_leaves_nothing_behind(
    client: httpx.AsyncClient,
    mock_http: respx.MockRouter,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(
        400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
    )

    response = await client.post("/subscriptions", json=BODY)

    assert response.status_code == 422
    assert "chat not found" in response.json()["detail"]
    assert await count(sessions, Subscription) == 0
    assert await count(sessions, Job) == 0


@pytest.mark.usefixtures("github_ok")
async def test_upgraded_group_reports_the_new_chat_id(
    client: httpx.AsyncClient, mock_http: respx.MockRouter
) -> None:
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(
        400,
        json={
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: group chat was upgraded to a supergroup chat",
            "parameters": {"migrate_to_chat_id": -1009999},
        },
    )

    response = await client.post("/subscriptions", json=BODY)

    assert response.status_code == 422
    assert "-1009999" in response.json()["detail"]


async def test_get_and_list(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    sub = await add_subscription(sessions)

    assert (await client.get(f"/subscriptions/{sub.id}")).json()["status"] == "active"
    assert [s["id"] for s in (await client.get("/subscriptions")).json()] == [sub.id]
    assert (await client.get("/subscriptions/999")).status_code == 404


async def test_patch_schedule_recomputes_next_run(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    sub = await add_subscription(sessions)

    response = await client.patch(
        f"/subscriptions/{sub.id}", json={"cron": "30 9 * * *", "timezone": "Asia/Tokyo"}
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["cron"], body["timezone"]) == ("30 9 * * *", "Asia/Tokyo")
    assert body["next_run_at"] == "2026-10-16T00:30:00Z"  # 09:30 Tokyo, after 12:00 today
    bad = await client.patch(f"/subscriptions/{sub.id}", json={"cron": "*/5 * * * *"})
    assert bad.status_code == 422


async def test_patch_alerts_and_watch_rules(
    client: httpx.AsyncClient,
    mock_http: respx.MockRouter,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    sub = await add_subscription(sessions)
    path = f"/subscriptions/{sub.id}"

    first = await client.patch(path, json={"alerts": {"ci": "changes"}})
    second = await client.patch(path, json={"alerts": {"release": "all", "ci": "failures"}})
    off = await client.patch(path, json={"alerts": {"release": "off"}})
    rules = await client.patch(
        path,
        json={"watch": [{"type": "path", "value": "/src/**"}, {"type": "PATH", "value": "src/**"},
                        {"type": "author", "value": "@Alice"}]},
    )  # fmt: skip

    assert first.status_code == 200
    assert first.json()["alerts"]["ci"] == "changes"
    assert first.json()["alerts"]["release"] == "off"
    assert second.json()["alerts"] | {} == {
        "release": "all",
        "tag": "off",
        "force_push": "off",
        "ci": "failures",
        "security": "off",
        "watch": "off",
    }
    assert off.json()["alerts"]["release"] == "off"
    assert off.json()["alerts"]["ci"] == "failures"  # only the kinds named change
    assert rules.json()["watch"] == [
        {"type": "path", "value": "src/**"}, {"type": "author", "value": "Alice"},
    ]  # fmt: skip
    async with sessions() as session:
        row = await session.get(Subscription, sub.id)
    assert row is not None
    assert row.alerts == {"ci": "failures"}  # only the kinds that are on are stored
    for bad in ({"alerts": {"ci": "loud"}}, {"alerts": {"fire": "on"}},
                {"watch": [{"type": "colour", "value": "red"}]},
                {"watch": [{"type": "label", "value": " "}]}):  # fmt: skip
        response = await client.patch(path, json=bad)
        assert response.status_code == 422, bad
    assert sent_texts(mock_http) == []  # settings changes post nothing


@pytest.mark.usefixtures("telegram_send")
async def test_patch_chat_confirms_in_the_new_chat(
    client: httpx.AsyncClient,
    mock_http: respx.MockRouter,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    sub = await add_subscription(sessions)
    await add_subscription(sessions, chat_id=-1003)

    moved = await client.patch(
        f"/subscriptions/{sub.id}", json={"telegram_chat_id": -1002, "telegram_thread_id": 5}
    )
    conflict = await client.patch(f"/subscriptions/{sub.id}", json={"telegram_chat_id": -1003})

    assert moved.status_code == 200
    assert (moved.json()["telegram_chat_id"], moved.json()["telegram_thread_id"]) == (-1002, 5)
    assert "từ nay được gửi vào nhóm này" in sent_texts(mock_http, -1002)[0]
    assert conflict.status_code == 409


async def test_delete(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    sub = await add_subscription(sessions)

    assert (await client.delete(f"/subscriptions/{sub.id}")).status_code == 204
    assert (await client.delete(f"/subscriptions/{sub.id}")).status_code == 404
    assert await count(sessions, Subscription) == 0


async def test_run_now_needs_an_active_subscription(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    importing = await add_subscription(sessions, status=SubscriptionStatus.IMPORTING)
    active = await add_subscription(sessions, chat_id=-1002)

    assert (await client.post(f"/subscriptions/{importing.id}/run")).status_code == 409
    first = await client.post(f"/subscriptions/{active.id}/run")
    second = await client.post(f"/subscriptions/{active.id}/run")
    assert first.status_code == 202
    assert first.json()["kind"] == "digest"
    assert second.json()["id"] == first.json()["id"]  # still the same queued job


async def test_retry_a_failed_import(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    failed = await add_subscription(sessions, status=SubscriptionStatus.FAILED, status_reason="x")

    response = await client.post(f"/subscriptions/{failed.id}/retry")

    assert response.status_code == 202
    assert response.json()["kind"] == "import"
    state = (await client.get(f"/subscriptions/{failed.id}")).json()
    assert (state["status"], state["status_reason"]) == ("importing", None)


async def test_rebaseline_with_a_model(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    sub = await add_subscription(sessions)

    response = await client.post(f"/subscriptions/{sub.id}/rebaseline", json={"model": "opus"})

    assert response.status_code == 202
    async with sessions() as session:
        job = await session.get(Job, response.json()["id"])
    assert job is not None
    assert (job.kind, job.payload) == (JobKind.REBASELINE, {"model": "opus"})


async def test_a_request_with_wrong_credentials_changes_nothing(
    client: httpx.AsyncClient, sessions: async_sessionmaker[AsyncSession], github_ok: respx.Route
) -> None:
    sub = await add_subscription(sessions)
    wrong = ("operator", "guess")

    responses = [
        await client.post("/subscriptions", json=BODY, auth=wrong),
        await client.delete(f"/subscriptions/{sub.id}", auth=wrong),
        await client.post(f"/subscriptions/{sub.id}/run", auth=("", "")),
    ]

    assert [r.status_code for r in responses] == [401, 401, 401]
    assert not github_ok.called  # refused before any check or write
    async with sessions() as session:
        assert await session.get(Subscription, sub.id) is not None
        assert await session.scalar(select(func.count()).select_from(Job)) == 0
