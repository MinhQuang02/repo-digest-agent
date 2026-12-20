"""Live GitHub tools (architecture §13.2): issues, pull requests, discussions, CI,
releases, current files and commits newer than the last sync.

Every request is built by code from a repository of the group's scope; the model
supplies only numbers, queries, paths and refs, which are checked. A search query
loses any qualifier that could reach another repository, and results from other
repositories are dropped. Each question has a request budget, and the tools refuse
when the account's remaining quota falls under a reserve kept for the hourly sync.
"""

import base64
import re
from typing import Any, Literal
from urllib.parse import quote

from pydantic_ai import RunContext

from repo_digest.chat import messages
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.scope import RepoScope
from repo_digest.chat.tools.common import Refusal, clip, run_tool, when
from repo_digest.github.client import NotFoundError

# Qualifiers that would search other repositories; the scope adds its own repo:.
_SCOPE_QUALIFIERS = re.compile(r"(?<!\S)-?(?:repo|org|user|owner):\S*", re.IGNORECASE)
_PATH = re.compile(r"[^\x00-\x1f]{1,400}")
_REF = re.compile(r"[\w./-]{1,100}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?Z?)?")
MAX_FILE_LINES = 800
BODY_LIMIT = 6000
COMMENT_LIMIT = 1500


async def github_get(
    deps: ChatDeps, path: str, params: dict[str, Any] | None = None, *, resource: str = "core"
) -> Any:
    """One request of the question's GitHub budget. A repository path must stay in that
    repository: a redirect elsewhere (a transferred issue) is refused."""
    spend_github(deps, resource)
    lowered = path.lower()
    within: tuple[str, ...] = ()
    for repo in deps.scope.repos:
        prefix = base(repo).lower()
        if lowered == prefix or lowered.startswith(prefix + "/"):
            within = (base(repo), f"/repositories/{repo.repo_id}")  # renamed: by id
    return await deps.runtime.github.get_json(path, params=params, within=within)


def spend_github(deps: ChatDeps, resource: str = "core") -> None:
    config = deps.runtime.settings
    if deps.github_used >= config.chat_github_requests_per_question:
        raise Refusal(
            f"this question's GitHub budget ({config.chat_github_requests_per_question} "
            "requests) is used up: answer from what you have, or from local data"
        )
    remaining = deps.runtime.github.rate_remaining.get(resource)
    reserve = config.chat_github_quota_reserve if resource in ("core", "graphql") else 2
    if remaining is not None and remaining < reserve:
        raise Refusal(
            f"GitHub's {resource} quota is low and kept for the hourly sync: use local data "
            "(digests, the code snapshot, git history) instead"
        )
    deps.github_used += 1


def _url(item: dict[str, Any], key: str) -> str:
    return str(item.get(key, "")).lower()


def base(repo: RepoScope) -> str:
    return f"/repos/{repo.owner}/{repo.name}"


def stamp(deps: ChatDeps) -> str:
    return f"(GitHub, fetched {when(deps.now(), deps.timezone, deps.now())})"


async def github_search(
    ctx: RunContext[ChatDeps],
    query: str,
    kind: Literal["issue", "pr"] = "issue",
    state: Literal["open", "closed"] | None = None,
    repo: str | None = None,
) -> str:
    """Search the repository's issues or pull requests on GitHub (title, body and comments),
    newest activity first."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        terms = " ".join(_SCOPE_QUALIFIERS.sub(" ", query).split())[:200]
        q = f"repo:{target.full_name} is:{kind}" + (f" is:{state}" if state else "") + f" {terms}"
        data = await github_get(
            deps, "/search/issues", {"q": q, "per_page": 15, "sort": "updated"}, resource="search"
        )
        own = f"/repos/{target.full_name}".lower()
        items = [
            i
            for i in data.get("items", [])
            if str(i.get("repository_url", "")).lower().endswith(own)
        ]
        lines = [f"{stamp(deps)} {data.get('total_count', 0)} results for {q!r}:"]
        for item in items:
            lines.append(
                f"- #{item['number']} [{item['state']}] {clip(item['title'], 140)} "
                f"(by {(item.get('user') or {}).get('login')}, updated {item['updated_at'][:10]}, "
                f"{item.get('comments', 0)} comments)"
            )
        return "\n".join(lines)

    return await run_tool(ctx, repo, messages.ACTIVITY_GITHUB, body)


async def github_issue(
    ctx: RunContext[ChatDeps], number: int, page: int = 1, repo: str | None = None
) -> str:
    """An issue or pull request with its body, labels and state, and a page of its comments
    (30 per page)."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        issue = await github_get(deps, f"{base(target)}/issues/{int(number)}")
        lines = [
            f"{stamp(deps)} {'Pull request' if issue.get('pull_request') else 'Issue'} "
            f"#{issue['number']}: {issue['title']}",
            f"State: {issue['state']}"
            + (f" ({issue['state_reason']})" if issue.get("state_reason") else "")
            + f"; by {(issue.get('user') or {}).get('login')}, opened {issue['created_at']}"
            + (f", closed {issue['closed_at']}" if issue.get("closed_at") else ""),
            f"Labels: {', '.join(label['name'] for label in issue.get('labels', [])) or '-'}",
            f"URL: {issue['html_url']}",
            f"Body:\n{clip(issue.get('body') or '(empty)', BODY_LIMIT)}",
        ]
        total = int(issue.get("comments", 0))
        if total:
            comments = await github_get(
                deps,
                f"{base(target)}/issues/{int(number)}/comments",
                {"per_page": 30, "page": max(1, page)},
            )
            lines.append(f"Comments (page {max(1, page)}, {total} in all):")
            for c in comments:
                lines.append(
                    f"- {(c.get('user') or {}).get('login')} at {c['created_at']}:\n"
                    f"{clip(c.get('body') or '', COMMENT_LIMIT)}"
                )
        return "\n".join(lines)

    return await run_tool(ctx, repo, messages.ACTIVITY_GITHUB, body)


async def github_pull(
    ctx: RunContext[ChatDeps],
    number: int,
    part: Literal["overview", "files", "reviews", "review_comments", "commits", "checks"] = (
        "overview"
    ),
    page: int = 1,
    repo: str | None = None,
) -> str:
    """A pull request on GitHub: overview (state, branches, size, merge), changed files,
    reviews, review comments, commits, or CI check runs of its head commit."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        path = f"{base(target)}/pulls/{int(number)}"
        page_params = {"per_page": 50, "page": max(1, page)}
        if part == "overview":
            pr = await github_get(deps, path)
            return "\n".join(
                [
                    f"{stamp(deps)} Pull request #{pr['number']}: {pr['title']}",
                    f"State: {pr['state']}, merged: {pr.get('merged')}, draft: {pr.get('draft')}; "
                    f"by {(pr.get('user') or {}).get('login')}; {pr['head']['label']} → "
                    f"{pr['base']['ref']}",
                    f"Opened {pr['created_at']}, merged {pr.get('merged_at')}, closed "
                    f"{pr.get('closed_at')}; merge commit {pr.get('merge_commit_sha')}",
                    f"Size: {pr.get('commits')} commits, {pr.get('changed_files')} files, "
                    f"+{pr.get('additions')} -{pr.get('deletions')}; "
                    f"{pr.get('comments', 0)} comments, "
                    f"{pr.get('review_comments', 0)} review comments",
                    f"URL: {pr['html_url']}",
                    f"Body:\n{clip(pr.get('body') or '(empty)', BODY_LIMIT)}",
                ]
            )
        if part == "files":
            files = await github_get(deps, f"{path}/files", page_params)
            return f"{stamp(deps)} Files of #{number} (page {page}):\n" + "\n".join(
                f"- {f['filename']} [{f['status']}, +{f['additions']} -{f['deletions']}]"
                for f in files
            )
        if part == "reviews":
            reviews = await github_get(deps, f"{path}/reviews", page_params)
            return f"{stamp(deps)} Reviews of #{number}:\n" + "\n".join(
                f"- {(r.get('user') or {}).get('login')} {r['state']} at {r.get('submitted_at')}: "
                f"{clip(r.get('body') or '', COMMENT_LIMIT)}"
                for r in reviews
            )
        if part == "review_comments":
            comments = await github_get(deps, f"{path}/comments", page_params)
            return f"{stamp(deps)} Review comments of #{number} (page {page}):\n" + "\n".join(
                f"- {(c.get('user') or {}).get('login')} on {c.get('path')}:{c.get('line')}: "
                f"{clip(c.get('body') or '', COMMENT_LIMIT)}"
                for c in comments
            )
        if part == "commits":
            commits = await github_get(deps, f"{path}/commits", page_params)
            return f"{stamp(deps)} Commits of #{number}:\n" + "\n".join(
                f"- {c['sha'][:10]} {clip(c['commit']['message'].splitlines()[0], 120)} "
                f"({(c.get('author') or {}).get('login') or c['commit']['author']['name']})"
                for c in commits
            )
        pr = await github_get(deps, path)
        runs = await github_get(
            deps, f"{base(target)}/commits/{pr['head']['sha']}/check-runs", {"per_page": 50}
        )
        return f"{stamp(deps)} Checks of #{number} at {pr['head']['sha'][:10]}:\n" + "\n".join(
            f"- {r['name']}: {r['status']}, {r.get('conclusion')}"
            for r in runs.get("check_runs", [])
        )

    return await run_tool(ctx, repo, messages.ACTIVITY_GITHUB, body)


async def github_list(
    ctx: RunContext[ChatDeps],
    what: Literal["pulls", "issues", "releases", "tags", "workflow_runs", "contributors"],
    state: Literal["open", "closed", "all"] = "open",
    page: int = 1,
    repo: str | None = None,
) -> str:
    """Lists from GitHub: pull requests or issues (by state, newest first), releases, tags,
    recent workflow (CI) runs of the default branch, or top contributors."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        params: dict[str, Any] = {"per_page": 30, "page": max(1, page)}
        head = f"{stamp(deps)} {what} of {target.full_name} (page {max(1, page)}):"
        if what in ("pulls", "issues"):
            params |= {"state": state, "sort": "updated", "direction": "desc"}
            rows = await github_get(deps, f"{base(target)}/{what}", params)
            if what == "issues":
                rows = [r for r in rows if not r.get("pull_request")]
            return (
                head
                + "\n"
                + "\n".join(
                    f"- #{r['number']} [{r['state']}] {clip(r['title'], 140)} "
                    f"(by {(r.get('user') or {}).get('login')}, updated {r['updated_at'][:10]})"
                    for r in rows
                )
            )
        if what == "releases":
            rows = await github_get(deps, f"{base(target)}/releases", params)
            return (
                head
                + "\n"
                + "\n".join(
                    f"- {r['tag_name']} {clip(r.get('name') or '', 80)} (published "
                    f"{(r.get('published_at') or '')[:10]}"
                    f"{', prerelease' if r.get('prerelease') else ''})"
                    f"\n  {clip(r.get('body') or '', 600)}"
                    for r in rows
                )
            )
        if what == "tags":
            rows = await github_get(deps, f"{base(target)}/tags", params)
            return (
                head + "\n" + "\n".join(f"- {r['name']} → {r['commit']['sha'][:10]}" for r in rows)
            )
        if what == "workflow_runs":
            params |= {"branch": target.default_branch}
            data = await github_get(deps, f"{base(target)}/actions/runs", params)
            return (
                head
                + "\n"
                + "\n".join(
                    f"- {r['name']}: {r['status']}, {r.get('conclusion')} at {r['created_at']} "
                    f"({r['head_sha'][:10]}, {r.get('event')})"
                    for r in data.get("workflow_runs", [])
                )
            )
        rows = await github_get(deps, f"{base(target)}/contributors", params)
        return (
            head + "\n" + "\n".join(f"- {r['login']}: {r['contributions']} commits" for r in rows)
        )

    return await run_tool(ctx, repo, messages.ACTIVITY_GITHUB, body)


async def github_file(
    ctx: RunContext[ChatDeps],
    path: str,
    ref: str | None = None,
    start: int = 1,
    end: int | None = None,
    repo: str | None = None,
) -> str:
    """A file as it is now on GitHub (default branch, or ``ref``: a branch, tag or SHA), lines
    start..end, at most 800: for code newer than the synced snapshot."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        clean = path.strip().lstrip("/")
        if not _PATH.fullmatch(clean) or ".." in clean.split("/"):
            raise Refusal(f"invalid path {path!r}")
        if ref and (not _REF.fullmatch(ref) or ".." in ref):
            raise Refusal(f"invalid ref {ref!r}")
        params = {"ref": ref} if ref else None
        data = await github_get(deps, f"{base(target)}/contents/{quote(clean)}", params)
        if isinstance(data, list):
            return f"{stamp(deps)} {clean} is a directory:\n" + "\n".join(
                f"- {e['path']}{'/' if e['type'] == 'dir' else ''}" for e in data
            )
        if data.get("encoding") != "base64":
            raise Refusal(f"{clean} is too large or not a regular file")
        raw = base64.b64decode(data.get("content") or "")
        if b"\0" in raw[:8192]:
            return f"{stamp(deps)} {clean} is a binary file ({len(raw)} bytes)"
        lines = raw.decode(errors="replace").splitlines()
        first = max(start, 1)
        last = min(end or len(lines), len(lines), first + MAX_FILE_LINES - 1)
        numbered = "\n".join(f"{n}\t{lines[n - 1]}" for n in range(first, last + 1))
        return (
            f"{stamp(deps)} {clean} at {ref or target.default_branch} "
            f"(blob {str(data.get('sha'))[:10]}), lines {first}-{last} of {len(lines)}\n{numbered}"
        )

    return await run_tool(ctx, repo, messages.ACTIVITY_GITHUB, body)


async def github_commits(
    ctx: RunContext[ChatDeps],
    since: str | None = None,
    path: str | None = None,
    author: str | None = None,
    repo: str | None = None,
) -> str:
    """Commits of the default branch on GitHub now, newest first (30): for what landed after
    the last hourly sync. ``since`` is a date (YYYY-MM-DD)."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        params: dict[str, Any] = {"sha": target.default_branch, "per_page": 30}
        if since:
            if not _DATE.fullmatch(since):
                raise Refusal("since must be a date such as 2026-10-15")
            params["since"] = since if "T" in since else f"{since}T00:00:00Z"
        if path:
            if not _PATH.fullmatch(path) or ".." in path.split("/"):
                raise Refusal(f"invalid path {path!r}")
            params["path"] = path.strip().lstrip("/")
        if author:
            params["author"] = author[:100]
        try:
            rows = await github_get(deps, f"{base(target)}/commits", params)
        except NotFoundError:
            raise Refusal("no such branch, path or author") from None
        return f"{stamp(deps)} Commits of {target.default_branch}:\n" + "\n".join(
            f"- {c['sha'][:10]} {c['commit']['author']['date'][:16]} "
            f"{(c.get('author') or {}).get('login') or c['commit']['author']['name']}: "
            f"{clip(c['commit']['message'].splitlines()[0], 120)}"
            for c in rows
        )

    return await run_tool(ctx, repo, messages.ACTIVITY_GITHUB, body)


async def github_checks(
    ctx: RunContext[ChatDeps], ref: str | None = None, repo: str | None = None
) -> str:
    """The CI checks of a commit on GitHub (default: the default branch's HEAD): each check
    run's conclusion and, for the failed ones, their summary and first annotations (file,
    line, message): for why CI is red."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        commit = ref or target.default_branch
        if not _REF.fullmatch(commit) or ".." in commit:
            raise Refusal(f"invalid ref {ref!r}")
        try:
            data = await github_get(
                deps, f"{base(target)}/commits/{quote(commit, safe='')}/check-runs",
                {"per_page": 50},
            )  # fmt: skip
        except NotFoundError:
            raise Refusal(f"no commit, branch or tag {commit!r}") from None
        runs = list(data.get("check_runs") or [])
        if not runs:
            return f"{stamp(deps)} {commit} has no check runs (no CI, or CI not reported yet)."
        lines = [f"{stamp(deps)} Check runs of {commit} ({len(runs)}):"]
        failed = 0
        for run in runs:
            conclusion = run.get("conclusion") or run.get("status")
            line = f"- {run.get('name')}: {conclusion}"
            if run.get("html_url"):
                line += f" ({run['html_url']})"
            lines.append(line)
            if conclusion not in ("failure", "timed_out", "startup_failure") or failed >= 3:
                continue
            failed += 1
            output = run.get("output") or {}
            if output.get("title") or output.get("summary"):
                lines.append(f"  {clip(str(output.get('title') or ''), 200)}: "
                             f"{clip(str(output.get('summary') or ''), 600)}")  # fmt: skip
            if run.get("id") and (output.get("annotations_count") or 0) > 0:
                try:
                    notes = await github_get(
                        deps, f"{base(target)}/check-runs/{int(run['id'])}/annotations",
                        {"per_page": 10},
                    )  # fmt: skip
                except NotFoundError:
                    notes = []
                lines += [
                    f"  {n.get('path')}:{n.get('start_line')}: {n.get('annotation_level')} "
                    f"{clip(str(n.get('message') or ''), 300)}"
                    for n in notes
                ]
        return "\n".join(lines)

    return await run_tool(ctx, repo, messages.ACTIVITY_GITHUB, body)
