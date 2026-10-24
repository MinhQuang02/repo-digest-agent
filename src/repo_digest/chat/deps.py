"""What one question's agent run carries: the group's scope and the run's budgets.

In the admin group (ADR 0020) the scope holds every group's subscriptions and
``owners`` maps each to its group: a tool reads a repository's rows in a transaction
scoped to that group, never to several at once.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.agent.tools import CodeDeps
from repo_digest.chat.db import scoped
from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.scope import ChatScope, RepoScope

if TYPE_CHECKING:
    from repo_digest.chat.admin import AdminCommands


@dataclass(kw_only=True)
class ChatDeps(CodeDeps):
    runtime: ChatRuntime
    scope: ChatScope
    timezone: str
    github_used: int = 0
    # Repositories the tools touched, latest last: bare #123 and SHAs link to it.
    touched: list[str] = field(default_factory=list)
    activity: Callable[[str], None] = lambda _: None
    detailed: bool = False  # the question asks for detail: a longer answer is fine
    length_retries: int = 0
    trim_at: int = 0  # history characters past which old tool outputs are stubbed again
    rounds: int = 0  # responses of this run that called tools
    closed: bool = False  # past the limits: the tools refuse
    # The admin group only: the group of each subscription, and its reports (admin tools).
    owners: dict[int, int] = field(default_factory=dict)
    admin: "AdminCommands | None" = None

    def past_limits(self) -> bool:
        """Past ``CHAT_TOOL_BUDGET`` calls or ``CHAT_TOOL_ROUNDS`` rounds of calls."""
        over_budget = bool(self.tool_budget and self.tools_used > self.tool_budget)
        return over_budget or self.rounds >= self.runtime.settings.chat_tool_rounds

    @asynccontextmanager
    async def db(self, repo: RepoScope | None = None) -> AsyncIterator[AsyncSession]:
        """A transaction limited to one group's rows (row-level security): the asking
        group's, or in the admin group the group that follows ``repo``."""
        async with scoped(self.runtime.sessions, self.chat_of(repo)) as session:
            yield session

    def chat_of(self, repo: RepoScope | None) -> int:
        if repo is None:
            return self.scope.chat_id
        return self.owners.get(repo.subscription_id, self.scope.chat_id)

    def touch(self, repo: RepoScope) -> None:
        if repo.full_name in self.touched:
            self.touched.remove(repo.full_name)
        self.touched.append(repo.full_name)

    @property
    def focus(self) -> str | None:
        if self.touched:
            return self.touched[-1]
        return self.scope.repos[0].full_name if len(self.scope.repos) == 1 else None

    def now(self) -> datetime:
        return self.runtime.clock()
