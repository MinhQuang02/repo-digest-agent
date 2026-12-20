"""GitHub REST and GraphQL client (architecture §6.2 to §6.7).

Every request of the process goes through one client, which acts as the
process-wide queue: at most ``concurrency`` requests in flight, and when GitHub
rate-limits one request (403/429 with ``retry-after``, or an exhausted rate limit)
the whole queue waits as instructed (up to ``max_wait``). 5xx and network errors
back off exponentially. Renamed repositories are followed through their 301
redirects. "Anything new?" reads are conditional (ETag): a ``304`` costs no quota.
A GraphQL response carrying ``errors`` is a failure; partial data is never used.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
import structlog

API_URL = "https://api.github.com"
_REPO_URL = re.compile(
    r"^(?:https?://(?:www\.)?github\.com/)?([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$"
)
_SHA = re.compile(r"[0-9a-f]{40}")
GRAPHQL_BATCH = 25  # commits per associatedPullRequests query (P0 report §5)

log = structlog.get_logger(__name__)


class GitHubError(Exception):
    """A GitHub request failed; the message is safe to show to users. `detail` is
    GitHub's own explanation, when its answer had one ("Dependabot alerts are disabled
    for this repository.")."""

    def __init__(self, message: str, status: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


class NotFoundError(GitHubError):
    """The resource does not exist or is not accessible."""


class RepositoryNotFoundError(NotFoundError):
    """The repository does not exist or the token cannot read it."""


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


@dataclass(frozen=True)
class Comparison:
    """``compare/{base}...{head}``: commits only in head (ahead) and only in base (behind)."""

    status: str
    ahead_by: int
    behind_by: int


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    url: str
    body: str
    labels: tuple[str, ...]
    merged_at: str
    merge_commit: str | None
    commit_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "url": self.url,
            "body": self.body,
            "labels": list(self.labels),
            "merged_at": self.merged_at,
            "merge_commit": self.merge_commit,
            "commit_count": self.commit_count,
        }


@dataclass(frozen=True)
class CommitFacts:
    """GitHub's view of one commit: its statistics and the pull requests that merged it."""

    sha: str
    additions: int
    deletions: int
    changed_files: int | None  # null for very large commits
    pull_requests: tuple[PullRequest, ...]


_COMMIT_FIELDS = """
  oid additions deletions changedFilesIfAvailable
  associatedPullRequests(first: 5) {
    nodes {
      number title url body mergedAt baseRefName
      mergeCommit { oid }
      commits { totalCount }
      labels(first: 20) { nodes { name } }
    }
  }
"""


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
        concurrency: int = 4,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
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
        self._clock = clock
        self._slots = asyncio.Semaphore(concurrency)
        self._paused_until = 0.0
        self._etags: dict[str, tuple[str, Any]] = {}
        self.requests = 0  # requests sent, for run statistics
        # Requests left in the current window per resource (core, search, graphql),
        # from the last response's headers; the chat tools keep a reserve for the sync.
        self.rate_remaining: dict[str, int] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    # Repository metadata

    async def get_repository(self, owner: str, name: str) -> Repository:
        response = await self._get(
            f"/repos/{owner}/{name}", not_found=RepositoryNotFoundError, what="repository"
        )
        return _repository(response.json())

    async def get_repository_by_id(self, repo_id: int) -> Repository:
        """By numeric id: keeps working after the repository is renamed or moved."""
        response = await self._get(
            f"/repositories/{repo_id}", not_found=RepositoryNotFoundError, what="repository"
        )
        return _repository(response.json())

    async def get_branch_head(self, owner: str, name: str, branch: str) -> str:
        response = await self._get(
            f"/repos/{owner}/{name}/commits/{branch}",
            accept="application/vnd.github.sha",
            not_found=RepositoryNotFoundError,
            what="repository",
        )
        return response.text.strip()

    async def poll_branch_head(
        self, owner: str, name: str, branch: str, *, scope: str = ""
    ) -> tuple[str, bool]:
        """HEAD of a branch and whether it may have changed since the last poll in ``scope``."""
        head, changed = await self._get_cached(
            f"/repos/{owner}/{name}/commits/{branch}",
            scope=scope,
            accept="application/vnd.github.sha",
            parse=lambda r: r.text.strip(),
        )
        return str(head), changed

    # Activity, comparisons and commits

    async def list_activity(
        self, owner: str, name: str, branch: str, *, since: datetime
    ) -> list[dict[str, Any]]:
        """Activity events of a branch, newest first, back to at least ``since``.

        Paging stops after the first page that reaches an event older than
        ``since``, so the result overlaps what an earlier read already stored.
        """
        url: str | None = f"/repos/{owner}/{name}/activity"
        params: dict[str, Any] | None = {"ref": branch, "direction": "desc", "per_page": 100}
        events: list[dict[str, Any]] = []
        while url:
            response = await self._get(url, params=params, what="activity")
            page = response.json()
            events.extend(page)
            if not page or _parse_time(page[-1]["timestamp"]) < since:
                break
            url, params = response.links.get("next", {}).get("url"), None
        return events

    async def compare(self, owner: str, name: str, base: str, head: str) -> Comparison:
        response = await self._get(
            f"/repos/{owner}/{name}/compare/{base}...{head}",
            params={"per_page": 1},
            what="comparison",
        )
        data = response.json()
        return Comparison(
            status=str(data["status"]),
            ahead_by=int(data["ahead_by"]),
            behind_by=int(data["behind_by"]),
        )

    async def compare_commits(
        self, owner: str, name: str, base: str, head: str, *, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """Commits reachable from head but not from base, oldest first (paginated)."""
        commits: list[dict[str, Any]] = []
        page = 1
        while len(commits) < limit:
            response = await self._get(
                f"/repos/{owner}/{name}/compare/{base}...{head}",
                params={"per_page": 100, "page": page},
                what="comparison",
            )
            chunk = response.json().get("commits", [])
            commits.extend(chunk)
            if len(chunk) < 100:
                break
            page += 1
        return commits[:limit]

    async def get_commit(self, owner: str, name: str, sha: str) -> dict[str, Any]:
        """One commit with its files and patches (used when git cannot fetch it)."""
        response = await self._get(f"/repos/{owner}/{name}/commits/{sha}", what="commit")
        data: dict[str, Any] = response.json()
        return data

    async def commit_facts(
        self, owner: str, name: str, shas: Iterable[str], default_branch: str
    ) -> dict[str, CommitFacts]:
        """Statistics and merged pull requests of commits, in GraphQL batches.

        Only pull requests merged into ``default_branch`` are kept. Commits GitHub
        does not know are missing from the result.
        """
        pending = [sha for sha in dict.fromkeys(shas) if _SHA.fullmatch(sha)]
        facts: dict[str, CommitFacts] = {}
        for start in range(0, len(pending), GRAPHQL_BATCH):
            chunk = pending[start : start + GRAPHQL_BATCH]
            aliases = " ".join(
                f'c{i}: object(oid: "{sha}") {{ ... on Commit {{ {_COMMIT_FIELDS} }} }}'
                for i, sha in enumerate(chunk)
            )
            query = "query($o: String!, $n: String!) { repository(owner: $o, name: $n) { %s } }"
            data = await self.graphql(query % aliases, {"o": owner, "n": name})
            repository = data.get("repository") or {}
            for i, sha in enumerate(chunk):
                node = repository.get(f"c{i}")
                if node:
                    facts[sha] = _commit_facts(node, default_branch)
        return facts

    # Monitors (ADR 0025)

    async def ci_rollups(
        self, owner: str, name: str, branch: str, count: int = 10
    ) -> list[dict[str, Any]]:
        """The newest commits of ``branch``, each with GitHub's rollup of its checks and
        statuses (``None`` for a commit without any), newest first."""
        data = await self.graphql(_CI_QUERY, {"o": owner, "n": name, "b": f"refs/heads/{branch}",
                                              "count": count})  # fmt: skip
        ref = (data.get("repository") or {}).get("ref") or {}
        history = (ref.get("target") or {}).get("history") or {}
        return [node for node in history.get("nodes") or [] if node]

    async def recent_pulls(self, owner: str, name: str, count: int = 50) -> list[dict[str, Any]]:
        """The pull requests updated last, newest first, with labels, author and files."""
        data = await self.graphql(_PULLS_QUERY, {"o": owner, "n": name, "count": count})
        pulls = (data.get("repository") or {}).get("pullRequests") or {}
        return [node for node in pulls.get("nodes") or [] if node]

    # Tags and releases

    async def list_tag_refs(
        self, owner: str, name: str, *, scope: str = ""
    ) -> tuple[list[dict[str, Any]], bool]:
        """All ``refs/tags/*`` (name, object sha and type) and whether they may have changed."""
        refs, changed = await self._get_cached(
            f"/repos/{owner}/{name}/git/matching-refs/tags", scope=scope, parse=lambda r: r.json()
        )
        return list(refs), changed

    async def peel_tag(self, owner: str, name: str, sha: str) -> str:
        """Commit an annotated tag object points to (following nested tags)."""
        for _ in range(5):
            response = await self._get(f"/repos/{owner}/{name}/git/tags/{sha}", what="tag")
            target = response.json()["object"]
            if target["type"] != "tag":
                return str(target["sha"])
            sha = str(target["sha"])
        raise GitHubError("tag nesting too deep")

    async def list_releases(
        self, owner: str, name: str, *, scope: str = ""
    ) -> tuple[list[dict[str, Any]], bool]:
        """All releases and whether they may have changed (ETag on the first page)."""
        path = f"/repos/{owner}/{name}/releases"
        first, changed = await self._get_cached(
            path, scope=scope, params={"per_page": 100}, parse=lambda r: (r.json(), r.links)
        )
        releases, links = list(first[0]), first[1]
        url: str | None = links.get("next", {}).get("url") if changed else None
        while url:
            response = await self._get(url, what="releases")
            releases.extend(response.json())
            url = response.links.get("next", {}).get("url")
        return releases, changed

    # Generic reads (the chat agent's live tools)

    async def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        accept: str | None = None,
        within: tuple[str, ...] = (),
    ) -> Any:
        """A GET under ``/repos/…`` or ``/search/…``; the path is built by the caller.

        With ``within``, a redirect (a transferred issue, say) that ends outside those
        path prefixes is refused as not found.
        """
        response = await self._get(path, params=params, accept=accept)
        final = response.url.path.lower().rstrip("/")
        if within and not any(
            final == prefix.lower() or final.startswith(prefix.lower() + "/") for prefix in within
        ):
            raise NotFoundError(f"{path} moved to {response.url.path}, outside the repository")
        return response.json()

    # GraphQL

    async def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(1, self._max_attempts + 1):
            response = await self._request(
                "POST", "/graphql", json={"query": query, "variables": variables}, what="graphql"
            )
            body = response.json()
            if not body.get("errors"):
                data: dict[str, Any] = body.get("data") or {}
                return data
            kinds = sorted({str(err.get("type", "ERROR")) for err in body["errors"]})
            if attempt == self._max_attempts:
                raise GitHubError(f"GitHub GraphQL errors: {', '.join(kinds)}")
            await self._backoff(attempt, "/graphql", f"GraphQL errors {kinds}")
        raise AssertionError("unreachable")

    # Transport

    async def _get(
        self,
        path: str,
        *,
        accept: str | None = None,
        params: dict[str, Any] | None = None,
        not_found: type[NotFoundError] = NotFoundError,
        what: str = "resource",
    ) -> httpx.Response:
        headers = {"Accept": accept} if accept else None
        return await self._request(
            "GET", path, params=params, headers=headers, not_found=not_found, what=what
        )

    async def _get_cached(
        self,
        path: str,
        *,
        parse: Callable[[httpx.Response], Any],
        scope: str = "",
        accept: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[Any, bool]:
        """GET with If-None-Match; returns the parsed value and whether it may have changed.

        ETags are kept per ``scope`` (a subscription): each consumer sees every change
        once, even when several subscriptions follow the same repository.
        """
        key = f"{scope}|{path}?{sorted((params or {}).items())}|{accept}"
        cached = self._etags.get(key)
        headers = {"Accept": accept} if accept else {}
        if cached:
            headers["If-None-Match"] = cached[0]
        response = await self._request("GET", path, params=params, headers=headers or None)
        if response.status_code == 304 and cached:
            return cached[1], False
        value = parse(response)
        if etag := response.headers.get("etag"):
            self._etags[key] = (etag, value)
        return value, True

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        not_found: type[NotFoundError] = NotFoundError,
        what: str = "resource",
    ) -> httpx.Response:
        url = path if path.startswith("http") else f"{API_URL}{path}"
        name = path.removeprefix(API_URL).split("?")[0]
        waited_until = 0.0  # end of the pause this request already waited out
        for attempt in range(1, self._max_attempts + 1):
            last = attempt == self._max_attempts
            if self._paused_until > waited_until:
                if (remaining := self._paused_until - self._clock()) > 0:
                    await self._sleep(remaining)  # another request hit the rate limit
                waited_until = self._paused_until
            try:
                async with self._slots:
                    self.requests += 1
                    response = await self._http.request(
                        method, url, params=params, headers=headers, json=json
                    )
            except httpx.TransportError as exc:
                if last:
                    raise GitHubError(f"GitHub unreachable ({type(exc).__name__})") from None
                await self._backoff(attempt, name, type(exc).__name__)
                continue
            resource = response.headers.get("x-ratelimit-resource")
            remaining = response.headers.get("x-ratelimit-remaining")
            if resource and remaining and remaining.isdigit():
                self.rate_remaining[resource] = int(remaining)
            if response.status_code < 300 or response.status_code == 304:
                return response
            if response.status_code == 404:
                raise not_found(
                    f"{what} not found or not readable with the GitHub token",
                    404,
                    _github_message(response),
                )
            wait = _rate_limit_wait(response)
            if wait is not None:
                if last or wait > self._max_wait:
                    raise GitHubError(f"GitHub rate limit reached; retry in {int(wait)} s", 429)
                log.warning("github.rate_limited", path=name, wait_seconds=wait)
                self._paused_until = max(self._paused_until, self._clock() + wait)
                await self._sleep(wait)
                waited_until = self._paused_until
                continue
            if response.status_code >= 500 and not last:
                await self._backoff(attempt, name, f"HTTP {response.status_code}")
                continue
            raise GitHubError(
                f"GitHub {what} request failed with HTTP {response.status_code}",
                response.status_code,
                _github_message(response),
            )
        raise AssertionError("unreachable")

    async def _backoff(self, attempt: int, path: str, reason: str) -> None:
        delay = float(2 ** (attempt - 1))
        log.warning("github.retry", path=path, reason=reason, delay_seconds=delay)
        await self._sleep(delay)


def _github_message(response: httpx.Response) -> str | None:
    """The `message` of a GitHub error answer, shortened; None without one."""
    try:
        body = response.json()
    except ValueError:
        return None
    message = body.get("message") if isinstance(body, dict) else None
    if not isinstance(message, str) or not message.strip():
        return None
    return " ".join(message.split())[:160]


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


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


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


def _commit_facts(node: dict[str, Any], default_branch: str) -> CommitFacts:
    prs = []
    for pr in node["associatedPullRequests"]["nodes"]:
        if not pr.get("mergedAt") or pr.get("baseRefName") != default_branch:
            continue
        prs.append(
            PullRequest(
                number=int(pr["number"]),
                title=str(pr["title"]),
                url=str(pr["url"]),
                body=str(pr.get("body") or "")[:20_000],
                labels=tuple(str(label["name"]) for label in pr["labels"]["nodes"]),
                merged_at=str(pr["mergedAt"]),
                merge_commit=(pr.get("mergeCommit") or {}).get("oid"),
                commit_count=int(pr["commits"]["totalCount"]),
            )
        )
    return CommitFacts(
        sha=str(node["oid"]),
        additions=int(node["additions"]),
        deletions=int(node["deletions"]),
        changed_files=node.get("changedFilesIfAvailable"),
        pull_requests=tuple(prs),
    )


_CI_QUERY = """
query($o: String!, $n: String!, $b: String!, $count: Int!) {
  repository(owner: $o, name: $n) {
    ref(qualifiedName: $b) {
      target {
        ... on Commit {
          history(first: $count) {
            nodes {
              oid
              committedDate
              statusCheckRollup {
                state
                contexts(first: 50) {
                  nodes {
                    __typename
                    ... on CheckRun {
                      name
                      conclusion
                      detailsUrl
                      checkSuite { workflowRun { workflow { name } } }
                    }
                    ... on StatusContext { context state targetUrl }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

_PULLS_QUERY = """
query($o: String!, $n: String!, $count: Int!) {
  repository(owner: $o, name: $n) {
    pullRequests(first: $count, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number
        title
        url
        body
        isDraft
        createdAt
        mergedAt
        baseRefName
        author { login }
        labels(first: 20) { nodes { name } }
        files(first: 100) { nodes { path } }
      }
    }
  }
}
"""
