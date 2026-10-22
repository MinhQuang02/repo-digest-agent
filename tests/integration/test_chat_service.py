"""The chat service end to end: intake, answers, failures, queues, recovery, memory."""

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.chat import memory
from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.service import ChatService
from repo_digest.storage.models import (
    Chat,
    ChatMember,
    ChatMemory,
    ChatMessage,
    ChatQuestion,
    CommitDiff,
    Delivery,
    Digest,
    GroupAnalysis,
    QuestionState,
    Subscription,
)
from tests.agents import ScriptedChatModel
from tests.integration.conftest import ADMIN_CHAT, Clock, add_subscription, set_chat_config
from tests.integration.faketelegram import ALICE_ID, BOB, FakeTelegram

GROUP = -1001
OTHER = -1002
SHA = "c" * 40


async def follow_sglang(
    sessions: async_sessionmaker[AsyncSession], clock: Clock, chat_id: int = GROUP
) -> Subscription:
    """sglang followed by ``chat_id``, with one delivered digest (message 900)."""
    sub = await add_subscription(
        sessions, chat_id=chat_id, next_run_at=clock() + timedelta(hours=5),
        last_digest_at=clock() - timedelta(hours=19), head_sha=SHA,
        head_observed_at=clock() - timedelta(minutes=10),
    )  # fmt: skip
    report = {
        "added": 1,
        "groups": [{"key": "pr-1", "style": "squash", "commits": [SHA], "base": None,
                    "head": SHA, "prefilter": None,
                    "pr": {"number": 1, "title": "Add a sampler", "url": "u"}}],
    }  # fmt: skip
    async with sessions() as session, session.begin():
        digest = Digest(
            subscription_id=sub.id, status="acked", kind="notable", from_sha="b" * 40,
            pending_sha=SHA, pending_tree=SHA, pending_observed_at=clock(), report=report,
            draft={"entries": [{"section": "feature", "groups": ["pr-1"],
                                "text": "Thêm sampler mới cho decode."}],
                   "rest": [], "rest_hint": ""},
            acked_at=clock() - timedelta(hours=19),
        )  # fmt: skip
        session.add(digest)
        await session.flush()
        session.add(Delivery(digest_id=digest.id, seq=0, text="📰 <b>sglang</b>", message_id=900))
        session.add(
            GroupAnalysis(
                subscription_id=sub.id, digest_id=digest.id, group_key="pr-1", group_head=SHA,
                analysis={"importance": "high", "category": "feature", "breaking": False,
                          "summary": "Sampler mới.", "key_files": ["python/sampler.py"]},
                model="m",
            )
        )  # fmt: skip
        session.add(
            CommitDiff(
                subscription_id=sub.id, sha=SHA, parents=[], tree=SHA, author_name="Alice",
                author_email="a@x", authored_at=clock(), committed_at=clock(),
                subject="feat: sampler (#1)",
                files=[{"path": "python/sampler.py", "old_path": None, "status": "A",
                        "additions": 10, "deletions": 0, "submodule": None, "noise": None}],
                file_count=1, additions=10, deletions=0,
            )
        )  # fmt: skip
    return sub


async def ask(chat: ChatService) -> None:
    """Deliver the scripted updates and wait until every question is answered."""
    await chat.poll_once(wait=0)
    await chat.wait_idle()


async def answered(chat: ChatService) -> None:
    """Deliver the scripted updates and wait for the answers, not for compactions."""
    await chat.poll_once(wait=0)
    async with asyncio.timeout(10):
        while chat.runners:
            await asyncio.gather(*list(chat.runners.values()), return_exceptions=True)


async def questions(sessions: async_sessionmaker[AsyncSession]) -> list[ChatQuestion]:
    async with sessions() as session:
        return list(await session.scalars(select(ChatQuestion).order_by(ChatQuestion.id)))


async def test_a_new_group_is_welcomed_once(chat: ChatService, telegram: FakeTelegram,
                                            clock: Clock) -> None:  # fmt: skip
    telegram.added(GROUP, at=clock())
    telegram.added(GROUP, at=clock(), old="member", new="administrator")  # promoted: no welcome
    telegram.added(OTHER, at=clock() - timedelta(hours=2))  # a stale backlog event

    await ask(chat)

    [welcome] = telegram.texts(GROUP)
    assert "mình là Repo Digest" in welcome
    assert f"<code>{GROUP}</code>" in welcome
    assert telegram.texts(OTHER) == []


async def test_a_group_without_subscriptions_gets_the_fixed_reply(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    asked = telegram.mention(GROUP, "repo nào mới?", at=clock())

    await ask(chat)

    [reply] = telegram.sent_to(GROUP)
    assert "chưa theo dõi repo nào" in reply["text"]
    assert reply["reply_parameters"]["message_id"] == asked
    assert chat_model.requests["question"] == 0
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ChatMessage)) == 0


async def test_only_messages_that_address_the_bot_are_stored(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await follow_sglang(sessions, clock)
    telegram.message(GROUP, "chào cả nhà, họp lúc 3h nhé", at=clock())
    telegram.message(GROUP, "@digest_test_bot riêng tư", at=clock(), chat_type="private")
    telegram.mention(GROUP, "sampler mới là gì?", at=clock())

    await ask(chat)

    async with sessions() as session:
        texts = list(await session.scalars(select(ChatMessage.text).order_by(ChatMessage.id)))
    assert texts == ["sampler mới là gì?", "Đây là câu trả lời ngắn."]
    assert chat.dropped == 2


async def test_a_question_is_answered_as_a_reply_that_mentions_the_asker(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    chat_model.calls = [("list_repos", {}), ("read_digest", {"repo": "sglang"})]
    chat_model.answers = ["**Có**: bản tin hôm qua có sampler mới (#1)."]
    asked = telegram.mention(GROUP, "bản tin hôm qua có gì?", at=clock())

    await ask(chat)

    [placeholder] = telegram.sent_to(GROUP)
    assert placeholder["reply_parameters"]["message_id"] == asked
    assert "🔎 Đang tìm hiểu" in placeholder["text"]
    answer = telegram.edits[-1]
    assert answer["message_id"] == placeholder["message_id"]
    assert answer["text"].startswith('<a href="tg://user?id=501">Alice</a>,\n\n<b>Có</b>')
    assert 'href="https://github.com/sgl-project/sglang/issues/1"' in answer["text"]
    assert telegram.actions >= 1  # "typing"
    tools = "\n".join(chat_model.results)
    assert "next digest" in tools  # list_repos
    assert "Thêm sampler mới cho decode." in tools  # read_digest
    [question] = await questions(sessions)
    assert question.state == QuestionState.ANSWERED
    assert question.answer_message_ids == [placeholder["message_id"]]
    assert question.stats["tool_calls"] == {"list_repos": 1, "read_digest": 1}
    assert question.stats["requests"] == 2
    prompt = chat_model.prompts[0]
    assert prompt.startswith("<group_context>")
    assert "Alice (@alice): bản tin hôm qua có gì?" in prompt


async def test_the_answer_time_limit_tells_the_asker(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    set_chat_config(chat_runtime, chat_answer_timeout_seconds=0.5)
    chat_model.hang = True
    telegram.mention(GROUP, "chạy lâu không?", at=clock())

    await ask(chat)

    assert "chưa trả lời kịp" in telegram.texts(GROUP)[-1]
    [question] = await questions(sessions)
    assert question.state == QuestionState.TIMED_OUT
    assert any("timeout" in t for t in telegram.texts(ADMIN_CHAT))


async def test_a_dead_model_gets_its_own_text_and_one_admin_note(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    chat_model.down = True
    telegram.mention(GROUP, "câu 1", at=clock())
    telegram.mention(GROUP, "câu 2", at=clock(), user=BOB)

    await ask(chat)

    notices = [t for t in telegram.texts(GROUP) if "Model phân tích đang không phản hồi" in t]
    assert len(notices) == 2
    assert [q.state for q in await questions(sessions)] == [QuestionState.FAILED] * 2
    assert len([t for t in telegram.texts(ADMIN_CHAT) if "model_down" in t]) == 1


async def test_a_failed_run_is_run_again(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    chat_model.fail_runs = 1
    telegram.mention(GROUP, "thử lại được không?", at=clock())

    await ask(chat)

    [question] = await questions(sessions)
    assert question.state == QuestionState.ANSWERED
    assert question.stats["attempts"] == 2
    assert chat_model.requests["probe"] == 1  # the model is probed between runs


async def test_old_questions_after_an_outage_get_an_apology(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    telegram.mention(GROUP, "hỏi từ hôm qua", at=clock() - timedelta(hours=3))
    telegram.mention(GROUP, "hỏi 15 phút trước", at=clock() - timedelta(minutes=15))

    await ask(chat)

    texts = telegram.texts(GROUP)
    assert "bỏ lỡ câu hỏi này" in texts[0]
    assert "chưa trả lời kịp trong 10 phút" in texts[1]
    assert not any("Đang tìm hiểu" in t for t in texts)  # no placeholder for them
    states = [q.state for q in await questions(sessions)]
    assert states == [QuestionState.STALE, QuestionState.TIMED_OUT]
    assert chat_model.requests["question"] == 0


async def test_a_full_queue_says_busy_and_groups_run_in_parallel(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    await follow_sglang(sessions, clock, chat_id=OTHER)
    set_chat_config(chat_runtime, chat_max_queued_per_chat=1)
    gate = chat_model.gate = asyncio.Event()
    for text in ("một", "hai", "ba"):
        telegram.mention(GROUP, text, at=clock())
    telegram.mention(OTHER, "nhóm khác", at=clock())

    await chat.poll_once(wait=0)
    for _ in range(50):
        if chat.slots.busy == 2:
            break
        await asyncio.sleep(0.02)
    assert chat.slots.busy == 2  # one question of each group at once
    gate.set()
    await chat.wait_idle()

    states = [(q.chat_id, q.state) for q in await questions(sessions)]
    assert states == [
        (GROUP, QuestionState.ANSWERED),
        (GROUP, QuestionState.ANSWERED),
        (GROUP, QuestionState.REFUSED),
        (OTHER, QuestionState.ANSWERED),
    ]
    assert "nhiều câu hỏi chờ" in telegram.texts(GROUP)[2]
    asked = [p.rsplit(": ", 1)[1] for p in chat_model.prompts]
    assert asked.index("một") < asked.index("hai")  # one group's questions in order


async def test_a_restart_neither_repeats_nor_loses_updates(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    telegram.mention(GROUP, "câu đầu", at=clock())
    await ask(chat)

    restarted = ChatService(chat_runtime)
    await restarted.start()
    telegram.mention(GROUP, "câu sau", at=clock())
    await ask(restarted)

    assert telegram.polls == [None, 2]  # the restart resumed at the stored offset
    assert restarted.offset == 3
    assert chat_model.requests["question"] == 2  # nothing answered twice
    assert [q.state for q in await questions(sessions)] == [QuestionState.ANSWERED] * 2


async def test_unfinished_questions_are_taken_up_once_after_a_crash(
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    async with sessions() as session, session.begin():
        session.add(Chat(chat_id=GROUP, type="group", bot_status="member", settings={}))
        await session.flush()
        for message_id, ids in ((11, []), (12, [77])):  # 12 was answered before the crash
            question = ChatQuestion(
                chat_id=GROUP, asker_id=501, asker_name="Alice", message_id=message_id,
                placeholder_message_id=50 + message_id, state="running", received_at=clock(),
                answer_message_ids=ids, stats={},
            )  # fmt: skip
            session.add(question)
            await session.flush()
            session.add(
                ChatMessage(chat_id=GROUP, message_id=message_id, role="user", text="hỏi lại",
                            question_id=question.id, sender_id=501, created_at=clock())
            )  # fmt: skip

    service = ChatService(chat_runtime)
    await service.start()
    await service.wait_idle()

    assert chat_model.requests["question"] == 1
    assert [e["message_id"] for e in telegram.edits] == [61]  # the first one's placeholder
    assert [q.state for q in await questions(sessions)] == [QuestionState.ANSWERED] * 2


async def test_a_reply_to_a_digest_brings_the_digest_into_the_turn(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    telegram.message(
        GROUP, "dòng này nghĩa là gì?", at=clock(),
        reply_to=telegram.reply_to_bot(900, "📰 sglang"),
    )  # fmt: skip

    await ask(chat)

    prompt = chat_model.prompts[0]
    assert "The question replies to this message of yours:\nYour digest:" in prompt
    assert "- [feature] Thêm sampler mới cho decode. (groups: #1 Add a sampler)" in prompt


async def test_follow_ups_keep_the_cached_prefix(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    telegram.mention(GROUP, "câu một", at=clock())
    await ask(chat)
    clock.advance(timedelta(minutes=3))
    telegram.mention(GROUP, "câu hai", at=clock(), user=BOB)
    await ask(chat)
    clock.advance(timedelta(minutes=3))
    telegram.mention(GROUP, "câu ba", at=clock())
    await ask(chat)

    second, third = chat_model.histories[1], chat_model.histories[2]
    assert third[: len(second)] == second  # the prefix only grows
    texts = [getattr(part, "content", "") for m in third for part in m.parts]
    assert "[2026-10-15 10:03 +07] Bob (@bob): câu hai" in texts[2]
    assert texts[3] == "Đây là câu trả lời ngắn."
    bob = telegram.sent_to(GROUP)[1]
    assert bob["text"].startswith('<a href="tg://user?id=502">Bob</a>')


async def test_memory_is_compacted_with_profiles_and_never_mixes_groups(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    await follow_sglang(sessions, clock, chat_id=OTHER)
    set_chat_config(
        chat_runtime, chat_history_max_tokens=1000, chat_history_keep_tokens=200,
        chat_compact_idle_minutes=0,
    )  # fmt: skip
    chat_model.answers = ["Trả lời dài. " * 60]
    for number in range(4):
        telegram.mention(GROUP, f"câu {number} về sampler", at=clock())
        await ask(chat)
    telegram.mention(OTHER, "câu của nhóm khác", at=clock(), user=BOB)
    await ask(chat)

    async with sessions() as session:
        memories = {m.chat_id: m for m in await session.scalars(select(ChatMemory))}
        profiles = {(m.chat_id, m.user_id): m.profile for m in await session.scalars(
            select(ChatMember))}  # fmt: skip
    assert set(memories) == {GROUP}  # the other group stayed under its budget
    assert memories[GROUP].summary == chat_model.summary
    assert memories[GROUP].covers_message_id > 0
    assert profiles[(GROUP, 501)] == chat_model.profile
    assert profiles[(OTHER, 502)] == ""
    # Compaction follows the chat's reasoning switch (off by default).
    thinking = {"type": "enabled", "budget_tokens": 1024}
    assert chat_model.compaction_settings[0]["anthropic_thinking"] == thinking
    telegram.mention(GROUP, "tiếp nhé", at=clock())
    await ask(chat)
    # Every turn was folded (each is over the kept budget): the summary leads the prompt.
    assert chat_model.histories[-1] == []
    assert f"<memory_summary>\n{chat_model.summary}\n</memory_summary>" in chat_model.prompts[-1]


async def test_compaction_never_holds_up_the_groups_next_question(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    set_chat_config(
        chat_runtime, chat_history_max_tokens=1000, chat_history_keep_tokens=200,
        chat_compact_idle_minutes=0,
    )  # fmt: skip
    chat_model.answers = ["Trả lời dài. " * 60]
    gate = chat_model.compaction_gate = asyncio.Event()
    for number in range(4):
        telegram.mention(GROUP, f"câu {number} về sampler", at=clock())
        await answered(chat)
    await asyncio.sleep(0.5)
    assert chat_model.requests["compaction"] == 1  # GLM is writing the summary

    telegram.mention(GROUP, "câu tiếp theo", at=clock())
    await answered(chat)  # not behind the summary

    assert [q.state for q in await questions(sessions)] == [QuestionState.ANSWERED] * 5
    assert GROUP in chat.compactions  # still writing the summary
    assert len(chat_model.histories[-1]) == 8  # asked with the memory as it was: 4 turns
    gate.set()
    await chat.wait_idle()
    async with sessions() as session:
        assert (await session.get(ChatMemory, GROUP)) is not None


async def test_compaction_waits_for_the_group_to_go_quiet_unless_far_over_budget(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    set_chat_config(
        chat_runtime, chat_history_max_tokens=1000, chat_history_keep_tokens=200,
        chat_compact_idle_minutes=60,
    )  # fmt: skip
    chat_model.answers = ["Trả lời dài. " * 60]
    for number in range(4):  # a little over the budget after the fourth answer
        telegram.mention(GROUP, f"câu {number} về sampler", at=clock())
        await answered(chat)
    await asyncio.sleep(0.2)
    waiting = chat.compactions[GROUP]
    assert not waiting.done()
    assert chat_model.requests["compaction"] == 0  # the cached prefix holds meanwhile

    telegram.mention(GROUP, "câu 4 về sampler", at=clock())  # now past 1.25 times the budget
    await answered(chat)
    await chat.wait_idle()

    assert waiting.cancelled()
    assert chat_model.requests["compaction"] == 1
    async with sessions() as session:
        assert (await session.get(ChatMemory, GROUP)) is not None


async def test_a_forget_during_compaction_is_not_undone(
    chat: ChatService,
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    chat_model.answers = ["Trả lời dài. " * 60]
    for number in range(3):
        telegram.mention(GROUP, f"câu {number}", at=clock())
        await ask(chat)
    set_chat_config(chat_runtime, chat_history_max_tokens=500, chat_history_keep_tokens=200)
    gate = chat_model.gate = asyncio.Event()
    compaction = asyncio.create_task(memory.compact(chat_runtime, GROUP))
    await asyncio.sleep(0.5)  # the summary request now waits at the gate
    assert not compaction.done()

    await memory.forget_group(chat_runtime, GROUP)  # /forget while GLM writes the summary
    gate.set()

    assert await compaction is None
    async with sessions() as session:
        assert list(await session.scalars(select(ChatMemory))) == []
        assert await session.scalar(select(func.count()).select_from(ChatMessage)) == 0


async def test_html_refused_by_telegram_is_sent_as_plain_text(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await follow_sglang(sessions, clock)
    telegram.refuse_html = True
    telegram.mention(GROUP, "câu hỏi", at=clock())

    await ask(chat)

    [placeholder] = telegram.sent_to(GROUP)
    assert "parse_mode" not in placeholder
    assert telegram.edits[-1]["text"].startswith("Alice,\n\nĐây là câu trả lời ngắn.")
    [question] = await questions(sessions)
    assert question.state == QuestionState.ANSWERED


async def test_the_master_switch_and_the_local_allowlist_drop_messages(
    chat_runtime: ChatRuntime,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await follow_sglang(sessions, clock)
    await follow_sglang(sessions, clock, chat_id=OTHER)
    local = ChatService(chat_runtime, only_chats=frozenset({OTHER}))
    await local.start()
    telegram.mention(GROUP, "không được trả lời ở đây", at=clock())
    await ask(local)
    set_chat_config(chat_runtime, chat_enabled=False)
    telegram.mention(OTHER, "tắt rồi", at=clock())
    await ask(local)

    assert telegram.sent == []
    assert local.dropped == 2


def ids(rows: list[Any]) -> list[int]:
    return [row.id for row in rows]


async def test_progress_shows_the_current_activity(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repo_digest.chat import service

    monkeypatch.setattr(service, "PROGRESS_EDIT_SECONDS", 0.0)
    monkeypatch.setattr(service, "TYPING_SECONDS", 0.01)
    await follow_sglang(sessions, clock)
    chat_model.calls = [("git_log", {})]
    chat_model.delay = 0.2
    telegram.mention(GROUP, "commit gần nhất?", at=clock())

    await ask(chat)

    shown = [e["text"] for e in telegram.edits]
    assert any("🗂 Đang xem lịch sử commit…" in t for t in shown[:-1])
    assert shown[-1].endswith("Đây là câu trả lời ngắn.")


async def test_a_group_upgraded_to_a_supergroup_keeps_its_memory_and_digests(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    sub = await follow_sglang(sessions, clock)
    telegram.mention(GROUP, "trước khi nâng cấp", at=clock())
    await ask(chat)
    upgraded = -1009001

    telegram.message(GROUP, "", at=clock(), migrate_to_chat_id=upgraded)
    await ask(chat)

    async with sessions() as session:
        moved = await session.get(Subscription, sub.id)
        chats = {c.chat_id: c.bot_status for c in await session.scalars(select(Chat))}
        texts = list(await session.scalars(select(ChatMessage.chat_id)))
    assert moved is not None
    assert moved.chat_id == upgraded  # through the API, which confirms in the new group
    assert chats == {GROUP: "migrated", upgraded: "member"}
    assert set(texts) == {upgraded}
    assert any("từ nay được gửi vào nhóm này" in t for t in telegram.texts(upgraded))


async def test_old_commands_and_messages_from_the_backlog_are_not_acted_on(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await follow_sglang(sessions, clock)
    telegram.statuses[(GROUP, ALICE_ID)] = "administrator"
    telegram.command(GROUP, "run", "sglang", at=clock() - timedelta(hours=5))
    telegram.mention(OTHER, "nhóm chưa theo dõi gì", at=clock() - timedelta(hours=5))

    await ask(chat)

    assert telegram.sent == []
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ChatQuestion)) == 0


async def test_a_refused_placeholder_does_not_lose_the_question(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    await follow_sglang(sessions, clock)
    telegram.forbidden = 1  # the placeholder
    telegram.mention(GROUP, "sampler mới là gì?", at=clock())

    await ask(chat)

    [question] = await questions(sessions)
    assert question.state == QuestionState.ANSWERED
    assert question.placeholder_message_id is None
    [answer] = telegram.sent_to(GROUP)
    assert "Đây là câu trả lời ngắn." in answer["text"]


async def test_an_answer_that_cannot_be_sent_ends_the_question(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    gate = chat_model.gate = asyncio.Event()
    telegram.mention(GROUP, "sampler mới là gì?", at=clock())
    await chat.poll_once(wait=0)  # the placeholder is out
    telegram.forbidden = 10  # then the bot loses the right to post
    gate.set()
    await chat.wait_idle()

    [question] = await questions(sessions)
    assert question.state == QuestionState.FAILED  # not left running
    assert question.error is not None
    assert question.error.startswith("delivery failed: Forbidden")


async def test_the_progress_ticker_is_stopped_between_telegram_calls(
    chat: ChatService,
    telegram: FakeTelegram,
    clock: Clock,
    sessions: async_sessionmaker[AsyncSession],
    chat_model: ScriptedChatModel,
) -> None:
    await follow_sglang(sessions, clock)
    telegram.action_latency = 0.3  # the answer arrives while "typing" is in flight
    chat_model.delay = 0.1
    telegram.mention(GROUP, "sampler mới là gì?", at=clock())

    await ask(chat)

    # A call cut off after it was sent may reach Telegram after the answer.
    assert telegram.unfinished == 0
    answer = max(i for i, c in enumerate(telegram.calls) if c == "editMessageText")
    assert "sendChatAction" not in telegram.calls[answer:]
    assert "Đây là câu trả lời ngắn." in telegram.texts(GROUP)[-1]
