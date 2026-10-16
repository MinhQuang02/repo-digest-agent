"""Tags and releases (architecture §6.5, ADR 0012).

Tags: ``GET git/matching-refs/tags`` with an ETag every sync (a ``304`` costs no
quota), ``git ls-remote --tags`` when the REST call fails. A new snapshot is stored
only when something changed; it records new, deleted and moved tags. The first
snapshot of a subscription is its baseline and reports nothing.

Releases: listed with an ETag and compared by id. Releases published before the
subscription's base was read are baseline and never reported; releases that
disappear get ``deleted_at``.
"""

from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import select

from repo_digest.github.client import GitHubError
from repo_digest.gitmirror.mirror import GitError
from repo_digest.storage.models import Release, TagSnapshot
from repo_digest.tracking.context import RepoContext

log = structlog.get_logger(__name__)

PEEL_WITH_GIT_ABOVE = 10  # annotated tags to peel; above this, one ls-remote does it


async def sync_tags(ctx: RepoContext, *, now: datetime) -> dict[str, Any] | None:
    """Store a new snapshot when tags changed; returns its changes (None if unchanged)."""
    async with ctx.sessions() as session:
        previous = await session.scalar(
            select(TagSnapshot)
            .where(TagSnapshot.subscription_id == ctx.subscription_id)
            .order_by(TagSnapshot.taken_at.desc())
            .limit(1)
        )
    old: dict[str, Any] | None = previous.tags if previous else None
    try:
        refs, changed = await ctx.github.list_tag_refs(ctx.owner, ctx.name, scope=ctx.scope)
        if not changed and old is not None:
            return None
        current = await _peel(ctx, refs, old or {})
    except GitHubError as exc:
        log.warning("tags.rest_failed", subscription_id=ctx.subscription_id, error=str(exc))
        try:
            remote = await ctx.mirror.remote_tags()
        except GitError as git_exc:
            raise GitHubError(f"tags unavailable: {exc}; {git_exc}") from None
        current = {name: {"sha": sha, "commit": commit} for name, (sha, commit) in remote.items()}
    changes = diff_tags(old or {}, current)
    if old is not None and not any(changes.values()):
        return None
    async with ctx.sessions() as session, session.begin():
        session.add(
            TagSnapshot(
                subscription_id=ctx.subscription_id,
                taken_at=now,
                tags=current,
                changes=changes if old is not None else {"new": [], "deleted": [], "moved": []},
                baseline=old is None,
            )
        )
    return changes if old is not None else None


def diff_tags(old: dict[str, Any], new: dict[str, Any]) -> dict[str, list[Any]]:
    return {
        "new": [{"name": n, "commit": new[n]["commit"]} for n in sorted(new.keys() - old.keys())],
        "deleted": [
            {"name": n, "commit": old[n]["commit"]} for n in sorted(old.keys() - new.keys())
        ],
        "moved": [
            {"name": n, "from": old[n]["commit"], "to": new[n]["commit"]}
            for n in sorted(new.keys() & old.keys())
            if old[n]["commit"] != new[n]["commit"]
        ],
    }


async def _peel(
    ctx: RepoContext, refs: list[dict[str, Any]], old: dict[str, Any]
) -> dict[str, dict[str, str]]:
    """Tag name -> object SHA and the commit it points to (annotated tags are peeled).

    A few new annotated tags are peeled one REST call each; many (a first snapshot
    of a repository with signed tags) are peeled at once with ``git ls-remote``.
    """
    entries = [
        (str(ref["ref"]).removeprefix("refs/tags/"), str(ref["object"]["sha"]),
         str(ref["object"]["type"]))
        for ref in refs
    ]  # fmt: skip
    to_peel = [
        (name, sha)
        for name, sha, kind in entries
        if kind == "tag" and not (name in old and old[name]["sha"] == sha)
    ]
    remote: dict[str, tuple[str, str]] = {}
    if len(to_peel) > PEEL_WITH_GIT_ABOVE:
        try:
            remote = await ctx.mirror.remote_tags()
        except GitError as exc:
            log.warning(
                "tags.ls_remote_failed", subscription_id=ctx.subscription_id, error=str(exc)
            )
    tags = {}
    for name, sha, kind in entries:
        if kind != "tag":
            commit = sha
        elif name in old and old[name]["sha"] == sha:
            commit = old[name]["commit"]
        elif name in remote and remote[name][0] == sha:
            commit = remote[name][1]
        else:
            commit = await ctx.github.peel_tag(ctx.owner, ctx.name, sha)
        tags[name] = {"sha": sha, "commit": commit}
    return tags


async def sync_releases(
    ctx: RepoContext, *, now: datetime, base_observed_at: datetime | None
) -> dict[str, Any] | None:
    """Record new and deleted releases; returns them (None if the list did not change)."""
    releases, changed = await ctx.github.list_releases(ctx.owner, ctx.name, scope=ctx.scope)
    if not changed:
        return None
    current = {int(release["id"]): release for release in releases}
    async with ctx.sessions() as session, session.begin():
        rows = {
            row.release_id: row
            for row in await session.scalars(
                select(Release).where(Release.subscription_id == ctx.subscription_id)
            )
        }
        new, deleted = [], []
        for release_id, data in current.items():
            row = rows.get(release_id)
            if row is None:
                published = _time(data.get("published_at"))
                baseline = published is not None and (
                    base_observed_at is None or published <= base_observed_at
                )
                session.add(
                    Release(
                        subscription_id=ctx.subscription_id,
                        release_id=release_id,
                        tag_name=str(data["tag_name"]),
                        name=data.get("name"),
                        url=str(data["html_url"]),
                        draft=bool(data.get("draft")),
                        prerelease=bool(data.get("prerelease")),
                        published_at=published,
                        first_seen_at=now,
                        baseline=baseline,
                    )
                )
                if not baseline:
                    new.append(str(data["tag_name"]))
            elif row.deleted_at is not None:
                row.deleted_at = None
        for release_id, row in rows.items():
            if release_id not in current and row.deleted_at is None:
                row.deleted_at = now
                deleted.append(row.tag_name)
    return {"new": new, "deleted": deleted}


def _time(value: Any) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
