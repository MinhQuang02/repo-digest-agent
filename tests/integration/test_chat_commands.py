"""Management commands from a group (architecture §13.6): scope, admins, the API."""

from typing import Any

import respx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.chat.service import ChatService
from repo_digest.storage.models import (
    Chat,
    ChatMember,
    ChatMemory,
    ChatMessage,
    Job,
    JobKind,
    Subscription,
    SubscriptionStatus,
)
from tests.integration.conftest import (
    ADMIN_CHAT,
    Clock,
    FakeGitHub,
    add_subscription,
    set_chat_config,
)
from tests.integration.faketelegram import ALICE_ID, BOB_ID, FakeTelegram

GROUP = -1001
OTHER = -1002


async def command(
    chat: ChatService, telegram: FakeTelegram, clock: Clock, name: str, args: str = "",
    **kwargs: Any,
) -> str:  # fmt: skip
    """Send a command; returns the bot's reply to it."""
    asked = telegram.command(GROUP, name, args, at=clock(), **kwargs)
    await chat.poll_once(wait=0)
    await chat.wait_idle()
    replies = [s for s in telegram.sent if s.get("reply_parameters", {}).get("message_id") == asked]
    assert len(replies) == 1, replies
    return str(replies[0]["text"])


async def subscriptions(sessions: async_sessionmaker[AsyncSession]) -> list[Subscription]:
    async with sessions() as session:
        return list(await session.scalars(select(Subscription).order_by(Subscription.id)))


async def test_members_read_and_only_admins_write(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    github: FakeGitHub,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    help_text = await command(chat, telegram, clock, "help")
    assert "@digest_test_bot" in help_text
    assert "/subscribe" in help_text

    refused = await command(chat, telegram, clock, "subscribe", "sgl-project/sglang")
    assert refused == "Lệnh này chỉ admin của nhóm dùng được."
    assert await subscriptions(sessions) == []

    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"
    assert chat.commands is not None
    chat.commands._admins.clear()  # the member check expires after 30 s
    done = await command(
        chat, telegram, clock, "subscribe", "https://github.com/sgl-project/sglang"
    )
    assert done == "✅ Đã nhận: subscription #1 đang import."
    [sub] = await subscriptions(sessions)
    assert (sub.chat_id, sub.cron, sub.timezone) == (GROUP, "0 8 * * *", "Asia/Ho_Chi_Minh")
    assert sub.status == SubscriptionStatus.IMPORTING
    assert any("Đã đăng ký theo dõi" in t for t in telegram.texts(GROUP))  # the API's own check

    again = await command(chat, telegram, clock, "subscribe", "sgl-project/sglang")
    assert "đã theo dõi" in again
    bad = await command(chat, telegram, clock, "subscribe", "sgl-project/sglang '0 8,20 * * *'")
    assert "Lịch không hợp lệ" in bad


async def test_commands_resolve_repositories_only_in_their_group(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    own = await add_subscription(sessions, chat_id=GROUP)
    other = await add_subscription(
        sessions, chat_id=OTHER, repo_owner="secret-org", repo_name="secret", repo_id=9
    )
    telegram.statuses[(GROUP, ALICE_ID)] = "creator"

    repos = await command(chat, telegram, clock, "repos")
    assert "sgl-project/sglang" in repos
    assert "secret" not in repos
    for args in (
        "secret-org/secret",
        "secret",
        str(other.id),
        "https://github.com/secret-org/secret",
    ):
        assert "không theo dõi repo đó" in await command(chat, telegram, clock, "run", args)
        assert "không theo dõi repo đó" in await command(chat, telegram, clock, "status", args)
    async with sessions() as session:
        assert list(await session.scalars(select(Job))) == []

    queued = await command(chat, telegram, clock, "run", "sglang")
    assert "Đã xếp lịch chạy bản tin ngay" in queued
    async with sessions() as session:
        [job] = list(await session.scalars(select(Job)))
    assert (job.subscription_id, job.kind) == (own.id, JobKind.DIGEST)

    status = await command(chat, telegram, clock, "status", "sglang")
    assert "sgl-project/sglang" in status
    assert "đang hoạt động" in status


async def test_schedule_unsubscribe_with_confirmation(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await add_subscription(sessions, chat_id=GROUP)
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"

    moved = await command(chat, telegram, clock, "schedule", "sglang 30 9 * * 1-5 Europe/Berlin")
    assert "<code>30 9 * * 1-5</code> (Europe/Berlin)" in moved
    [sub] = await subscriptions(sessions)
    assert (sub.cron, sub.timezone) == ("30 9 * * 1-5", "Europe/Berlin")

    asked = await command(chat, telegram, clock, "unsubscribe", "sglang")
    assert "/unsubscribe sgl-project/sglang confirm" in asked
    assert len(await subscriptions(sessions)) == 1
    gone = await command(chat, telegram, clock, "unsubscribe", "sglang confirm")
    assert "Đã ngừng theo dõi" in gone
    assert await subscriptions(sessions) == []


async def test_memory_commands(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await add_subscription(sessions, chat_id=GROUP)
    async with sessions() as session, session.begin():
        session.add(Chat(chat_id=GROUP, type="group", bot_status="member", settings={}))
        await session.flush()
        session.add(ChatMemory(chat_id=GROUP, summary="Nhóm quan tâm tới scheduler."))
        session.add(ChatMember(chat_id=GROUP, user_id=ALICE_ID, display_name="Alice",
                               profile="Làm backend."))  # fmt: skip
        session.add(ChatMember(chat_id=GROUP, user_id=BOB_ID, display_name="Bob",
                               profile="Làm frontend."))  # fmt: skip
        session.add(ChatMessage(chat_id=GROUP, message_id=1, role="user", text="cũ",
                                created_at=clock()))  # fmt: skip

    shown = await command(chat, telegram, clock, "memory")
    assert "Nhóm quan tâm tới scheduler." in shown
    assert "Làm backend." in shown
    assert "Làm frontend." not in shown  # only the asker's own profile

    assert "Đã xóa những gì mình biết về Alice" in await command(chat, telegram, clock, "forget_me")
    assert "chỉ admin" in await command(chat, telegram, clock, "forget")
    anonymous: dict[str, Any] = {"sender_chat": {"id": GROUP, "type": "group", "title": "G"},
                 "user": {"id": 1087968824, "is_bot": True, "first_name": "Group"}}  # fmt: skip
    cleared = await command(chat, telegram, clock, "forget", **anonymous)
    assert "Đã xóa trí nhớ của nhóm" in cleared
    async with sessions() as session:
        assert list(await session.scalars(select(ChatMemory))) == []
        assert list(await session.scalars(select(ChatMessage))) == []


async def test_the_admin_check_is_cached(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    mock_http: respx.MockRouter,
) -> None:
    await add_subscription(sessions, chat_id=GROUP)
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"
    for _ in range(3):
        await command(chat, telegram, clock, "run", "sglang")

    calls = [c for c in mock_http.calls if c.request.url.path.endswith("/getChatMember")]
    assert len(calls) == 1


async def test_refused_api_credentials_are_reported_not_shown(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await add_subscription(sessions, chat_id=GROUP)
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"
    set_chat_config(chat.runtime, api_password=SecretStr("stale-password"))

    reply = await command(chat, telegram, clock, "run", "sglang")

    assert reply == "⚠️ Không gọi được API quản lý lúc này; bạn thử lại sau ít phút nhé."
    assert any("API refused the credentials" in t for t in telegram.texts(ADMIN_CHAT))
    assert not any("stale-password" in t for t in telegram.texts())
    async with sessions() as session:
        assert list(await session.scalars(select(Job))) == []
