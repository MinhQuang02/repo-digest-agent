"""Activity API events and force-pushes (architecture §6.2).

Every event of the default branch is stored, keyed by its id; an event repeating
an earlier (before, after) pair is marked as a duplicate. Each read goes back past
the newest stored event (minus a few minutes for clock skew), so a previously
stored event must be seen again: if one is missing, events may have been lost
(pagination-overlap cross-check).

For each force-push, the commits that left the branch are found right away
(``before`` is fetched by SHA and pinned) and their diffs and patches are stored
before GitHub can garbage-collect them. If GitHub refuses to serve ``before``,
the Compare and Commits APIs are used instead.
"""

from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import select, tuple_

from repo_digest.github.client import GitHubError
from repo_digest.gitmirror.mirror import CommitInfo, GitError, ObjectUnavailableError
from repo_digest.storage.models import ActivityEvent, CommitDiff
from repo_digest.tracking import noise
from repo_digest.tracking.context import RepoContext
from repo_digest.tracking.diffs import PATCH_LIMIT, CommitDiffData, compute_diffs

log = structlog.get_logger(__name__)

FORCE_PUSH = "force_push"


async def sync_activity(ctx: RepoContext, *, since: datetime) -> dict[str, Any]:
    events = await ctx.github.list_activity(ctx.owner, ctx.name, ctx.default_branch, since=since)
    seen = {int(event["id"]) for event in events}
    async with ctx.sessions() as session, session.begin():
        known = set(
            await session.scalars(
                select(ActivityEvent.event_id).where(
                    ActivityEvent.subscription_id == ctx.subscription_id,
                    ActivityEvent.occurred_at >= since,
                )
            )
        )
        stored = set(
            await session.scalars(
                select(ActivityEvent.event_id).where(
                    ActivityEvent.subscription_id == ctx.subscription_id,
                    ActivityEvent.event_id.in_(seen),
                )
            )
        )
        pairs = {(e["before"], e["after"]) for e in events}
        existing_pairs = {
            (before, after)
            for before, after in await session.execute(
                select(ActivityEvent.before, ActivityEvent.after).where(
                    ActivityEvent.subscription_id == ctx.subscription_id,
                    tuple_(ActivityEvent.before, ActivityEvent.after).in_(list(pairs)),
                )
            )
        }
        new = 0
        for event in reversed(events):  # oldest first, so the first of a pair is the original
            if int(event["id"]) in stored:
                continue
            pair = (event["before"], event["after"])
            session.add(
                ActivityEvent(
                    subscription_id=ctx.subscription_id,
                    event_id=int(event["id"]),
                    activity_type=str(event["activity_type"]),
                    ref=str(event["ref"]),
                    before=pair[0],
                    after=pair[1],
                    actor=(event.get("actor") or {}).get("login"),
                    occurred_at=_time(event["timestamp"]),
                    duplicate=pair in existing_pairs,
                )
            )
            existing_pairs.add(pair)
            new += 1
    lost = sorted(known - seen)
    if lost:
        log.warning("activity.overlap_missing", subscription_id=ctx.subscription_id, lost=lost[:20])
    return {
        "read": len(events),
        "new": new,
        "overlap": None if not known else not lost,
        "lost_events": lost[:20],
    }


async def process_force_pushes(ctx: RepoContext) -> dict[str, Any]:
    """Find and store the commits that each new force-push removed from the branch."""
    async with ctx.sessions() as session:
        pending = list(
            await session.scalars(
                select(ActivityEvent)
                .where(
                    ActivityEvent.subscription_id == ctx.subscription_id,
                    ActivityEvent.activity_type == FORCE_PUSH,
                    ActivityEvent.duplicate.is_(False),
                    ActivityEvent.removed_commits.is_(None),
                )
                .order_by(ActivityEvent.occurred_at)
            )
        )
    limitations: list[str] = []
    removed_total = 0
    for event in pending:
        try:
            removed = await _removed_by_git(ctx, event.before, event.after)
        except (ObjectUnavailableError, GitError) as exc:
            log.warning("force_push.git_failed", event_id=event.event_id, error=str(exc))
            try:
                removed = await _removed_by_api(ctx, event.before, event.after)
            except GitHubError as api_exc:
                limitations.append(
                    f"force-push {event.before[:12]}→{event.after[:12]}: "
                    f"commit cũ không lấy được ({api_exc})"
                )
                removed = []
        async with ctx.sessions() as session, session.begin():
            row = await session.get(ActivityEvent, event.id)
            if row is not None:
                row.removed_commits = removed
        removed_total += len(removed)
    return {"processed": len(pending), "removed": removed_total, "limitations": limitations}


async def _removed_by_git(ctx: RepoContext, before: str, after: str) -> list[str]:
    mirror = ctx.mirror
    for sha in (before, after):
        if await mirror.has_commit(sha):
            await mirror.update_ref(f"refs/digest/pinned/{sha}", sha)
        else:
            await mirror.fetch(sha, f"refs/digest/pinned/{sha}")
    removed = await mirror.rev_list(before, f"^{after}")
    todo = await _without_diffs(ctx, removed)
    if todo:
        diffs = await compute_diffs(mirror, todo, max_bytes=ctx.max_file_bytes, with_patch=True)
        await store_diffs(ctx, diffs)
    return removed


async def _removed_by_api(ctx: RepoContext, before: str, after: str) -> list[str]:
    commits = await ctx.github.compare_commits(ctx.owner, ctx.name, after, before)
    removed = [str(commit["sha"]) for commit in commits]
    for sha in await _without_diffs(ctx, removed):
        data = await ctx.github.get_commit(ctx.owner, ctx.name, sha)
        await store_diffs(ctx, [_diff_from_api(data, ctx.max_file_bytes)], source="api")
    return removed


async def _without_diffs(ctx: RepoContext, shas: list[str]) -> list[str]:
    if not shas:
        return []
    async with ctx.sessions() as session:
        done = set(
            await session.scalars(
                select(CommitDiff.sha).where(
                    CommitDiff.subscription_id == ctx.subscription_id, CommitDiff.sha.in_(shas)
                )
            )
        )
    return [sha for sha in shas if sha not in done]


async def store_diffs(
    ctx: RepoContext, diffs: list[CommitDiffData], *, source: str = "git"
) -> None:
    async with ctx.sessions() as session, session.begin():
        for diff in diffs:
            info = diff.info
            await session.merge(
                CommitDiff(
                    subscription_id=ctx.subscription_id,
                    sha=info.sha,
                    parents=list(info.parents),
                    tree=info.tree,
                    author_name=info.author_name,
                    author_email=info.author_email,
                    authored_at=info.authored_at,
                    committed_at=info.committed_at,
                    subject=info.subject,
                    files=diff.files,
                    file_count=diff.file_count,
                    additions=diff.additions,
                    deletions=diff.deletions,
                    patch=diff.patch,
                    source=source,
                )
            )


def _diff_from_api(data: dict[str, Any], max_bytes: int) -> CommitDiffData:
    commit = data["commit"]
    info = CommitInfo(
        sha=str(data["sha"]),
        parents=tuple(str(p["sha"]) for p in data.get("parents", [])),
        tree=str(commit["tree"]["sha"]),
        author_name=str(commit["author"]["name"]),
        author_email=str(commit["author"]["email"]),
        authored_at=_time(commit["author"]["date"]),
        committed_at=_time(commit["committer"]["date"]),
        subject=str(commit["message"]).split("\n", 1)[0],
    )
    statuses = {"added": "A", "removed": "D", "renamed": "R", "modified": "M", "changed": "T"}
    files, patches = [], []
    for f in data.get("files", []):
        binary = "patch" not in f and f.get("changes", 0) == 0
        reason = noise.classify(
            f["filename"], attributes=(), binary=binary, size=None, max_bytes=max_bytes
        )
        files.append(
            {
                "path": f["filename"],
                "old_path": f.get("previous_filename"),
                "status": statuses.get(f["status"], "M"),
                "additions": None if binary else int(f.get("additions", 0)),
                "deletions": None if binary else int(f.get("deletions", 0)),
                "submodule": None,
                "noise": reason,
            }
        )
        if not reason and f.get("patch"):
            patches.append(f"--- {f['filename']}\n{f['patch']}\n")
    return CommitDiffData(info=info, files=files, patch="".join(patches)[:PATCH_LIMIT])


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
