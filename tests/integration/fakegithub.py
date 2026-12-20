"""A GitHub API stand-in backed by a throwaway origin repository.

HEAD, comparisons, commit statistics, commits, file contents, blame and tags are
computed from the origin with git, so they agree with what the mirror sees.
Activity events, pull requests, issues (with comments), reviews, check runs and
releases are scripted by the test.
"""

import base64
import json
import re
import subprocess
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
        self.issues: dict[int, dict[str, Any]] = {}  # number -> issue (pull requests too)
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.transferred: dict[int, str] = {}  # issue number -> where GitHub redirects
        self.private = False
        # Monitors (ADR 0025): the default branch's commits with their check rollups
        # (newest first; None for a commit without checks), the pull requests updated
        # last, and security alerts by source (a list, or an HTTP status to answer).
        self.rollups: list[tuple[str, dict[str, Any] | None]] = []
        self.pulls: list[dict[str, Any]] = []
        self.security: dict[str, list[dict[str, Any]] | int] = {}
        base = f"{API_URL}/repos/{owner}/{name}"
        for source, path in SECURITY_PATHS.items():
            router.get(url__regex=rf"^{re.escape(base)}/{path}(\?|$)").mock(
                side_effect=lambda request, source=source: self._security(source)
            )
        router.get(f"{API_URL}/search/issues").mock(side_effect=self._search)
        router.get(url__regex=rf"^{re.escape(base)}/issues/(?P<n>\d+)$").mock(
            side_effect=self._issue
        )
        router.get(url__regex=rf"^{re.escape(base)}/issues/(?P<n>\d+)/comments").mock(
            side_effect=lambda request, n: httpx.Response(200, json=self.comments.get(int(n), []))
        )
        router.get(url__regex=rf"^{re.escape(base)}/pulls/(?P<n>\d+)(?P<part>/\w+)?").mock(
            side_effect=self._pull
        )
        router.get(url__regex=rf"^{re.escape(base)}/(?P<what>issues|pulls)(\?|$)").mock(
            side_effect=self._issue_list
        )
        router.get(url__regex=rf"^{re.escape(base)}/contents/(?P<path>[^?]+)").mock(
            side_effect=self._contents
        )
        router.get(url__regex=rf"^{re.escape(base)}/commits(\?|$)").mock(side_effect=self._commits)
        router.get(url__regex=rf"^{re.escape(base)}/commits/(?P<sha>\w+)/check-runs").mock(
            side_effect=lambda request, sha: httpx.Response(
                200, json={"check_runs": [{"name": "tests", "status": "completed",
                                           "conclusion": "success"}]}
            )
        )  # fmt: skip
        router.get(url__regex=rf"^{re.escape(base)}/(?P<what>tags|contributors|actions/runs)").mock(
            side_effect=self._lists
        )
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
                "private": self.private,
                "archived": False,
            },
        )

    def issue(self, number: int, title: str, *, body: str = "", pull: bool = False) -> None:
        self.issues[number] = {
            "number": number,
            "title": title,
            "body": body,
            "state": "open",
            "state_reason": None,
            "user": {"login": "carol"},
            "labels": [{"name": "bug"}],
            "comments": len(self.comments.get(number, [])),
            "created_at": "2026-10-14T01:00:00Z",
            "updated_at": "2026-10-14T02:00:00Z",
            "closed_at": None,
            "html_url": f"https://github.com/{self.owner}/{self.name}/issues/{number}",
            "repository_url": f"{API_URL}/repos/{self.owner}/{self.name}",
            **({"pull_request": {"url": "u"}} if pull else {}),
        }

    def comment(self, number: int, body: str) -> None:
        self.comments.setdefault(number, []).append(
            {"user": {"login": "dave"}, "created_at": "2026-10-14T03:00:00Z", "body": body}
        )
        if number in self.issues:
            self.issues[number]["comments"] = len(self.comments[number])

    # Routes

    def _commit(self, request: httpx.Request, ref: str) -> httpx.Response:
        try:
            sha = self.origin.git("rev-parse", "--verify", f"{ref}^{{commit}}")
        except subprocess.CalledProcessError:  # unknown to this repository
            return httpx.Response(422, json={"message": "No commit found for SHA"})
        if request.headers.get("accept") == "application/vnd.github.sha":
            return httpx.Response(200, text=sha + "\n")
        parents = self.origin.git("rev-list", "--parents", "-n", "1", sha).split()[1:]
        message = self.origin.git("log", "-1", "--format=%B", sha)
        return httpx.Response(
            200,
            json={
                "sha": sha,
                "parents": [{"sha": p} for p in parents],
                "commit": {
                    "message": message,
                    "author": {"name": "Alice", "date": "2026-10-14T00:00:00Z"},
                },
                "files": self._files(parents[0] if parents else None, sha),
            },
        )

    def _files(self, base: str | None, head: str) -> list[dict[str, Any]]:
        args = ["diff", "--numstat", base, head] if base else [
            "diff-tree", "-r", "--numstat", "--root", "--no-commit-id", head]  # fmt: skip
        files = []
        for line in self.origin.git(*args).splitlines():
            added, deleted, path = line.split("\t")
            patch = self.origin.git("diff", base or "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
                                    head, "--", path)  # fmt: skip
            files.append({"filename": path, "status": "modified", "additions": int(added),
                          "deletions": int(deleted), "patch": patch})  # fmt: skip
        return files

    def _search(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("q", "")
        mine = f"repo:{self.owner}/{self.name}"
        items = [i for i in self.issues.values() if mine in query.split()]
        words = [w for w in query.split() if ":" not in w]
        items = [
            i for i in items if all(w.lower() in (i["title"] + i["body"]).lower() for w in words)
        ]
        return httpx.Response(200, json={"total_count": len(items), "items": items})

    def _issue(self, request: httpx.Request, n: str) -> httpx.Response:
        if int(n) in self.transferred:
            return httpx.Response(301, headers={"Location": self.transferred[int(n)]})
        if int(n) not in self.issues:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=self.issues[int(n)])

    def _pull(self, request: httpx.Request, n: str, part: str | None) -> httpx.Response:
        issue = self.issues.get(int(n))
        if issue is None or "pull_request" not in issue:
            return httpx.Response(404, json={"message": "Not Found"})
        head = self.origin.head()
        if part == "/files":
            return httpx.Response(200, json=self._files(f"{head}~1", head))
        if part == "/reviews":
            return httpx.Response(200, json=self.reviews.get(int(n), []))
        if part in ("/comments", "/commits"):
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json=issue | {
                "merged": True, "draft": False, "head": {"label": "carol:feat", "sha": head},
                "base": {"ref": self.branch}, "merged_at": "2026-10-14T05:00:00Z",
                "merge_commit_sha": head, "commits": 1, "changed_files": 1, "additions": 1,
                "deletions": 0, "review_comments": 0,
            },
        )  # fmt: skip

    def _issue_list(self, request: httpx.Request, what: str) -> httpx.Response:
        rows = [i for i in self.issues.values() if (what == "pulls") == ("pull_request" in i)]
        return httpx.Response(200, json=rows)

    def _contents(self, request: httpx.Request, path: str) -> httpx.Response:
        ref = request.url.params.get("ref") or "HEAD"
        try:
            content = self.origin.git("show", f"{ref}:{path}")
        except Exception:
            return httpx.Response(404, json={"message": "Not Found"})
        data = base64.b64encode((content + "\n").encode()).decode()
        return httpx.Response(
            200, json={"type": "file", "encoding": "base64", "content": data, "sha": "b" * 40}
        )

    def _commits(self, request: httpx.Request) -> httpx.Response:
        log = self.origin.git("log", "-30", "--format=%H%x1f%s%x1f%aI").splitlines()
        rows = []
        for line in log:
            sha, subject, date = line.split("\x1f")
            author = {"name": "Alice", "date": date}
            rows.append(
                {"sha": sha, "author": {"login": "alice"},
                 "commit": {"message": subject, "author": author}}
            )  # fmt: skip
        return httpx.Response(200, json=rows)

    def _lists(self, request: httpx.Request, what: str) -> httpx.Response:
        head = self.origin.head()
        rows: Any = {
            "tags": [{"name": "v1.0", "commit": {"sha": head}}],
            "contributors": [{"login": "alice", "contributions": 12}],
            "actions/runs": {"workflow_runs": [{"name": "CI", "status": "completed",
                                                "conclusion": "success", "head_sha": head,
                                                "created_at": "2026-10-14T00:00:00Z",
                                                "event": "push"}]},
        }[what]  # fmt: skip
        return httpx.Response(200, json=rows)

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
                "files": self._files(a, b),
            },
        )

    def rollup(self, state: str, *failing: str) -> dict[str, Any]:
        """A commit's check rollup: ``state`` (SUCCESS, FAILURE, PENDING), failed runs."""
        runs = [{"__typename": "CheckRun", "name": name, "conclusion": "FAILURE",
                 "detailsUrl": f"https://github.com/{self.owner}/{self.name}/actions/runs/1",
                 "checkSuite": {"workflowRun": {"workflow": {"name": "CI"}}}}
                for name in failing]  # fmt: skip
        return {"state": state, "contexts": {"nodes": runs}}

    def pull(
        self, number: int, *, title: str = "", files: tuple[str, ...] = (),
        labels: tuple[str, ...] = (), author: str = "alice", created: datetime,
        merged: datetime | None = None,
    ) -> None:  # fmt: skip
        self.pulls.insert(0, {
            "number": number, "title": title or f"PR {number}",
            "url": f"https://github.com/{self.owner}/{self.name}/pull/{number}", "body": "",
            "isDraft": False, "createdAt": _iso(created),
            "mergedAt": _iso(merged) if merged else None, "baseRefName": self.branch,
            "author": {"login": author}, "labels": {"nodes": [{"name": n} for n in labels]},
            "files": {"nodes": [{"path": f} for f in files]},
        })  # fmt: skip

    def _security(self, source: str) -> httpx.Response:
        rows = self.security.get(source, 404)
        if rows == 404:
            return httpx.Response(404, json={"message": "Not Found"})
        if isinstance(rows, int):  # GitHub's answer for a feature the repository turned off
            return httpx.Response(
                rows, json={"message": f"{source} is disabled for this repository."}
            )
        return httpx.Response(200, json=rows)

    def _graphql(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query = body["query"]
        if "blame(path" in query:
            return self._blame(body["variables"])
        if "statusCheckRollup" in query:
            nodes = [{"oid": sha, "committedDate": "2026-10-15T00:00:00Z",
                      "statusCheckRollup": rollup} for sha, rollup in self.rollups]  # fmt: skip
            ref = {"target": {"history": {"nodes": nodes}}}
            return httpx.Response(200, json={"data": {"repository": {"ref": ref}}})
        if "pullRequests(" in query:
            pulls = {"nodes": self.pulls}
            return httpx.Response(200, json={"data": {"repository": {"pullRequests": pulls}}})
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

    def _blame(self, variables: dict[str, Any]) -> httpx.Response:
        if (variables["owner"], variables["name"]) != (self.owner, self.name):
            return httpx.Response(200, json={"data": {"repository": None}})
        lines = self.origin.git("show", f"{variables['expr']}:{variables['path']}").splitlines()
        sha = self.origin.head(variables["expr"])
        commit = {
            "abbreviatedOid": sha[:7], "committedDate": "2026-10-14T00:00:00Z",
            "messageHeadline": self.origin.git("log", "-1", "--format=%s", sha),
            "author": {"name": "Alice", "user": {"login": "alice"}},
            "associatedPullRequests": {"nodes": [{"number": 1, "title": "PR 1"}]},
        }  # fmt: skip
        ranges = [{"startingLine": 1, "endingLine": max(1, len(lines)), "commit": commit}]
        blame = {"object": {"blame": {"ranges": ranges}}}
        return httpx.Response(200, json={"data": {"repository": blame}})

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


SECURITY_PATHS = {
    "dependabot": "dependabot/alerts",
    "code_scanning": "code-scanning/alerts",
    "secret_scanning": "secret-scanning/alerts",
    "advisory": "security-advisories",
}


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def _text(issue: dict[str, Any]) -> str:
    return str(issue["title"] + issue["body"]).lower()
