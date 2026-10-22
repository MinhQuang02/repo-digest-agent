"""Integration tests run against a real Postgres (Docker, via testcontainers)."""

import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from testcontainers.community.postgres import PostgresContainer

from repo_digest.api.app import create_app
from repo_digest.api.services import ApiServices
from repo_digest.chat.api import ManagementApi
from repo_digest.chat.runtime import AdminNotes, ChatRuntime, ConfigHolder
from repo_digest.chat.service import ChatService
from repo_digest.config import (
    ApiConfig,
    ChatConfig,
    Settings,
    WorkerConfig,
    config_from_rows,
    get_settings,
)
from repo_digest.github.client import API_URL as GITHUB_API
from repo_digest.github.client import GitHubClient
from repo_digest.jobs.handlers import Services
from repo_digest.manage import CHAT_GROUP, ensure_login_role
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.storage.models import Checkpoint, Subscription, SubscriptionStatus
from repo_digest.telegram.admin import AdminNotifier
from repo_digest.telegram.client import API_URL as TELEGRAM_API
from repo_digest.telegram.client import TelegramClient
from tests.agents import ScriptedChatModel, ScriptedGuideModel, sandbox_service
from tests.gitrepo import Origin
from tests.integration.fakegithub import FakeGitHub
from tests.integration.faketelegram import FakeTelegram

ROOT = Path(__file__).parents[2]
BOT_TOKEN = "111:test-bot-token"
TELEGRAM = f"{TELEGRAM_API}/bot{BOT_TOKEN}"
ADMIN_CHAT = -1009000
API_LOGIN = ("operator", "test-api-pass")
API_CONFIG = ApiConfig.model_validate(
    {
        "github_token": "gh", "telegram_bot_token": BOT_TOKEN,
        "api_username": API_LOGIN[0], "api_password": API_LOGIN[1],
    }
)  # fmt: skip
REPO_JSON: dict[str, Any] = {
    "id": 123,
    "node_id": "R_123",
    "name": "sglang",
    "owner": {"login": "sgl-project"},
    "default_branch": "main",
    "private": False,
    "archived": False,
}
HEAD = "a" * 40


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration" in str(item.path):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    with PostgresContainer(
        "postgres:18-alpine", username="test", password="test", dbname="test"
    ) as pg:
        url = pg.get_connection_url(driver="asyncpg")
        previous = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = url
        get_settings.cache_clear()
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
        yield url
        if previous is None:
            del os.environ["DATABASE_URL"]
        else:
            os.environ["DATABASE_URL"] = previous
        get_settings.cache_clear()


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(Settings(database_url=database_url))  # type: ignore[arg-type]
    yield engine
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE subscriptions, configuration, chats, telegram_state "
                "RESTART IDENTITY CASCADE"
            )
        )
    await engine.dispose()


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return session_factory(engine)


class Clock:
    """Controllable time for scheduler tests."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime(2026, 10, 15, 3, 0, tzinfo=UTC))  # 10:00 in Ho Chi Minh City


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
async def mock_http() -> AsyncIterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{TELEGRAM}/getMe").respond(json={"ok": True, "result": {"id": 777}})
        yield router


def telegram_ok(message_id: int = 1) -> dict[str, Any]:
    return {"ok": True, "result": {"message_id": message_id}}


def sent_texts(router: respx.MockRouter, chat_id: int | None = None) -> list[str]:
    import json

    texts = []
    for call in router.calls:
        if call.request.url.path.endswith("/sendMessage"):
            payload = json.loads(call.request.content)
            if chat_id is None or payload["chat_id"] == chat_id:
                texts.append(payload["text"])
    return texts


@pytest.fixture
def origin(tmp_path: Path) -> Origin:
    """The repository the subscription follows, served over file:// like GitHub."""
    repo = Origin(tmp_path / "origin")
    repo.commit("initial", {"README.md": "hello\n", "python/app.py": "print(1)\n"})
    return repo


@pytest.fixture
def github(mock_http: respx.MockRouter, origin: Origin) -> FakeGitHub:
    return FakeGitHub(mock_http, origin)


@pytest.fixture
def guide_model() -> ScriptedGuideModel:
    return ScriptedGuideModel()


@pytest.fixture
async def services(
    sessions: async_sessionmaker[AsyncSession],
    clock: Clock,
    mock_http: respx.MockRouter,
    origin: Origin,
    guide_model: ScriptedGuideModel,
    tmp_path: Path,
) -> AsyncIterator[Services]:
    github = GitHubClient("github_pat_test", sleep=_no_sleep)
    telegram = TelegramClient(BOT_TOKEN, sleep=_no_sleep)
    config = config_from_rows(
        WorkerConfig,
        {
            "GITHUB_TOKEN": "github_pat_test",
            "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
            "TELEGRAM_ADMIN_CHAT_ID": str(ADMIN_CHAT),
            "MAX_CONCURRENT_JOBS": "2",
            "MODEL_PROBE_PAUSE_SECONDS": "0",
        },
    )
    async with sandbox_service(tmp_path / "data" / "workspaces") as sandbox:
        yield Services(
            sessions=sessions,
            github=github,
            telegram=telegram,
            admin=AdminNotifier(telegram, ADMIN_CHAT),
            config=config,
            clock=clock,
            data_dir=tmp_path / "data",
            git_url=lambda owner, name: origin.url,
            git_protocols="file",
            sandbox=sandbox,
            workspaces_dir=tmp_path / "data" / "workspaces",
            models=guide_model.factory(),
        )
    await github.aclose()
    await telegram.aclose()


async def add_subscription(
    sessions: async_sessionmaker[AsyncSession], **overrides: Any
) -> Subscription:
    values: dict[str, Any] = {
        "repo_owner": "sgl-project",
        "repo_name": "sglang",
        "repo_id": 123,
        "repo_node_id": "R_123",
        "default_branch": "main",
        "chat_id": -1001,
        "cron": "0 8 * * *",
        "timezone": "Asia/Ho_Chi_Minh",
        "import_model": "glm",
        "status": SubscriptionStatus.ACTIVE,
    } | overrides
    async with sessions() as session, session.begin():
        sub = Subscription(**values)
        session.add(sub)
    return sub


async def add_active(
    sessions: async_sessionmaker[AsyncSession], base: str, observed_at: datetime, **overrides: Any
) -> Subscription:
    """An active subscription whose checkpoint #0 is ``base``, as an import leaves it."""
    sub = await add_subscription(sessions, base_sha=base, base_observed_at=observed_at, **overrides)
    async with sessions() as session, session.begin():
        session.add(Checkpoint(subscription_id=sub.id, seq=0, sha=base, observed_at=observed_at))
    return sub


# Chat service (phase C): its own database role under row-level security, the api
# in-process for management commands, Telegram faked with respx.
CHAT_ROLE = ("test_chat", "chat-pass")
CHAT_ROWS = {
    "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
    "TELEGRAM_ADMIN_CHAT_ID": str(ADMIN_CHAT),
    "GITHUB_TOKEN": "github_pat_test",
    "MODEL_PROBE_PAUSE_SECONDS": "0",
    "API_USERNAME": API_LOGIN[0],
    "API_PASSWORD": API_LOGIN[1],
}


@pytest.fixture
async def chat_sessions(
    engine: AsyncEngine, database_url: str
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    await ensure_login_role(engine, *CHAT_ROLE, CHAT_GROUP)
    url = make_url(database_url).set(username=CHAT_ROLE[0], password=CHAT_ROLE[1])
    chat_engine = create_async_engine(url, hide_parameters=True)
    yield session_factory(chat_engine)
    await chat_engine.dispose()


@pytest.fixture
def telegram(mock_http: respx.MockRouter) -> FakeTelegram:
    return FakeTelegram(mock_http, BOT_TOKEN)


@pytest.fixture
def chat_model() -> ScriptedChatModel:
    return ScriptedChatModel()


@pytest.fixture
async def chat_runtime(
    chat_sessions: async_sessionmaker[AsyncSession],
    sessions: async_sessionmaker[AsyncSession],
    services: Services,
    clock: Clock,
    mock_http: respx.MockRouter,
    telegram: FakeTelegram,
    chat_model: ScriptedChatModel,
) -> AsyncIterator[ChatRuntime]:
    api_services = ApiServices(
        sessions=sessions,
        github=GitHubClient("github_pat_test", sleep=_no_sleep, max_wait=1),
        telegram=TelegramClient(BOT_TOKEN, sleep=_no_sleep, max_wait=1),
        config=API_CONFIG,
        clock=clock,
    )
    app = create_app(api_services)
    app.state.services = api_services
    mock_http.route(host="api").pass_through()
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api")
    bot = TelegramClient(BOT_TOKEN, sleep=_no_sleep)
    github = GitHubClient("github_pat_chat", sleep=_no_sleep, max_wait=1)
    assert services.sandbox is not None
    holder = ConfigHolder(config_from_rows(ChatConfig, CHAT_ROWS))
    yield ChatRuntime(
        sessions=chat_sessions,
        telegram=bot,
        github=github,
        sandbox=services.sandbox,
        api=ManagementApi("http://api", credentials=holder.api_credentials, http=http),
        config=holder,
        notes=AdminNotes(AdminNotifier(bot, ADMIN_CHAT)),
        data_dir=services.data_dir,
        workspaces_dir=services.workspaces_dir,
        clock=clock,
        models=chat_model.factory(),
    )
    await http.aclose()
    await bot.aclose()
    await github.aclose()
    await api_services.aclose()


@pytest.fixture
async def chat(chat_runtime: ChatRuntime) -> AsyncIterator[ChatService]:
    service = ChatService(chat_runtime)
    await service.start()
    yield service
    for task in [*service.runners.values(), *service.compactions.values()]:
        task.cancel()


def set_chat_config(runtime: ChatRuntime, **values: object) -> None:
    """Change chat tunables, as the minute reload does after a database edit."""
    runtime.config.current = runtime.config.current.model_copy(update=values)


__all__ = [
    "ADMIN_CHAT",
    "CHAT_ROWS",
    "GITHUB_API",
    "HEAD",
    "REPO_JSON",
    "TELEGRAM",
    "Clock",
    "FakeGitHub",
    "Origin",
    "add_active",
    "add_subscription",
    "sent_texts",
    "set_chat_config",
    "telegram_ok",
]
