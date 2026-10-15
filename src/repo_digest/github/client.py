"""Minimal GitHub REST client: repository metadata and branch heads.

Requests are retried: 403/429 with ``retry-after`` or an exhausted rate limit wait
as instructed (up to ``max_wait``), 5xx and network errors back off exponentially.
Renamed repositories are followed through their 301 redirects. Phase P2 adds the
process-wide request queue, ETags and GraphQL.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

API_URL = "https://api.github.com"
_REPO_URL = re.compile(
    r"^(?:https?://(?:www\.)?github\.com/)?([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$"
)

log = structlog.get_logger(__name__)


class GitHubError(Exception):
    """A GitHub request failed; the message is safe to show to users."""


class RepositoryNotFoundError(GitHubError):
    """The repository does not exist, is private, or is not accessible."""


@dataclass(frozen=True)
class Repository:
    id: int
    node_id: str
    owner: str
    name: str
    default_branch: str
    private: bool
    archived: bool

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


def parse_repo_url(url: str) -> tuple[str, str]:
    """Owner and name from ``https://github.com/owner/repo`` or ``owner/repo``."""
    match = _REPO_URL.match(url.strip())
    if not match or match.group(2) in {".", ".."}:
        raise ValueError(f"not a GitHub repository URL: {url!r}")
    return match.group(1), match.group(2)


class GitHubClient:
    def __init__(
        self,
        token: str | None,
        *,
        http: httpx.AsyncClient | None = None,
        max_attempts: int = 4,
        max_wait: float = 60.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "repo-digest-agent",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = http or httpx.AsyncClient(timeout=30.0)
        self._http.headers.update(headers)
        self._http.follow_redirects = True
        self._max_attempts = max_attempts
        self._max_wait = max_wait
        self._sleep = sleep

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_repository(self, owner: str, name: str) -> Repository:
        response = await self._get(f"/repos/{owner}/{name}")
        return _repository(response.json())

    async def get_repository_by_id(self, repo_id: int) -> Repository:
        """By numeric id: keeps working after the repository is renamed or moved."""
        response = await self._get(f"/repositories/{repo_id}")
        return _repository(response.json())

    async def get_branch_head(self, owner: str, name: str, branch: str) -> str:
        response = await self._get(
            f"/repos/{owner}/{name}/commits/{branch}", accept="application/vnd.github.sha"
        )
        return response.text.strip()

    async def _get(self, path: str, *, accept: str | None = None) -> httpx.Response:
        headers = {"Accept": accept} if accept else None
        for attempt in range(1, self._max_attempts + 1):
            last = attempt == self._max_attempts
            try:
                response = await self._http.get(f"{API_URL}{path}", headers=headers)
            except httpx.TransportError as exc:
                if last:
                    raise GitHubError(f"GitHub unreachable ({type(exc).__name__})") from None
                await self._backoff(attempt, path, type(exc).__name__)
                continue
            if response.status_code < 300:
                return response
            if response.status_code == 404:
                raise RepositoryNotFoundError("repository not found or not public")
            wait = _rate_limit_wait(response)
            if wait is not None:
                if last or wait > self._max_wait:
                    raise GitHubError(f"GitHub rate limit reached; retry in {int(wait)} s")
                log.warning("github.rate_limited", path=path, wait_seconds=wait)
                await self._sleep(wait)
                continue
            if response.status_code >= 500 and not last:
                await self._backoff(attempt, path, f"HTTP {response.status_code}")
                continue
            raise GitHubError(f"GitHub request failed with HTTP {response.status_code}")
        raise AssertionError("unreachable")

    async def _backoff(self, attempt: int, path: str, reason: str) -> None:
        delay = float(2 ** (attempt - 1))
        log.warning("github.retry", path=path, reason=reason, delay_seconds=delay)
        await self._sleep(delay)


def _rate_limit_wait(response: httpx.Response) -> float | None:
    """Seconds to wait if the response is a rate-limit rejection, else None."""
    if response.status_code not in (403, 429):
        return None
    if retry_after := response.headers.get("retry-after"):
        return float(retry_after)
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset = float(response.headers.get("x-ratelimit-reset", time.time() + 60))
        return max(reset - time.time(), 1.0)
    return None


def _repository(data: dict[str, Any]) -> Repository:
    return Repository(
        id=int(data["id"]),
        node_id=str(data["node_id"]),
        owner=str(data["owner"]["login"]),
        name=str(data["name"]),
        default_branch=str(data["default_branch"]),
        private=bool(data["private"]),
        archived=bool(data.get("archived", False)),
    )
