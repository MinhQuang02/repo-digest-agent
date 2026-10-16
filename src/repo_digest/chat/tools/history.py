"""History tools on the read-only mirror, with GitHub as the fallback (plan §8.5).

The mirror holds every commit and tree of the default branch up to the last sync,
and the blobs the sync needed for the diffs of new commits. A diff whose blobs are
missing locally (older history) is read from GitHub's commit or compare API
instead, within the question's GitHub budget. Blame comes from GitHub's GraphQL
API, since the blobless mirror lacks old file versions.
"""

import fnmatch
from typing import Any

from pydantic_ai import RunContext
from sqlalchemy import select

from repo_digest.chat import messages
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.scope import RepoScope
from repo_digest.chat.tools.common import Refusal, clip, run_tool, short, when
from repo_digest.chat.tools.github import base, github_get, spend_github, stamp
from repo_digest.digest.analysis import DIFF_PAGE
from repo_digest.gitmirror.mirror import GitError
from repo_digest.storage.models import CommitDiff, CommitFacts
from repo_digest.tracking import noise

_BLAME = """
query($owner: String!, $name: String!, $expr: String!, $path: String!) {
  repository(owner: $owner, name: $name) {
    object(expression: $expr) {
      ... on Commit {
        blame(path: $path) {
          ranges {
            startingLine endingLine
            commit {
              abbreviatedOid committedDate messageHeadline
              author { name user { login } }
              associatedPullRequests(first: 1) { nodes { number title } }
            }
          }
        }
      }
    }
  }
}
"""


async def git_log(
    ctx: RunContext[ChatDeps],
    repo: str | None = None,
    path: str | None = None,
    since: str | None = None,
    until: str | None = None,
    author: str | None = None,
    grep: str | None = None,
    limit: int = 20,
    skip: int = 0,
) -> str:
    """Commits of the default branch up to the last synced HEAD, newest first, with their
    pull requests when known; filter by path, date (YYYY-MM-DD or '2 weeks ago'), author or
    a message pattern. At most 50 per call; ``skip`` pages back."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        if not target.head_sha:
            raise Refusal(f"{target.full_name} has not been synced yet")
        rows = await deps.runtime.mirror(target.subscription_id).log(
            target.head_sha, path=path, since=since, until=until, author=author, grep=grep,
            limit=min(max(limit, 1), 50), skip=skip,
        )  # fmt: skip
        prs = await _pull_requests(deps, target, [sha for sha, *_ in rows])
        lines = [
            f"Commits of {target.full_name} up to {short(target.head_sha)} (synced "
            f"{when(target.head_observed_at, deps.timezone, deps.now())}):"
        ]
        for sha, name, date, subject in rows:
            pr = f" ({prs[sha]})" if sha in prs else ""
            lines.append(f"- {sha[:10]} {date[:16]} {name}: {clip(subject, 140)}{pr}")
        if not rows:
            lines.append("(no matching commit)")
        return "\n".join(lines)

    return await run_tool(ctx, repo, messages.ACTIVITY_HISTORY, body)


async def show_commit(ctx: RunContext[ChatDeps], sha: str, repo: str | None = None) -> str:
    """One commit: full message, author, dates, parents, changed files with line counts and
    the pull request that merged it."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        mirror = deps.runtime.mirror(target.subscription_id)
        full = await mirror.resolve(sha.strip().lower())
        if full is None:
            return await _commit_from_github(deps, target, sha.strip())
        info = (await mirror.commits([full]))[full]
        message = await mirror.message(full)
        async with deps.db() as session:
            diff = await session.get(CommitDiff, (target.subscription_id, full))
        if diff is not None:
            files = [
                f"- {f['path']} [{f['status']}, "
                + ("binary" if f["additions"] is None else f"+{f['additions']} -{f['deletions']}")
                + (f", {f['noise']}" if f.get("noise") else "")
                + "]"
                for f in diff.files[:150]
            ]
        else:
            files = [f"- {line}" for line in (await mirror.name_status(full))[:150]]
        in_branch = await mirror.is_ancestor(full, target.head_sha) if target.head_sha else None
        prs = await _pull_requests(deps, target, [full])
        return "\n".join(
            [
                f"Commit {full} of {target.full_name}",
                f"Author: {info.author_name}, {info.authored_at.isoformat()}; committed "
                f"{info.committed_at.isoformat()}",
                f"Parents: {', '.join(p[:10] for p in info.parents) or '(root)'}",
                f"On the default branch up to the synced HEAD: {in_branch}",
                f"Pull request: {prs.get(full, 'none known')}",
                f"Message:\n{clip(message, 4000)}",
                f"Files ({len(files)}{'+' if len(files) >= 150 else ''}):",
                *files,
            ]
        )

    return await run_tool(ctx, repo, messages.ACTIVITY_HISTORY, body)


async def get_diff(
    ctx: RunContext[ChatDeps],
    sha: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    path_glob: str | None = None,
    page: int = 1,
    repo: str | None = None,
) -> str:
    """The unified diff of one commit (``sha``, against its first parent) or of a range
    (``base_sha``..``head_sha``), optionally limited to paths matching a glob, in pages of
    30,000 characters. Lockfiles, generated and vendored files are left out."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        mirror = deps.runtime.mirror(target.subscription_id)
        if sha:
            head = await mirror.resolve(sha.strip().lower())
            if head is None:
                return await _diff_from_github(deps, target, sha.strip(), None, path_glob, page)
            parents = (await mirror.commits([head]))[head].parents
            left = parents[0] if parents else None
        elif base_sha and head_sha:
            left = await mirror.resolve(base_sha.strip().lower())
            head = await mirror.resolve(head_sha.strip().lower())
            if left is None or head is None:
                return await _diff_from_github(
                    deps, target, head_sha.strip(), base_sha.strip(), path_glob, page
                )
        else:
            raise Refusal("give sha, or base_sha and head_sha")
        changes = await mirror.raw_changes(left, head)
        paths = [
            c.path
            for c in changes
            if not c.is_submodule and _wanted(c.path, path_glob)
            and noise.classify(c.path, attributes=(), binary=False, size=None, max_bytes=2**31)
            is None
        ]  # fmt: skip
        if not paths:
            return "No changed file (outside lockfiles, generated and vendored files) matches."
        try:
            text = await mirror.patch(left, head, paths)
        except GitError:  # blobs not in the mirror: older history
            return await _diff_from_github(deps, target, head, left, path_glob, page)
        title = f"Diff of {target.full_name} {short(left)}..{short(head)}"
        return _page(title, text, page)

    return await run_tool(ctx, repo, messages.ACTIVITY_HISTORY, body)


async def blame(
    ctx: RunContext[ChatDeps],
    path: str,
    start: int = 1,
    end: int | None = None,
    repo: str | None = None,
) -> str:
    """Who last changed lines start..end of a file (at the synced HEAD), with the commit,
    date and pull request of each range (GitHub)."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        spend_github(deps, "graphql")
        expression = target.head_sha or target.default_branch
        data = await deps.runtime.github.graphql(
            _BLAME,
            {
                "owner": target.owner,
                "name": target.name,
                "expr": expression,
                "path": path.strip().lstrip("/"),
            },
        )
        obj = (data.get("repository") or {}).get("object") or {}
        ranges = (obj.get("blame") or {}).get("ranges")
        if ranges is None:
            raise Refusal(f"no blame for {path!r} at {short(expression)}")
        last = end or start + 200
        lines = [f"{stamp(deps)} Blame of {path} at {short(expression)}, lines {start}-{last}:"]
        for r in ranges:
            if r["endingLine"] < start or r["startingLine"] > last:
                continue
            c = r["commit"]
            pr = (c.get("associatedPullRequests") or {}).get("nodes") or []
            author = c.get("author") or {}
            who = author.get("user") or {}
            lines.append(
                f"- lines {r['startingLine']}-{r['endingLine']}: {c['abbreviatedOid']} "
                f"{c['committedDate'][:10]} {who.get('login') or author.get('name')}"
                f": {clip(c['messageHeadline'], 100)}" + (f" (#{pr[0]['number']})" if pr else "")
            )
        return "\n".join(lines)

    return await run_tool(ctx, repo, messages.ACTIVITY_HISTORY, body)


async def _pull_requests(deps: ChatDeps, repo: RepoScope, shas: list[str]) -> dict[str, str]:
    if not shas:
        return {}
    async with deps.db() as session:
        rows = await session.scalars(
            select(CommitFacts).where(
                CommitFacts.subscription_id == repo.subscription_id, CommitFacts.sha.in_(shas)
            )
        )
        return {
            row.sha: f"#{row.pull_requests[0]['number']} {clip(row.pull_requests[0]['title'], 80)}"
            for row in rows
            if row.pull_requests
        }


async def _commit_from_github(deps: ChatDeps, repo: RepoScope, sha: str) -> str:
    if not sha or len(sha) < 7 or not all(c in "0123456789abcdefABCDEF" for c in sha):
        raise Refusal(f"{sha!r} is not a commit SHA")
    data = await github_get(deps, f"{base(repo)}/commits/{sha}")
    commit = data["commit"]
    files = [
        f"- {f['filename']} [{f['status']}, +{f.get('additions', 0)} -{f.get('deletions', 0)}]"
        for f in data.get("files", [])[:150]
    ]
    return "\n".join(
        [
            f"{stamp(deps)} Commit {data['sha']} of {repo.full_name} (not in the synced history: "
            "newer than the last sync, or not on the default branch)",
            f"Author: {commit['author']['name']}, {commit['author']['date']}",
            f"Parents: {', '.join(p['sha'][:10] for p in data.get('parents', []))}",
            f"Message:\n{clip(commit['message'], 4000)}",
            "Files:",
            *files,
        ]
    )


async def _diff_from_github(
    deps: ChatDeps, repo: RepoScope, head: str, left: str | None, glob: str | None, page: int
) -> str:
    for value in (head, left):
        if value is not None and not (
            7 <= len(value) <= 40 and all(c in "0123456789abcdef" for c in value.lower())
        ):
            raise Refusal(f"{value!r} is not a commit SHA")
    path = f"{base(repo)}/compare/{left}...{head}" if left else f"{base(repo)}/commits/{head}"
    data: dict[str, Any] = await github_get(deps, path)
    parts = []
    for f in data.get("files", []):
        name = f["filename"]
        if not _wanted(name, glob) or noise.classify(
            name, attributes=(), binary=False, size=None, max_bytes=2**31
        ):
            continue
        patch = f.get("patch")
        parts.append(f"--- {name} [{f['status']}]\n{patch or '(no textual diff from GitHub)'}\n")
    title = f"{stamp(deps)} Diff of {repo.full_name} {short(left)}..{short(head)}"
    return _page(title, "".join(parts) or "(no matching file)", page)


def _wanted(path: str, glob: str | None) -> bool:
    return (
        not glob or noise.matches_any(path, [glob]) or fnmatch.fnmatch(path, glob) or glob in path
    )


def _page(title: str, text: str, page: int) -> str:
    pages = max(1, -(-len(text) // DIFF_PAGE))
    page = min(max(page, 1), pages)
    return f"{title}, page {page} of {pages}\n{text[(page - 1) * DIFF_PAGE : page * DIFF_PAGE]}"
