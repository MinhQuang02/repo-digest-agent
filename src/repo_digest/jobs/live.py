"""Live snapshots: the code the chat agent reads (ADR 0017).

After a sync that moved HEAD, and after an import, the worker extracts a workspace
of the synced HEAD (``<id>-live-<sha12>``, the same ``create_workspace`` as digests:
symbolic links neutralized) and points ``subscriptions.live_snapshot`` at it in one
transaction. The worker already holds the subscription's lock and its mirror then,
so the chat service never writes to a mirror. The previous snapshot is retired
(its mtime is set to now) and removed after a grace period, since questions may
still be reading it; the hourly sweep keeps current snapshots and removes retired
ones the same way.
"""

import asyncio
import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from repo_digest.guide.workspace import create_workspace
from repo_digest.storage.models import Subscription
from repo_digest.tracking.context import RepoContext

if TYPE_CHECKING:
    from repo_digest.jobs.handlers import Services

log = structlog.get_logger(__name__)

MARKER = "-live-"
GRACE_SECONDS = 1800.0  # a retired snapshot outlives the longest question


def live_name(subscription_id: int, sha: str) -> str:
    return f"{subscription_id}{MARKER}{sha[:12]}"


async def refresh_live_snapshot(services: "Services", ctx: RepoContext, sha: str) -> dict[str, Any]:
    """Point the subscription's live snapshot at ``sha``; never raises (the sync goes on)."""
    try:
        return await _refresh(services, ctx, sha)
    except Exception as exc:
        error = f"{type(exc).__name__}: {str(exc)[:300]}"
        log.warning("live_snapshot.failed", subscription_id=ctx.subscription_id, error=error)
        return {"error": error}


async def _refresh(services: "Services", ctx: RepoContext, sha: str) -> dict[str, Any]:
    sub_id = ctx.subscription_id
    name = live_name(sub_id, sha)
    path = services.workspaces_dir / name
    async with services.sessions() as session:
        sub = await session.get(Subscription, sub_id)
        current = (sub.live_snapshot if sub else None) or {}
    if current.get("name") == name and await asyncio.to_thread(path.is_dir):
        return {"unchanged": name}
    free = await asyncio.to_thread(lambda: shutil.disk_usage(services.workspaces_dir).free)
    if free < services.config.min_free_disk_mb * 2**20:
        return {"skipped": f"only {free // 2**20} MiB free"}
    started = time.monotonic()
    await asyncio.to_thread(services.workspaces_dir.mkdir, parents=True, exist_ok=True)
    await create_workspace(ctx.mirror, sha, path)
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, sub_id, with_for_update=True)
        if sub is None:
            await asyncio.to_thread(shutil.rmtree, path, True)
            return {"skipped": "subscription deleted"}
        sub.live_snapshot = {
            "name": name,
            "sha": sha,
            "created_at": services.clock().isoformat(),
        }
    previous = current.get("name")
    removed = await asyncio.to_thread(
        retire_and_clean, services.workspaces_dir, sub_id, name, previous
    )
    seconds = round(time.monotonic() - started, 1)
    log.info("live_snapshot.refreshed", subscription_id=sub_id, sha=sha, seconds=seconds)
    return {"name": name, "seconds": seconds, "removed": removed}


def retire_and_clean(
    workspaces: Path, subscription_id: int, current: str, previous: str | None
) -> list[str]:
    """Mark ``previous`` retired now; remove this subscription's retired snapshots past
    the grace period."""
    if previous and previous != current and (workspaces / previous).is_dir():
        os.utime(workspaces / previous)
    removed = []
    for path in workspaces.glob(f"{subscription_id}{MARKER}*"):
        if path.name != current and time.time() - path.stat().st_mtime > GRACE_SECONDS:
            shutil.rmtree(path, ignore_errors=True)
            removed.append(path.name)
    return removed
