"""Row-level security of the chat service's role (ADR 0016)."""

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import CursorResult, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from repo_digest.chat.db import scoped, unscoped
from repo_digest.storage.models import (
    ActivityEvent,
    Chat,
    ChatMember,
    ChatMemory,
    ChatMessage,
    ChatQuestion,
    Checkpoint,
    CommitDiff,
    CommitFacts,
    Delivery,
    Digest,
    GroupAnalysis,
    GuideVersion,
    Job,
    Release,
    Run,
    Subscription,
    TagSnapshot,
)
from tests.integration.conftest import add_subscription

NOW = datetime(2026, 10, 16, 3, 0, tzinfo=UTC)
SUBSCRIPTION_TABLES = (
    Job, Run, Checkpoint, Digest, GroupAnalysis, CommitDiff, CommitFacts, ActivityEvent,
    Release, TagSnapshot, GuideVersion,
)  # fmt: skip
CHAT_TABLES = (ChatMessage, ChatQuestion, ChatMemory, ChatMember)


async def seed(sessions: async_sessionmaker[AsyncSession], chat_id: int, repo_id: int) -> int:
    """A subscription of ``chat_id`` with a row in every table the chat service reads."""
    sub = await add_subscription(
        sessions, chat_id=chat_id, repo_id=repo_id, repo_name=f"repo{repo_id}"
    )
    sha = f"{repo_id:x}" * 40
    async with sessions() as session, session.begin():
        session.add_all([
            Job(subscription_id=sub.id, kind="sync", scheduled_at=NOW, payload={}),
            Run(subscription_id=sub.id, kind="sync", details={}),
            Checkpoint(subscription_id=sub.id, seq=0, sha=sha[:40], observed_at=NOW),
            CommitDiff(
                subscription_id=sub.id, sha=sha[:40], parents=[], tree=sha[:40], author_name="a",
                author_email="a@x", authored_at=NOW, committed_at=NOW, subject=f"secret {repo_id}",
                files=[], file_count=0, additions=0, deletions=0,
            ),
            CommitFacts(subscription_id=sub.id, sha=sha[:40], additions=0, deletions=0,
                        pull_requests=[]),
            ActivityEvent(subscription_id=sub.id, event_id=repo_id, activity_type="push",
                          ref="refs/heads/main", before=sha[:40], after=sha[:40], occurred_at=NOW),
            Release(subscription_id=sub.id, release_id=repo_id, tag_name="v1", url="u",
                    draft=False, prerelease=False, first_seen_at=NOW),
            TagSnapshot(subscription_id=sub.id, taken_at=NOW, tags={}, changes={}),
            GuideVersion(subscription_id=sub.id, sha=sha[:40], path="g.md", model="m",
                         kind="import", tokens=1, details={}),
        ])  # fmt: skip
        digest = Digest(
            subscription_id=sub.id, from_sha=sha[:40], pending_sha=sha[:40],
            pending_tree=sha[:40], pending_observed_at=NOW, report={},
        )  # fmt: skip
        session.add(digest)
        await session.flush()
        session.add(Delivery(digest_id=digest.id, seq=0, text="digest", message_id=repo_id))
        session.add(
            GroupAnalysis(subscription_id=sub.id, digest_id=digest.id, group_key="direct",
                          group_head=sha[:40], analysis={}, model="m")
        )  # fmt: skip
        session.add(Chat(chat_id=chat_id, type="group", bot_status="member", settings={}))
        await session.flush()
        question = ChatQuestion(
            chat_id=chat_id, asker_id=1, asker_name="A", message_id=repo_id, state="queued",
            received_at=NOW, answer_message_ids=[], stats={},
        )  # fmt: skip
        session.add(question)
        await session.flush()
        session.add_all([
            ChatMessage(chat_id=chat_id, message_id=repo_id, role="user", text=f"q {repo_id}",
                        question_id=question.id, created_at=NOW - timedelta(days=100)),
            ChatMemory(chat_id=chat_id, summary=f"summary {repo_id}"),
            ChatMember(chat_id=chat_id, user_id=1, display_name="A", profile=f"p {repo_id}"),
        ])  # fmt: skip
    return sub.id


async def test_the_chat_role_sees_only_the_current_chat(
    sessions: async_sessionmaker[AsyncSession], chat_sessions: async_sessionmaker[AsyncSession]
) -> None:
    own = await seed(sessions, -1, 1)
    other = await seed(sessions, -2, 2)

    async with scoped(chat_sessions, -1) as session:
        assert list(await session.scalars(select(Subscription.id))) == [own]
        for model in SUBSCRIPTION_TABLES:
            ids = set(await session.scalars(select(model.subscription_id)))
            assert ids == {own}, model.__tablename__
        assert await session.scalar(select(func.count()).select_from(Delivery)) == 1
        for chat_model in (Chat, *CHAT_TABLES):
            chats = set(await session.scalars(select(chat_model.chat_id)))
            assert chats == {-1}, chat_model.__tablename__
        # Asking by id for the other chat's rows finds nothing either.
        assert await session.get(Subscription, other) is None
        assert await session.get(ChatMemory, -2) is None
    async with chat_sessions() as session:  # no chat set: nothing at all
        assert await session.scalar(select(func.count()).select_from(Subscription)) == 0
        assert await session.scalar(select(func.count()).select_from(ChatMessage)) == 0


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT value FROM configuration",
        "UPDATE subscriptions SET cron = '0 9 * * *'",
        "DELETE FROM digests",
        "INSERT INTO jobs (subscription_id, kind, state, scheduled_at, attempt, max_attempts, "
        "payload) VALUES (1, 'digest', 'queued', now(), 0, 3, '{}')",
        "UPDATE checkpoints SET sha = 'x'",
    ],
)
async def test_the_chat_role_cannot_write_core_tables_or_read_secrets(
    sessions: async_sessionmaker[AsyncSession],
    chat_sessions: async_sessionmaker[AsyncSession],
    statement: str,
) -> None:
    await seed(sessions, -1, 1)
    with pytest.raises(DBAPIError, match="permission denied"):
        async with scoped(chat_sessions, -1) as session:
            await session.execute(text(statement))


async def test_chat_rows_of_another_chat_cannot_be_written(
    sessions: async_sessionmaker[AsyncSession], chat_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await seed(sessions, -1, 1)
    await seed(sessions, -2, 2)

    with pytest.raises(DBAPIError, match="row-level security"):
        async with scoped(chat_sessions, -1) as session:
            session.add(
                ChatMessage(chat_id=-2, message_id=9, role="user", text="x", created_at=NOW)
            )
    async with scoped(chat_sessions, -1) as session:
        changed = await session.execute(text("UPDATE chat_members SET profile = 'hacked'"))
        assert cast(CursorResult[Any], changed).rowcount == 1  # only this chat's member
        await session.execute(text("DELETE FROM chat_messages"))
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ChatMessage)) == 1
        profiles = set(await session.scalars(select(ChatMember.profile)))
    assert profiles == {"hacked", "p 2"}


async def test_the_chat_role_reads_only_its_configuration_keys(
    engine: AsyncEngine, chat_sessions: async_sessionmaker[AsyncSession]
) -> None:
    from repo_digest.manage import set_config

    for key, value in {
        "TELEGRAM_BOT_TOKEN": "tg",
        "TELEGRAM_API_URL": "http://bot-api:8081",
        "CHAT_ANSWER_TIMEOUT_SECONDS": "300",
        "GLM_API_KEY": "glm",
        "ANTHROPIC_API_KEY": "secret",
        "GITHUB_TOKEN": "gh",
        "API_PASSWORD": "pw",  # for the management commands (ADR 0019)
        "MAX_CONCURRENT_JOBS": "2",
    }.items():
        await set_config(engine, key, value)
    async with chat_sessions() as session:
        keys = sorted(await session.scalars(text("SELECT key FROM chat_configuration")))
    assert keys == ["API_PASSWORD", "CHAT_ANSWER_TIMEOUT_SECONDS", "GITHUB_TOKEN",
                    "GLM_API_KEY", "TELEGRAM_API_URL", "TELEGRAM_BOT_TOKEN"]  # fmt: skip


async def test_narrow_functions_for_recovery_retention_and_migration(
    sessions: async_sessionmaker[AsyncSession], chat_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await seed(sessions, -1, 1)
    await seed(sessions, -2, 2)

    async with unscoped(chat_sessions) as session:
        pending = sorted(await session.scalars(text("SELECT chat_pending_chats()")))
        assert pending == [-2, -1]
        purged = await session.scalar(
            text("SELECT chat_purge_messages(:cutoff)"), {"cutoff": NOW - timedelta(days=90)}
        )
        assert purged == 2
        await session.execute(text("SELECT chat_migrate(-1, -1001)"))
    async with scoped(chat_sessions, -1001) as session:
        assert await session.scalar(select(ChatMemory.summary)) == "summary 1"
        assert await session.scalar(select(ChatQuestion.message_id)) == 1
    async with scoped(chat_sessions, -1) as session:
        old = await session.get(Chat, -1)
        assert old is not None
        assert old.bot_status == "migrated"
        assert await session.scalar(select(func.count()).select_from(ChatMemory)) == 0


async def test_the_api_and_readonly_roles_still_see_every_row(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession], database_url: str
) -> None:
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    from repo_digest.manage import API_GROUP, READONLY_GROUP, ensure_login_role

    await seed(sessions, -1, 1)
    await seed(sessions, -2, 2)
    for name, group in (("rls_api", API_GROUP), ("rls_ro", READONLY_GROUP)):
        await ensure_login_role(engine, name, "pw", group)
        other = create_async_engine(
            make_url(database_url).set(username=name, password="pw"), hide_parameters=True
        )
        try:
            async with other.connect() as conn:
                assert await conn.scalar(text("SELECT count(*) FROM subscriptions")) == 2
                assert await conn.scalar(text("SELECT count(*) FROM checkpoints")) == 2
        finally:
            await other.dispose()
