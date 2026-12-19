from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from repo_digest.manage import (
    API_GROUP,
    READONLY_GROUP,
    UsageError,
    ensure_login_role,
    set_config,
)
from repo_digest.storage.models import Checkpoint, Job, JobKind, Run, Subscription
from tests.integration.conftest import add_subscription


async def test_api_role_sees_only_its_configuration(engine: AsyncEngine, database_url: str) -> None:
    for key, value in {
        "GITHUB_TOKEN": "gh",
        "TELEGRAM_BOT_TOKEN": "tg",
        "IMPORT_MODEL_DEFAULT": "glm",
        "API_USERNAME": "operator",
        "API_PASSWORD": "api-secret",
        "TELEGRAM_API_URL": "http://bot-api:8081",
        "GLM_API_KEY": "glm-secret",
    }.items():
        await set_config(engine, key, value)
    assert await ensure_login_role(engine, "test_api", "api-pass", API_GROUP) == "created"
    assert await ensure_login_role(engine, "test_api", "api-pass-2", API_GROUP) == "updated"
    api_url = make_url(database_url).set(username="test_api", password="api-pass-2")
    api_engine = create_async_engine(api_url, hide_parameters=True)
    try:
        async with api_engine.connect() as conn:
            rows = (await conn.execute(text("SELECT key FROM api_configuration"))).scalars().all()
            assert sorted(rows) == [
                "API_PASSWORD", "API_USERNAME", "GITHUB_TOKEN", "IMPORT_MODEL_DEFAULT",
                "TELEGRAM_API_URL", "TELEGRAM_BOT_TOKEN",
            ]  # fmt: skip
            with pytest.raises(DBAPIError, match="permission denied"):
                await conn.execute(text("SELECT value FROM configuration"))
    finally:
        await api_engine.dispose()


async def test_api_role_can_manage_subscriptions_and_jobs(
    engine: AsyncEngine, database_url: str
) -> None:
    await ensure_login_role(engine, "test_api2", "pw", API_GROUP)
    api_engine = create_async_engine(
        make_url(database_url).set(username="test_api2", password="pw"), hide_parameters=True
    )
    api_sessions = async_sessionmaker(api_engine, expire_on_commit=False)
    try:
        sub = await add_subscription(api_sessions)
        async with api_sessions() as session, session.begin():
            session.add(
                Job(
                    subscription_id=sub.id,
                    kind=JobKind.IMPORT,
                    scheduled_at=datetime.now(UTC),
                    payload={},
                )
            )
        async with engine.begin() as conn:  # the worker writes runs and checkpoints
            await conn.execute(
                text("INSERT INTO runs (subscription_id, kind, details) VALUES (:s, 'sync', '{}')"),
                {"s": sub.id},
            )
        async with api_sessions() as session, session.begin():
            await session.delete(await session.get(Subscription, sub.id))  # cascades
    finally:
        await api_engine.dispose()


async def test_readonly_role_reads_tables_but_no_configuration_values(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession], database_url: str
) -> None:
    await set_config(engine, "GITHUB_TOKEN", "gh")
    await add_subscription(sessions)
    assert await ensure_login_role(engine, "test_ro", "ro-pass", READONLY_GROUP) == "created"
    with pytest.raises(UsageError, match="unknown group role"):
        await ensure_login_role(engine, "test_ro", "ro-pass", "pg_write_all_data")
    ro_engine = create_async_engine(
        make_url(database_url).set(username="test_ro", password="ro-pass"), hide_parameters=True
    )
    try:
        async with ro_engine.connect() as conn:
            for table in ("jobs", "runs", "checkpoints"):
                await conn.execute(text(f"SELECT * FROM {table}"))  # noqa: S608
            assert await conn.scalar(text("SELECT count(*) FROM subscriptions")) == 1
            keys = (await conn.execute(text("SELECT key FROM configuration_keys"))).scalars()
            assert keys.all() == ["GITHUB_TOKEN"]
        for statement in ("SELECT value FROM configuration", "DELETE FROM subscriptions"):
            async with ro_engine.connect() as conn:
                with pytest.raises(DBAPIError, match="permission denied"):
                    await conn.execute(text(statement))
    finally:
        await ro_engine.dispose()


async def test_deleting_a_subscription_cascades(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    sub = await add_subscription(sessions)
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        job = Job(subscription_id=sub.id, kind=JobKind.SYNC, scheduled_at=now, payload={})
        session.add(job)
        await session.flush()
        run = Run(subscription_id=sub.id, job_id=job.id, kind=JobKind.SYNC, details={})
        session.add(run)
        session.add(Checkpoint(subscription_id=sub.id, seq=0, sha="a" * 40, observed_at=now))
    async with sessions() as session, session.begin():
        await session.delete(await session.get(Subscription, sub.id))
    async with sessions() as session:
        for model in (Job, Run, Checkpoint):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_one_subscription_per_repository_and_chat(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await add_subscription(sessions)
    await add_subscription(sessions, chat_id=-1002)  # same repo, another chat: fine
    with pytest.raises(DBAPIError, match="uq_subscriptions_repo_chat"):
        await add_subscription(sessions)
