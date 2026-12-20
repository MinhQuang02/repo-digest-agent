"""Management commands from the group (architecture §13.6).

Commands are parsed by code; the agent has no write tool, so no message (and no
prompt injection) can make it change anything. Read commands are open to every
member; write commands need a Telegram admin of the group (creator, administrator
or an anonymous admin posting as the group), checked with ``getChatMember`` and
cached (five minutes for admins, thirty seconds for members). A ``<repo>``
argument resolves only among the group's own subscriptions, and the chat id and
topic always come from the update, never from the arguments. Writes call the
internal HTTP API, which runs its usual checks.

``/alerts`` shows a subscription's instant alert settings with one button per kind
(ADR 0025); every member sees them, a press by a group admin moves that kind to its
next option through the API and redraws the buttons. ``/watch`` lists, adds and
removes the watch rules the same way.
"""

import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import select

from repo_digest.chat import memory, messages
from repo_digest.chat.api import ApiUnavailableError
from repo_digest.chat.db import scoped
from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.scope import ChatScope, OutOfScopeError, RepoScope, build_scope
from repo_digest.chat.updates import Addressed, Press
from repo_digest.monitor.settings import (
    ALERT_OPTIONS,
    OFF,
    SettingsError,
    next_option,
    option,
    parse_rule,
)
from repo_digest.scheduler.cron import InvalidScheduleError, Schedule
from repo_digest.storage.models import ChatMember, ChatMemory, Digest
from repo_digest.telegram import messages as telegram_messages
from repo_digest.telegram.client import ADMIN_STATUSES, Buttons, TelegramError, escape_html

log = structlog.get_logger(__name__)

ADMIN_CACHE_SECONDS = 300.0
NOT_ADMIN_CACHE_SECONDS = 30.0  # a member just promoted waits at most this long
WRITE_COMMANDS = frozenset(
    {"subscribe", "unsubscribe", "schedule", "run", "rebaseline", "retry", "forget"}
)


ALERTS_DATA = "al"  # callback data: al:<subscription id>[:<kind>|off|close]
MAX_PICK = 30
WATCH_VERBS = frozenset({"add", "remove", "rm", "del", "delete", "clear"})


@dataclass
class Reply:
    """A command's reply with inline buttons."""

    text: str
    buttons: Buttons | None = None


@dataclass
class PressResult:
    notice: str | None = None  # shown to the presser
    alert: bool = False  # as a dialog
    panel: Reply | None = None  # the message's new text and buttons
    close: bool = False  # remove the buttons


class Commands:
    writes = WRITE_COMMANDS

    def __init__(self, runtime: ChatRuntime, bot_username: str) -> None:
        self.runtime = runtime
        self.bot = bot_username
        self._admins: dict[tuple[int, int], tuple[bool, float]] = {}

    async def handle(self, message: Addressed) -> str | Reply:
        """The reply to a command (HTML)."""
        name = message.command or "help"
        handler: Callable[[Addressed, ChatScope, list[str]], Awaitable[str | Reply]] | None = (
            getattr(self, f"_cmd_{name}", None)
        )
        if handler is None:
            return self._help()
        if name in self.writes and not await self.is_admin(message):
            return self._not_admin()
        try:
            args = shlex.split(message.args)
        except ValueError:
            args = message.args.split()
        scope = await self._scope(message)
        try:
            return await handler(message, scope, args)
        except OutOfScopeError as exc:
            return self._out_of_scope(scope, exc)
        except ApiUnavailableError as exc:
            log.warning("chat.api_unavailable", chat_id=message.chat_id, error=str(exc))
            await self.runtime.notes.note(
                "api", telegram_messages.admin_note(f"chat: lệnh quản lý lỗi ({exc})")
            )
            return "⚠️ Không gọi được API quản lý lúc này; bạn thử lại sau ít phút nhé."

    async def _scope(self, message: Addressed | Press) -> ChatScope:
        """The subscriptions a command may touch: the group's own."""
        async with scoped(self.runtime.sessions, message.chat_id) as session:
            return await build_scope(session, message.chat_id)

    def _out_of_scope(self, scope: ChatScope, exc: OutOfScopeError) -> str:
        return messages.unknown_repo(scope.names)

    def _not_admin(self) -> str:
        return messages.not_admin()

    async def is_admin(self, message: Addressed | Press) -> bool:
        if isinstance(message, Addressed) and message.sender.anonymous_admin:
            return True
        key = (message.chat_id, message.sender.id)
        cached = self._admins.get(key)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        try:
            status = await self.runtime.telegram.member_status(message.chat_id, message.sender.id)
        except TelegramError as exc:
            log.warning("chat.admin_check_failed", chat_id=message.chat_id, error=exc.description)
            return False
        admin = status in ADMIN_STATUSES
        ttl = ADMIN_CACHE_SECONDS if admin else NOT_ADMIN_CACHE_SECONDS
        self._admins[key] = (admin, time.monotonic() + ttl)
        return admin

    # Members

    async def _cmd_help(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return self._help()

    async def _cmd_repos(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if not scope.repos:
            return messages.no_subscription()
        lines = [f"📚 Nhóm đang theo dõi {len(scope.repos)} repo:"]
        async with scoped(self.runtime.sessions, scope.chat_id) as session:
            for repo in scope.repos:
                delivered = await session.scalar(
                    select(Digest.acked_at)
                    .where(Digest.subscription_id == repo.subscription_id)
                    .where(Digest.acked_at.is_not(None))
                    .order_by(Digest.acked_at.desc())
                    .limit(1)
                )
                lines.append(
                    f"• <b>{escape_html(repo.full_name)}</b> (#{repo.subscription_id}, "
                    f"{escape_html(_status(repo))})\n  Lịch <code>{escape_html(repo.cron)}</code> "
                    f"({escape_html(repo.timezone)}); bản tin kế tiếp "
                    f"{messages.local_time(repo.next_run_at, repo.timezone)}; gần nhất "
                    f"{messages.local_time(delivered, repo.timezone)}"
                )
        return "\n".join(lines)

    async def _cmd_status(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        repo = scope.resolve(args[0] if args else None)
        async with scoped(self.runtime.sessions, scope.chat_id) as session:
            digest = await session.scalar(
                select(Digest)
                .where(Digest.subscription_id == repo.subscription_id)
                .order_by(Digest.id.desc())
                .limit(1)
            )
        tz = repo.timezone
        lines = [
            f"📊 <b>{escape_html(repo.full_name)}</b>: {escape_html(_status(repo))}",
            f"Lịch <code>{escape_html(repo.cron)}</code> ({escape_html(tz)}); bản tin kế tiếp "
            f"{messages.local_time(repo.next_run_at, tz)}",
            f"Đồng bộ gần nhất: {messages.local_time(repo.last_sync_at, tz)}"
            + (f", HEAD <code>{repo.head_sha[:7]}</code>" if repo.head_sha else ""),
        ]
        if ci := telegram_messages.ci_status(
            repo.full_name, repo.default_branch, repo.monitor.get("ci")
        ):
            lines.append(ci)
        if security := messages.security_summary(repo.monitor.get("security")):
            lines.append(security)
        lines.append(messages.alerts_summary(repo.alerts))
        if digest is not None:
            state = {
                "collecting": "đang phân tích",
                "rendered": "đang gửi",
                "acked": "đã gửi",
                "abandoned": "bị thay thế",
            }.get(digest.status, digest.status)
            lines.append(
                f"Bản tin gần nhất: {state} (bắt đầu {messages.local_time(digest.created_at, tz)}"
                + (
                    f", gửi xong {messages.local_time(digest.acked_at, tz)}"
                    if digest.acked_at
                    else ""
                )
                + ")"
            )
        lines.append("Hỏi mình (@mention) để biết chi tiết hơn, ví dụ vì sao bản tin chậm.")
        return "\n".join(lines)

    async def _cmd_memory(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        async with scoped(self.runtime.sessions, scope.chat_id) as session:
            row = await session.get(ChatMemory, scope.chat_id)
            member = await session.get(ChatMember, (scope.chat_id, message.sender.id))
        summary = row.summary if row and row.summary else "(chưa có: nhóm chưa hỏi nhiều)"
        profile = member.profile if member and member.profile else "(chưa có)"
        return (
            "🧠 <b>Mình nhớ về nhóm</b> (tóm tắt các trao đổi cũ; các trao đổi gần đây được giữ "
            f"nguyên văn):\n{escape_html(summary[:2500])}\n\n"
            f"<b>Về {escape_html(message.sender.name)}</b>:\n{escape_html(profile)}\n\n"
            "Admin dùng /forget để xóa trí nhớ của nhóm; /forget_me xóa phần về bạn."
        )

    async def _cmd_forget_me(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        await memory.forget_member(self.runtime, scope.chat_id, message.sender.id)
        return f"🧹 Đã xóa những gì mình biết về {escape_html(message.sender.name)}."

    # Admins

    async def _cmd_forget(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        await memory.forget_group(self.runtime, scope.chat_id)
        return "🧹 Đã xóa trí nhớ của nhóm (tin nhắn đã lưu, tóm tắt và hồ sơ thành viên)."

    async def _cmd_subscribe(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if not args:
            return "Cú pháp: <code>/subscribe &lt;link repo&gt; [cron] [múi giờ]</code>"
        return await self._subscribe(scope.chat_id, message.thread_id, args)

    async def _subscribe(self, chat_id: int, thread_id: int | None, args: list[str]) -> str:
        """``POST /subscriptions`` for ``chat_id``: ``args`` is the URL, then cron and zone."""
        config = self.runtime.settings
        repo_url, rest = args[0], args[1:]
        timezone = config.chat_default_timezone
        if rest and ("/" in rest[-1] or rest[-1].upper() == "UTC"):
            timezone = rest.pop()
        cron = " ".join(rest) or config.chat_default_cron
        try:
            Schedule.parse(cron, timezone)
        except InvalidScheduleError as exc:
            return f"⚠️ Lịch không hợp lệ: {escape_html(str(exc))}"
        body: dict[str, Any] = {
            "repo_url": repo_url,
            "cron": cron,
            "timezone": timezone,
            "telegram_chat_id": chat_id,
            "telegram_thread_id": thread_id,
        }
        status, data = await self.runtime.api.request("POST", "/subscriptions", body)
        if status == 200:
            return f"ℹ️ Nhóm đã theo dõi <b>{escape_html(data['repo'])}</b> (#{data['id']}) rồi."
        if status == 202:
            # The API posted its confirmation to the group already.
            return f"✅ Đã nhận: subscription #{data['id']} đang import."
        return _failed(status, data)

    async def _cmd_unsubscribe(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        repo = scope.resolve(args[0] if args else None)
        if not args[1:] or args[1].lower() not in ("confirm", "xacnhan", "xác_nhận"):
            return (
                f"⚠️ Ngừng theo dõi <b>{escape_html(repo.full_name)}</b> sẽ xóa lịch sử bản tin "
                "của nó và không hoàn tác được. Gõ "
                f"<code>/unsubscribe {escape_html(repo.full_name)} confirm</code> để xác nhận."
            )
        status, data = await self.runtime.api.request(
            "DELETE", f"/subscriptions/{repo.subscription_id}"
        )
        if status == 204:
            return f"🗑 Đã ngừng theo dõi <b>{escape_html(repo.full_name)}</b>."
        return _failed(status, data)

    async def _cmd_schedule(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if len(args) < 2:
            return "Cú pháp: <code>/schedule &lt;repo&gt; &lt;cron&gt; [múi giờ]</code>"
        repo = scope.resolve(args[0])
        rest = args[1:]
        timezone = rest.pop() if len(rest) > 1 and ("/" in rest[-1] or rest[-1] == "UTC") else None
        cron = " ".join(rest)
        try:
            Schedule.parse(cron, timezone or repo.timezone)
        except InvalidScheduleError as exc:
            return f"⚠️ Lịch không hợp lệ: {escape_html(str(exc))}"
        body: dict[str, Any] = {"cron": cron}
        if timezone:
            body["timezone"] = timezone
        status, data = await self.runtime.api.request(
            "PATCH", f"/subscriptions/{repo.subscription_id}", body
        )
        if status == 200:
            next_run = messages.local_time(_time(data["next_run_at"]), data["timezone"])
            return (
                f"🗓 Lịch mới của <b>{escape_html(repo.full_name)}</b>: "
                f"<code>{escape_html(data['cron'])}</code> ({escape_html(data['timezone'])}); "
                f"bản tin kế tiếp {next_run}"
            )
        return _failed(status, data)

    async def _cmd_run(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self._action(scope, args, "run", "▶️ Đã xếp lịch chạy bản tin ngay cho")

    async def _cmd_rebaseline(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self._action(
            scope, args, "rebaseline", "📘 Đang viết lại guide dự án (10–30 phút) cho"
        )

    async def _cmd_retry(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        return await self._action(scope, args, "retry", "🔁 Đang import lại")

    async def _action(self, scope: ChatScope, args: list[str], action: str, done: str) -> str:
        repo = scope.resolve(args[0] if args else None)
        status, data = await self.runtime.api.request(
            "POST", f"/subscriptions/{repo.subscription_id}/{action}"
        )
        if status == 202:
            return f"{done} <b>{escape_html(repo.full_name)}</b>."
        return _failed(status, data)

    # Instant alerts and watch rules (ADR 0025)

    async def _cmd_alerts(
        self, message: Addressed, scope: ChatScope, args: list[str]
    ) -> str | Reply:
        if not scope.repos:
            return messages.no_subscription()
        if not args:
            if len(scope.repos) == 1:
                return _alerts_panel(scope.repos[0])
            return Reply(
                messages.alerts_pick(list(scope.names)),
                [
                    [(f"#{r.subscription_id} {r.full_name}", f"{ALERTS_DATA}:{r.subscription_id}")]
                    for r in scope.repos[:MAX_PICK]
                ],
            )
        repo = scope.resolve(args[0])
        if len(args) == 1:
            return _alerts_panel(repo)
        if not await self.is_admin(message):
            return self._not_admin()
        if len(args) == 2 and args[1].lower() == OFF:
            changes = dict.fromkeys(ALERT_OPTIONS, OFF)
        elif len(args) == 3:
            changes = {args[1].lower(): args[2].lower()}
        else:
            return messages.alerts_usage()
        status, data = await self._patch(repo, {"alerts": changes})
        if status != 200:
            return _failed(status, data)
        return _alerts_panel(repo, data)

    async def press(self, press: Press) -> PressResult:
        """A press on an ``/alerts`` button."""
        parts = press.data.split(":")
        if parts[0] != ALERTS_DATA or len(parts) < 2 or not parts[1].isdigit():
            return PressResult()
        scope = await self._scope(press)
        repo = next((r for r in scope.repos if r.subscription_id == int(parts[1])), None)
        if repo is None:
            return PressResult(messages.unknown_repo(scope.names)[:200], alert=True)
        action = parts[2] if len(parts) > 2 else "show"
        if action == "show":
            return PressResult(panel=_alerts_panel(repo))
        if action == "close":
            return PressResult(close=True)
        if action != OFF and action not in ALERT_OPTIONS:
            return PressResult()
        if not await self.is_admin(press):
            return PressResult(messages.alerts_not_admin(), alert=True)
        if action == OFF:
            changes, notice = (
                dict.fromkeys(ALERT_OPTIONS, OFF),
                messages.alerts_all_off(repo.full_name),
            )
        else:
            value = next_option(repo.alerts, action)
            changes, notice = {action: value}, messages.alert_changed(action, value)
        status, data = await self._patch(repo, {"alerts": changes})
        if status != 200:
            return PressResult(f"⚠️ Không đổi được ({status}); thử lại sau.", alert=True)
        return PressResult(notice, panel=_alerts_panel(repo, data))

    async def _cmd_watch(self, message: Addressed, scope: ChatScope, args: list[str]) -> str:
        if args and args[0].lower() in WATCH_VERBS:
            repo, rest = scope.resolve(None), args
        elif args:
            repo, rest = scope.resolve(args[0]), args[1:]
        else:
            repo, rest = scope.resolve(None), []
        current = [dict(rule) for rule in repo.watch]
        texts = [f"{r['type']}:{r['value']}" for r in current]
        if not rest:
            return messages.watch_list(repo.full_name, texts, option(repo.alerts, "watch") != OFF)
        if not await self.is_admin(message):
            return self._not_admin()
        verb, values = rest[0].lower(), rest[1:]
        body: dict[str, Any]
        if verb == "add":
            if not values:
                return messages.watch_list(repo.full_name, texts, False)
            try:
                added = [parse_rule(value) for value in values]
            except SettingsError as exc:
                return f"⚠️ {escape_html(str(exc))}"
            body = {"watch": current + [rule.as_dict() for rule in added]}
            turned_on = option(repo.alerts, "watch") == OFF
            if turned_on:
                body["alerts"] = {"watch": "on"}
            status, data = await self._patch(repo, body)
            if status != 200:
                return _failed(status, data)
            return messages.watch_added(repo.full_name, [r.text for r in added], turned_on)
        if not values:
            return messages.watch_list(repo.full_name, texts, option(repo.alerts, "watch") != OFF)
        if values[0].lower() == "all" or verb == "clear":
            keep: list[dict[str, str]] = []
        else:
            try:
                drop = {int(v) for v in values}
            except ValueError:
                return "Cú pháp: <code>/watch [repo] remove &lt;số|all&gt;</code> (số trong /watch)"
            keep = [rule for i, rule in enumerate(current, 1) if i not in drop]
        status, data = await self._patch(repo, {"watch": keep})
        if status != 200:
            return _failed(status, data)
        return messages.watch_removed(repo.full_name, len(current) - len(keep))

    async def _patch(self, repo: RepoScope, body: dict[str, Any]) -> tuple[int, Any]:
        path = f"/subscriptions/{repo.subscription_id}"
        return await self.runtime.api.request("PATCH", path, body)

    def _help(self) -> str:
        config = self.runtime.settings
        return messages.help_text(self.bot, config.chat_default_cron, config.chat_default_timezone)


def _alerts_panel(repo: RepoScope, data: dict[str, Any] | None = None) -> Reply:
    """The settings message of ``repo``: from the API's answer after a change, else from
    the scope (what the database held when the command came)."""
    stored = (data or {}).get("alerts") if data else repo.alerts
    settings = {kind: option(stored or {}, kind) for kind in ALERT_OPTIONS}
    rules = len(data.get("watch") or []) if data else len(repo.watch)
    ci = data.get("ci") if data else repo.monitor.get("ci")
    text = messages.alerts_panel(
        repo.full_name, settings, rules, telegram_messages.ci_status(repo.full_name,
                                                                     repo.default_branch, ci)
    )  # fmt: skip
    data_prefix = f"{ALERTS_DATA}:{repo.subscription_id}"
    buttons: list[list[tuple[str, str]]] = [
        [(messages.alert_choice(kind, value), f"{data_prefix}:{kind}")]
        for kind, value in settings.items()
    ]
    buttons.append([("🔕 Tắt hết", f"{data_prefix}:{OFF}"), ("✖ Đóng", f"{data_prefix}:close")])
    return Reply(text, buttons)


def _status(repo: RepoScope) -> str:
    return messages.subscription_status(repo.status, repo.status_reason)


def _failed(status: int, data: Any) -> str:
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, list):  # validation errors of FastAPI
        detail = "; ".join(str(item.get("msg", item)) for item in detail)
    return f"⚠️ Không thực hiện được ({status}): {escape_html(str(detail or 'lỗi không rõ'))}"


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
