"""The group's instant alert settings and watch rules from Telegram (ADR 0025)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.chat.service import ChatService
from repo_digest.storage.models import Subscription
from tests.integration.conftest import Clock, add_subscription
from tests.integration.faketelegram import ALICE_ID, BOB, FakeTelegram

GROUP = -1001


async def command(
    chat: ChatService, telegram: FakeTelegram, clock: Clock, name: str, args: str = "",
    **kwargs: Any,
) -> dict[str, Any]:  # fmt: skip
    """Send a command; returns the bot's reply (the sent message)."""
    asked = telegram.command(GROUP, name, args, at=clock(), **kwargs)
    await chat.poll_once(wait=0)
    await chat.wait_idle()
    [reply] = [s for s in telegram.sent if s.get("reply_parameters", {}).get("message_id") == asked]
    return reply


async def press(
    chat: ChatService, telegram: FakeTelegram, clock: Clock, message_id: int, data: str,
    **kwargs: Any,
) -> dict[str, Any]:  # fmt: skip
    """Press a button; returns Telegram's answer to the press."""
    query = telegram.press(GROUP, message_id, data, at=clock(), **kwargs)
    await chat.poll_once(wait=0)
    [answer] = [a for a in telegram.answers if a["callback_query_id"] == query]
    return answer


async def settings(sessions: async_sessionmaker[AsyncSession], sub: Subscription) -> Subscription:
    async with sessions() as session:
        row = await session.get(Subscription, sub.id)
    assert row is not None
    return row


async def test_admins_change_alerts_with_the_buttons_members_only_look(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    sub = await add_subscription(sessions, chat_id=GROUP)
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"

    panel = await command(chat, telegram, clock, "alerts")

    assert "Cảnh báo tức thì: sgl-project/sglang" in panel["text"]
    assert "Mặc định tắt hết" in panel["text"]
    buttons = telegram.buttons(panel)
    assert buttons[3] == ("🧪 CI nhánh chính: tắt", f"al:{sub.id}:ci")
    assert buttons[-2:] == [("🔕 Tắt hết", f"al:{sub.id}:off"), ("✖ Đóng", f"al:{sub.id}:close")]

    first = await press(chat, telegram, clock, panel["message_id"], f"al:{sub.id}:ci")
    assert first["text"] == "Đã đổi: 🧪 CI nhánh chính: khi đỏ"
    assert (await settings(sessions, sub)).alerts == {"ci": "failures"}
    edited = telegram.edits[-1]
    assert edited["message_id"] == panel["message_id"]
    assert ("🧪 CI nhánh chính: khi đỏ", f"al:{sub.id}:ci") in telegram.buttons(edited)

    await press(chat, telegram, clock, panel["message_id"], f"al:{sub.id}:security")
    await press(chat, telegram, clock, panel["message_id"], f"al:{sub.id}:ci")
    assert (await settings(sessions, sub)).alerts == {"ci": "changes", "security": "critical"}

    refused = await press(chat, telegram, clock, panel["message_id"], f"al:{sub.id}:ci", user=BOB)
    assert refused["show_alert"] is True
    assert "Chỉ admin" in refused["text"]
    assert (await settings(sessions, sub)).alerts == {"ci": "changes", "security": "critical"}

    off = await press(chat, telegram, clock, panel["message_id"], f"al:{sub.id}:off")
    assert "Đã tắt mọi cảnh báo" in off["text"]
    assert (await settings(sessions, sub)).alerts == {}
    await press(chat, telegram, clock, panel["message_id"], f"al:{sub.id}:close")
    assert telegram.markup_edits[-1]["reply_markup"] == {"inline_keyboard": []}


async def test_buttons_reach_only_the_groups_own_subscriptions(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    mine = await add_subscription(sessions, chat_id=GROUP)
    theirs = await add_subscription(
        sessions, chat_id=-1002, repo_owner="pallets", repo_name="flask", repo_id=7
    )
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"
    panel = await command(chat, telegram, clock, "alerts")

    answer = await press(chat, telegram, clock, panel["message_id"], f"al:{theirs.id}:ci")

    assert answer["show_alert"] is True
    assert (await settings(sessions, theirs)).alerts == {}
    assert (await settings(sessions, mine)).alerts == {}


async def test_several_repositories_are_picked_first_and_text_commands_work(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    first = await add_subscription(sessions, chat_id=GROUP)
    second = await add_subscription(
        sessions, chat_id=GROUP, repo_owner="pallets", repo_name="flask", repo_id=7
    )
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"

    pick = await command(chat, telegram, clock, "alerts")
    assert telegram.buttons(pick) == [
        (f"#{first.id} sgl-project/sglang", f"al:{first.id}"),
        (f"#{second.id} pallets/flask", f"al:{second.id}"),
    ]
    await press(chat, telegram, clock, pick["message_id"], f"al:{second.id}")
    assert "pallets/flask" in telegram.edits[-1]["text"]

    changed = await command(chat, telegram, clock, "alerts", "flask release all")
    assert "🚀 Release mới: cả pre-release" in changed["text"]
    assert (await settings(sessions, second)).alerts == {"release": "all"}
    member = await command(chat, telegram, clock, "alerts", "flask off", user=BOB)
    assert "chỉ admin" in member["text"]


async def test_watch_rules_from_the_group(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    sub = await add_subscription(sessions, chat_id=GROUP)
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"

    empty = await command(chat, telegram, clock, "watch")
    added = await command(
        chat,
        telegram,
        clock,
        "watch",
        'add path:src/auth/** label:security "keyword:breaking change"',
    )
    listed = await command(chat, telegram, clock, "watch", "", user=BOB)
    bad = await command(chat, telegram, clock, "watch", "add colour:red")
    member = await command(chat, telegram, clock, "watch", "add label:x", user=BOB)
    removed = await command(chat, telegram, clock, "watch", "remove 2")

    assert "Chưa có quy tắc nào" in empty["text"]
    assert "Đã thêm 3 quy tắc" in added["text"]
    assert "đã được bật" in added["text"]
    assert "1. <code>path:src/auth/**</code>" in listed["text"]
    assert "Cảnh báo PR khớp quy tắc: bật" in listed["text"]
    assert "not a rule" in bad["text"]
    assert "chỉ admin" in member["text"]
    assert "Đã bỏ 1 quy tắc" in removed["text"]
    row = await settings(sessions, sub)
    assert row.watch == [
        {"type": "path", "value": "src/auth/**"},
        {"type": "keyword", "value": "breaking change"},
    ]
    assert row.alerts == {"watch": "on"}


async def test_status_shows_ci_security_and_alerts(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    sha = "a" * 40
    await add_subscription(
        sessions,
        chat_id=GROUP,
        alerts={"ci": "changes"},
        monitor={
            "ci": {"state": "failing", "sha": sha, "failing": [{"name": "CI / tests"}]},
            "security": {"open": {"dependabot": {"high": 2}}, "unavailable": {"advisory": "x"}},
        },
    )

    status = await command(chat, telegram, clock, "status")

    assert (
        f'❌ CI <code>main</code>: đỏ ở <a href="https://github.com/sgl-project/sglang/commit/{sha}">'
        in status["text"]
    )
    assert "(CI / tests)" in status["text"]
    assert "🛡 Bảo mật: Dependabot 2 high đang mở (không đọc được: advisory;" in status["text"]
    assert "🔔 Cảnh báo tức thì: 🧪 CI nhánh chính (khi đỏ và xanh lại)" in status["text"]
