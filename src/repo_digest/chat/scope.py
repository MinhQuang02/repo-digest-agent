"""The group's scope: the repositories a question or a command may touch (ADR 0016).

A scope is built by code for one chat id taken from the Telegram update, through
a session that row-level security limits to that chat. Tools, commands and the
renderer receive it; a repository named by a member or by the model resolves
only among its entries, so no text can widen it.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.storage.models import Subscription

_URL = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([^/\s]+)/([^/\s#?]+)", re.IGNORECASE)


class OutOfScopeError(LookupError):
    """The repository is not one the group follows; the message lists those it does."""


@dataclass(frozen=True)
class RepoScope:
    subscription_id: int
    owner: str
    name: str
    repo_id: int
    default_branch: str
    status: str
    status_reason: str | None
    thread_id: int | None
    cron: str
    timezone: str
    next_run_at: datetime | None
    last_digest_at: datetime | None
    last_sync_at: datetime | None
    head_sha: str | None
    head_observed_at: datetime | None
    guide_version_id: int | None
    guide_sha: str | None
    live_snapshot: dict[str, Any] | None
    created_at: datetime
    private: bool = False
    alerts: dict[str, str] = field(default_factory=dict)  # ADR 0025: the kinds that are on
    watch: tuple[dict[str, str], ...] = ()
    monitor: dict[str, Any] = field(default_factory=dict)  # CI and security as last read

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.full_name}"


@dataclass(frozen=True)
class ChatScope:
    chat_id: int
    repos: tuple[RepoScope, ...]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(repo.full_name for repo in self.repos)

    @property
    def timezone(self) -> str | None:
        """The group's time zone: the most common one of its subscriptions."""
        counts = Counter(repo.timezone for repo in self.repos).most_common()
        if not counts or (len(counts) > 1 and counts[0][1] == counts[1][1]):
            return None
        return counts[0][0]

    def matching(self, text: str) -> list[RepoScope]:
        """The entries ``text`` names: ``owner/name`` or a GitHub URL, else a bare name,
        else a subscription id."""
        if url := _URL.match(text):
            text = f"{url.group(1)}/{url.group(2).removesuffix('.git')}"
        lowered = text.lower().removesuffix(".git")
        matches = [r for r in self.repos if r.full_name.lower() == lowered]
        if not matches and "/" not in lowered:
            matches = [r for r in self.repos if r.name.lower() == lowered]
            if not matches and lowered.lstrip("#").isdigit():
                matches = [r for r in self.repos if r.subscription_id == int(lowered.lstrip("#"))]
        return matches

    def resolve(self, ref: str | None) -> RepoScope:
        """The repository ``ref`` names (``owner/name``, ``name``, a GitHub URL or a
        subscription id); with one repository, ``ref`` may be omitted."""
        if not self.repos:
            raise OutOfScopeError("this group follows no repository")
        text = (ref or "").strip().strip("`'\"").rstrip("/")
        if not text:
            if len(self.repos) == 1:
                return self.repos[0]
            raise OutOfScopeError(f"say which repository: {', '.join(self.names)}")
        matches = self.matching(text)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise OutOfScopeError(
                f"{ref!r} is ambiguous; use owner/name: {', '.join(r.full_name for r in matches)}"
            )
        raise OutOfScopeError(
            f"this group does not follow {ref!r}; it follows: {', '.join(self.names)}"
        )


async def build_scope(session: AsyncSession, chat_id: int) -> ChatScope:
    """The scope of ``chat_id``; ``session`` must be ``chat.db.scoped`` to that chat."""
    rows = await session.scalars(
        select(Subscription).where(Subscription.chat_id == chat_id).order_by(Subscription.id)
    )
    return ChatScope(chat_id, tuple(_repo(sub) for sub in rows))


def _repo(sub: Subscription) -> RepoScope:
    return RepoScope(
        subscription_id=sub.id,
        owner=sub.repo_owner,
        name=sub.repo_name,
        repo_id=sub.repo_id,
        default_branch=sub.default_branch,
        status=sub.status,
        status_reason=sub.status_reason,
        thread_id=sub.thread_id,
        cron=sub.cron,
        timezone=sub.timezone,
        next_run_at=sub.next_run_at,
        last_digest_at=sub.last_digest_at,
        last_sync_at=sub.last_sync_at,
        head_sha=sub.head_sha,
        head_observed_at=sub.head_observed_at,
        guide_version_id=sub.guide_version_id,
        guide_sha=sub.guide_sha,
        live_snapshot=sub.live_snapshot,
        created_at=sub.created_at,
        private=bool(sub.private),
        alerts=dict(sub.alerts or {}),
        watch=tuple(sub.watch or ()),
        monitor=dict(sub.monitor or {}),
    )
