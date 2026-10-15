"""Shared objects of the api process, built once at startup."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.config import ApiConfig
from repo_digest.github.client import GitHubClient
from repo_digest.telegram.client import TelegramClient


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class ApiServices:
    sessions: async_sessionmaker[AsyncSession]
    github: GitHubClient
    telegram: TelegramClient
    config: ApiConfig
    clock: Callable[[], datetime] = utcnow

    async def aclose(self) -> None:
        await self.github.aclose()
        await self.telegram.aclose()


def get_services(request: Request) -> ApiServices:
    services: ApiServices = request.app.state.services
    return services
