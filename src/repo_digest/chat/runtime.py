"""What the chat service's parts share: clients, configuration, limits.

- ``ConfigHolder``: the configuration, re-read every minute so a value edited in
  the database (for example ``CHAT_ANSWER_TIMEOUT_SECONDS`` or ``CHAT_ENABLED``)
  applies without a restart (plan D10). A row that fails validation keeps the
  previous configuration and is logged.
- ``Slots``: the global limit on questions answered at once, resizable at runtime.
- ``AdminNotes``: one admin note per failure kind and hour, not one per question.
"""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

import structlog

from repo_digest.agent.models import build_model
from repo_digest.chat.api import ManagementApi
from repo_digest.chat.db import Sessions
from repo_digest.chat.git import ReadOnlyMirror
from repo_digest.config import ChatConfig, ConfigError, load_chat_config
from repo_digest.github.client import GitHubClient
from repo_digest.guide.builder import ModelFactory
from repo_digest.sandbox.client import SandboxClient
from repo_digest.telegram.admin import AdminNotifier
from repo_digest.telegram.client import TelegramClient

log = structlog.get_logger(__name__)

ADMIN_NOTE_INTERVAL = 3600.0


def utcnow() -> datetime:
    return datetime.now(UTC)


class ConfigHolder:
    def __init__(self, config: ChatConfig) -> None:
        self.current = config

    async def reload(self, sessions: Sessions) -> bool:
        """Re-read the configuration; returns whether a value changed."""
        try:
            async with sessions() as session:
                fresh = await load_chat_config(session)
        except ConfigError as exc:
            log.warning("chat.config_invalid", error=str(exc))
            return False
        changed = fresh != self.current
        if changed:
            log.info("chat.config_reloaded")
        self.current = fresh
        return changed

    def api_credentials(self) -> tuple[str, str] | None:
        """The api's basic-auth login, or None while no password is configured."""
        password = self.current.api_password
        if password is None:
            return None
        return self.current.api_username, password.get_secret_value()


class Slots:
    """At most ``limit()`` holders at once; the limit is read at every acquisition."""

    def __init__(self, limit: Callable[[], int]) -> None:
        self._limit = limit
        self._busy = 0
        self._changed = asyncio.Condition()

    async def __aenter__(self) -> None:
        async with self._changed:
            await self._changed.wait_for(lambda: self._busy < self._limit())
            self._busy += 1

    async def __aexit__(
        self, _t: type[BaseException] | None, _e: BaseException | None, _tb: TracebackType | None
    ) -> None:
        async with self._changed:
            self._busy -= 1
            self._changed.notify_all()

    @property
    def busy(self) -> int:
        return self._busy


@dataclass
class AdminNotes:
    admin: AdminNotifier
    interval: float = ADMIN_NOTE_INTERVAL
    clock: Callable[[], float] = time.monotonic
    _last: dict[str, float] = field(default_factory=dict)

    async def note(self, kind: str, text: str) -> None:
        now = self.clock()
        if kind in self._last and now - self._last[kind] < self.interval:
            return
        self._last[kind] = now
        await self.admin.notify(text)


@dataclass
class ChatRuntime:
    sessions: Sessions
    telegram: TelegramClient
    github: GitHubClient
    sandbox: SandboxClient
    api: ManagementApi
    config: ConfigHolder
    notes: AdminNotes
    data_dir: Path = Path("data")
    workspaces_dir: Path = Path("data/workspaces")
    clock: Callable[[], datetime] = utcnow
    models: ModelFactory | None = None  # tests inject scripted models

    @property
    def settings(self) -> ChatConfig:
        return self.config.current

    def model_factory(self) -> ModelFactory:
        return self.models or (lambda kind: build_model(kind, self.config.current))

    def mirror(self, subscription_id: int) -> ReadOnlyMirror:
        return ReadOnlyMirror(self.data_dir / "subscriptions" / str(subscription_id) / "mirror.git")

    def subscription_dir(self, subscription_id: int) -> Path:
        return self.data_dir / "subscriptions" / str(subscription_id)
