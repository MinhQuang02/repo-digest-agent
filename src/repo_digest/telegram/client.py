"""Telegram Bot API client.

The bot token is part of every request URL, so neither URLs nor transport
exception texts ever reach logs or error messages; ``repo_digest.logs`` also keeps
the HTTP client's request logging off.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import structlog

API_URL = "https://api.telegram.org"
# Bot statuses in a chat that allow it to post.
MEMBER_STATUSES = frozenset({"creator", "administrator", "member"})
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
        http: httpx.AsyncClient | None = None,
        max_attempts: int = 4,
        max_wait: float = 60.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base = f"{API_URL}/bot{token}"
        self._http = http or httpx.AsyncClient(timeout=30.0)
        self._max_attempts = max_attempts
        self._max_wait = max_wait
        self._sleep = sleep
        self._bot_id: int | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def bot_id(self) -> int:
        if self._bot_id is None:
            me = await self._call("getMe", {})
            self._bot_id = int(me["id"])
        return self._bot_id

    async def send_message(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        """Send an HTML message; returns its message_id."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        result = await self._call("sendMessage", payload)
        return int(result["message_id"])

    async def bot_status(self, chat_id: int) -> str:
        """The bot's membership status in a chat, without posting anything."""
        result = await self._call(
            "getChatMember", {"chat_id": chat_id, "user_id": await self.bot_id()}
        )
        return str(result["status"])

    async def _call(self, method: str, payload: dict[str, Any]) -> Any:
        for attempt in range(1, self._max_attempts + 1):
            last = attempt == self._max_attempts
            try:
                response = await self._http.post(f"{self._base}/{method}", json=payload)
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
