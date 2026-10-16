"""Collection of one subscription: the hourly sync and the digest's dry run.

``sync_repository`` is the LLM-free hourly work (architecture §4, ADR 0008):
mirror, HEAD, activity, force-pushes, diffs and pull-request facts of new
commits, tags and releases. ``collect`` catches up with a sync, then derives what
a digest would cover since the checkpoint (new, removed, temporary and rewritten
commits, pull-request groups, tags and releases) and runs the cross-checks of
architecture §7. Phase P4 adds the LLM steps, delivery and the ack on top.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select

from repo_digest.github.client import GitHubError
from repo_digest.gitmirror.mirror import GitError
from repo_digest.storage.models import (
    ActivityEvent,
    Checkpoint,
    CommitDiff,
    CommitFacts,
    Release,
    Subscription,
    TagSnapshot,
)
from repo_digest.tracking import groups as grouping
from repo_digest.tracking import noise
from repo_digest.tracking.activity import (
    FORCE_PUSH,
    process_force_pushes,
    store_diffs,
    sync_activity,
)
from repo_digest.tracking.chain import check_ref_chain
from repo_digest.tracking.context import RepoContext
from repo_digest.tracking.diffs import compute_diffs
from repo_digest.tracking.refs import sync_releases, sync_tags

log = structlog.get_logger(__name__)

HEAD_REF = "refs/digest/head"


@dataclass(frozen=True)
class Position:
    """Where a range starts: a checkpoint (or any commit, for testing) and when it was seen."""

    sha: str
    observed_at: datetime
    seq: int | None = None


async def latest_checkpoint(ctx: RepoContext) -> Position:
    async with ctx.sessions() as session:
        row = await session.scalar(
            select(Checkpoint)
            .where(Checkpoint.subscription_id == ctx.subscription_id)
            .order_by(Checkpoint.seq.desc())
            .limit(1)
        )
    if row is None:
        raise LookupError(f"subscription {ctx.subscription_id} has no checkpoint")
    return Position(row.sha, row.observed_at, row.seq)


async def ensure_mirror(ctx: RepoContext, checkpoint: Position) -> bool:
    """Clone the mirror if needed and pin the checkpoint commit; returns True if cloned."""
    cloned = False
    if not ctx.mirror.exists():
        await ctx.mirror.clone(ctx.default_branch)
        cloned = True
    else:
        await ctx.mirror.ensure_url()
    ref = f"refs/digest/checkpoints/{checkpoint.seq}"
    if await ctx.mirror.has_commit(checkpoint.sha):
        await ctx.mirror.update_ref(ref, checkpoint.sha)
    else:
        await ctx.mirror.fetch(checkpoint.sha, ref)
    return cloned


async def sync_repository(
    ctx: RepoContext, *, activity_since: datetime | None = None
) -> dict[str, Any]:
    """The hourly, LLM-free sync. Returns statistics for the run's details."""
    started_requests = ctx.github.requests
    checkpoint = await latest_checkpoint(ctx)
    cloned = await ensure_mirror(ctx, checkpoint)

    # HEAD is read once, after taking observed_at (§7, invariant 1), and fetched by SHA.
    observed_at = ctx.clock()
    head, _ = await ctx.github.poll_branch_head(
        ctx.owner, ctx.name, ctx.default_branch, scope=ctx.scope
    )
    async with ctx.sessions() as session:
        sub = await session.get(Subscription, ctx.subscription_id)
        previous_head = sub.head_sha if sub else None
        base_observed_at = sub.base_observed_at if sub else None
    fetched = head != previous_head or not await ctx.mirror.has_commit(head)
    if fetched:
        await ctx.mirror.fetch(head, HEAD_REF)
    async with ctx.sessions() as session, session.begin():
        sub = await session.get(Subscription, ctx.subscription_id, with_for_update=True)
        if sub is not None:
            sub.head_sha, sub.head_observed_at = head, observed_at

    since = activity_since or await _activity_since(ctx, checkpoint)
    activity = await sync_activity(ctx, since=since)
    force_pushes = await process_force_pushes(ctx)

    added = await ctx.mirror.rev_list(head, f"^{checkpoint.sha}")
    diffs_computed = await ensure_diffs(ctx, added)
    facts_fetched = await ensure_facts(ctx, added)

    now = ctx.clock()
    tags = await sync_tags(ctx, now=now)
    releases = await sync_releases(ctx, now=now, base_observed_at=base_observed_at)
    return {
        "cloned": cloned,
        "head": head,
        "head_changed": head != previous_head,
        "fetched": fetched,
        "activity": activity,
        "force_pushes": force_pushes,
        "pending_commits": len(added),
        "diffs_computed": diffs_computed,
        "facts_fetched": facts_fetched,
        "tags": tags,
        "releases": releases,
        "github_requests": ctx.github.requests - started_requests,
    }


async def ensure_diffs(ctx: RepoContext, shas: Sequence[str]) -> int:
    todo = await _missing_rows(ctx, CommitDiff, shas)
    if todo:
        await store_diffs(ctx, await compute_diffs(ctx.mirror, todo, max_bytes=ctx.max_file_bytes))
    return len(todo)


async def ensure_facts(ctx: RepoContext, shas: Sequence[str]) -> int:
    todo = await _missing_rows(ctx, CommitFacts, shas)
    if not todo:
        return 0
    facts = await ctx.github.commit_facts(ctx.owner, ctx.name, todo, ctx.default_branch)
    async with ctx.sessions() as session, session.begin():
        for fact in facts.values():
            await session.merge(
                CommitFacts(
                    subscription_id=ctx.subscription_id,
                    sha=fact.sha,
                    additions=fact.additions,
                    deletions=fact.deletions,
                    changed_files=fact.changed_files,
                    pull_requests=[pr.as_dict() for pr in fact.pull_requests],
                )
            )
    return len(facts)


async def collect(ctx: RepoContext, *, start: Position | None = None) -> dict[str, Any]:
    """Everything a digest covers from ``start`` (default: the checkpoint) to HEAD."""
    skew = timedelta(minutes=ctx.config.activity_overlap_minutes)
    position = start or await latest_checkpoint(ctx)
    sync = await sync_repository(ctx, activity_since=position.observed_at - skew if start else None)
    head = sync["head"]
    async with ctx.sessions() as session:
        sub = await session.get(Subscription, ctx.subscription_id)
        head_observed_at = sub.head_observed_at if sub and sub.head_observed_at else ctx.clock()
    if start and not await ctx.mirror.has_commit(start.sha):
        await ctx.mirror.fetch(start.sha, "refs/digest/start")

    mirror = ctx.mirror
    added = await mirror.rev_list(head, f"^{position.sha}")
    removed = await mirror.rev_list(position.sha, f"^{head}")
    mainline = await mirror.rev_list(head, f"^{position.sha}", first_parent=True)
    await ensure_diffs(ctx, [*added, *removed])
    await ensure_facts(ctx, added)
    diffs = await _rows(ctx, CommitDiff, [*added, *removed])
    facts = await _rows(ctx, CommitFacts, added)

    parents = {sha: row.parents for sha, row in diffs.items()}
    side: dict[str, list[str]] = {}
    for sha in mainline:
        if len(parents.get(sha, [])) >= 2:
            side[sha] = [c for c in await mirror.rev_list(sha, f"^{parents[sha][0]}") if c != sha]
    pull_requests = {sha: row.pull_requests for sha, row in facts.items()}
    groups, uncovered = grouping.build_groups(added, mainline, parents, pull_requests, side)
    duplicates = grouping.duplicated_commits(groups)

    events = await _events(ctx, position.observed_at - skew, head_observed_at + skew)
    temporary = _temporary(events, set(added) | set(removed))
    await ensure_diffs(ctx, [sha for sha in temporary if await mirror.has_commit(sha)])
    all_diffs = diffs | await _rows(ctx, CommitDiff, temporary)
    rewritten = _rewritten([*removed, *temporary], added, all_diffs)
    late = [sha for sha in added if sha in diffs and diffs[sha].authored_at < position.observed_at]

    ci_globs = noise.parse_globs(ctx.config.ci_globs)
    test_globs = noise.parse_globs(ctx.config.test_globs)
    group_reports = []
    for group in groups:
        files = await _group_files(ctx, group, diffs)
        report = group.summary()
        report["files"] = len(files)
        report["additions"] = sum(f["additions"] or 0 for f in files)
        report["deletions"] = sum(f["deletions"] or 0 for f in files)
        report["noise_files"] = sum(1 for f in files if f["noise"])
        report["prefilter"] = _prefilter([f["path"] for f in files], ci_globs, test_globs)
        group_reports.append(report)

    checks = await _cross_checks(
        ctx, position, head, added, removed, events, diffs, facts, uncovered, duplicates, sync
    )
    tags, releases = await _refs_between(ctx, position.observed_at, head_observed_at)
    verdict = (
        "hold"
        if checks["commit_count"]["mismatch"] or uncovered or duplicates
        else "warn"
        if checks["warnings"]
        else "ok"
    )
    return {
        "start": {"sha": position.sha, "observed_at": position.observed_at.isoformat(),
                  "checkpoint_seq": position.seq},
        "head": head,
        "added": len(added),
        "removed": removed,
        "temporary": temporary,
        "rewritten": rewritten,
        "late": late,
        "groups": group_reports,
        "prefiltered": sum(1 for g in group_reports if g["prefilter"]),
        "tags": tags,
        "releases": releases,
        "limitations": sync["force_pushes"]["limitations"],
        "checks": checks,
        "verdict": verdict,
        "sync": {k: v for k, v in sync.items() if k not in ("tags", "releases")},
    }  # fmt: skip


async def _cross_checks(
    ctx: RepoContext,
    position: Position,
    head: str,
    added: list[str],
    removed: list[str],
    events: list[ActivityEvent],
    diffs: dict[str, CommitDiff],
    facts: dict[str, CommitFacts],
    uncovered: list[str],
    duplicates: list[str],
    sync: dict[str, Any],
) -> dict[str, Any]:
    warnings: list[str] = []

    async def is_ancestor(old: str, new: str) -> bool | None:
        try:
            return await ctx.mirror.is_ancestor(old, new)
        except GitError:
            return None

    chain = await check_ref_chain(
        [e for e in events if not e.duplicate], position.sha, head, is_ancestor
    )
    if chain.warnings:
        warnings.append(f"{len(chain.warnings)} non-fast-forward gap(s) in the activity chain")
    overlap = sync["activity"]["overlap"]
    if overlap is False:
        warnings.append("activity pagination overlap missing: events may have been lost")

    try:
        comparison = await ctx.github.compare(ctx.owner, ctx.name, position.sha, head)
        count = {
            "status": comparison.status,
            "github_ahead": comparison.ahead_by,
            "github_behind": comparison.behind_by,
            "git_added": len(added),
            "git_removed": len(removed),
            "mismatch": (comparison.ahead_by, comparison.behind_by) != (len(added), len(removed)),
        }
    except GitHubError as exc:
        count = {"error": str(exc), "mismatch": True}

    stat_mismatches = []
    unavailable = 0
    for sha in added:
        diff, fact = diffs.get(sha), facts.get(sha)
        if diff is None or fact is None:
            unavailable += 1
            continue
        net_git = diff.additions - diff.deletions
        net_github = fact.additions - fact.deletions
        files_match = fact.changed_files is None or fact.changed_files == diff.file_count
        if not files_match or net_git != net_github:
            stat_mismatches.append(
                {"sha": sha, "git_files": diff.file_count, "github_files": fact.changed_files,
                 "git_net": net_git, "github_net": net_github}
            )  # fmt: skip
    if stat_mismatches:
        warnings.append(f"{len(stat_mismatches)} commit(s) differ from GitHub's statistics")
    return {
        "ref_chain": chain.as_dict(),
        "pagination_overlap": overlap,
        "commit_count": count,
        "diff_stats": {
            "checked": len(added) - unavailable,
            "unavailable": unavailable,
            "mismatches": stat_mismatches,
        },
        "group_coverage": {"uncovered": uncovered, "duplicated": duplicates},
        "warnings": warnings,
    }


async def _group_files(
    ctx: RepoContext, group: grouping.Group, diffs: dict[str, CommitDiff]
) -> list[dict[str, Any]]:
    """Files of a group's diff (architecture §6.3); per-commit files for direct pushes."""
    if group.style in ("squash", "merge") and group.head in diffs:
        return list(diffs[group.head].files)
    if group.style == "rebase" and group.base and group.head:
        try:
            changes = await ctx.mirror.changes(group.base, group.head)
        except GitError:
            pass
        else:
            noisy = {f["path"]: f["noise"] for sha in group.commits for f in diffs[sha].files}
            return [
                {"path": c.raw.path, "additions": c.additions, "deletions": c.deletions,
                 "noise": noisy.get(c.raw.path)}
                for c in changes
            ]  # fmt: skip
    return [f for sha in group.commits if sha in diffs for f in diffs[sha].files]


def _prefilter(paths: list[str], ci: tuple[str, ...], tests: tuple[str, ...]) -> str | None:
    """``ci`` or ``tests`` when every changed file matches those globs (ADR 0008)."""
    if not paths:
        return None
    if all(noise.matches_any(path, ci) for path in paths):
        return "ci"
    if all(noise.matches_any(path, tests) for path in paths):
        return "tests"
    return None


def _temporary(events: list[ActivityEvent], known: set[str]) -> list[str]:
    """Commits removed by force-pushes in the window that are neither new nor removed."""
    seen: dict[str, None] = {}
    for event in events:
        if event.activity_type == FORCE_PUSH and event.removed_commits:
            for sha in event.removed_commits:
                if sha not in known:
                    seen[sha] = None
    return list(seen)


def _rewritten(
    old: list[str], added: list[str], diffs: dict[str, CommitDiff]
) -> list[dict[str, str]]:
    """Pairs of removed and added commits with the same author, author date and subject."""

    def key(sha: str) -> tuple[str, datetime, str] | None:
        row = diffs.get(sha)
        return (row.author_email, row.authored_at, row.subject) if row else None

    new_by_key = {k: sha for sha in added if (k := key(sha))}
    return [
        {"old": sha, "new": new_by_key[k]} for sha in old if (k := key(sha)) and k in new_by_key
    ]


async def _activity_since(ctx: RepoContext, checkpoint: Position) -> datetime:
    async with ctx.sessions() as session:
        newest = await session.scalar(
            select(ActivityEvent.occurred_at)
            .where(ActivityEvent.subscription_id == ctx.subscription_id)
            .order_by(ActivityEvent.occurred_at.desc())
            .limit(1)
        )
    skew = timedelta(minutes=ctx.config.activity_overlap_minutes)
    return (newest or checkpoint.observed_at) - skew


async def _events(ctx: RepoContext, since: datetime, until: datetime) -> list[ActivityEvent]:
    async with ctx.sessions() as session:
        return list(
            await session.scalars(
                select(ActivityEvent)
                .where(
                    ActivityEvent.subscription_id == ctx.subscription_id,
                    ActivityEvent.occurred_at >= since,
                    ActivityEvent.occurred_at <= until,
                )
                .order_by(ActivityEvent.occurred_at, ActivityEvent.event_id)
            )
        )


async def _refs_between(
    ctx: RepoContext, since: datetime, until: datetime
) -> tuple[dict[str, Any], list[str]]:
    """Tag changes and releases first seen in (since, until].

    The window ends when HEAD was read, like the commits: the checkpoint's
    ``observed_at`` is that time, so a tag first seen later in the same sync falls
    in the next digest's window instead of in both.
    """
    async with ctx.sessions() as session:
        snapshots = list(
            await session.scalars(
                select(TagSnapshot)
                .where(
                    TagSnapshot.subscription_id == ctx.subscription_id,
                    TagSnapshot.taken_at > since,
                    TagSnapshot.taken_at <= until,
                    TagSnapshot.baseline.is_(False),
                )
                .order_by(TagSnapshot.taken_at)
            )
        )
        releases = list(
            await session.scalars(
                select(Release.tag_name).where(
                    Release.subscription_id == ctx.subscription_id,
                    Release.first_seen_at > since,
                    Release.first_seen_at <= until,
                    Release.baseline.is_(False),
                    Release.deleted_at.is_(None),
                )
            )
        )
    tags: dict[str, list[Any]] = {"new": [], "deleted": [], "moved": []}
    for snapshot in snapshots:
        for kind in tags:
            tags[kind] += snapshot.changes.get(kind, [])
    return tags, releases


async def _missing_rows(
    ctx: RepoContext, model: type[CommitDiff] | type[CommitFacts], shas: Sequence[str]
) -> list[str]:
    if not shas:
        return []
    async with ctx.sessions() as session:
        done = set(
            await session.scalars(
                select(model.sha).where(
                    model.subscription_id == ctx.subscription_id, model.sha.in_(list(shas))
                )
            )
        )
    return [sha for sha in dict.fromkeys(shas) if sha not in done]


async def _rows[T: (CommitDiff, CommitFacts)](
    ctx: RepoContext, model: type[T], shas: Sequence[str]
) -> dict[str, T]:
    if not shas:
        return {}
    async with ctx.sessions() as session:
        rows = await session.scalars(
            select(model).where(
                model.subscription_id == ctx.subscription_id, model.sha.in_(list(shas))
            )
        )
        return {row.sha: row for row in rows}
