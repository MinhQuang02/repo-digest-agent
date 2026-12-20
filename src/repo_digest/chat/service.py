"""The chat service: long polling, intake, per-group queues and answers (architecture §13.1).

1. ``getUpdates`` long polling. The next offset is stored after a batch is handled,
   so a restart neither loses nor repeats updates (questions are also deduplicated
   on chat and message id). Only one process may poll a bot token.
2. Intake keeps only what addresses the bot (``chat.updates``). A command is
   answered at once (``chat.commands``; in the admin group ``chat.admin``, which
   ``CHAT_ENABLED=false`` does not stop, so it can be turned back on). A question in
   a group without subscriptions gets a fixed reply and nothing is stored; in the
   admin group a question reaches every group's subscriptions.
   Otherwise the question and its text are stored, the asker gets a placeholder
   reply, and the question joins its group's FIFO queue; a full queue gets a "busy"
   reply.
3. Questions of one group run in order, of different groups in parallel, at most
   ``CHAT_CONCURRENCY`` at once. The clock starts when the question was sent: past
   ``CHAT_ANSWER_TIMEOUT_SECONDS`` the run is cancelled and the asker told; older
   than ``CHAT_STALE_QUESTION_MINUTES`` when it starts (after an outage), it gets an
   apology instead. While it runs, the placeholder shows the current activity
   (edited at most every few seconds) and a "typing" action keeps going.
4. The answer replaces the placeholder (up to two more replies for a long one) and
   starts with a clickable mention of the asker. A group whose memory is over budget
   gets it compacted beside its questions, never before them: once the group has
   been quiet for ``CHAT_COMPACT_IDLE_MINUTES``, since compaction moves the cached
   prompt prefix, or at once past the hard limit.
5. At start, questions left queued or running are taken up again; one whose answer
   was already sent is only marked answered, so nothing is answered twice.
"""

import asyncio
import contextlib
import re
from collections import deque
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from repo_digest.agent.models import ModelDownError
from repo_digest.chat import agent, memory, messages, prompt
from repo_digest.chat.admin import AdminCommands, AdminScope
from repo_digest.chat.api import ApiUnavailableError
from repo_digest.chat.commands import Commands, Reply
from repo_digest.chat.db import scoped, unscoped
from repo_digest.chat.render import LinkPolicy, render_answer, split_lines, to_plain
from repo_digest.chat.runtime import ChatRuntime, Slots
from repo_digest.chat.scope import ChatScope, RepoScope, build_scope
from repo_digest.chat.tools.digests import describe_digest, scoped_groups
from repo_digest.chat.updates import (
    ALLOWED_UPDATES,
    Addressed,
    Bot,
    Membership,
    Migration,
    Press,
    Sender,
    parse,
)
from repo_digest.guide.store import read_version
from repo_digest.guide.update import parse_guide
from repo_digest.storage.models import (
    Chat,
    ChatMember,
    ChatMessage,
    ChatQuestion,
    Delivery,
    Digest,
    GuideVersion,
    QuestionState,
    TelegramState,
)
from repo_digest.telegram.client import Buttons, TelegramError

log = structlog.get_logger(__name__)

POLL_TIMEOUT = 50
PROGRESS_EDIT_SECONDS = 8.0
TYPING_SECONDS = 4.5
PROGRESS_STOP_SECONDS = 15.0
CONFIG_RELOAD_SECONDS = 60.0
RETENTION_SECONDS = 24 * 3600.0
OPEN = (QuestionState.QUEUED, QuestionState.RUNNING)
MEMBER_STATUSES = ("member", "administrator", "creator")


class ChatService:
    def __init__(self, runtime: ChatRuntime, *, only_chats: frozenset[int] = frozenset()) -> None:
        self.runtime = runtime
        # Local runs against the production bot answer only in these chats (CHAT_ONLY_CHATS).
        self.only_chats = only_chats
        self.bot: Bot | None = None
        self.commands: Commands | None = None
        self.admin_commands: AdminCommands | None = None
        self.queues: dict[int, deque[int]] = {}
        self.runners: dict[int, asyncio.Task[None]] = {}
        self.compactions: dict[int, asyncio.Task[None]] = {}
        self._waiting: set[asyncio.Task[None]] = set()  # compactions waiting for quiet
        self.slots = Slots(lambda: runtime.settings.chat_concurrency)
        self.offset: int | None = None
        self.dropped = 0  # updates that did not address the bot (never stored)
        self._about: dict[tuple[int, int], str] = {}  # guide overviews by (sub, version)

    # Lifecycle

    async def start(self) -> None:
        telegram = self.runtime.telegram
        me = await telegram.get_me()
        self.bot = Bot(int(me["id"]), str(me["username"]))
        self.commands = Commands(self.runtime, self.bot.username)
        self.admin_commands = AdminCommands(
            self.runtime, self.bot.username, activity=self._activity
        )
        await telegram.delete_webhook()
        try:
            await telegram.set_my_commands(messages.MENU)
            admin = self.runtime.settings.telegram_admin_chat_id
            await telegram.set_my_commands(messages.ADMIN_MENU, scope="chat", chat_id=admin)
        except TelegramError as exc:
            log.warning("chat.set_commands_failed", error=exc.description)
        async with unscoped(self.runtime.sessions) as session:
            stored = await session.get(TelegramState, "offset")
            self.offset = int(stored.value) if stored else None
        await self.recover()
        log.info("chat.started", bot=self.bot.username, offset=self.offset)

    async def run(self, stop: asyncio.Event) -> None:
        await self.start()
        background = [
            asyncio.create_task(self._every(stop, CONFIG_RELOAD_SECONDS, self._reload)),
            asyncio.create_task(self._every(stop, RETENTION_SECONDS, self.purge)),
        ]
        while not stop.is_set():
            poll = asyncio.create_task(self.poll_once())
            stopper = asyncio.create_task(stop.wait())
            await asyncio.wait({poll, stopper}, return_when=asyncio.FIRST_COMPLETED)
            stopper.cancel()
            if not poll.done():
                poll.cancel()  # unacknowledged updates are delivered again after a restart
                break
            if (error := poll.exception()) is not None:
                log.warning("chat.poll_failed", error=f"{type(error).__name__}: {error}")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), 5)
        for task in background:
            task.cancel()
        log.info("chat.stopping", running=len(self.runners))
        if self.runners:
            await asyncio.wait(list(self.runners.values()), timeout=20)
        log.info("chat.stopped")

    async def poll_once(self, wait: int = POLL_TIMEOUT) -> int:
        updates = await self.runtime.telegram.get_updates(
            self.offset, wait=wait, allowed_updates=ALLOWED_UPDATES
        )
        for update in updates:
            try:
                await self.handle_update(update)
            except Exception:
                log.exception("chat.update_failed", update_id=update.get("update_id"))
        if updates:
            self.offset = int(updates[-1]["update_id"]) + 1
            async with unscoped(self.runtime.sessions) as session:
                await session.execute(
                    insert(TelegramState)
                    .values(key="offset", value=self.offset)
                    .on_conflict_do_update(
                        index_elements=[TelegramState.key],
                        set_={"value": self.offset, "updated_at": func.now()},
                    )
                )
        return len(updates)

    async def recover(self) -> None:
        """Take up questions left queued or running by a previous process."""
        async with unscoped(self.runtime.sessions) as session:
            chats = [int(c) for c in await session.scalars(text("SELECT chat_pending_chats()"))]
        for chat_id in chats:
            async with scoped(self.runtime.sessions, chat_id) as session:
                ids = list(
                    await session.scalars(
                        select(ChatQuestion.id)
                        .where(ChatQuestion.chat_id == chat_id, ChatQuestion.state.in_(OPEN))
                        .order_by(ChatQuestion.id)
                    )
                )
            for question_id in ids:
                self._enqueue(chat_id, question_id)
        if chats:
            log.info("chat.recovered", chats=chats)

    async def purge(self) -> None:
        days = self.runtime.settings.chat_retention_days
        cutoff = self.runtime.clock() - timedelta(days=days)
        async with unscoped(self.runtime.sessions) as session:
            removed = await session.scalar(
                text("SELECT chat_purge_messages(:cutoff)"), {"cutoff": cutoff}
            )
        if removed:
            log.info("chat.messages_purged", removed=removed, older_than_days=days)

    async def wait_idle(self) -> None:
        """Until every queued question is answered and no compaction waits or runs (tests)."""
        while self.runners or self.compactions:
            tasks = [*self.runners.values(), *self.compactions.values()]
            await asyncio.gather(*tasks, return_exceptions=True)

    # Updates

    async def handle_update(self, update: dict[str, Any]) -> None:
        assert self.bot is not None  # noqa: S101
        event = parse(update, self.bot, admin_chat=self.runtime.settings.telegram_admin_chat_id)
        if self.only_chats and _chat_of(event) not in self.only_chats:
            event = None
        match event:
            case None:
                self.dropped += 1
            case Membership():
                await self._on_membership(event)
            case Migration():
                await self._on_migration(event)
            case Addressed():
                await self._on_message(event)
            case Press():
                await self._on_press(event)

    async def _on_membership(self, event: Membership) -> None:
        now = self.runtime.clock()
        async with scoped(self.runtime.sessions, event.chat_id) as session:
            row = await session.get(Chat, event.chat_id)
            was_member = row is not None and row.bot_status in MEMBER_STATUSES
            if row is None:
                row = Chat(chat_id=event.chat_id, type=event.chat_type, settings={})
                session.add(row)
            row.type, row.title, row.is_forum = event.chat_type, event.chat_title, event.is_forum
            row.bot_status = event.new_status
            if event.joined:
                row.added_at, row.removed_at = now, None
            elif event.left:
                row.removed_at = now
        log.info(
            "chat.membership", chat_id=event.chat_id, old=event.old_status, new=event.new_status
        )
        if event.joined and not was_member and not self._stale(event.date):
            await self._send(event.chat_id, messages.welcome(event.chat_id))

    async def _on_migration(self, event: Migration) -> None:
        log.info("chat.migrated", old=event.old_chat_id, new=event.new_chat_id)
        async with unscoped(self.runtime.sessions) as session:
            await session.execute(
                text("SELECT chat_migrate(:old, :new)"),
                {"old": event.old_chat_id, "new": event.new_chat_id},
            )
        # The digests follow too (the worker would find out at its next hourly probe).
        async with scoped(self.runtime.sessions, event.old_chat_id) as session:
            scope = await build_scope(session, event.old_chat_id)
        for repo in scope.repos:
            try:
                await self.runtime.api.request(
                    "PATCH",
                    f"/subscriptions/{repo.subscription_id}",
                    {"telegram_chat_id": event.new_chat_id},
                )
            except ApiUnavailableError as exc:
                log.warning("chat.migration_patch_failed", error=str(exc))

    async def _on_press(self, press: Press) -> None:
        """A press on a settings button (ADR 0025); always answered, so the button's
        spinner stops."""
        config = self.runtime.settings
        admin = press.chat_id == config.telegram_admin_chat_id
        telegram = self.runtime.telegram
        if not config.chat_enabled and not admin:
            self.dropped += 1
            return
        commands = self.admin_commands if admin else self.commands
        assert commands is not None  # noqa: S101
        try:
            result = await commands.press(press)
        except Exception:
            log.exception("chat.press_failed", chat_id=press.chat_id)
            result = None
        try:
            if result is not None and result.panel is not None:
                await telegram.edit_message_text(
                    press.chat_id, press.message_id, result.panel.text,
                    buttons=result.panel.buttons or [],
                )  # fmt: skip
            elif result is not None and result.close:
                await telegram.edit_message_reply_markup(press.chat_id, press.message_id)
        except TelegramError as exc:
            log.warning("chat.press_edit_failed", chat_id=press.chat_id, error=exc.description)
        notice = result.notice if result else "⚠️ Có lỗi; thử lại sau."
        try:
            await telegram.answer_callback_query(
                press.query_id, notice, alert=bool(result and result.alert)
            )
        except TelegramError as exc:  # too old, or already answered
            log.info("chat.press_answer_failed", chat_id=press.chat_id, error=exc.description)

    async def _on_message(self, message: Addressed) -> None:
        config = self.runtime.settings
        admin = message.chat_id == config.telegram_admin_chat_id
        if not config.chat_enabled and not (admin and message.command):
            self.dropped += 1
            return
        await self._ensure_chat(message)
        # After an outage, an old command is not run and an old message gets no fixed
        # reply; an old question is stored and gets its apology.
        stale = self._stale(message.date)
        if message.command:
            if stale:
                log.info("chat.stale_command", chat_id=message.chat_id, command=message.command)
                return
            commands = self.admin_commands if admin else self.commands
            assert commands is not None  # noqa: S101
            reply = await commands.handle(message)
            await self._reply(message, reply)
            return
        scope = await self._scope_for(message.chat_id)
        if not scope.repos or not message.text:
            if not stale:
                if not scope.repos:
                    text_ = messages.admin_question_hint() if admin else messages.no_subscription()
                else:
                    text_ = messages.empty_question(message.sender)
                await self._reply(message, text_)
            return
        question_id = await self._store_question(message)
        if question_id is None:
            return  # an update seen before
        waiting = len(self.queues.get(message.chat_id, ()))
        if config.chat_max_queued_per_chat and waiting >= config.chat_max_queued_per_chat:
            await self._finish(
                message.chat_id, question_id, QuestionState.REFUSED,
                messages.busy(message.sender), placeholder=None,
            )  # fmt: skip
            return
        if not self._stale(message.date) and not self._late(message.date):
            try:
                placeholder = await self._send(
                    message.chat_id,
                    messages.placeholder(message.sender),
                    thread_id=message.thread_id,
                    reply_to=message.message_id,
                )
            except TelegramError as exc:  # the question is still answered
                log.warning(
                    "chat.placeholder_failed", chat_id=message.chat_id, error=exc.description
                )
            else:
                async with scoped(self.runtime.sessions, message.chat_id) as session:
                    row = await session.get(ChatQuestion, question_id)
                    if row is not None:
                        row.placeholder_message_id = placeholder
        self._enqueue(message.chat_id, question_id)

    async def _ensure_chat(self, message: Addressed) -> None:
        """A chats row for groups the bot joined before the chat service existed."""
        async with scoped(self.runtime.sessions, message.chat_id) as session:
            await session.execute(
                insert(Chat)
                .values(
                    chat_id=message.chat_id,
                    type=message.chat_type,
                    title=message.chat_title,
                    is_forum=message.is_forum,
                    bot_status="member",
                    settings={},
                )
                .on_conflict_do_update(
                    index_elements=[Chat.chat_id],
                    set_={"title": message.chat_title, "updated_at": func.now()},
                )
            )

    async def _store_question(self, message: Addressed) -> int | None:
        sender = message.sender
        async with scoped(self.runtime.sessions, message.chat_id) as session:
            known = await session.scalar(
                select(ChatQuestion.id).where(
                    ChatQuestion.chat_id == message.chat_id,
                    ChatQuestion.message_id == message.message_id,
                )
            )
            if known is not None:
                return None
            question = ChatQuestion(
                chat_id=message.chat_id,
                thread_id=message.thread_id,
                asker_id=sender.id,
                asker_name=sender.name,
                asker_username=sender.username,
                anonymous_admin=sender.anonymous_admin,
                message_id=message.message_id,
                reply_to_message_id=message.reply_to_message_id if message.reply_to_bot else None,
                reply_to_text=message.reply_to_text,
                state=QuestionState.QUEUED,
                received_at=message.date,
                answer_message_ids=[],
                stats={},
            )
            session.add(question)
            await session.flush()
            session.add(
                ChatMessage(
                    chat_id=message.chat_id,
                    thread_id=message.thread_id,
                    message_id=message.message_id,
                    reply_to_message_id=message.reply_to_message_id,
                    sender_id=sender.id,
                    sender_name=sender.name,
                    sender_username=sender.username,
                    role="user",
                    text=message.text,
                    question_id=question.id,
                    created_at=message.date,
                )
            )
            await session.execute(
                insert(ChatMember)
                .values(
                    chat_id=message.chat_id,
                    user_id=sender.id,
                    display_name=sender.name,
                    username=sender.username,
                    profile="",
                )
                .on_conflict_do_update(
                    index_elements=[ChatMember.chat_id, ChatMember.user_id],
                    set_={
                        "display_name": sender.name,
                        "username": sender.username,
                        "updated_at": func.now(),
                    },
                )
            )
            question_id = question.id
        log.info("chat.question", chat_id=message.chat_id, question_id=question_id)
        return question_id

    # Queues

    def _enqueue(self, chat_id: int, question_id: int) -> None:
        self.queues.setdefault(chat_id, deque()).append(question_id)
        if chat_id not in self.runners:
            self.runners[chat_id] = asyncio.create_task(self._run_chat(chat_id))

    async def _run_chat(self, chat_id: int) -> None:
        try:
            while queue := self.queues.get(chat_id):
                question_id = queue.popleft()
                try:
                    await self._process(chat_id, question_id)
                except Exception:
                    log.exception("chat.process_failed", chat_id=chat_id, question_id=question_id)
                self._plan_compaction(chat_id)
        finally:
            self.runners.pop(chat_id, None)
            if not self.queues.get(chat_id):
                self.queues.pop(chat_id, None)

    # Memory

    def _plan_compaction(self, chat_id: int) -> None:
        """After each answer: a compaction still waiting for the group to go quiet starts
        waiting again; one already running is left to finish."""
        current = self.compactions.get(chat_id)
        if current is not None:
            if current not in self._waiting:
                return
            current.cancel()
        task = asyncio.create_task(self._compaction(chat_id))
        self._waiting.add(task)
        self.compactions[chat_id] = task

    async def _compaction(self, chat_id: int) -> None:
        """Compact the group's memory without holding up its questions, which keep the
        cached prefix of the memory as it was until the new one is stored."""
        task = asyncio.current_task()
        assert task is not None  # noqa: S101
        try:
            config = self.runtime.settings
            stored = await memory.load(self.runtime, chat_id, exclude_question=None)
            if stored.tokens <= config.chat_history_max_tokens:
                return
            if stored.tokens <= config.chat_history_max_tokens * memory.HARD_LIMIT:
                await asyncio.sleep(config.chat_compact_idle_minutes * 60)
                if chat_id in self.runners:
                    return  # asked again meanwhile: planned again after that answer
            self._waiting.discard(task)
            await memory.compact(self.runtime, chat_id)
        except Exception as exc:  # retried after the next answer
            log.warning("chat.compaction_failed", chat_id=chat_id, error=str(exc)[:300])
        finally:
            self._waiting.discard(task)
            if self.compactions.get(chat_id) is task:
                del self.compactions[chat_id]

    # Answering

    async def _process(self, chat_id: int, question_id: int) -> None:
        async with scoped(self.runtime.sessions, chat_id) as session:
            question = await session.get(ChatQuestion, question_id)
        if question is None or question.state not in OPEN:
            return
        asker = Sender(
            question.asker_id, question.asker_name, question.asker_username,
            question.anonymous_admin,
        )  # fmt: skip
        if question.answer_message_ids:  # sent before a crash: never answer twice
            await self._set_state(chat_id, question_id, QuestionState.ANSWERED)
            return
        if self._stale(question.received_at):
            await self._finish(
                chat_id, question_id, QuestionState.STALE, messages.stale(asker),
                placeholder=question.placeholder_message_id, thread_id=question.thread_id,
                reply_to=question.message_id,
            )  # fmt: skip
            return
        async with self.slots:
            remaining = self._remaining(question.received_at)
            if remaining <= 0:
                await self._timed_out(question, asker)
                return
            started = self.runtime.clock()
            async with scoped(self.runtime.sessions, chat_id) as session:
                row = await session.get(ChatQuestion, question_id)
                if row is not None:
                    row.state, row.started_at = QuestionState.RUNNING, started
            progress = _Progress(self, question, asker)
            ticker = asyncio.create_task(progress.run())
            try:
                async with asyncio.timeout(remaining):
                    built = await self._build(question, asker)
                    if built is None:
                        result = None
                    else:
                        deadline = asyncio.get_running_loop().time() + remaining
                        result = await agent.answer(
                            self.runtime, built, deadline=deadline, activity=progress.update
                        )
            except TimeoutError:
                await self._timed_out(question, asker)
                return
            except ModelDownError as exc:
                await self._failed(question, asker, "model_down", exc)
                return
            except Exception as exc:
                log.exception("chat.answer_failed", chat_id=chat_id, question_id=question_id)
                await self._failed(question, asker, "failure", exc)
                return
            finally:
                await progress.stop(ticker)
        if result is None:
            await self._finish(
                chat_id, question_id, QuestionState.FAILED, messages.no_subscription(),
                placeholder=question.placeholder_message_id, thread_id=question.thread_id,
                reply_to=question.message_id,
            )  # fmt: skip
            return
        try:
            await self._deliver(question, asker, result, started)
        except TelegramError as exc:
            log.warning("chat.delivery_failed", chat_id=chat_id, error=exc.description)
            async with scoped(self.runtime.sessions, chat_id) as session:
                row = await session.get(ChatQuestion, question_id)
                if row is not None and not row.answer_message_ids:
                    row.state, row.finished_at = QuestionState.FAILED, self.runtime.clock()
                    row.error = f"delivery failed: {exc.description[:300]}"
                elif row is not None:  # part of the answer is out: never sent twice
                    row.state, row.finished_at = QuestionState.ANSWERED, self.runtime.clock()

    async def _build(self, question: ChatQuestion, asker: Sender) -> agent.Question | None:
        """The run's prompt and history; None if the group no longer follows anything."""
        runtime, chat_id = self.runtime, question.chat_id
        config = runtime.settings
        admin = self._admin_scope(chat_id) is not None
        scope = await self._scope_for(chat_id)
        if not scope.repos:
            return None
        owners = scope.owners if isinstance(scope, AdminScope) else {}
        last_digests: dict[int, datetime | None] = {}
        for owner in sorted(set(owners.values()) or {chat_id}):
            async with scoped(runtime.sessions, owner) as session:
                last_digests |= dict(
                    (
                        await session.execute(
                            select(Digest.subscription_id, func.max(Digest.acked_at)).group_by(
                                Digest.subscription_id
                            )
                        )
                    ).all()
                )
        if isinstance(scope, AdminScope):
            timezone = config.chat_default_timezone
            cards = [
                prompt.RepoCard(repo, "", last_digests.get(repo.subscription_id))
                for repo in scope.repos
            ]
            chats = [(c.chat_id, c.title, c.bot_status) for c in scope.chats]
            context = prompt.admin_context(chat_id, chats, scope.repos, owners, timezone)
        else:
            timezone = scope.timezone or config.chat_default_timezone
            cards = [
                prompt.RepoCard(
                    repo,
                    await self._overview(chat_id, repo),
                    last_digests.get(repo.subscription_id),
                )
                for repo in scope.repos
            ]
            context = prompt.group_context(scope, cards, timezone)
        stored = await memory.load(runtime, chat_id, exclude_question=question.id)
        head = prompt.memory_head(context, stored.summary)
        turns = memory.prompt_turns(stored, config.chat_history_max_tokens)
        history = prompt.history(head, turns, timezone)
        question_text = await self._question_text(chat_id, question.id)
        sender = asker.label
        text_prompt = prompt.new_turn(
            now=runtime.clock(),
            asked_at=question.received_at,
            timezone=timezone,
            latest=prompt.latest(cards, ids=admin),
            asker=sender,
            profile=await memory.profile_of(runtime, chat_id, asker.id),
            question=question_text,
            replied=await self._replied(question, scope),
            head=None if history else head,
        )
        return agent.Question(
            scope=scope,
            timezone=timezone,
            label=f"chat:{chat_id}:q{question.id}",
            prompt=text_prompt,
            history=history,
            prefix_chars=len(messages.mention(asker)) + 2,
            detailed=agent.wants_detail(question_text),
            admin=self.admin_commands if admin else None,
            owners=owners,
        )

    async def _question_text(self, chat_id: int, question_id: int) -> str:
        async with scoped(self.runtime.sessions, chat_id) as session:
            text_row = await session.scalar(
                select(ChatMessage.text).where(
                    ChatMessage.chat_id == chat_id,
                    ChatMessage.question_id == question_id,
                    ChatMessage.role == "user",
                )
            )
        return text_row or ""

    def _admin_scope(self, chat_id: int) -> AdminCommands | None:
        """The admin group's commands when ``chat_id`` is the admin group."""
        if chat_id == self.runtime.settings.telegram_admin_chat_id:
            return self.admin_commands
        return None

    async def _scope_for(self, chat_id: int) -> ChatScope:
        """What a question may touch: the group's subscriptions; in the admin group every
        group's (ADR 0020)."""
        admin = self._admin_scope(chat_id)
        if admin is not None:
            return await admin.everything(chat_id)
        async with scoped(self.runtime.sessions, chat_id) as session:
            return await build_scope(session, chat_id)

    async def _overview(self, chat_id: int, repo: RepoScope) -> str:
        """The first paragraph of the guide's overview (cached per guide version)."""
        if repo.guide_version_id is None:
            return ""
        key = (repo.subscription_id, repo.guide_version_id)
        if key not in self._about:
            async with scoped(self.runtime.sessions, chat_id) as session:
                version = await session.get(GuideVersion, repo.guide_version_id)
            about = ""
            if version is not None:
                try:
                    guide = await asyncio.to_thread(
                        read_version, self.runtime.subscription_dir(repo.subscription_id),
                        version.path,
                    )  # fmt: skip
                except OSError:
                    guide = ""
                overview = parse_guide(guide).get("overview", "")
                paragraphs = [p for p in re.split(r"\n\s*\n", overview) if not p.startswith("#")]
                about = " ".join((paragraphs[0] if paragraphs else "").split())
            self._about[key] = about
        return self._about[key]

    async def _replied(self, question: ChatQuestion, scope: ChatScope) -> str | None:
        """What the question replies to: a digest, an earlier answer, another message."""
        target = question.reply_to_message_id
        if target is None:
            return None
        chat_id = question.chat_id
        async with scoped(self.runtime.sessions, chat_id) as session:
            found = (
                await session.execute(
                    select(Digest)
                    .join(Delivery, Delivery.digest_id == Digest.id)
                    .where(Delivery.message_id == target)
                    .limit(1)
                )
            ).scalar()
            texts = (
                list(
                    await session.scalars(
                        select(Delivery.text)
                        .where(Delivery.digest_id == found.id)
                        .order_by(Delivery.seq)
                    )
                )
                if found
                else []
            )
            earlier = await session.scalar(
                select(ChatMessage.text).where(
                    ChatMessage.chat_id == chat_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.message_id == target,
                )
            )
        if found is not None:
            repo = next(
                (r for r in scope.repos if r.subscription_id == found.subscription_id), None
            )
            if repo is not None:
                groups = await scoped_groups(
                    self.runtime, chat_id, repo.subscription_id, found.report
                )
                return "Your digest:\n" + describe_digest(repo, found, groups, texts)
        if earlier is not None:
            return f"Your earlier answer:\n{earlier[:3000]}"
        if question.reply_to_text:
            return question.reply_to_text[:3000]
        return None

    async def _deliver(
        self, question: ChatQuestion, asker: Sender, result: agent.Answer, started: datetime
    ) -> None:
        chat_id = question.chat_id
        scope = await self._scope_for(chat_id)
        parts = render_answer(
            result.text,
            prefix=messages.mention(asker) + ",",
            policy=LinkPolicy(
                scope.names, result.focus, bare_refs=not isinstance(scope, AdminScope)
            ),
        )
        ids: list[int] = []
        for index, part in enumerate(parts):
            placeholder = question.placeholder_message_id
            if index == 0 and placeholder and await self._edit(chat_id, placeholder, part):
                ids.append(placeholder)
                await self._record_ids(chat_id, question.id, ids)
                continue
            ids.append(
                await self._send(
                    chat_id, part, thread_id=question.thread_id, reply_to=question.message_id
                )
            )
            await self._record_ids(chat_id, question.id, ids)
        finished = self.runtime.clock()
        stats = result.stats | {
            "seconds": round((finished - started).total_seconds(), 1),
            "wait_seconds": round((started - question.received_at).total_seconds(), 1),
            "answer_chars": len(result.text),
            "messages": len(ids),
        }
        async with scoped(self.runtime.sessions, chat_id) as session:
            row = await session.get(ChatQuestion, question.id)
            if row is not None:
                row.state, row.finished_at, row.stats = QuestionState.ANSWERED, finished, stats
            session.add(
                ChatMessage(
                    chat_id=chat_id,
                    thread_id=question.thread_id,
                    message_id=ids[0],
                    reply_to_message_id=question.message_id,
                    role="assistant",
                    text=result.text,
                    for_user_id=asker.id,
                    question_id=question.id,
                    created_at=finished,
                )
            )
        log.info(
            "chat.answered",
            chat_id=chat_id,
            question_id=question.id,
            seconds=stats["seconds"],
            requests=stats.get("requests"),
            input_tokens=stats.get("input_tokens"),
            cached_tokens=stats.get("cached_tokens"),
            tools=stats.get("tools_used"),
            github_requests=stats.get("github_requests"),
        )

    async def _timed_out(self, question: ChatQuestion, asker: Sender) -> None:
        minutes = max(1, round(self.runtime.settings.chat_answer_timeout_seconds / 60))
        await self._finish(
            question.chat_id, question.id, QuestionState.TIMED_OUT,
            messages.timed_out(asker, minutes), placeholder=question.placeholder_message_id,
            thread_id=question.thread_id, reply_to=question.message_id,
            error=f"no answer within {minutes} min",
        )  # fmt: skip
        await self.runtime.notes.note(
            "timeout",
            messages.admin_chat_failure("timeout", question.chat_id, f"câu hỏi #{question.id}"),
        )

    async def _failed(
        self, question: ChatQuestion, asker: Sender, kind: str, exc: Exception
    ) -> None:
        error = f"{type(exc).__name__}: {str(exc)[:500]}"
        text_ = messages.model_down(asker) if kind == "model_down" else messages.failure(asker)
        await self._finish(
            question.chat_id, question.id, QuestionState.FAILED, text_,
            placeholder=question.placeholder_message_id, thread_id=question.thread_id,
            reply_to=question.message_id, error=error,
        )  # fmt: skip
        await self.runtime.notes.note(
            kind, messages.admin_chat_failure(kind, question.chat_id, error)
        )

    async def _finish(
        self,
        chat_id: int,
        question_id: int,
        state: QuestionState,
        html: str,
        *,
        placeholder: int | None,
        thread_id: int | None = None,
        reply_to: int | None = None,
        error: str | None = None,
    ) -> None:
        """End a question without an answer: the text replaces the placeholder if any."""
        if reply_to is None or thread_id is None:
            async with scoped(self.runtime.sessions, chat_id) as session:
                row = await session.get(ChatQuestion, question_id)
                if row is not None:
                    reply_to = reply_to or row.message_id
                    thread_id = thread_id if thread_id is not None else row.thread_id
        sent = None
        try:
            if placeholder and await self._edit(chat_id, placeholder, html):
                sent = placeholder
            else:
                sent = await self._send(chat_id, html, thread_id=thread_id, reply_to=reply_to)
        except TelegramError as exc:
            log.warning("chat.notice_failed", chat_id=chat_id, error=exc.description)
        async with scoped(self.runtime.sessions, chat_id) as session:
            row = await session.get(ChatQuestion, question_id)
            if row is not None:
                row.state, row.finished_at, row.error = state, self.runtime.clock(), error
                if sent and state != QuestionState.REFUSED:
                    row.stats = {**(row.stats or {}), "notice_message_id": sent}
        log.info("chat.question_ended", chat_id=chat_id, question_id=question_id, state=state)

    async def _set_state(self, chat_id: int, question_id: int, state: QuestionState) -> None:
        async with scoped(self.runtime.sessions, chat_id) as session:
            row = await session.get(ChatQuestion, question_id)
            if row is not None:
                row.state, row.finished_at = state, self.runtime.clock()

    async def _record_ids(self, chat_id: int, question_id: int, ids: list[int]) -> None:
        async with scoped(self.runtime.sessions, chat_id) as session:
            row = await session.get(ChatQuestion, question_id)
            if row is not None:
                row.answer_message_ids = list(ids)

    # Telegram

    async def _reply(self, message: Addressed, reply: str | Reply) -> None:
        """A command's reply; a long one (the admin group's lists) in several messages,
        the buttons under the last."""
        html, buttons = (reply.text, reply.buttons) if isinstance(reply, Reply) else (reply, None)
        try:
            parts = split_lines(html)
            for index, part in enumerate(parts):
                await self._send(
                    message.chat_id, part, thread_id=message.thread_id,
                    reply_to=message.message_id,
                    buttons=buttons if index == len(parts) - 1 else None,
                )  # fmt: skip
        except TelegramError as exc:
            log.warning("chat.reply_failed", chat_id=message.chat_id, error=exc.description)

    def _activity(self) -> dict[str, int]:
        return {"questions": self.slots.busy, "compactions": len(self.compactions)}

    async def _send(
        self,
        chat_id: int,
        html: str,
        *,
        thread_id: int | None = None,
        reply_to: int | None = None,
        buttons: Buttons | None = None,
    ) -> int:
        """Send HTML, once more as plain text if Telegram refuses the markup."""
        telegram = self.runtime.telegram
        try:
            return await telegram.send_message(
                chat_id, html, thread_id=thread_id, reply_to=reply_to, buttons=buttons
            )
        except TelegramError as exc:
            if "parse" not in exc.description.lower():
                raise
            log.warning("chat.html_refused", chat_id=chat_id, error=exc.description)
            return await telegram.send_message(
                chat_id, to_plain(html), thread_id=thread_id, reply_to=reply_to, html=False,
                buttons=buttons,
            )  # fmt: skip

    async def _edit(self, chat_id: int, message_id: int, html: str) -> bool:
        """Replace a message's text; False if it cannot be edited (deleted, too old)."""
        telegram = self.runtime.telegram
        try:
            await telegram.edit_message_text(chat_id, message_id, html)
        except TelegramError as exc:
            if "parse" not in exc.description.lower():
                log.info("chat.edit_failed", chat_id=chat_id, error=exc.description)
                return False
            try:
                await telegram.edit_message_text(chat_id, message_id, to_plain(html), html=False)
            except TelegramError:
                return False
        return True

    # Time

    def _stale(self, sent: datetime) -> bool:
        limit = timedelta(minutes=self.runtime.settings.chat_stale_question_minutes)
        return self.runtime.clock() - sent > limit

    def _late(self, sent: datetime) -> bool:
        return self._remaining(sent) <= 0

    def _remaining(self, sent: datetime) -> float:
        timeout = self.runtime.settings.chat_answer_timeout_seconds
        return timeout - (self.runtime.clock() - sent).total_seconds()

    async def _reload(self) -> None:
        await self.runtime.config.reload(self.runtime.sessions)

    @staticmethod
    async def _every(stop: asyncio.Event, seconds: float, action: Any) -> None:
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), seconds)
            if stop.is_set():
                return
            try:
                await action()
            except Exception:
                log.exception("chat.periodic_failed", action=getattr(action, "__name__", "?"))


def _chat_of(event: object) -> int | None:
    if isinstance(event, Migration):
        return event.old_chat_id
    return getattr(event, "chat_id", None)


class _Progress:
    """The placeholder shows the current activity; a "typing" action keeps going.

    It is stopped between two Telegram calls, never during one: an edit cut off after
    it was sent could reach Telegram after the answer and replace it.
    """

    def __init__(self, service: ChatService, question: ChatQuestion, asker: Sender) -> None:
        self.service = service
        self.question = question
        self.asker = asker
        self.current: str | None = None
        self.shown: str | None = None
        self.done = asyncio.Event()

    def update(self, activity: str) -> None:
        self.current = activity

    async def stop(self, task: asyncio.Task[None]) -> None:
        self.done.set()
        await asyncio.wait({task}, timeout=PROGRESS_STOP_SECONDS)
        task.cancel()  # a call that hangs past the limit

    async def run(self) -> None:
        telegram = self.service.runtime.telegram
        question = self.question
        loop = asyncio.get_running_loop()
        last_edit = loop.time()
        while not self.done.is_set():
            with contextlib.suppress(TelegramError):
                await telegram.send_chat_action(question.chat_id, thread_id=question.thread_id)
            now = loop.time()
            placeholder = question.placeholder_message_id
            if (
                placeholder
                and self.current
                and self.current != self.shown
                and now - last_edit >= PROGRESS_EDIT_SECONDS
            ):
                self.shown, last_edit = self.current, now
                with contextlib.suppress(TelegramError):
                    await telegram.edit_message_text(
                        question.chat_id,
                        placeholder,
                        messages.placeholder(self.asker, self.current),
                    )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.done.wait(), TYPING_SECONDS)
