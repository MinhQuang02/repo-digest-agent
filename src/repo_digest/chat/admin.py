"""Commands of the admin group (ADR 0020, architecture §13.8).

The admin group is the chat of ``TELEGRAM_ADMIN_CHAT_ID``, where the worker and the
chat service already report problems. There, commands reach every group:

- Reads, for every member of the admin group: /groups, /subs, /sub, /digests, /jobs,
  /chatstats, /health, /config, /memory.
- Writes, for its Telegram admins: /set and /unset (configuration), and the group
  commands on any subscription (/subscribe <chat id> …, /unsubscribe, /schedule, /run,
  /rebaseline, /retry), /forget <chat id> and /announce (a message to groups: shown as a
  draft first, sent on ``/announce confirm`` by the same admin within 15 minutes, to
  known groups only).

Authorization comes from the update: only a command sent in that chat gets here, and
no text can name another admin chat. Other chats' rows are read one chat per
transaction under row-level security (``chat.db.scoped``). The list of chats and the
configuration go through database functions that never return nor write credentials,
the endpoints they are sent to, or who the operators are (``config.PROTECTED_KEY``).
Subscription writes go through the HTTP API, as in the groups. Questions (@mention)
there are answered by the agent with the same reports as tools (``chat.tools.admin``).
"""

import asyncio
import math
import re
import shutil
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import func, select, text

from repo_digest import __version__
from repo_digest.agent.models import ModelDownError, probe_model
from repo_digest.chat import memory, messages
from repo_digest.chat.agent import with_thinking
from repo_digest.chat.commands import Commands, Reply
from repo_digest.chat.db import scoped, unscoped
from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.scope import ChatScope, OutOfScopeError, RepoScope, build_scope
from repo_digest.chat.updates import Addressed, Press
from repo_digest.config import (
    KNOWN_KEYS,
    WORKER_STARTUP_KEYS,
    ConfigError,
    check_value,
    default_of,
    is_protected,
    readers,
)
from repo_digest.gitmirror.mirror import GitError
from repo_digest.storage.models import (
    ChatMember,
    ChatMemory,
    ChatMessage,
    ChatQuestion,
    Checkpoint,
    Delivery,
    Digest,
    Job,
    JobKind,
    JobState,
    QuestionState,
    Run,
)
from repo_digest.telegram.client import TelegramError, escape_html

log = structlog.get_logger(__name__)

ADMIN_WRITES = frozenset(
    {"set", "unset", "subscribe", "unsubscribe", "schedule", "run", "rebaseline", "retry",
     "forget", "announce"}
)  # fmt: skip
CONFIRM = ("confirm", "xacnhan", "xác_nhận")
PROBE_SECONDS = 20.0  # a command is answered inline: the probe must not hold the intake
MAX_VALUE_SHOWN = 150
DRAFT_MINUTES = 15
MAX_ANNOUNCEMENT = 3500  # characters, so the message stays one Telegram message
GONE = ("left", "kicked", "migrated")  # chats the bot can no longer post to
BOT_STATUS = {
    "member": "thành viên",
    "administrator": "admin",
    "creator": "chủ nhóm",
    "left": "đã rời nhóm",
    "kicked": "bị xóa khỏi nhóm",
    "migrated": "nhóm đã nâng cấp (chat id mới)",
}
DIGEST_STATUS = {
    "collecting": "đang phân tích",
    "rendered": "đang gửi",
    "acked": "đã gửi",
    "abandoned": "bị thay thế",
}
QUESTION_PROBLEMS = {
    QuestionState.TIMED_OUT: "quá giờ",
    QuestionState.FAILED: "lỗi",
    QuestionState.REFUSED: "bận",
    QuestionState.STALE: "bỏ lỡ",
}


@dataclass(frozen=True)
class KnownChat:
    chat_id: int
    title: str | None
    type: str | None
    bot_status: str | None

    @property
    def label(self) -> str:
        return f"<b>{escape_html(self.title or '(chưa rõ tên)')}</b> <code>{self.chat_id}</code>"


@dataclass(frozen=True)
class Draft:
    """An announcement waiting for its author's ``/announce confirm``."""

    targets: tuple[KnownChat, ...]
    text: str
    at: datetime


@dataclass(frozen=True, eq=False)
class AdminScope(ChatScope):
    """Every subscription of every group. Names repeat across groups, so an id comes
    first and a name must be unique."""

    chats: tuple[KnownChat, ...] = ()
    owners: dict[int, int] = field(default_factory=dict)  # subscription id -> chat id

    def resolve(self, ref: str | None) -> RepoScope:
        if not self.repos:
            raise OutOfScopeError("chưa có subscription nào")
        text_ = (ref or "").strip().strip("`'\"").rstrip("/")
        if not text_:
            raise OutOfScopeError("cần số id của subscription (xem /subs)")
        if text_.lstrip("#").isdigit():
            wanted = int(text_.lstrip("#"))
            found = [r for r in self.repos if r.subscription_id == wanted]
        else:
            found = self.matching(text_)
        if len(found) == 1:
            return found[0]
        if found:
            ids = ", ".join(
                f"#{r.subscription_id} ({self.chat(r).title or self.owners[r.subscription_id]})"
                for r in found
            )
            raise OutOfScopeError(f"nhiều nhóm theo dõi {text_}: {ids}; dùng số id")
        raise OutOfScopeError(f"không có subscription {text_} (xem /subs)")

    def chat(self, repo: RepoScope) -> KnownChat:
        chat_id = self.owners[repo.subscription_id]
        return next(c for c in self.chats if c.chat_id == chat_id)

    def of(self, chat_id: int) -> list[RepoScope]:
        return [r for r in self.repos if self.owners[r.subscription_id] == chat_id]


class AdminCommands(Commands):
    """The admin group's commands; the group commands it inherits act on every group."""

    writes = ADMIN_WRITES

    def __init__(
        self,
        runtime: ChatRuntime,
        bot_username: str,
        *,
        activity: Callable[[], dict[str, int]] = lambda: {},
    ) -> None:
        super().__init__(runtime, bot_username)
        self.activity = activity  # the chat service's running questions and compactions
        self.started = time.monotonic()
        self.drafts: dict[int, Draft] = {}  # by author: one announcement each

    async def handle(self, message: Addressed) -> str | Reply:
        try:
            return await super().handle(message)
        except Exception as exc:  # the operator gets an answer, the log the details
            log.exception("chat.admin_command_failed", command=message.command)
            return (
                f"⚠️ Lệnh /{escape_html(message.command or 'help')} gặp lỗi "
                f"({escape_html(type(exc).__name__)}); chi tiết trong log của chat."
            )

    async def _scope(self, message: Addressed | Press) -> ChatScope:
        return await self.everything(message.chat_id)

    async def everything(self, admin_chat: int) -> AdminScope:
        """Every subscription of every group, each read under its own group's scope."""
        async with unscoped(self.runtime.sessions) as session:
            rows = (await session.execute(text("SELECT * FROM chat_admin_chats()"))).all()
        chats = tuple(KnownChat(int(r.chat_id), r.title, r.type, r.bot_status) for r in rows)
        repos: list[RepoScope] = []
        owners: dict[int, int] = {}
        for chat in chats:
            async with scoped(self.runtime.sessions, chat.chat_id) as session:
                own = await build_scope(session, chat.chat_id)
            repos += own.repos
            owners |= {repo.subscription_id: chat.chat_id for repo in own.repos}
        ordered = tuple(sorted(repos, key=lambda r: r.subscription_id))
        return AdminScope(admin_chat, ordered, chats=chats, owners=owners)

    def _out_of_scope(self, scope: ChatScope, exc: OutOfScopeError) -> str:
        return f"⚠️ {escape_html(str(exc))}."

    def _help(self) -> str:
        return messages.ADMIN_HELP.format(bot=escape_html(self.bot))

    def _not_admin(self) -> str:
        return messages.not_group_admin()

    # Reads

    async def _cmd_groups(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self.groups(_admin(scope))

    async def groups(self, every: AdminScope) -> str:
        since = self.runtime.clock() - timedelta(hours=24)
        lines = [f"👥 <b>{len(every.chats)} nhóm</b> bot biết:"]
        for chat in every.chats:
            async with scoped(self.runtime.sessions, chat.chat_id) as session:
                states = dict(
                    (
                        await session.execute(
                            select(ChatQuestion.state, func.count())
                            .where(ChatQuestion.chat_id == chat.chat_id)
                            .where(ChatQuestion.received_at >= since)
                            .group_by(ChatQuestion.state)
                        )
                    ).all()
                )
                last = await session.scalar(
                    select(func.max(ChatQuestion.received_at)).where(
                        ChatQuestion.chat_id == chat.chat_id
                    )
                )
            total = sum(states.values())
            problems = total - states.get(QuestionState.ANSWERED, 0)
            line = (
                f"• {chat.label}{' 🛡 nhóm admin' if chat.chat_id == every.chat_id else ''}: "
                f"{len(every.of(chat.chat_id))} repo; bot "
                f"{BOT_STATUS.get(chat.bot_status or '', chat.bot_status or 'chưa ghi nhận')}; "
                f"24 giờ: {total} câu hỏi"
            )
            if problems:
                line += f" ({problems} không trả lời được)"
            if last is not None:
                line += f"; hỏi gần nhất {self._time(last)}"
            lines.append(line)
        return "\n".join(lines)

    async def _cmd_subs(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if args and not _is_int(args[0]):
            return "Cú pháp: <code>/subs [chat id]</code>"
        return await self.subs(_admin(scope), int(args[0]) if args else None)

    async def subs(self, every: AdminScope, chat_id: int | None = None) -> str:
        chats = every.chats
        if chat_id is not None:
            chats = tuple(c for c in chats if c.chat_id == chat_id)
        chats = tuple(c for c in chats if every.of(c.chat_id))
        if not chats:
            return "Chưa có subscription nào" + (" ở nhóm này." if chat_id is not None else ".")
        count = sum(len(every.of(c.chat_id)) for c in chats)
        lines = [f"📚 <b>{count} subscription</b> ở {len(chats)} nhóm:"]
        for chat in chats:
            lines.append(chat.label)
            for repo in every.of(chat.chat_id):
                tz = repo.timezone
                lines.append(
                    f"• #{repo.subscription_id} <b>{escape_html(repo.full_name)}</b>: "
                    f"{escape_html(_status(repo))}; <code>{escape_html(repo.cron)}</code> "
                    f"({escape_html(tz)}); kế tiếp {messages.local_time(repo.next_run_at, tz)}; "
                    f"chạy gần nhất {messages.local_time(repo.last_digest_at, tz)}"
                )
        return "\n".join(lines)

    async def _cmd_repos(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self._cmd_subs(message, scope, args)

    async def _cmd_sub(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self.sub(_admin(scope), args[0] if args else None)

    async def sub(self, every: AdminScope, ref: str | None) -> str:
        repo = every.resolve(ref)
        chat = every.chat(repo)
        async with scoped(self.runtime.sessions, chat.chat_id) as session:
            digests = list(
                await session.scalars(
                    select(Digest)
                    .where(Digest.subscription_id == repo.subscription_id)
                    .order_by(Digest.id.desc())
                    .limit(3)
                )
            )
            sent = dict(
                (
                    await session.execute(
                        select(Delivery.digest_id, func.count())
                        .where(Delivery.digest_id.in_([d.id for d in digests]))
                        .where(Delivery.message_id.is_not(None))
                        .group_by(Delivery.digest_id)
                    )
                ).all()
            )
            jobs = list(
                await session.scalars(
                    select(Job)
                    .where(Job.subscription_id == repo.subscription_id)
                    .order_by(Job.id.desc())
                    .limit(5)
                )
            )
            checkpoint = await session.scalar(
                select(Checkpoint)
                .where(Checkpoint.subscription_id == repo.subscription_id)
                .order_by(Checkpoint.seq.desc())
                .limit(1)
            )
        tz = repo.timezone
        lines = [
            f"📊 #{repo.subscription_id} <b>{escape_html(repo.full_name)}</b> · {chat.label}",
            f"Trạng thái: {escape_html(_status(repo))}",
            f"Lịch <code>{escape_html(repo.cron)}</code> ({escape_html(tz)}); kế tiếp "
            f"{messages.local_time(repo.next_run_at, tz)}; chạy gần nhất "
            f"{messages.local_time(repo.last_digest_at, tz)}",
        ]
        sync = f"Đồng bộ gần nhất {messages.local_time(repo.last_sync_at, tz)}"
        if repo.head_sha:
            sync += f", HEAD <code>{repo.head_sha[:7]}</code>"
            pending = await self._pending(repo, checkpoint)
            if pending is not None:
                sync += f"; chờ báo cáo {pending} commit"
        lines.append(sync)
        snapshot = (repo.live_snapshot or {}).get("sha")
        lines.append(
            f"Guide ở commit <code>{(repo.guide_sha or '-')[:7]}</code>; snapshot code "
            f"<code>{str(snapshot or '-')[:7]}</code>"
        )
        if digests:
            lines.append("<b>Bản tin gần đây</b>")
            for digest in digests:
                state = DIGEST_STATUS.get(digest.status, digest.status)
                line = f"• {messages.local_time(digest.created_at, tz)}: {state}"
                if digest.acked_at:
                    line += f" lúc {messages.local_time(digest.acked_at, tz)}"
                if sent.get(digest.id):
                    line += f" ({sent[digest.id]} tin)"
                if digest.kind and digest.kind != "notable":
                    line += f", {escape_html(digest.kind)}"
                lines.append(line)
        if jobs:
            lines.append("<b>Job gần đây</b>")
            lines += [self._job_line(job, None) for job in jobs]
        return "\n".join(lines)

    async def _cmd_status(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self._cmd_sub(message, scope, args)

    async def _cmd_jobs(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self.jobs(_admin(scope))

    async def jobs(self, every: AdminScope) -> str:
        since = self.runtime.clock() - timedelta(hours=24)
        found: list[Job] = []
        for chat in every.chats:
            if not every.of(chat.chat_id):
                continue
            async with scoped(self.runtime.sessions, chat.chat_id) as session:
                found += await session.scalars(
                    select(Job)
                    .where(
                        Job.state.in_((JobState.QUEUED, JobState.RUNNING))
                        | ((Job.state == JobState.FAILED) & (Job.finished_at >= since))
                    )
                    .order_by(Job.id.desc())
                    .limit(30)
                )
        if not found:
            return "✅ Không có job nào đang chạy, đang chờ hay lỗi trong 24 giờ qua."
        order = {JobState.RUNNING: 0, JobState.QUEUED: 1, JobState.FAILED: 2}
        found.sort(key=lambda j: (order.get(JobState(j.state), 3), -j.id))
        names = {r.subscription_id: r.full_name for r in every.repos}
        lines = ["⚙️ <b>Job</b> (đang chạy, đang chờ, lỗi 24 giờ qua):"]
        lines += [self._job_line(job, names.get(job.subscription_id)) for job in found[:40]]
        if len(found) > 40:
            lines.append(f"… và {len(found) - 40} job nữa.")
        return "\n".join(lines)

    async def _cmd_digests(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self.digests(_admin(scope))

    async def digests(self, every: AdminScope) -> str:
        now = self.runtime.clock()
        lines = ["📰 <b>Bản tin hôm nay</b> (theo múi giờ của từng subscription):"]
        for repo in every.repos:
            tz = ZoneInfo(repo.timezone)
            midnight = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
            chat_id = every.owners[repo.subscription_id]
            async with scoped(self.runtime.sessions, chat_id) as session:
                digest = await session.scalar(
                    select(Digest)
                    .where(Digest.subscription_id == repo.subscription_id)
                    .where(Digest.created_at >= midnight)
                    .order_by(Digest.id.desc())
                    .limit(1)
                )
                job = await session.scalar(
                    select(Job)
                    .where(Job.subscription_id == repo.subscription_id)
                    .where(Job.kind == JobKind.DIGEST)
                    .where(
                        (Job.scheduled_at >= midnight)
                        | Job.state.in_((JobState.QUEUED, JobState.RUNNING))
                    )
                    .order_by(Job.id.desc())
                    .limit(1)
                )
            state = self._digest_state(repo, digest, job, now)
            lines.append(f"• #{repo.subscription_id} <b>{escape_html(repo.full_name)}</b>: {state}")
        if len(lines) == 1:
            return "Chưa có subscription nào."
        return "\n".join(lines)

    async def _cmd_chatstats(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        hours = int(args[0]) if args and args[0].isdigit() else 24
        return await self.chatstats(_admin(scope), hours)

    async def chatstats(self, every: AdminScope, hours: int = 24) -> str:
        hours = hours if 0 < hours <= 720 else 24
        since = self.runtime.clock() - timedelta(hours=hours)
        lines: list[str] = []
        quiet = 0
        totals = {"questions": 0, "input": 0, "cached": 0}
        all_seconds: list[float] = []
        for chat in every.chats:
            async with scoped(self.runtime.sessions, chat.chat_id) as session:
                rows = list(
                    await session.scalars(
                        select(ChatQuestion)
                        .where(ChatQuestion.chat_id == chat.chat_id)
                        .where(ChatQuestion.received_at >= since)
                    )
                )
            if not rows:
                quiet += 1
                continue
            seconds = sorted(
                (q.finished_at - q.received_at).total_seconds()
                for q in rows
                if q.state == QuestionState.ANSWERED and q.finished_at
            )
            all_seconds += seconds
            states = {state: sum(1 for q in rows if q.state == state) for state in QuestionState}
            spent = {k: sum(int((q.stats or {}).get(f"{k}_tokens", 0)) for q in rows)
                     for k in ("input", "cached", "output")}  # fmt: skip
            totals["questions"] += len(rows)
            totals["input"] += spent["input"]
            totals["cached"] += spent["cached"]
            problems = ", ".join(
                f"{states[s]} {name}" for s, name in QUESTION_PROBLEMS.items() if states[s]
            )
            line = f"• {chat.label}: {len(rows)} câu, {states[QuestionState.ANSWERED]} trả lời"
            if problems:
                line += f" ({problems})"
            if seconds:
                line += f"; trung vị {_median(seconds)} s, p90 {_p90(seconds)} s"
            if spent["input"]:
                line += f"; cache {100 * spent['cached'] // spent['input']}%"
                line += f"; output {spent['output'] // len(rows)} token/câu"
            lines.append(line)
        head = f"💬 <b>Hỏi đáp {hours} giờ qua</b>: {totals['questions']} câu"
        if all_seconds:
            head += f"; trung vị {_median(all_seconds)} s, p90 {_p90(all_seconds)} s"
        if totals["input"]:
            head += f"; cache {100 * totals['cached'] // totals['input']}%"
        tail = [f"{quiet} nhóm không có câu hỏi."] if quiet else []
        return "\n".join([head, *lines, *tail])

    async def _cmd_health(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self.health(_admin(scope))

    async def health(self, every: AdminScope) -> str:
        runtime = self.runtime
        config = runtime.settings
        lines = ["🩺 <b>Sức khỏe hệ thống</b>"]
        model, settings, label = runtime.model_factory()("glm")
        settings = with_thinking(settings, config.chat_thinking_budget, config.glm_api_format)
        started = time.monotonic()
        try:
            await probe_model(model, settings, time_limit=PROBE_SECONDS, attempts=1)
        except ModelDownError as exc:
            lines.append(f"❌ GLM ({escape_html(label)}): {escape_html(str(exc)[:200])}")
        else:
            lines.append(
                f"✅ GLM ({escape_html(label)}) trả lời sau {time.monotonic() - started:.1f} s"
            )
        try:
            limits = (await runtime.github.get_json("/rate_limit"))["resources"]
        except Exception as exc:  # one failing check must not hide the others
            lines.append(f"❌ GitHub: {escape_html(type(exc).__name__)}")
        else:
            parts = []
            for resource in ("core", "graphql"):
                item = limits.get(resource) or {}
                reset = datetime.fromtimestamp(int(item.get("reset", 0)), UTC)
                parts.append(
                    f"{resource} còn {item.get('remaining')}/{item.get('limit')} "
                    f"(đặt lại {self._time(reset)})"
                )
            lines.append("✅ GitHub (token của chat): " + "; ".join(parts))
        try:
            usage = await asyncio.to_thread(shutil.disk_usage, runtime.data_dir)
        except OSError as exc:
            lines.append(f"❌ Ổ dữ liệu: {escape_html(type(exc).__name__)}")
        else:
            free = usage.free / usage.total
            lines.append(
                f"{'✅' if free > 0.1 else '⚠️'} Ổ dữ liệu: trống {usage.free / 2**30:.1f} GiB "
                f"({free:.0%})"
            )
        last_run: datetime | None = None
        running = 0
        for chat in every.chats:
            if not every.of(chat.chat_id):
                continue
            async with scoped(runtime.sessions, chat.chat_id) as session:
                latest = await session.scalar(select(func.max(Run.started_at)))
                running += (
                    await session.scalar(
                        select(func.count()).select_from(Job).where(Job.state == JobState.RUNNING)
                    )
                    or 0
                )
            if latest is not None and (last_run is None or latest > last_run):
                last_run = latest
        if last_run is None:
            lines.append("ℹ️ Worker: chưa có lần chạy nào")
        else:
            age = runtime.clock() - last_run
            mark = "✅" if age < timedelta(hours=2) else "⚠️"
            lines.append(
                f"{mark} Worker: job gần nhất bắt đầu {self._time(last_run)} "
                f"({int(age.total_seconds() // 60)} phút trước); {running} job đang chạy"
            )
        state = self.activity()
        uptime = int(time.monotonic() - self.started)
        lines.append(
            f"✅ Chat {__version__}: chạy {uptime // 3600} giờ {uptime % 3600 // 60} phút; "
            f"{state.get('questions', 0)} câu đang trả lời, {state.get('compactions', 0)} việc "
            f"nén trí nhớ; chat {'bật' if config.chat_enabled else 'TẮT (CHAT_ENABLED)'}"
        )
        rows = await self._config_rows()
        if rows:
            changed = max(updated for _, updated in rows.values())
            lines.append(f"ℹ️ Cấu hình: {len(rows)} khóa, đổi gần nhất {self._time(changed)}")
        return "\n".join(lines)

    async def _cmd_config(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self.config(args[0] if args else "")

    async def config(self, wanted: str = "") -> str:
        rows = await self._config_rows()
        wanted = wanted.strip().upper()
        if wanted:
            keys = sorted(k for k in KNOWN_KEYS | rows.keys() if wanted in k)
            if not keys:
                return f"Không có khóa nào chứa <code>{escape_html(wanted)}</code>."
            lines = [f"⚙️ <b>Cấu hình chứa {escape_html(wanted)}</b>:"]
        else:
            keys = sorted(rows)
            lines = [
                f"⚙️ <b>{len(keys)} khóa đã đặt</b> (các khóa khác dùng giá trị mặc định; "
                "<code>/config &lt;lọc&gt;</code> để xem, ví dụ <code>/config chat_</code>):"
            ]
        for key in keys:
            if is_protected(key):
                shown = "🔒 đã đặt" if key in rows else "🔒 chưa đặt"
            elif key in rows:
                shown = f"<code>{escape_html(_clip(rows[key][0] or ''))}</code>"
            elif key in KNOWN_KEYS:
                shown = f"<code>{escape_html(_clip(str(default_of(key))))}</code> (mặc định)"
            else:
                shown = "(không dùng)"
            used = ", ".join(readers(key)) or "không service nào đọc"
            lines.append(f"• <code>{escape_html(key)}</code> = {shown} [{used}]")
        return "\n".join(lines)

    async def _cmd_memory(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if not args or not _is_int(args[0]):
            return "Cú pháp: <code>/memory &lt;chat id&gt;</code> (xem /groups)"
        return await self.group_memory(_admin(scope), int(args[0]))

    async def group_memory(self, every: AdminScope, chat_id: int) -> str:
        chat = next((c for c in every.chats if c.chat_id == chat_id), None)
        if chat is None:
            return "Mình không biết nhóm này (xem /groups)."
        async with scoped(self.runtime.sessions, chat.chat_id) as session:
            row = await session.get(ChatMemory, chat.chat_id)
            stored = await session.scalar(
                select(func.count())
                .select_from(ChatMessage)
                .where(ChatMessage.chat_id == chat.chat_id)
            )
            profiles = await session.scalar(
                select(func.count())
                .select_from(ChatMember)
                .where(ChatMember.chat_id == chat.chat_id, ChatMember.profile != "")
            )
        summary = row.summary if row and row.summary else "(chưa có tóm tắt)"
        return (
            f"🧠 Trí nhớ của {chat.label}: {stored or 0} tin nhắn đã lưu, hồ sơ "
            f"{profiles or 0} thành viên.\n<b>Tóm tắt</b>:\n{escape_html(summary[:2500])}"
        )

    # Writes

    async def _cmd_set(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        parts = message.args.strip().split(None, 1)
        if len(parts) < 2:
            return "Cú pháp: <code>/set &lt;KEY&gt; &lt;giá trị&gt;</code> (xem /config)"
        key, value = parts[0].upper(), parts[1].strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1].strip()  # quoted like the arguments of /schedule
        refused = _refused(key)
        if refused:
            return refused
        try:
            check_value(key, value)
        except ConfigError as exc:
            return f"⚠️ {escape_html(str(exc))}"
        async with unscoped(self.runtime.sessions) as session:
            await session.execute(
                text("SELECT chat_admin_set_config(:key, :value)"), {"key": key, "value": value}
            )
        await self.runtime.config.reload(self.runtime.sessions)
        log.info("chat.admin_config_set", key=key, by=message.sender.id)
        return (
            f"✅ Đã đặt <code>{escape_html(key)}</code> = <code>{escape_html(_clip(value))}</code>."
            f"\n{_applies(key)}"
        )

    async def _cmd_unset(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if len(args) != 1:
            return "Cú pháp: <code>/unset &lt;KEY&gt;</code>"
        key = args[0].upper()
        refused = _refused(key)
        if refused:
            return refused
        async with unscoped(self.runtime.sessions) as session:
            removed = await session.scalar(
                text("SELECT chat_admin_unset_config(:key)"), {"key": key}
            )
        await self.runtime.config.reload(self.runtime.sessions)
        log.info("chat.admin_config_unset", key=key, by=message.sender.id, removed=removed)
        default = escape_html(_clip(str(default_of(key))))
        if not removed:
            return f"ℹ️ <code>{escape_html(key)}</code> chưa đặt; đang dùng mặc định {default}."
        return (
            f"✅ Đã xóa <code>{escape_html(key)}</code>: dùng mặc định <code>{default}</code>.\n"
            f"{_applies(key)}"
        )

    async def _cmd_subscribe(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if len(args) < 2 or not _is_int(args[0]):
            return (
                "Cú pháp: <code>/subscribe &lt;chat id&gt; &lt;link repo&gt; [cron] "
                "[múi giờ]</code> (chat id xem ở /groups)"
            )
        return await self._subscribe(int(args[0]), None, args[1:])

    async def _cmd_unsubscribe(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        repo = scope.resolve(args[0] if args else None)
        if not args[1:] or args[1].lower() not in CONFIRM:
            return (
                f"⚠️ Ngừng theo dõi #{repo.subscription_id} <b>{escape_html(repo.full_name)}</b> "
                f"của {_admin(scope).chat(repo).label} sẽ xóa lịch sử bản tin của nó và không "
                f"hoàn tác được. Gõ <code>/unsubscribe {repo.subscription_id} confirm</code> "
                "để xác nhận."
            )
        confirmed = [str(repo.subscription_id), "confirm"]
        return await super()._cmd_unsubscribe(message, scope, confirmed)

    async def _cmd_forget(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        every = _admin(scope)
        if not args or not _is_int(args[0]):
            return "Cú pháp: <code>/forget &lt;chat id&gt; confirm</code> (xem /groups)"
        chat = next((c for c in every.chats if c.chat_id == int(args[0])), None)
        if chat is None:
            return "Mình không biết nhóm này (xem /groups)."
        if not args[1:] or args[1].lower() not in CONFIRM:
            return (
                f"⚠️ Xóa toàn bộ trí nhớ của {chat.label} (tin nhắn đã lưu, tóm tắt, hồ sơ "
                f"thành viên)? Gõ <code>/forget {chat.chat_id} confirm</code> để xác nhận."
            )
        await memory.forget_group(self.runtime, chat.chat_id)
        log.info("chat.admin_forget", chat_id=chat.chat_id, by=message.sender.id)
        return f"🧹 Đã xóa trí nhớ của {chat.label}."

    async def _cmd_announce(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        every = _admin(scope)
        found = re.match(r"(\S+)\s*(.*)", message.raw_args, re.DOTALL)
        word, text_ = (found.group(1), found.group(2).strip()) if found else ("", "")
        if word.lower() == "confirm":
            return await self._announce(message, every)
        if word.lower() == "cancel":
            dropped = self.drafts.pop(message.sender.id, None)
            return "🗑 Đã hủy bản nháp thông báo." if dropped else "Không có bản nháp nào."
        if not word or not text_:
            return (
                "Cú pháp: <code>/announce &lt;all|chat id,…&gt; &lt;nội dung&gt;</code> (nội dung "
                "có thể nhiều dòng; xem chat id ở /groups)"
            )
        targets = self._targets(every, word)
        if isinstance(targets, str):
            return targets
        if len(text_) > MAX_ANNOUNCEMENT:
            return f"⚠️ Nội dung dài {len(text_)} ký tự, tối đa {MAX_ANNOUNCEMENT}."
        self.drafts[message.sender.id] = Draft(targets, text_, self.runtime.clock())
        names = ", ".join(chat.label for chat in targets)
        return (
            f"📝 <b>Bản nháp</b> gửi tới {len(targets)} nhóm: {names}\n\n"
            f"{messages.announcement(text_)}\n\n"
            f"Gõ <code>/announce confirm</code> trong {DRAFT_MINUTES} phút để gửi, "
            "<code>/announce cancel</code> để hủy."
        )

    async def _announce(self, message: Addressed, every: AdminScope) -> str:
        draft = self.drafts.pop(message.sender.id, None)
        if draft is None:
            return "Không có bản nháp nào của bạn: gõ <code>/announce &lt;all|chat id&gt; …</code>."
        if self.runtime.clock() - draft.at > timedelta(minutes=DRAFT_MINUTES):
            return f"⌛ Bản nháp đã quá {DRAFT_MINUTES} phút; gõ lại lệnh để tạo bản mới."
        html = messages.announcement(draft.text)
        failed: list[str] = []
        for chat in draft.targets:
            # Forum groups get it in the topic their digests go to.
            topic = next((r.thread_id for r in every.of(chat.chat_id) if r.thread_id), None)
            try:
                await self.runtime.telegram.send_message(chat.chat_id, html, thread_id=topic)
            except TelegramError as exc:
                failed.append(f"{chat.label} ({escape_html(exc.description[:120])})")
        sent = len(draft.targets) - len(failed)
        log.info("chat.announcement_sent", sent=sent, failed=len(failed), by=message.sender.id)
        if not failed:
            return f"📢 Đã gửi thông báo tới {sent}/{len(draft.targets)} nhóm."
        return f"⚠️ Đã gửi tới {sent}/{len(draft.targets)} nhóm; không gửi được: " + "; ".join(
            failed
        )

    def _targets(self, every: AdminScope, word: str) -> tuple[KnownChat, ...] | str:
        """The groups ``word`` names: ``all`` (every group the bot is in, not the admin
        group), or chat ids separated by commas, among the known groups only."""
        if word.lower() == "all":
            chosen = tuple(
                c for c in every.chats
                if c.chat_id != every.chat_id and (c.bot_status or "") not in GONE
            )  # fmt: skip
            return chosen or "Chưa có nhóm nào để gửi."
        known = {c.chat_id: c for c in every.chats}
        picked: list[KnownChat] = []
        for part in word.split(","):
            if not _is_int(part) or int(part) not in known:
                return f"⚠️ Mình không biết nhóm <code>{escape_html(part)}</code> (xem /groups)."
            if int(part) == every.chat_id:
                return "⚠️ Không gửi thông báo vào chính nhóm admin."
            if known[int(part)] not in picked:
                picked.append(known[int(part)])
        return tuple(picked)

    # Helpers

    async def _config_rows(self) -> dict[str, tuple[str | None, datetime]]:
        async with unscoped(self.runtime.sessions) as session:
            rows = (await session.execute(text("SELECT * FROM chat_admin_config()"))).all()
        return {str(r.key): (r.value, r.updated_at) for r in rows}

    async def _pending(self, repo: RepoScope, checkpoint: Checkpoint | None) -> int | None:
        """Commits between the last acknowledged checkpoint and the synced HEAD."""
        if checkpoint is None or repo.head_sha is None:
            return None
        try:
            return await self.runtime.mirror(repo.subscription_id).count(
                repo.head_sha, checkpoint.sha
            )
        except (GitError, OSError):
            return None

    def _digest_state(
        self, repo: RepoScope, digest: Digest | None, job: Job | None, now: datetime
    ) -> str:
        tz = repo.timezone
        if digest is not None and digest.status == "acked":
            kind = " (không có gì mới)" if digest.kind in ("quiet", "empty") else ""
            return f"✅ đã gửi lúc {messages.local_time(digest.acked_at, tz)}{kind}"
        if job is not None and job.state == JobState.RUNNING:
            return f"⏳ đang chạy, lần {job.attempt}/{job.max_attempts}"
        if job is not None and job.state == JobState.QUEUED and job.last_error:
            return (
                f"🔁 chờ thử lại lúc {messages.local_time(job.scheduled_at, tz)} (lần "
                f"{job.attempt}/{job.max_attempts}): {escape_html(_clip(job.last_error))}"
            )
        if job is not None and job.state == JobState.QUEUED:
            return f"🕗 đã xếp lịch {messages.local_time(job.scheduled_at, tz)}"
        if job is not None and job.state == JobState.FAILED:
            return f"❌ lỗi sau {job.attempt} lần: {escape_html(_clip(job.last_error or ''))}"
        if repo.status != "active":
            return f"— {escape_html(_status(repo))}"
        today = now.astimezone(ZoneInfo(tz)).date()
        if repo.next_run_at and repo.next_run_at.astimezone(ZoneInfo(tz)).date() == today:
            return f"🕗 chưa tới giờ ({messages.local_time(repo.next_run_at, tz)})"
        return "— chưa có bản tin hôm nay"

    def _job_line(self, job: Job, name: str | None) -> str:
        tz = self.runtime.settings.chat_default_timezone
        where = f" {escape_html(name)}" if name else ""
        line = (
            f"• #{job.id} {escape_html(job.kind)} sub #{job.subscription_id}{where}: "
            f"{escape_html(job.state)}, lần {job.attempt}/{job.max_attempts}"
        )
        if job.state == JobState.RUNNING and job.started_at:
            line += f", từ {messages.local_time(job.started_at, tz)}"
        elif job.state == JobState.QUEUED:
            line += f", lúc {messages.local_time(job.scheduled_at, tz)}"
        elif job.finished_at:
            line += f", {messages.local_time(job.finished_at, tz)}"
        if job.last_error and job.state != JobState.DONE:
            line += f": {escape_html(_clip(job.last_error))}"
        return line

    def _time(self, at: datetime) -> str:
        return messages.local_time(at, self.runtime.settings.chat_default_timezone)


def _admin(scope: ChatScope) -> AdminScope:
    assert isinstance(scope, AdminScope)  # noqa: S101 - built by AdminCommands._scope
    return scope


def _status(repo: RepoScope) -> str:
    return messages.subscription_status(repo.status, repo.status_reason)


def _refused(key: str) -> str | None:
    if is_protected(key):
        return (
            f"🔒 <code>{escape_html(key)}</code> là khóa được bảo vệ (thông tin xác thực, URL "
            "endpoint hoặc danh tính admin): chỉ đặt được trên máy chủ bằng "
            "<code>make vm-config</code>."
        )
    if key not in KNOWN_KEYS:
        return f"⚠️ Không có khóa <code>{escape_html(key)}</code> (xem <code>/config</code>)."
    return None


def _applies(key: str) -> str:
    """When a changed key takes effect, for each service that reads it."""
    notes = []
    for service in readers(key):
        if service == "chat":
            notes.append("chat: áp dụng ngay")
        elif service == "worker" and key in WORKER_STARTUP_KEYS:
            notes.append("worker: chỉ áp dụng khi worker khởi động lại (deploy)")
        elif service == "worker":
            notes.append("worker: áp dụng trong vòng 1 phút, cho các job bắt đầu sau đó")
        else:
            notes.append("api: áp dụng khi api khởi động lại (deploy)")
    return "; ".join(notes) + "."


def _is_int(value: str) -> bool:
    return value.lstrip("-").isdigit()


def _clip(value: str) -> str:
    value = " ".join(value.split())
    return value if len(value) <= MAX_VALUE_SHOWN else value[: MAX_VALUE_SHOWN - 1] + "…"


def _median(values: list[float]) -> int:
    return round(statistics.median(values))


def _p90(values: list[float]) -> int:
    """The 90th percentile, nearest rank: of two values, the larger."""
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)])
