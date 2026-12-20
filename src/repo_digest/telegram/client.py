"""Telegram Bot API client.

The bot token is part of every request URL, so neither URLs nor transport
exception texts ever reach logs or error messages; ``repo_digest.logs`` also keeps
the HTTP client's request logging off.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx
import structlog

API_URL = "https://api.telegram.org"
# Bot statuses in a chat that allow it to post.
MEMBER_STATUSES = frozenset({"creator", "administrator", "member"})
ADMIN_STATUSES = frozenset({"creator", "administrator"})
# Descriptions Telegram returns when the bot can no longer post to a chat.
_UNAVAILABLE = (
    "chat not found",
    "bot was kicked",
    "bot was blocked",
    "bot is not a member",
    "not enough rights",
    "have no rights",
    "need administrator rights",
    "chat_write_forbidden",
    "topic_closed",
    "message thread not found",
    "group chat was deactivated",
)

log = structlog.get_logger(__name__)

Buttons = Sequence[Sequence[tuple[str, str]]]  # rows of (label, callback data)


def inline_keyboard(buttons: Buttons) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row] for row in buttons
        ]
    }


class TelegramError(Exception):
    def __init__(self, description: str, error_code: int | None = None) -> None:
        super().__init__(description)
        self.description = description
        self.error_code = error_code


class ChatUnavailableError(TelegramError):
    """The bot cannot post to this chat (removed, blocked, missing rights, wrong id)."""


class ChatMigratedError(TelegramError):
    """The group became a supergroup with a new chat id."""

    def __init__(self, description: str, new_chat_id: int) -> None:
        super().__init__(description, 400)
        self.new_chat_id = new_chat_id


class TelegramClient:
    def __init__(
        self,
        token: str,
        *,
        api_url: str = API_URL,
        http: httpx.AsyncClient | None = None,
        max_attempts: int = 4,
        max_wait: float = 60.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base = f"{api_url.rstrip('/')}/bot{token}"
        self._http = http or httpx.AsyncClient(timeout=30.0)
        self._max_attempts = max_attempts
        self._max_wait = max_wait
        self._sleep = sleep
        self._bot_id: int | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_me(self) -> dict[str, Any]:
        me: dict[str, Any] = await self._call("getMe", {})
        self._bot_id = int(me["id"])
        return me

    async def bot_id(self) -> int:
        if self._bot_id is None:
            await self.get_me()
        assert self._bot_id is not None  # noqa: S101
        return self._bot_id

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None = None,
        reply_to: int | None = None,
        html: bool = True,
        buttons: Buttons | None = None,
    ) -> int:
        """Send a message (HTML unless ``html`` is false); returns its message_id.

        ``reply_to`` makes it a reply; it is still sent if that message is gone.
        ``buttons`` are inline keyboard rows of (label, callback data).
        """
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if html:
            payload["parse_mode"] = "HTML"
        if buttons:
            payload["reply_markup"] = inline_keyboard(buttons)
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        if reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        result = await self._call("sendMessage", payload)
        return int(result["message_id"])

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        html: bool = True,
        buttons: Buttons | None = None,
    ) -> None:
        """Replace a message's text (and its buttons); an unchanged text is not an error."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if html:
            payload["parse_mode"] = "HTML"
        if buttons is not None:
            payload["reply_markup"] = inline_keyboard(buttons)
        try:
            await self._call("editMessageText", payload)
        except TelegramError as exc:
            if "message is not modified" not in exc.description:
                raise

    async def edit_message_reply_markup(self, chat_id: int, message_id: int) -> None:
        """Remove a message's buttons."""
        try:
            await self._call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": {"inline_keyboard": []},
                },
            )
        except TelegramError as exc:
            if "message is not modified" not in exc.description:
                raise

    async def answer_callback_query(
        self, query_id: str, text: str | None = None, *, alert: bool = False
    ) -> None:
        """Acknowledge a button press: a short notice, or a dialog with ``alert``."""
        payload: dict[str, Any] = {"callback_query_id": query_id, "show_alert": alert}
        if text:
            payload["text"] = text[:200]
        await self._call("answerCallbackQuery", payload)

    async def send_chat_action(
        self, chat_id: int, action: str = "typing", *, thread_id: int | None = None
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "action": action}
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        await self._call("sendChatAction", payload)

    async def get_updates(
        self, offset: int | None, *, wait: int = 50, allowed_updates: Sequence[str] = ()
    ) -> list[dict[str, Any]]:
        """Long polling: waits up to ``wait`` seconds for updates after ``offset``."""
        payload: dict[str, Any] = {"timeout": wait, "allowed_updates": list(allowed_updates)}
        if offset is not None:
            payload["offset"] = offset
        updates: list[dict[str, Any]] = await self._call(
            "getUpdates", payload, http_timeout=wait + 20.0
        )
        return updates

    async def delete_webhook(self) -> None:
        """Long polling only works without a webhook; pending updates are kept."""
        await self._call("deleteWebhook", {"drop_pending_updates": False})

    async def set_my_commands(
        self,
        commands: Sequence[tuple[str, str]],
        *,
        scope: str = "all_group_chats",
        chat_id: int | None = None,
    ) -> None:
        """The command menu for a scope; ``chat_id`` with the ``chat`` scope (one chat)."""
        target: dict[str, Any] = {"type": scope}
        if chat_id is not None:
            target["chat_id"] = chat_id
        await self._call(
            "setMyCommands",
            {"commands": [{"command": c, "description": d} for c, d in commands], "scope": target},
        )

    async def bot_status(self, chat_id: int) -> str:
        """The bot's membership status in a chat, without posting anything."""
        return await self.member_status(chat_id, await self.bot_id())

    async def member_status(self, chat_id: int, user_id: int) -> str:
        """A user's status in a chat: creator, administrator, member, restricted, left, kicked."""
        result = await self._call("getChatMember", {"chat_id": chat_id, "user_id": user_id})
        return str(result["status"])

    async def _call(
        self, method: str, payload: dict[str, Any], *, http_timeout: float | None = None
    ) -> Any:
        request_timeout: Any = httpx.USE_CLIENT_DEFAULT if http_timeout is None else http_timeout
        for attempt in range(1, self._max_attempts + 1):
            last = attempt == self._max_attempts
            try:
                response = await self._http.post(
                    f"{self._base}/{method}", json=payload, timeout=request_timeout
                )
                body = response.json()
            except (httpx.TransportError, ValueError) as exc:
                if last:
                    raise TelegramError(
                        f"{method}: Telegram unreachable ({type(exc).__name__})"
                    ) from None
                await self._backoff(attempt, method, type(exc).__name__)
                continue
            if body.get("ok"):
                return body["result"]
            code = body.get("error_code")
            description = str(body.get("description", "unknown error"))
            parameters = body.get("parameters") or {}
            if code == 429 and not last:
                wait = float(parameters.get("retry_after", 1))
                if wait <= self._max_wait:
                    log.warning("telegram.rate_limited", method=method, wait_seconds=wait)
                    await self._sleep(wait)
                    continue
            if code is not None and code >= 500 and not last:
                await self._backoff(attempt, method, f"HTTP {code}")
                continue
            if "migrate_to_chat_id" in parameters:
                raise ChatMigratedError(description, int(parameters["migrate_to_chat_id"]))
            if code == 403 or any(marker in description.lower() for marker in _UNAVAILABLE):
                raise ChatUnavailableError(description, code)
            raise TelegramError(f"{method}: {description}", code)
        raise AssertionError("unreachable")

    async def _backoff(self, attempt: int, method: str, reason: str) -> None:
        delay = float(2 ** (attempt - 1))
        log.warning("telegram.retry", method=method, reason=reason, delay_seconds=delay)
        await self._sleep(delay)


def escape_html(text: str) -> str:
    """Escape the three characters Telegram's HTML parse mode requires."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
