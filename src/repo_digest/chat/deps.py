"""What one question's agent run carries: the group's scope and the run's budgets."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.agent.tools import CodeDeps
from repo_digest.chat.db import scoped
from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.scope import ChatScope, RepoScope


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

    def past_limits(self) -> bool:
        """Past ``CHAT_TOOL_BUDGET`` calls or ``CHAT_TOOL_ROUNDS`` rounds of calls."""
        over_budget = bool(self.tool_budget and self.tools_used > self.tool_budget)
        return over_budget or self.rounds >= self.runtime.settings.chat_tool_rounds

    @asynccontextmanager
    async def db(self) -> AsyncIterator[AsyncSession]:
        """A transaction limited to this group's rows (row-level security)."""
        async with scoped(self.runtime.sessions, self.scope.chat_id) as session:
            yield session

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
