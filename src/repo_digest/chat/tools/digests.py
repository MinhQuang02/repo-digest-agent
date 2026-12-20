"""Tools on the group's own data: schedules, digests, analyses, pending changes.

Everything here is read from Postgres (through the group's row-level security)
and the read-only mirrors: no model call, no GitHub request.
"""

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from pydantic_ai import RunContext
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.chat import messages
from repo_digest.chat.db import scoped
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.render import to_plain
from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.scope import RepoScope
from repo_digest.chat.tools.common import Refusal, clip, run_group_tool, run_tool, short, when
from repo_digest.digest.groups import ChangeGroup, load_groups
from repo_digest.gitmirror.mirror import GitError
from repo_digest.storage.models import (
    Checkpoint,
    CommitDiff,
    CommitFacts,
    Delivery,
    Digest,
    GroupAnalysis,
    Job,
    JobKind,
    JobState,
)
from repo_digest.telegram.render import FOLD_ORDER
from repo_digest.tracking import groups as grouping
from repo_digest.tracking import noise

MAX_PENDING_COMMITS = 400
MAX_GROUPS_SHOWN = 40
_REF = re.compile(r"^(?:#|pr-|pr\s*)?(\d{1,7})$", re.IGNORECASE)
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_GROUPS = (
    "SELECT d.id, g->>'key' FROM digests d, jsonb_array_elements(d.report->'groups') g "
    "WHERE d.subscription_id = :sub"
)
# Job errors as members may read them; the raw error stays in the admin channel.
_SAFE_ERRORS = (
    ("DigestHeldError", "held: the cross-check with GitHub did not pass yet (retried)"),
    ("ModelDownError", "the analysis model was not responding (retried)"),
    ("analysis failed", "some change analyses failed and are being retried"),
    ("TelegramError", "sending to Telegram failed (retried)"),
    ("GitHubError", "GitHub could not be reached (retried)"),
    ("GitError", "reading the repository failed (retried)"),
)


async def list_repos(ctx: RunContext[ChatDeps]) -> str:
    """The group's repositories: status, schedule, next and last digest, the last commit
    reported, the last hourly sync and the commits not reported yet, the guide version and
    the code snapshot the code tools read."""

    async def body() -> str:
        deps = ctx.deps
        blocks = [f"Now: {when(deps.now(), deps.timezone, deps.now())}"]
        for repo in deps.scope.repos:
            blocks.append(await _repo_card(deps, repo))
        return "\n\n".join(blocks)

    return await run_group_tool(ctx, messages.ACTIVITY_DIGESTS, body)


async def digest_status(ctx: RunContext[ChatDeps], repo: str | None = None) -> str:
    """Where a repository's digest stands now: the schedule, today's digest (job state,
    attempt, next retry, analyses done, messages sent, why it is late or held), the last
    sync and how many commits wait for the next digest."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        now, tz = deps.now(), target.timezone
        lines = [await _repo_card(deps, target), ""]
        async with deps.db(target) as session:
            digest = await session.scalar(
                select(Digest)
                .where(Digest.subscription_id == target.subscription_id)
                .order_by(Digest.id.desc())
                .limit(1)
            )
            jobs = list(
                await session.scalars(
                    select(Job)
                    .where(
                        Job.subscription_id == target.subscription_id,
                        (Job.kind != JobKind.SYNC) | Job.state.in_([JobState.RUNNING]),
                    )
                    .order_by(Job.id.desc())
                    .limit(4)
                )
            )
            if digest is not None:
                analysed = await session.scalar(
                    select(func.count())
                    .select_from(GroupAnalysis)
                    .where(GroupAnalysis.digest_id == digest.id)
                )
                deliveries = list(
                    await session.scalars(select(Delivery).where(Delivery.digest_id == digest.id))
                )
        if digest is None:
            lines.append("No digest has been made yet.")
        else:
            groups = digest.report.get("groups") or []
            to_analyse = sum(1 for g in groups if not g.get("prefilter"))
            sent = sum(1 for d in deliveries if d.message_id is not None)
            lines.append(
                f"Latest digest #{digest.id}: {digest.status}, started "
                f"{when(digest.created_at, tz, now)}, range {short(digest.from_sha)}.."
                f"{short(digest.pending_sha)}, {digest.report.get('added', 0)} commits in "
                f"{len(groups)} change groups ({to_analyse} to analyse, {analysed or 0} analysed)"
            )
            if deliveries:
                lines.append(f"Messages sent: {sent} of {len(deliveries)}")
            if digest.acked_at:
                lines.append(f"Delivered: {when(digest.acked_at, tz, now)}")
        for job in jobs:
            line = (
                f"Job {job.kind}: {job.state}, attempt {job.attempt} of {job.max_attempts}, "
                f"scheduled {when(job.scheduled_at, tz, now)}"
            )
            if job.finished_at:
                line += f", finished {when(job.finished_at, tz, now)}"
            if job.last_error:
                line += f"; last problem: {_safe_error(job.last_error)}"
            lines.append(line)
        return "\n".join(lines)

    return await run_tool(ctx, repo, messages.ACTIVITY_DIGESTS, body)


async def list_digests(
    ctx: RunContext[ChatDeps], repo: str | None = None, limit: int = 5, before: str | None = None
) -> str:
    """The latest digests of a repository (newest first): id, date, kind, range and the
    headline of each line. ``before`` is a digest id or a date (YYYY-MM-DD) to page back."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        query = (
            select(Digest)
            .where(Digest.subscription_id == target.subscription_id)
            .order_by(Digest.id.desc())
            .limit(max(1, min(limit, 20)))
        )
        if before:
            if before.strip().isdigit():
                query = query.where(Digest.id < int(before))
            else:
                query = query.where(Digest.created_at < _local_day(before, target.timezone))
        async with deps.db(target) as session:
            rows = list(await session.scalars(query))
        if not rows:
            return f"No digest of {target.full_name} found."
        out = [f"Digests of {target.full_name} (times in {target.timezone}):"]
        for d in rows:
            out.append(
                f"- digest {d.id}: {_day(d.created_at, target.timezone)}, {d.status}, "
                f"{d.kind or 'not rendered'}, {short(d.from_sha)}..{short(d.pending_sha)}, "
                f"{d.report.get('added', 0)} commits, {len(d.report.get('groups') or [])} groups"
            )
            for entry in (d.draft or {}).get("entries", [])[:8]:
                out.append(f"  • [{entry['section']}] {clip(entry['text'], 160)}")
        return "\n".join(out)

    return await run_tool(ctx, repo, messages.ACTIVITY_DIGESTS, body)


async def read_digest(
    ctx: RunContext[ChatDeps], repo: str | None = None, digest: str = "latest"
) -> str:
    """One digest in full: what was sent, its lines with the change groups (pull requests)
    each covers, the counted groups, releases, tags, force-push warnings and limitations.
    ``digest`` is "latest", a digest id, or a date (YYYY-MM-DD)."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        async with deps.db(target) as session:
            row = await _find_digest(session, target, digest)
            if row is None:
                return f"No digest {digest!r} of {target.full_name}."
            texts = list(
                await session.scalars(
                    select(Delivery.text).where(Delivery.digest_id == row.id).order_by(Delivery.seq)
                )
            )
        groups = await _groups(deps, target, row.report)
        return describe_digest(target, row, groups, texts)

    return await run_tool(ctx, repo, messages.ACTIVITY_DIGESTS, body)


async def change_analysis(ctx: RunContext[ChatDeps], ref: str, repo: str | None = None) -> str:
    """The analysis of one change group of a digest and its facts (pull request, commits,
    files): ``ref`` is a pull request number (#123), a commit SHA prefix of the group, or a
    group key (pr-123, direct)."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        async with deps.db(target) as session:
            found = await _find_group(session, target, ref.strip())
        if found is None:
            return (
                f"{ref!r} is in no digest of {target.full_name} yet. If it was merged after the "
                "last digest, pending_changes lists it; github_pull reads it on GitHub."
            )
        digest, key = found
        async with deps.db(target) as session:
            analysis = await session.scalar(
                select(GroupAnalysis.analysis)
                .where(
                    GroupAnalysis.subscription_id == target.subscription_id,
                    GroupAnalysis.group_key == key,
                )
                .order_by((GroupAnalysis.digest_id == digest.id).desc(), GroupAnalysis.id.desc())
                .limit(1)
            )
        group = next(g for g in await _groups(deps, target, digest.report) if g.key == key)
        lines = [
            f"Change group {key} of {target.full_name}, in digest {digest.id} "
            f"({_day(digest.created_at, target.timezone)})",
            group.describe(),
        ]
        if group.prefilter:
            lines.append(f"Not analysed: only {group.prefilter} files changed (counted only).")
        elif analysis:
            lines.append(
                "Analysis: "
                + ", ".join(f"{k}: {analysis[k]}" for k in ("importance", "category", "breaking"))
                + f"\nSummary (Vietnamese): {analysis['summary']}\n"
                f"Key files: {', '.join(analysis.get('key_files') or []) or '-'}"
            )
        else:
            lines.append("No analysis was stored for this group (it was only counted).")
        return "\n".join(lines)

    return await run_tool(ctx, repo, messages.ACTIVITY_DIGESTS, body)


async def pending_changes(ctx: RunContext[ChatDeps], repo: str | None = None) -> str:
    """Changes merged since the last digest, up to the HEAD of the last hourly sync, grouped
    by pull request like the next digest will group them (no analysis yet)."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        if not target.head_sha:
            raise Refusal(f"{target.full_name} has not been synced yet")
        async with deps.db(target) as session:
            checkpoint = await session.scalar(
                select(Checkpoint)
                .where(Checkpoint.subscription_id == target.subscription_id)
                .order_by(Checkpoint.seq.desc())
                .limit(1)
            )
        if checkpoint is None:
            raise Refusal(f"{target.full_name} has no digest checkpoint yet (still importing)")
        mirror = deps.runtime.mirror(target.subscription_id)
        added = await mirror.rev_list(target.head_sha, f"^{checkpoint.sha}")
        header = (
            f"{target.full_name}: {len(added)} commits since the last digest (reported up to "
            f"{short(checkpoint.sha)}, {when(checkpoint.acked_at, target.timezone, deps.now())}), "
            f"up to the synced HEAD {short(target.head_sha)} "
            f"(read {when(target.head_observed_at, target.timezone, deps.now())})."
        )
        if not added:
            return header
        if len(added) > MAX_PENDING_COMMITS:
            return header + " Too many to group here; use git_log for the list."
        mainline = await mirror.rev_list(target.head_sha, f"^{checkpoint.sha}", first_parent=True)
        async with deps.db(target) as session:
            diffs = {
                row.sha: row
                for row in await session.scalars(
                    select(CommitDiff).where(
                        CommitDiff.subscription_id == target.subscription_id,
                        CommitDiff.sha.in_(added),
                    )
                )
            }
            facts = {
                row.sha: row.pull_requests
                for row in await session.scalars(
                    select(CommitFacts).where(
                        CommitFacts.subscription_id == target.subscription_id,
                        CommitFacts.sha.in_(added),
                    )
                )
            }
        parents = {sha: row.parents for sha, row in diffs.items()}
        side: dict[str, list[str]] = {}
        for sha in mainline:
            if len(parents.get(sha, [])) >= 2:
                side[sha] = [
                    c for c in await mirror.rev_list(sha, f"^{parents[sha][0]}") if c != sha
                ]
        groups, _ = grouping.build_groups(added, mainline, parents, facts, side)
        ci, tests = noise.DEFAULT_CI_GLOBS, noise.DEFAULT_TEST_GLOBS
        out = [header, f"{len(groups)} change groups (oldest first):"]
        for group in groups[:MAX_GROUPS_SHOWN]:
            files = [f for sha in group.commits if sha in diffs for f in diffs[sha].files]
            paths = [f["path"] for f in files]
            kind = (
                " [CI only]" if paths and all(noise.matches_any(p, ci) for p in paths)
                else " [tests only]" if paths and all(noise.matches_any(p, tests) for p in paths)
                else ""
            )  # fmt: skip
            pr = group.pull_request
            title = f"#{pr['number']} {pr['title']}" if pr else "direct pushes"
            subjects = [diffs[s].subject for s in group.commits[:3] if s in diffs]
            out.append(
                f"- {group.key}: {clip(title, 140)} ({group.style}, {len(group.commits)} commits, "
                f"{len(set(paths))} files, +{sum(f['additions'] or 0 for f in files)} "
                f"-{sum(f['deletions'] or 0 for f in files)}){kind}"
                + ("" if pr else f": {'; '.join(clip(s, 80) for s in subjects)}")
            )
        if len(groups) > MAX_GROUPS_SHOWN:
            out.append(f"… and {len(groups) - MAX_GROUPS_SHOWN} more groups")
        missing = [sha for sha in added if sha not in diffs]
        if missing:
            out.append(f"({len(missing)} commits are not processed by the sync yet)")
        return "\n".join(out)

    return await run_tool(ctx, repo, messages.ACTIVITY_DIGESTS, body)


def describe_digest(
    repo: RepoScope, digest: Digest, groups: list[ChangeGroup], texts: list[str]
) -> str:
    """A digest as the agent reads it (also the context of a reply to a digest)."""
    report = digest.report
    by_key = {g.key: g for g in groups}
    draft = digest.draft or {}
    lines = [
        f"Digest {digest.id} of {repo.full_name}, {_day(digest.created_at, repo.timezone)} "
        f"({digest.status}, {digest.kind or 'not rendered'}): commits {short(digest.from_sha)}.."
        f"{short(digest.pending_sha)}, {report.get('added', 0)} commits in "
        f"{len(report.get('groups') or [])} change groups.",
        f"Compare: {repo.url}/compare/{short(digest.from_sha)}...{short(digest.pending_sha)}",
    ]
    if report.get("releases"):
        lines.append(f"New releases: {', '.join(report['releases'])}")
    tags = report.get("tags") or {}
    if any(tags.get(k) for k in ("new", "deleted", "moved")):
        lines.append(
            "Tags: "
            + "; ".join(f"{k}: {', '.join(t['name'] for t in tags[k])}" for k in tags if tags[k])
        )
    if report.get("removed") or report.get("temporary"):
        lines.append(
            f"History rewritten: {len(report.get('removed') or [])} reported commits removed, "
            f"{len(report.get('temporary') or [])} temporary commits force-pushed away."
        )
    for section in reversed(FOLD_ORDER):
        for entry in [e for e in draft.get("entries", []) if e["section"] == section]:
            refs = ", ".join(_group_label(by_key.get(k), k) for k in entry["groups"])
            lines.append(f"- [{section}] {entry['text']} (groups: {refs})")
    rest = list(draft.get("rest") or [])
    rest += [g.key for g in groups if g.prefilter and g.key not in rest]
    if rest:
        shown = ", ".join(_group_label(by_key.get(k), k) for k in rest[:30])
        more = f" and {len(rest) - 30} more" if len(rest) > 30 else ""
        lines.append(f"Counted only ({len(rest)}): {shown}{more}")
    if report.get("limitations"):
        lines.append(f"Limitations: {'; '.join(report['limitations'])}")
    if texts:
        lines.append("As sent:\n" + clip("\n\n".join(to_plain(t) for t in texts), 6000))
    return "\n".join(lines)


async def _repo_card(deps: ChatDeps, repo: RepoScope) -> str:
    now, tz = deps.now(), repo.timezone
    async with deps.db(repo) as session:
        delivered = await session.scalar(
            select(Digest)
            .where(Digest.subscription_id == repo.subscription_id, Digest.acked_at.is_not(None))
            .order_by(Digest.acked_at.desc())
            .limit(1)
        )
        checkpoint = await session.scalar(
            select(Checkpoint)
            .where(Checkpoint.subscription_id == repo.subscription_id)
            .order_by(Checkpoint.seq.desc())
            .limit(1)
        )
    status = repo.status + (f" ({repo.status_reason})" if repo.status_reason else "")
    lines = [
        f"{repo.full_name} (subscription {repo.subscription_id}, branch {repo.default_branch}): "
        f"{status}",
        f"  schedule: `{repo.cron}` in {tz}; next digest {when(repo.next_run_at, tz, now)}",
    ]
    if delivered:
        lines.append(
            f"  last digest delivered: {when(delivered.acked_at, tz, now)} (digest {delivered.id}, "
            f"{delivered.kind})"
        )
    if checkpoint:
        lines.append(f"  reported up to commit {short(checkpoint.sha)}")
    synced = f"  last hourly sync: {when(repo.last_sync_at, tz, now)}"
    if repo.head_sha:
        synced += f", HEAD {short(repo.head_sha)}"
        if checkpoint:
            try:
                count = await deps.runtime.mirror(repo.subscription_id).count(
                    repo.head_sha, checkpoint.sha
                )
                synced += f", {count} commits not reported yet"
            except GitError:
                pass
    lines.append(synced)
    if repo.guide_sha:
        lines.append(f"  project guide describes commit {short(repo.guide_sha)}")
    live = repo.live_snapshot or {}
    if live.get("sha"):
        lines.append(f"  code tools read commit {short(live['sha'])} (latest synced snapshot)")
    else:
        lines.append("  no code snapshot yet: code tools are unavailable, use github_file")
    lines += _monitor_lines(repo)
    return "\n".join(lines)


def _monitor_lines(repo: RepoScope) -> list[str]:
    """CI, security and instant alerts (ADR 0025), as the last sync saw them."""
    lines = []
    if repo.private:
        lines.append("  private repository (followed with the server's GitHub token)")
    ci = repo.monitor.get("ci") or {}
    if ci:
        text = f"  default branch CI: {ci.get('state')}"
        if ci.get("sha"):
            text += f" at {short(str(ci['sha']))}"
        if failing := [str(f.get("name")) for f in ci.get("failing") or [] if isinstance(f, dict)]:
            text += f"; failing: {', '.join(failing)}"
        text += f" (checked {ci.get('checked_at', '?')[:16]}; github_checks has the details)"
        lines.append(text)
    security = repo.monitor.get("security") or {}
    if security:
        lines.append(
            f"  open security alerts by source and severity: {security.get('open') or {}}; "
            f"unreadable sources and GitHub's reasons: {security.get('unavailable') or 'none'}"
        )
    on = {kind: value for kind, value in repo.alerts.items() if value != "off"}
    lines.append(f"  instant alerts on: {on or 'none (all off; /alerts changes them)'}")
    if repo.watch:
        rules = ", ".join(f"{r['type']}:{r['value']}" for r in repo.watch)
        lines.append(f"  watch rules for pull requests: {rules}")
    return lines


async def _find_digest(session: AsyncSession, repo: RepoScope, ref: str) -> Digest | None:
    query = select(Digest).where(Digest.subscription_id == repo.subscription_id)
    ref = (ref or "latest").strip().lower()
    if ref in ("latest", "last", ""):
        query = query.where(Digest.status.in_(["acked", "rendered"]))
    elif ref.lstrip("#").isdigit():
        query = query.where(Digest.id == int(ref.lstrip("#")))
    else:
        day = _local_day(ref, repo.timezone)
        query = query.where(Digest.created_at >= day, Digest.created_at < day + timedelta(days=1))
    return await session.scalar(query.order_by(Digest.id.desc()).limit(1))


async def _find_group(
    session: AsyncSession, repo: RepoScope, ref: str
) -> tuple[Digest, str] | None:
    """The latest digest that contains the group ``ref`` names, and the group's key."""
    if match := _REF.match(ref):
        condition = "(g->>'key' = :key OR g->>'key' LIKE :variant)"
        params = {"key": f"pr-{match.group(1)}", "variant": f"pr-{match.group(1)}#%"}
    elif _SHA.match(ref.lower()):
        condition = (
            "EXISTS (SELECT 1 FROM jsonb_array_elements_text(g->'commits') c WHERE c LIKE :sha)"
        )
        params = {"sha": f"{ref.lower()}%"}
    else:
        condition = "g->>'key' = :key"
        params = {"key": ref}
    query = f"{_GROUPS} AND {condition} ORDER BY d.id DESC LIMIT 1"
    row = (await session.execute(text(query), {"sub": repo.subscription_id, **params})).first()
    if row is None:
        return None
    digest = await session.get(Digest, row[0])
    return (digest, str(row[1])) if digest else None


async def _groups(deps: ChatDeps, repo: RepoScope, report: dict[str, Any]) -> list[ChangeGroup]:
    return await scoped_groups(deps.runtime, deps.chat_of(repo), repo.subscription_id, report)


async def scoped_groups(
    runtime: ChatRuntime, chat_id: int, subscription_id: int, report: dict[str, Any]
) -> list[ChangeGroup]:
    """A digest's groups with their facts, read through the group's scope."""

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncSession]:
        async with scoped(runtime.sessions, chat_id) as scoped_session:
            yield scoped_session

    return await load_groups(
        cast(async_sessionmaker[AsyncSession], session), subscription_id, report
    )


def _group_label(group: ChangeGroup | None, key: str) -> str:
    if group and group.pull_request:
        return f"#{group.pull_request['number']} {clip(group.pull_request['title'], 70)}"
    if group and group.commits:
        return f"{key} ({', '.join(c[:7] for c in group.commits[:3])})"
    return key


def _safe_error(error: str) -> str:
    for marker, safe in _SAFE_ERRORS:
        if marker in error:
            return safe
    return "an internal error (the admins were told)"


def _day(at: datetime, timezone: str) -> str:
    return f"{at.astimezone(ZoneInfo(timezone)):%Y-%m-%d}"


def _local_day(value: str, timezone: str) -> datetime:
    try:
        day = datetime.strptime(value.strip(), "%Y-%m-%d")  # noqa: DTZ007 - made aware below
    except ValueError:
        raise Refusal(f"{value!r} is neither a digest id nor a date (YYYY-MM-DD)") from None
    return day.replace(tzinfo=ZoneInfo(timezone))
