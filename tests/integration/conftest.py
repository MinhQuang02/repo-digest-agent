"""Integration tests run against a real Postgres (Docker, via testcontainers)."""

import os
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import respx
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer

from repo_digest.config import Settings, WorkerConfig, config_from_rows, get_settings
from repo_digest.github.client import API_URL as GITHUB_API
from repo_digest.github.client import GitHubClient
from repo_digest.jobs.handlers import Services
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.storage.models import Checkpoint, Subscription, SubscriptionStatus
from repo_digest.telegram.admin import AdminNotifier
from repo_digest.telegram.client import API_URL as TELEGRAM_API
from repo_digest.telegram.client import TelegramClient
from tests.agents import ScriptedGuideModel, sandbox_service
from tests.gitrepo import Origin
from tests.integration.fakegithub import FakeGitHub

ROOT = Path(__file__).parents[2]
BOT_TOKEN = "111:test-bot-token"
TELEGRAM = f"{TELEGRAM_API}/bot{BOT_TOKEN}"
ADMIN_CHAT = -1009000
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
        await conn.execute(text("TRUNCATE subscriptions, configuration RESTART IDENTITY CASCADE"))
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


__all__ = [
    "ADMIN_CHAT",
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
    "telegram_ok",
]
