"""What the collection steps of one subscription share."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.config import WorkerConfig
from repo_digest.github.client import GitHubClient
from repo_digest.gitmirror.mirror import Mirror


@dataclass(frozen=True)
class RepoContext:
    subscription_id: int
    owner: str
    name: str
    default_branch: str
    mirror: Mirror
    github: GitHubClient
    sessions: async_sessionmaker[AsyncSession]
    config: WorkerConfig
    clock: Callable[[], datetime]

    @property
    def scope(self) -> str:
        """ETag cache scope of this subscription."""
        return f"subscription-{self.subscription_id}"

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def max_file_bytes(self) -> int:
        return self.config.noise_max_file_kb * 1024
