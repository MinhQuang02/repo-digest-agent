"""Admin channel: system errors, pause/resume notices and the daily heartbeat."""

import structlog

from repo_digest.telegram.client import TelegramClient, TelegramError

log = structlog.get_logger(__name__)


class AdminNotifier:
    def __init__(self, client: TelegramClient, chat_id: int) -> None:
        self._client = client
        self._chat_id = chat_id

    async def notify(self, text: str) -> None:
        """Best effort: a failing admin channel must never break the job that reports."""
        try:
            await self._client.send_message(self._chat_id, text)
        except TelegramError as exc:
            log.warning("admin.notify_failed", error=exc.description)
