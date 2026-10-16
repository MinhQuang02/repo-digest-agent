"""A GitHub API stand-in backed by a throwaway origin repository.

HEAD, comparisons, commit statistics and tags are computed from the origin with
git, so they agree with what the mirror sees. Activity events, pull requests and
releases are scripted by the test.
"""

import json
import re
from datetime import datetime
from typing import Any

import httpx
import respx

from repo_digest.github.client import API_URL
from tests.gitrepo import Origin

REPO_ID = 123


class FakeGitHub:
    def __init__(
        self,
        router: respx.MockRouter,
        origin: Origin,
        *,
        owner: str = "sgl-project",
        name: str = "sglang",
    ) -> None:
        self.origin = origin
        self.owner, self.name = owner, name
        self.events: list[dict[str, Any]] = []  # newest first, as GitHub returns them
        self.pull_requests: dict[str, list[dict[str, Any]]] = {}  # sha -> GraphQL PR nodes
        self.releases: list[dict[str, Any]] = []
        self.compare_override: dict[str, Any] | None = None
        self.compare_status: int | None = None  # an HTTP error for every comparison
        base = f"{API_URL}/repos/{owner}/{name}"
        router.get(f"{API_URL}/repositories/{REPO_ID}").mock(side_effect=self._repository)
        router.get(f"{API_URL}/repos/{owner}/{name}").mock(side_effect=self._repository)
        router.get(url__regex=rf"^{re.escape(base)}/commits/(?P<ref>[^/?]+)$").mock(
            side_effect=self._commit
        )
        router.get(url__startswith=f"{base}/activity").mock(
            side_effect=lambda request: httpx.Response(200, json=self.events)
        )
        router.get(url__regex=rf"^{re.escape(base)}/compare/(?P<a>\w+)\.\.\.(?P<b>\w+)").mock(
            side_effect=self._compare
        )
        router.post(f"{API_URL}/graphql").mock(side_effect=self._graphql)
        router.get(f"{base}/git/matching-refs/tags").mock(side_effect=self._tags)
        router.get(url__regex=rf"^{re.escape(base)}/git/tags/(?P<sha>\w+)$").mock(
            side_effect=self._tag
        )
        router.get(url__startswith=f"{base}/releases").mock(
            side_effect=lambda request: httpx.Response(200, json=self.releases)
        )

    @property
    def branch(self) -> str:
        return self.origin.branch

    # Scripting helpers

    def event(self, before: str, after: str, at: datetime, kind: str = "push") -> None:
        self.events.insert(
            0,
            {
                "id": len(self.events) + 1,
                "before": before,
                "after": after,
                "ref": f"refs/heads/{self.branch}",
                "timestamp": at.isoformat().replace("+00:00", "Z"),
                "activity_type": kind,
                "actor": {"login": "alice"},
            },
        )

    def pull_request(self, number: int, *shas: str, merge_commit: str | None = None) -> None:
        node = {
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/{self.owner}/{self.name}/pull/{number}",
            "body": "",
            "mergedAt": "2026-10-15T00:00:00Z",
            "baseRefName": self.branch,
            "mergeCommit": {"oid": merge_commit or shas[-1]},
            "commits": {"totalCount": len(shas)},
            "labels": {"nodes": []},
        }
        for sha in shas:
            self.pull_requests.setdefault(sha, []).append(node)

    def release(self, release_id: int, tag: str, published_at: datetime) -> None:
        self.releases.insert(
            0,
            {
                "id": release_id,
                "tag_name": tag,
                "name": tag,
                "html_url": f"https://github.com/{self.owner}/{self.name}/releases/tag/{tag}",
                "draft": False,
                "prerelease": False,
                "published_at": published_at.isoformat().replace("+00:00", "Z"),
            },
        )

    # Routes

    def _repository(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": REPO_ID,
                "node_id": "R_123",
                "name": self.name,
                "owner": {"login": self.owner},
                "default_branch": self.branch,
                "private": False,
                "archived": False,
            },
        )

    def _commit(self, request: httpx.Request, ref: str) -> httpx.Response:
        return httpx.Response(200, text=self.origin.head(ref) + "\n")

    def _compare(self, request: httpx.Request, a: str, b: str) -> httpx.Response:
        if self.compare_status is not None:
            return httpx.Response(self.compare_status, json={"message": "Not Found"})
        if self.compare_override is not None:
            return httpx.Response(200, json=self.compare_override)
        ahead = int(self.origin.git("rev-list", "--count", b, f"^{a}"))
        behind = int(self.origin.git("rev-list", "--count", a, f"^{b}"))
        commits = self.origin.git("rev-list", "--reverse", b, f"^{a}").split()
        status = "identical" if not ahead and not behind else "ahead" if not behind else "diverged"
        return httpx.Response(
            200,
            json={
                "status": status,
                "ahead_by": ahead,
                "behind_by": behind,
                "commits": [{"sha": sha} for sha in commits],
            },
        )

    def _graphql(self, request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        repository = {}
        for alias, sha in re.findall(r'(c\d+): object\(oid: "([0-9a-f]{40})"\)', query):
            parent = self.origin.git("rev-list", "--parents", "-n", "1", sha).split()[1:2]
            numstat = (
                self.origin.git("diff", "--numstat", "-M", parent[0], sha)
                if parent
                else self.origin.git(
                    "diff-tree", "-r", "--numstat", "--root", "--no-commit-id", sha
                )
            ).splitlines()
            rows = [line.split("\t") for line in numstat if line]
            repository[alias] = {
                "oid": sha,
                "additions": sum(int(r[0]) for r in rows if r[0] != "-"),
                "deletions": sum(int(r[1]) for r in rows if r[1] != "-"),
                "changedFilesIfAvailable": len(rows),
                "associatedPullRequests": {"nodes": self.pull_requests.get(sha, [])},
            }
        return httpx.Response(200, json={"data": {"repository": repository}})

    def _tags(self, request: httpx.Request) -> httpx.Response:
        refs = self.origin.git(
            "for-each-ref", "--format=%(refname) %(objectname) %(objecttype)", "refs/tags"
        ).splitlines()
        return httpx.Response(
            200,
            json=[
                {"ref": ref, "object": {"sha": sha, "type": kind}}
                for ref, sha, kind in (line.split() for line in refs)
            ],
        )

    def _tag(self, request: httpx.Request, sha: str) -> httpx.Response:
        target = self.origin.git("rev-parse", f"{sha}^{{commit}}")
        return httpx.Response(200, json={"object": {"sha": target, "type": "commit"}})
