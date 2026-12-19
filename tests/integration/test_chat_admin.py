"""The admin group's commands (ADR 0020): every group, the configuration, its limits."""

from datetime import timedelta
from typing import Any

import pytest
import respx
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.service import ChatService
from repo_digest.storage.models import (
    Chat,
    ChatMemory,
    ChatQuestion,
    Configuration,
    Delivery,
    Digest,
    Job,
    JobKind,
    JobState,
    QuestionState,
    Subscription,
)
from tests.agents import ScriptedChatModel
from tests.integration.conftest import (
    ADMIN_CHAT,
    CHAT_ROWS,
    GITHUB_API,
    Clock,
    FakeGitHub,
    add_subscription,
    set_chat_config,
)
from tests.integration.faketelegram import ALICE_ID, BOB, BOB_ID, FakeTelegram

GROUP = -1001
OTHER = -1002
SECRET = "glm-key-that-must-not-leak"
SECRET_URL = "https://glm.internal.example/v1"


async def admin(
    chat: ChatService, telegram: FakeTelegram, clock: Clock, name: str, args: str = "",
    *, chat_id: int = ADMIN_CHAT, **kwargs: Any,
) -> str:  # fmt: skip
    """Send a command; returns every reply to it, joined."""
    asked = telegram.command(chat_id, name, args, at=clock(), **kwargs)
    await chat.poll_once(wait=0)
    await chat.wait_idle()
    replies = [s for s in telegram.sent if s.get("reply_parameters", {}).get("message_id") == asked]
    assert replies, f"no reply to /{name}"
    return "\n".join(str(r["text"]) for r in replies)


def operator(telegram: FakeTelegram, chat: ChatService) -> None:
    """Alice becomes an admin of the admin group."""
    telegram.statuses[(ADMIN_CHAT, ALICE_ID)] = "administrator"
    assert chat.admin_commands is not None
    chat.admin_commands._admins.clear()


async def two_groups(sessions: async_sessionmaker[AsyncSession], clock: Clock) -> tuple[int, int]:
    """sglang followed by GROUP (with a digest, a failed sync and an answered question) and
    by OTHER; the ids of the two subscriptions."""
    mine = await add_subscription(sessions, chat_id=GROUP, last_digest_at=clock())
    theirs = await add_subscription(
        sessions, chat_id=OTHER, repo_owner="pallets", repo_name="flask", repo_id=7
    )
    async with sessions() as session, session.begin():
        session.add_all([
            Chat(chat_id=GROUP, type="supergroup", title="Team A", bot_status="member",
                 settings={}),
            Chat(chat_id=OTHER, type="group", title="Team B", bot_status="administrator",
                 settings={}),
        ])  # fmt: skip
        digest = Digest(
            subscription_id=mine.id, status="acked", kind="notable", from_sha="a" * 40,
            pending_sha="b" * 40, pending_tree="b" * 40, pending_observed_at=clock(),
            report={}, created_at=clock() - timedelta(minutes=30), acked_at=clock(),
        )  # fmt: skip
        session.add(digest)
        await session.flush()
        session.add(Delivery(digest_id=digest.id, seq=0, text="📰", message_id=900))
        session.add(
            Job(subscription_id=mine.id, kind=JobKind.SYNC, state=JobState.FAILED,
                scheduled_at=clock(), attempt=3, finished_at=clock(),
                last_error="GitError: fetch timed out")
        )  # fmt: skip
        session.add(
            ChatQuestion(
                chat_id=GROUP, asker_id=ALICE_ID, asker_name="Alice", message_id=5,
                state=QuestionState.ANSWERED, received_at=clock() - timedelta(minutes=5),
                started_at=clock() - timedelta(minutes=5), finished_at=clock(),
                stats={"input_tokens": 1000, "cached_tokens": 800, "output_tokens": 300},
            )
        )  # fmt: skip
        session.add(ChatMemory(chat_id=GROUP, summary="Nhóm hỏi về sampler.", covers_message_id=0,
                               version=1, tokens=10))  # fmt: skip
    return mine.id, theirs.id


async def seed_configuration(sessions: async_sessionmaker[AsyncSession]) -> None:
    """The configuration table as on the VM: what the chat service reloads from."""
    rows = CHAT_ROWS | {"GLM_API_KEY": SECRET, "GLM_BASE_URL": SECRET_URL}
    async with sessions() as session, session.begin():
        session.add_all(Configuration(key=k, value=v) for k, v in rows.items())


async def config_value(sessions: async_sessionmaker[AsyncSession], key: str) -> str | None:
    async with sessions() as session:
        row = await session.get(Configuration, key)
    return row.value if row else None


async def test_admin_commands_exist_only_in_the_admin_group(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await two_groups(sessions, clock)
    entity = [{"type": "bot_command", "offset": 0, "length": 7}]
    telegram.message(GROUP, "/groups", at=clock(), entities=entity)  # bare: another bot's
    telegram.statuses[(GROUP, ALICE_ID)] = "creator"
    in_group = await admin(chat, telegram, clock, "set", "CHAT_TOOL_BUDGET 3", chat_id=GROUP)

    assert "Lệnh cho mọi thành viên" in in_group  # the group's help: no such command there
    assert len(telegram.sent_to(GROUP)) == 1  # nothing for the bare /groups
    assert await config_value(sessions, "CHAT_TOOL_BUDGET") is None
    help_text = await admin(chat, telegram, clock, "help")
    assert "Nhóm admin" in help_text
    assert "/set" in help_text


async def test_the_admin_group_follows_every_group(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    mock_http: respx.MockRouter,
) -> None:
    mine, theirs = await two_groups(sessions, clock)

    groups = await admin(chat, telegram, clock, "groups")
    assert "Team A" in groups
    assert str(GROUP) in groups
    assert "Team B" in groups
    assert str(OTHER) in groups
    assert "24 giờ: 1 câu hỏi" in groups

    subs = await admin(chat, telegram, clock, "subs")
    assert f"#{mine} <b>sgl-project/sglang</b>" in subs
    assert f"#{theirs} <b>pallets/flask</b>" in subs
    only = await admin(chat, telegram, clock, "subs", str(OTHER))
    assert "pallets/flask" in only
    assert "sglang" not in only

    detail = await admin(chat, telegram, clock, "sub", str(mine))
    assert "Team A" in detail
    assert "đã gửi" in detail
    assert "(1 tin)" in detail
    assert "GitError: fetch timed out" in detail

    jobs = await admin(chat, telegram, clock, "jobs")
    assert f"sub #{mine} sgl-project/sglang: failed, lần 3/3" in jobs

    digests = await admin(chat, telegram, clock, "digests")
    assert f"#{mine} <b>sgl-project/sglang</b>: ✅ đã gửi" in digests
    assert f"#{theirs} <b>pallets/flask</b>" in digests

    stats = await admin(chat, telegram, clock, "chatstats")
    assert "1 câu, 1 trả lời; trung vị 300 s" in stats
    assert "cache 80%" in stats

    remembered = await admin(chat, telegram, clock, "memory", str(GROUP))
    assert "Nhóm hỏi về sampler." in remembered

    mock_http.get(f"{GITHUB_API}/rate_limit").respond(
        json={"resources": {"core": {"limit": 5000, "remaining": 4900, "reset": 1_800_000_000},
                            "graphql": {"limit": 5000, "remaining": 5000, "reset": 1_800_000_000}}}
    )  # fmt: skip
    health = await admin(chat, telegram, clock, "health")
    assert "✅ GLM" in health
    assert "core còn 4900/5000" in health
    assert "Ổ dữ liệu" in health
    assert "Chat " in health


async def test_configuration_from_the_admin_group_never_shows_or_sets_secrets(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed_configuration(sessions)
    every = await admin(chat, telegram, clock, "config")
    filtered = await admin(chat, telegram, clock, "config", "glm")
    for shown in (every, filtered):
        assert SECRET not in shown
        assert SECRET_URL not in shown
        assert "<code>GLM_API_KEY</code> = 🔒 đã đặt" in shown
    assert "<code>GLM_MAX_TOKENS</code> = <code>16000</code> (mặc định) [worker, chat]" in filtered

    assert await admin(chat, telegram, clock, "set", "CHAT_TOOL_BUDGET 7") == (
        "Lệnh này chỉ admin của nhóm admin dùng được."
    )
    operator(telegram, chat)
    done = await admin(chat, telegram, clock, "set", "chat_tool_budget 7")
    assert "✅ Đã đặt <code>CHAT_TOOL_BUDGET</code> = <code>7</code>" in done
    assert "chat: áp dụng ngay" in done
    assert chat_runtime.settings.chat_tool_budget == 7  # reloaded at once
    assert await config_value(sessions, "CHAT_TOOL_BUDGET") == "7"

    spaced = await admin(chat, telegram, clock, "set", "HEARTBEAT_CRON '0 10 * * *'")
    assert "worker: áp dụng trong vòng 1 phút" in spaced
    assert await config_value(sessions, "HEARTBEAT_CRON") == "0 10 * * *"
    later = await admin(chat, telegram, clock, "set", "GITHUB_CONCURRENCY 6")
    assert "worker: chỉ áp dụng khi worker khởi động lại" in later

    refused = {
        "CHAT_TOOL_BUDGET 0": "Input should be greater than or equal to 1",
        "NO_SUCH_SETTING 1": "Không có khóa",
        f"GLM_API_KEY {SECRET}-2": "khóa được bảo vệ",
        "GLM_BASE_URL https://evil.example": "khóa được bảo vệ",
        "TELEGRAM_ADMIN_CHAT_ID -1": "khóa được bảo vệ",
        "TELEGRAM_BOT_TOKEN x": "khóa được bảo vệ",
        "CHAT_TOOL_BUDGET": "Cú pháp",
        "HEARTBEAT_CRON 0 8,20 * * *": "HEARTBEAT_CRON",
    }
    for args, reason in refused.items():
        assert reason in await admin(chat, telegram, clock, "set", args), args
    assert await config_value(sessions, "CHAT_TOOL_BUDGET") == "7"
    assert await config_value(sessions, "GLM_API_KEY") == SECRET
    assert await config_value(sessions, "GLM_BASE_URL") == SECRET_URL
    assert await config_value(sessions, "TELEGRAM_ADMIN_CHAT_ID") == str(ADMIN_CHAT)

    back = await admin(chat, telegram, clock, "unset", "CHAT_TOOL_BUDGET")
    assert "dùng mặc định <code>15</code>" in back
    assert chat_runtime.settings.chat_tool_budget == 15
    assert "khóa được bảo vệ" in await admin(chat, telegram, clock, "unset", "GLM_API_KEY")
    assert await config_value(sessions, "GLM_API_KEY") == SECRET


async def test_the_chat_role_cannot_read_or_write_protected_keys_whatever_it_asks(
    sessions: async_sessionmaker[AsyncSession],
    chat_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed_configuration(sessions)

    async with chat_sessions() as session:
        result = await session.execute(text("SELECT key, value FROM chat_admin_config()"))
        rows: dict[str, str | None] = {str(key): value for key, value in result.all()}
    assert rows["GLM_API_KEY"] is None
    assert rows["GLM_BASE_URL"] is None
    assert rows["TELEGRAM_BOT_TOKEN"] is None
    assert rows["API_PASSWORD"] is None
    assert rows["MODEL_PROBE_PAUSE_SECONDS"] == "0"
    for key in ("GLM_API_KEY", "glm_base_url", "TELEGRAM_ADMIN_CHAT_ID", "API_USERNAME"):
        with pytest.raises(DBAPIError, match="cannot be set from the chat service"):
            async with chat_sessions() as session, session.begin():
                await session.execute(text("SELECT chat_admin_set_config(:k, 'x')"), {"k": key})
    with pytest.raises(DBAPIError, match="permission denied"):
        async with chat_sessions() as session, session.begin():
            await session.execute(text("UPDATE configuration SET value = 'x'"))
    assert await config_value(sessions, "GLM_API_KEY") == SECRET


async def test_the_admin_group_manages_every_groups_subscriptions(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    github: FakeGitHub,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    mine = await add_subscription(sessions, chat_id=GROUP)
    theirs = await add_subscription(sessions, chat_id=OTHER, repo_id=124, repo_node_id="R_124")
    async with sessions() as session, session.begin():
        session.add(Chat(chat_id=OTHER, type="group", title="Team B", bot_status="member",
                         settings={}))  # fmt: skip
        await session.flush()
        session.add(ChatMemory(chat_id=OTHER, summary="Bí mật của nhóm B.", covers_message_id=0,
                               version=1, tokens=10))  # fmt: skip

    assert "chỉ admin của nhóm admin" in await admin(chat, telegram, clock, "run", str(theirs.id))
    operator(telegram, chat)
    ambiguous = await admin(chat, telegram, clock, "run", "sgl-project/sglang")
    assert f"#{mine.id}" in ambiguous
    assert f"#{theirs.id}" in ambiguous
    assert "dùng số id" in ambiguous
    queued = await admin(chat, telegram, clock, "run", str(theirs.id))
    assert "Đã xếp lịch chạy bản tin ngay" in queued
    async with sessions() as session:
        [job] = list(await session.scalars(select(Job)))
    assert (job.subscription_id, job.kind) == (theirs.id, JobKind.DIGEST)

    moved = await admin(chat, telegram, clock, "schedule", f"{theirs.id} '0 9 * * *'")
    assert "Lịch mới" in moved
    asked = await admin(chat, telegram, clock, "unsubscribe", f"#{mine.id}")
    assert f"/unsubscribe {mine.id} confirm" in asked
    gone = await admin(chat, telegram, clock, "unsubscribe", f"{mine.id} confirm")
    assert "Đã ngừng theo dõi" in gone
    async with sessions() as session:
        left = list(await session.scalars(select(Subscription)))
        forgotten = await session.get(ChatMemory, OTHER)
    assert [(s.id, s.cron) for s in left] == [(theirs.id, "0 9 * * *")]
    assert forgotten is not None

    created = await admin(
        chat, telegram, clock, "subscribe", f"{GROUP} https://github.com/sgl-project/sglang"
    )
    assert "✅ Đã nhận: subscription" in created
    assert any("Đã đăng ký theo dõi" in t for t in telegram.texts(GROUP))  # posted in GROUP
    assert "Cú pháp" in await admin(chat, telegram, clock, "subscribe", "sgl-project/sglang")

    assert "confirm" in await admin(chat, telegram, clock, "forget", str(OTHER))
    assert "Đã xóa trí nhớ" in await admin(chat, telegram, clock, "forget", f"{OTHER} confirm")
    async with sessions() as session:
        assert await session.get(ChatMemory, OTHER) is None


async def test_with_the_chat_off_the_admin_group_still_runs_commands(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await add_subscription(sessions, chat_id=GROUP)
    await seed_configuration(sessions)
    async with sessions() as session, session.begin():
        session.add(Configuration(key="CHAT_ENABLED", value="false"))
    await chat_runtime.config.reload(chat_runtime.sessions)
    assert not chat_runtime.settings.chat_enabled

    telegram.mention(GROUP, "bản tin hôm nay có gì?", at=clock())
    telegram.mention(ADMIN_CHAT, "có gì mới?", at=clock())
    await chat.poll_once(wait=0)
    await chat.wait_idle()
    assert telegram.sent == []  # questions are dropped, in every group

    operator(telegram, chat)
    back = await admin(chat, telegram, clock, "set", "CHAT_ENABLED true")
    assert "✅" in back
    assert chat_runtime.settings.chat_enabled


async def test_a_question_in_the_admin_group_points_to_its_commands(
    chat: ChatService, chat_runtime: ChatRuntime, telegram: FakeTelegram, clock: Clock
) -> None:
    set_chat_config(chat_runtime, chat_enabled=True)
    telegram.mention(ADMIN_CHAT, "nhóm nào lỗi hôm nay?", at=clock())
    await chat.poll_once(wait=0)
    await chat.wait_idle()

    [reply] = telegram.sent_to(ADMIN_CHAT)
    assert "Đây là nhóm admin" in reply["text"]
    assert "/help" in reply["text"]


async def test_a_failing_admin_command_still_gets_an_answer(
    chat: ChatService, telegram: FakeTelegram, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert chat.admin_commands is not None

    async def broken(*_: Any) -> str:
        raise RuntimeError("database gone")

    monkeypatch.setattr(chat.admin_commands, "_cmd_jobs", broken)
    reply = await admin(chat, telegram, clock, "jobs")

    assert reply == "⚠️ Lệnh /jobs gặp lỗi (RuntimeError); chi tiết trong log của chat."


async def test_the_admin_groups_agent_reads_every_group(
    chat: ChatService,
    chat_model: ScriptedChatModel,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    mine, theirs = await two_groups(sessions, clock)
    chat_model.calls = [
        ("admin_groups", {}),
        ("admin_subscription", {"subscription": str(mine)}),
        ("digest_status", {"repo": str(theirs)}),  # a group tool, on another group's sub
        ("list_digests", {"repo": str(mine)}),
    ]
    chat_model.answers = ["**Ổn**: Team A đã nhận bản tin, Team B chưa tới giờ."]
    telegram.mention(ADMIN_CHAT, "hôm nay các nhóm thế nào?", at=clock())
    await chat.poll_once(wait=0)
    await chat.wait_idle()

    groups, detail, status, digests = chat_model.results
    assert "Team A" in groups
    assert "Team B" in groups
    assert "<b>" not in groups  # the commands' reply without its markup
    assert "GitError: fetch timed out" in detail  # Team A's rows, under Team A's scope
    assert "pallets/flask" in status  # Team B's rows, under Team B's scope
    assert "acked, notable" in digests  # Team A's digest, under Team A's scope
    [asked] = chat_model.prompts
    assert asked.startswith("<admin_context>")
    assert f"- #{theirs} pallets/flask (https://github.com/pallets/flask) of Team B" in asked
    assert f"Last digest delivered: #{mine} sgl-project/sglang" in asked
    answer = telegram.edits[-1]
    assert answer["chat_id"] == ADMIN_CHAT
    assert "<b>Ổn</b>: Team A" in answer["text"]
    async with sessions() as session:
        stored = list(await session.scalars(select(ChatQuestion).order_by(ChatQuestion.id)))
    assert [(q.chat_id, q.state) for q in stored][-1] == (ADMIN_CHAT, QuestionState.ANSWERED)


async def test_admin_answers_link_only_named_issues(
    chat: ChatService,
    chat_model: ScriptedChatModel,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    mine, theirs = await two_groups(sessions, clock)
    chat_model.calls = [("digest_status", {"repo": str(theirs)})]
    chat_model.answers = [
        f"#{theirs} pallets/flask chưa tới giờ; bản tin #{mine} của Team A đã gửi. "
        "Liên quan: pallets/flask#12."
    ]
    telegram.mention(ADMIN_CHAT, "sub nào chưa có bản tin?", at=clock())
    await chat.poll_once(wait=0)
    await chat.wait_idle()

    answer = str(telegram.edits[-1]["text"])
    assert '/pallets/flask/issues/12"' in answer
    assert f'/issues/{theirs}"' not in answer
    assert f'/issues/{mine}"' not in answer
    assert f"#{theirs} pallets/flask" in answer


async def test_a_member_groups_agent_has_no_admin_tools(
    chat: ChatService,
    chat_model: ScriptedChatModel,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await two_groups(sessions, clock)
    chat_model.calls = [("admin_groups", {}), ("digest_status", {"repo": "pallets/flask"})]
    telegram.mention(GROUP, "các nhóm khác thế nào?", at=clock())
    await chat.poll_once(wait=0)
    await chat.wait_idle()

    unknown, refused = chat_model.results
    assert "Unknown tool name: 'admin_groups'" in unknown
    assert "does not follow" in refused
    assert not any("Team B" in r for r in chat_model.results)
    assert "<admin_context>" not in chat_model.prompts[0]


async def test_an_announcement_is_drafted_then_sent_by_its_author(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    _, theirs = await two_groups(sessions, clock)
    async with sessions() as session, session.begin():
        sub = await session.get(Subscription, theirs)
        assert sub is not None
        sub.thread_id = 42  # Team B's digests go to a forum topic
        session.add(Chat(chat_id=-1003, type="group", title="Gone", bot_status="kicked",
                         settings={}))  # fmt: skip
    text = "Bảo trì lúc 22:00, <b>không</b> phải HTML\nBot nghỉ   10 phút."

    refused = await admin(chat, telegram, clock, "announce", f"all {text}")
    assert refused == "Lệnh này chỉ admin của nhóm admin dùng được."
    operator(telegram, chat)
    draft = await admin(chat, telegram, clock, "announce", f"all {text}")
    assert "Bản nháp" in draft
    assert "Team A" in draft
    assert "Team B" in draft
    assert "Gone" not in draft  # the bot was removed from it
    assert telegram.sent_to(GROUP) == []
    assert telegram.sent_to(OTHER) == []

    telegram.statuses[(ADMIN_CHAT, BOB_ID)] = "administrator"
    other_admin = await admin(chat, telegram, clock, "announce", "confirm", user=BOB)
    assert "Không có bản nháp nào của bạn" in other_admin
    done = await admin(chat, telegram, clock, "announce", "confirm")

    assert done == "📢 Đã gửi thông báo tới 2/2 nhóm."
    [to_a] = telegram.sent_to(GROUP)
    [to_b] = telegram.sent_to(OTHER)
    assert to_a["text"] == (
        "📢 <b>Thông báo từ quản trị viên</b>\n\n"
        "Bảo trì lúc 22:00, &lt;b&gt;không&lt;/b&gt; phải HTML\nBot nghỉ 10 phút."  # lines kept
    )
    assert "message_thread_id" not in to_a
    assert to_b["message_thread_id"] == 42
    again = await admin(chat, telegram, clock, "announce", "confirm")
    assert "Không có bản nháp nào" in again  # sent once


async def test_announcement_targets_expiry_and_failures(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await two_groups(sessions, clock)
    operator(telegram, chat)

    assert "không biết nhóm" in await admin(chat, telegram, clock, "announce", "-5 xin chào")
    to_admin = await admin(chat, telegram, clock, "announce", f"{ADMIN_CHAT} xin chào")
    assert "chính nhóm admin" in to_admin
    assert "Cú pháp" in await admin(chat, telegram, clock, "announce", "all")
    too_long = await admin(chat, telegram, clock, "announce", "all " + "x" * 3501)
    assert "tối đa 3500" in too_long
    await admin(chat, telegram, clock, "announce", f"{OTHER} lần một")
    assert "Đã hủy" in await admin(chat, telegram, clock, "announce", "cancel")
    await admin(chat, telegram, clock, "announce", f"{OTHER},{GROUP} lần hai")
    clock.advance(timedelta(minutes=16))
    assert "quá 15 phút" in await admin(chat, telegram, clock, "announce", "confirm")

    await admin(chat, telegram, clock, "announce", f"{OTHER},{GROUP} lần ba")
    telegram.forbidden = 1  # Team B refuses it
    done = await admin(chat, telegram, clock, "announce", "confirm")

    assert done.startswith("⚠️ Đã gửi tới 1/2 nhóm; không gửi được: <b>Team B</b>")
    assert "not enough rights" in done
    assert [m["text"].endswith("lần ba") for m in telegram.sent_to(GROUP)] == [True]
    assert telegram.sent_to(OTHER) == []
