"""Instant alerts: what the hourly sync found, told to the group at once (ADR 0025).

After each sync the monitors run: new releases, tag changes and force-pushes are read
from the rows the sync stored (since the previous run), the default branch's CI is
read every time (status replies and digests show it), security alerts and watched
pull requests only while those alerts are on. An event becomes an ``alerts`` row only
if its kind is on, with a key that keeps it from being recorded twice. Pending rows
are then sent as one message to the subscription's chat (its topic, if any); rows
Telegram keeps refusing expire after a day. A monitor that fails is logged and never
fails the sync.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from repo_digest.github.client import GitHubError
from repo_digest.monitor import ci, security, watch
from repo_digest.monitor.settings import OFF, option, rules_of, severity_allowed
from repo_digest.storage.models import (
    ActivityEvent,
    Alert,
    AlertKind,
    AlertState,
    Release,
    Subscription,
    TagSnapshot,
)
from repo_digest.telegram import messages
from repo_digest.telegram.client import TelegramClient, TelegramError
from repo_digest.tracking.activity import FORCE_PUSH
from repo_digest.tracking.context import RepoContext

log = structlog.get_logger(__name__)

EXPIRE_AFTER = timedelta(days=1)
REFS_SKEW = timedelta(minutes=5)


@dataclass(frozen=True)
class Line:
    kind: AlertKind
    key: str
    text: str


async def run_monitors(ctx: RepoContext) -> dict[str, Any]:
    """Run every monitor of one subscription and record the alerts that are on."""
    async with ctx.sessions() as session:
        sub = await session.get(Subscription, ctx.subscription_id)
        if sub is None:
            return {}
        alerts, rules = dict(sub.alerts or {}), rules_of(sub.watch or [])
        state: dict[str, Any] = dict(sub.monitor or {})
    repo, now = f"{ctx.owner}/{ctx.name}", ctx.clock()
    details: dict[str, Any] = {}
    lines: list[Line] = []

    since = _time(state.get("refs_at"))
    last_event = await _last_force_push(ctx)
    if since is not None:
        lines += await _ref_lines(ctx, alerts, repo, since - REFS_SKEW)
        lines += await _force_pushes(ctx, alerts, repo, state.get("force_push_id"), last_event)
    state["refs_at"] = now.isoformat()
    state["force_push_id"] = last_event

    try:
        current = await ci.read_ci(ctx.github, ctx.owner, ctx.name, ctx.default_branch, now=now)
    except GitHubError as exc:
        log.warning("monitor.ci_failed", subscription_id=ctx.subscription_id, error=str(exc))
        current = {"state": ci.UNAVAILABLE, "error": str(exc), "checked_at": now.isoformat()}
    previous = state.get("ci")
    event = ci.transition(previous, current)
    state["ci"] = ci.kept(previous, current)
    details["ci"] = {"state": state["ci"]["state"], "event": event}
    chosen = option(alerts, "ci")
    if event and (chosen == "changes" or (chosen == "failures" and event == "failed")):
        sha = str(current["sha"])
        lines.append(
            Line(
                AlertKind.CI,
                f"ci:{current['state']}:{sha}",
                messages.alert_ci(repo, ctx.default_branch, event, sha, current["failing"]),
            )
        )

    if option(alerts, "security") != OFF:
        lines += await _security(ctx, alerts, repo, state, now, details)
    else:
        state.pop("security", None)
        state.pop("security_at", None)

    if option(alerts, "watch") != OFF and rules:
        lines += await _watch(ctx, rules, repo, state, now, details)
    else:
        state.pop("watch_at", None)

    async with ctx.sessions() as session, session.begin():
        if lines:
            rows = [
                {
                    "subscription_id": ctx.subscription_id,
                    "kind": line.kind,
                    "key": line.key,
                    "line": line.text,
                    "state": AlertState.PENDING,
                    "created_at": now,
                }
                for line in lines
            ]
            await session.execute(
                insert(Alert)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["subscription_id", "key"])
            )
        sub = await session.get(Subscription, ctx.subscription_id, with_for_update=True)
        if sub is not None:
            sub.monitor = state
    details["recorded"] = len(lines)
    return details


async def deliver(
    sessions: Any, telegram: TelegramClient, subscription_id: int, *, now: datetime
) -> dict[str, Any]:
    """Send the subscription's pending alerts as one message."""
    async with sessions() as session, session.begin():
        await session.execute(
            update(Alert)
            .where(Alert.subscription_id == subscription_id)
            .where(Alert.state == AlertState.PENDING)
            .where(Alert.created_at < now - EXPIRE_AFTER)
            .values(state=AlertState.EXPIRED)
        )
        rows = list(
            await session.scalars(
                select(Alert)
                .where(Alert.subscription_id == subscription_id)
                .where(Alert.state == AlertState.PENDING)
                .order_by(Alert.id)
            )
        )
        sub = await session.get(Subscription, subscription_id)
    if not rows or sub is None:
        return {"sent": 0}
    text = messages.alert_message(f"{sub.repo_owner}/{sub.repo_name}", [r.line for r in rows])
    try:
        message_id = await telegram.send_message(sub.chat_id, text, thread_id=sub.thread_id)
    except TelegramError as exc:
        log.warning("alerts.send_failed", subscription_id=subscription_id, error=exc.description)
        return {"sent": 0, "pending": len(rows), "error": exc.description}
    async with sessions() as session, session.begin():
        await session.execute(
            update(Alert)
            .where(Alert.id.in_([r.id for r in rows]))
            .values(state=AlertState.SENT, sent_at=now, message_id=message_id)
        )
    log.info("alerts.sent", subscription_id=subscription_id, lines=len(rows))
    return {"sent": len(rows), "message_id": message_id}


async def _ref_lines(
    ctx: RepoContext, alerts: dict[str, Any], repo: str, since: datetime
) -> list[Line]:
    lines: list[Line] = []
    releases, tags = option(alerts, "release"), option(alerts, "tag")
    async with ctx.sessions() as session:
        if releases != OFF:
            rows = await session.scalars(
                select(Release)
                .where(Release.subscription_id == ctx.subscription_id)
                .where(Release.first_seen_at > since)
                .where(Release.baseline.is_(False), Release.draft.is_(False))
                .order_by(Release.first_seen_at)
            )
            for release in rows:
                if release.prerelease and releases != "all":
                    continue
                lines.append(
                    Line(
                        AlertKind.RELEASE,
                        f"release:{release.release_id}",
                        messages.alert_release(
                            repo, release.tag_name, release.url, release.prerelease
                        ),
                    )
                )
        if tags != OFF:
            snapshots = await session.scalars(
                select(TagSnapshot)
                .where(TagSnapshot.subscription_id == ctx.subscription_id)
                .where(TagSnapshot.taken_at > since)
                .where(TagSnapshot.baseline.is_(False))
                .order_by(TagSnapshot.taken_at)
            )
            for snapshot in snapshots:
                changes = snapshot.changes or {}
                kinds = ("deleted", "moved", "new") if tags == "all" else ("deleted", "moved")
                for change in kinds:
                    for tag in changes.get(change) or []:
                        old = tag.get("from") if change == "moved" else tag.get("commit")
                        new = tag.get("to") if change == "moved" else tag.get("commit")
                        lines.append(
                            Line(
                                AlertKind.TAG,
                                f"tag:{snapshot.id}:{tag['name']}:{change}",
                                messages.alert_tag(
                                    repo,
                                    change,
                                    str(tag["name"]),
                                    old if change != "new" else None,
                                    new if change != "deleted" else None,
                                ),
                            )
                        )
    return lines


async def _last_force_push(ctx: RepoContext) -> int:
    async with ctx.sessions() as session:
        last = await session.scalar(
            select(func.max(ActivityEvent.id))
            .where(ActivityEvent.subscription_id == ctx.subscription_id)
            .where(ActivityEvent.activity_type == FORCE_PUSH)
        )
    return int(last or 0)


async def _force_pushes(
    ctx: RepoContext, alerts: dict[str, Any], repo: str, after: Any, upto: int
) -> list[Line]:
    """Force-pushes stored since the previous run (row ids grow; the sync has already
    found the commits each one removed)."""
    if option(alerts, "force_push") == OFF or not isinstance(after, int):
        return []
    async with ctx.sessions() as session:
        events = await session.scalars(
            select(ActivityEvent)
            .where(ActivityEvent.subscription_id == ctx.subscription_id)
            .where(ActivityEvent.activity_type == FORCE_PUSH)
            .where(ActivityEvent.duplicate.is_(False))
            .where(ActivityEvent.id > after, ActivityEvent.id <= upto)
            .order_by(ActivityEvent.id)
        )
        return [
            Line(
                AlertKind.FORCE_PUSH,
                f"force_push:{event.event_id}",
                messages.alert_force_push(
                    repo,
                    ctx.default_branch,
                    len(event.removed_commits) if event.removed_commits else None,
                    event.actor,
                ),
            )
            for event in events
        ]


async def _security(
    ctx: RepoContext,
    alerts: dict[str, Any],
    repo: str,
    state: dict[str, Any],
    now: datetime,
    details: dict[str, Any],
) -> list[Line]:
    try:
        found, summary = await security.read_security(ctx.github, ctx.owner, ctx.name)
    except GitHubError as exc:
        log.warning("monitor.security_failed", subscription_id=ctx.subscription_id, error=str(exc))
        details["security"] = {"error": str(exc)}
        return []
    since = _time(state.get("security_at"))
    refused_before = set((state.get("security") or {}).get("unavailable") or {})
    state["security"] = summary | {"checked_at": now.isoformat()}
    state["security_at"] = now.isoformat()
    if since is None:
        details["security"] = {"baseline": len(found)}
        return []
    # A source that was unreadable at the previous check starts from a baseline too:
    # turning Dependabot on for a repository creates every existing alert at once.
    readable_now = refused_before - set(summary["unavailable"])
    new = [
        a
        for a in security.new_since(found, since)
        if a.source not in readable_now and severity_allowed(alerts, a.severity)
    ]
    details["security"] = {"new": len(new), "unavailable": sorted(summary["unavailable"])}
    if readable_now:
        details["security"]["baseline_sources"] = sorted(readable_now)
    return [
        Line(
            AlertKind.SECURITY,
            f"security:{a.source}:{a.key}",
            messages.alert_security(repo, a.source, a.severity, a.title, a.detail, a.url),
        )
        for a in new
    ]


async def _watch(
    ctx: RepoContext,
    rules: list[Any],
    repo: str,
    state: dict[str, Any],
    now: datetime,
    details: dict[str, Any],
) -> list[Line]:
    try:
        pulls = await watch.read_pulls(ctx.github, ctx.owner, ctx.name)
    except GitHubError as exc:
        log.warning("monitor.watch_failed", subscription_id=ctx.subscription_id, error=str(exc))
        details["watch"] = {"error": str(exc)}
        return []
    since = _time(state.get("watch_at"))
    state["watch_at"] = now.isoformat()
    if since is None:
        details["watch"] = {"baseline": len(pulls)}
        return []
    found = watch.events(pulls, rules, since=since, branch=ctx.default_branch)
    details["watch"] = {"events": len(found)}
    return [
        Line(
            AlertKind.WATCH,
            f"watch:{e.pull.number}:{e.event}",
            messages.alert_watch(
                repo,
                e.pull.number,
                e.pull.title,
                e.pull.url,
                e.pull.author,
                e.event,
                [rule.text for rule in e.rules],
            ),
        )
        for e in found
    ]


def _time(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) and value else None
