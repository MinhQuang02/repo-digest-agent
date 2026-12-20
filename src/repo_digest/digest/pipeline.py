"""The digest job (architecture §4, §7 and §12; ADR 0007 and 0009).

1. A digest left rendered but not fully sent is finished (sent, acknowledged)
   before anything else, so no content is sent twice.
2. A new digest catches up with a sync and fixes ``pending`` (HEAD, its tree and
   when it was read). Retries of the same job keep that digest and its pending.
3. A blocking cross-check (commit count, group coverage) holds the digest: the
   attempt fails and is retried; from the N-th attempt the chat is told the
   digest is delayed and the admin channel gets the details.
4. The model is probed (one tiny request with a hard time limit), then every group
   that passed the prefilter is analysed (stored as it finishes; the map), then
   the digest's lines are composed and checked for coverage (the reduce). A dead
   model, a failed analysis or a failed composition fails the attempt and is
   retried; late in the day's attempts, or when no retry is left, the digest goes
   out without that step (unanalysed groups only counted, lines taken from the
   analyses) and says so. The chat hears about a dead model from the second
   attempt, the admin channel at once.
5. The messages are rendered and stored, then sent one by one (each message_id is
   stored at once), then the checkpoint advances to ``pending`` in the same
   transaction that marks the digest acknowledged and, when there are analyses the
   guide has not taken in yet, queues a ``guide_update`` job.
6. The workspace is removed; the digest job ends and frees its slot.

The guide update (ADR 0009) is a job of its own, run after the due digests
(ADR 0018, ``run_guide_update``); a failure is retried and otherwise only leaves
``guide_sha`` behind.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import structlog
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from repo_digest.agent.models import ModelDownError, check_model
from repo_digest.agent.tools import CodeDeps
from repo_digest.digest.analysis import AnalysisRun, GroupAnalysisResult, analyze_groups
from repo_digest.digest.compose import DigestDraft, compose, fallback_draft
from repo_digest.digest.groups import ChangeGroup, load_groups
from repo_digest.github.client import GitHubError
from repo_digest.guide.sections import BY_NAME, assemble, check_guide
from repo_digest.guide.store import read_version, write_version
from repo_digest.guide.update import ALWAYS, parse_guide, stale_sections, update_guide
from repo_digest.guide.workspace import create_workspace, remove_workspace
from repo_digest.monitor import ci as ci_state
from repo_digest.scheduler import queue
from repo_digest.storage.models import (
    Checkpoint,
    Delivery,
    Digest,
    DigestStatus,
    GroupAnalysis,
    GuideVersion,
    Job,
    JobKind,
    Run,
    Subscription,
    SubscriptionStatus,
)
from repo_digest.telegram import messages
from repo_digest.telegram.client import ChatMigratedError, ChatUnavailableError
from repo_digest.telegram.render import DigestView, Item, Link, render
from repo_digest.tracking.collect import Position, collect
from repo_digest.tracking.context import RepoContext

if TYPE_CHECKING:
    from repo_digest.jobs.handlers import Services

log = structlog.get_logger(__name__)

# From this attempt (45 min after the first), a digest whose commit count GitHub
# could not confirm (the comparison failed, not disagreed) is sent with a note.
UNCONFIRMED_COUNT_FROM_ATTEMPT = 3
EDITING_FAILED = "các dòng lấy thẳng từ phân tích từng thay đổi (bước biên tập lỗi)"


class DigestHeldError(RuntimeError):
    """A blocking cross-check failed: nothing is sent or acknowledged; retried later."""


@dataclass(frozen=True)
class SubInfo:
    id: int
    repo: str
    branch: str
    chat_id: int
    thread_id: int | None
    timezone: str
    guide_version_id: int | None
    guide_sha: str | None
    ci: dict[str, Any] | None = None  # the default branch's CI (the last sync's, then fresh)


async def run_digest(
    services: "Services", job: Job, start: Position | None
) -> dict[str, Any] | None:
    """The digest's details, or None when the subscription is not active."""
    async with services.sessions() as session:
        sub = await session.get(Subscription, job.subscription_id)
        if sub is None or sub.status != SubscriptionStatus.ACTIVE:
            return None
        ctx = services.repo_context(sub)
        info = _info(sub)
        open_digest = await session.scalar(
            select(Digest).where(
                Digest.subscription_id == sub.id,
                Digest.status.in_([DigestStatus.COLLECTING, DigestStatus.RENDERED]),
            )
        )
    details: dict[str, Any] = {}
    run_id = await _run_id(services, job)
    digest: Digest | None = None
    if open_digest is not None:
        if open_digest.status == DigestStatus.RENDERED:
            details["finished_earlier"] = await _deliver_and_ack(
                services, info, open_digest, run_id
            )
            if open_digest.job_id == job.id:
                return details
        elif open_digest.job_id == job.id:
            digest = open_digest  # a retry of this job: same pending, reuse the analyses
        else:
            await _set_status(services, open_digest.id, DigestStatus.ABANDONED)
            details["abandoned"] = open_digest.id
    if digest is None:
        digest = await _start(services, ctx, info, job, start)
    workspace = services.workspaces_dir / f"{info.id}-digest-{digest.pending_sha[:12]}"
    try:
        details |= await _produce(services, ctx, info, digest, workspace, job)
        details["delivery"] = await _deliver_and_ack(services, info, digest, run_id)
    finally:
        await remove_workspace(workspace)
    return details


async def run_guide_update(services: "Services", job: Job) -> dict[str, Any] | None:
    """Update the guide with the analyses of the digests acknowledged since it was
    written, at the latest acknowledged digest's HEAD. None when the subscription is
    gone or importing."""
    async with services.sessions() as session:
        sub = await session.get(Subscription, job.subscription_id)
        if sub is None or sub.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAUSED):
            return None
        ctx = services.repo_context(sub)
        info = _info(sub)
        digest = await session.scalar(
            select(Digest)
            .where(Digest.subscription_id == sub.id, Digest.status == DigestStatus.ACKED)
            .order_by(Digest.acked_at.desc(), Digest.id.desc())
            .limit(1)
        )
    if digest is None:
        return {"skipped": "no acknowledged digest"}
    if digest.pending_sha == info.guide_sha:
        return {"skipped": "the guide is current"}
    return await _update_guide(services, ctx, info, digest)


async def _start(
    services: "Services",
    ctx: RepoContext,
    info: SubInfo,
    job: Job,
    start: Position | None,
) -> Digest:
    report = await collect(ctx, start=start)
    if report["verdict"] == "hold":
        count, coverage = report["checks"]["commit_count"], report["checks"]["group_coverage"]
        blocking = []
        unconfirmed = "error" in count  # GitHub's comparison failed: nothing to compare
        if unconfirmed:
            blocking.append(f"không đối chiếu được số commit với GitHub ({count['error']})")
        elif count.get("mismatch"):
            blocking.append(f"số commit lệch với GitHub: {count}")
        if coverage["uncovered"] or coverage["duplicated"]:
            blocking.append(f"nhóm PR không phủ đúng: {coverage}")
        issues = list(report["checks"]["warnings"]) + list(report["limitations"])
        if (
            unconfirmed
            and len(blocking) == 1
            and (job.attempt >= UNCONFIRMED_COUNT_FROM_ATTEMPT or await _is_last(services, job))
        ):
            # Git's own count stands; the digest goes out and says it was not confirmed.
            report["verdict"] = "warn"
            report["limitations"] = [
                *report["limitations"],
                "không đối chiếu được số commit với GitHub",
            ]
            report["checks"]["warnings"] = [*report["checks"]["warnings"], blocking[0]]
        else:
            await services.admin.notify(
                messages.admin_cross_checks(info.id, info.repo, "hold", blocking + issues)
            )
            if job.attempt >= services.config.digest_held_notice_after and await _first_time(
                services, job, "chat_told"
            ):
                await _send_chat(services, info, messages.digest_delayed(info.repo))
            raise DigestHeldError("; ".join(blocking))
    issues = list(report["checks"]["warnings"]) + list(report["limitations"])
    if issues:
        await services.admin.notify(
            messages.admin_cross_checks(info.id, info.repo, report["verdict"], issues)
        )
    head = report["head"]
    tree = (await ctx.mirror.commits([head]))[head].tree
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, info.id)
        observed_at = sub.head_observed_at if sub and sub.head_observed_at else services.clock()
        digest = Digest(
            subscription_id=info.id,
            job_id=job.id,
            from_seq=report["start"]["checkpoint_seq"],
            from_sha=report["start"]["sha"],
            pending_sha=head,
            pending_tree=tree,
            pending_observed_at=observed_at,
            report=report,
        )
        session.add(digest)
    log.info("digest.started", subscription_id=info.id, digest_id=digest.id, added=report["added"])
    return digest


async def _produce(
    services: "Services",
    ctx: RepoContext,
    info: SubInfo,
    digest: Digest,
    workspace: Path,
    job: Job,
) -> dict[str, Any]:
    """Analyses, composition and rendering; returns statistics. Idempotent per digest.

    The model is probed first. A dead model, a failed analysis or a failed
    composition fails the attempt (the retry redoes only what is missing), unless
    it is time to fall back (``_may_fall_back``, decided when the failure
    happens): then the digest goes out without that step and says so.
    """
    if digest.status == DigestStatus.RENDERED:
        return {}
    groups = await load_groups(services.sessions, info.id, digest.report)
    analysed = [g for g in groups if not g.prefilter]
    stats: dict[str, Any] = {"groups": len(groups), "analysed": len(analysed)}
    analyses = await _analyses(services, digest, analysed)
    todo = [g for g in analysed if g.key not in analyses]
    draft = DigestDraft.model_validate(digest.draft) if digest.draft else None
    notes: list[str] = []
    model_down = False
    if todo or (draft is None and analysed):
        model, settings, label = services.model_factory()("glm")
        try:
            await check_model(model, settings, services.config)
            if todo:
                stats["analysis_agents"], failed = await _analyse(
                    services, ctx, info, digest, workspace, todo, model, settings, label
                )
                analyses = await _analyses(services, digest, analysed)
                if failed:
                    if await _first_time(services, job, "admin_analysis"):
                        await services.admin.notify(
                            messages.admin_note(
                                f"#{info.id} {info.repo}: không phân tích được {failed}"
                            )
                        )
                    if not await _may_fall_back(services, job):
                        await _tell_late(services, info, job)
                        count = f"{len(failed)} of {len(analysed)}"
                        raise RuntimeError(f"analysis failed for {count} groups: {failed[:10]}")
            if draft is None and analyses:
                titles = {g.key: (g.pull_request or {}).get("title", "") for g in analysed}
                try:
                    draft, stats["compose"] = await _retrying(
                        services, model, settings, "compose",
                        lambda: compose(
                            model, settings, repo=info.repo, analyses=analyses, titles=titles,
                            context=_context_line(digest),
                        ),
                    )  # fmt: skip
                except Exception as exc:
                    await check_model(model, settings, services.config)  # dead, or a bad answer?
                    error = f"{type(exc).__name__}: {str(exc)[:300]}"
                    if await _first_time(services, job, "admin_compose"):
                        await services.admin.notify(
                            messages.admin_note(
                                f"#{info.id} {info.repo}: soạn bản tin lỗi ({error})"
                            )
                        )
                    if not await _may_fall_back(services, job):
                        await _tell_late(services, info, job)
                        raise
                    log.warning("digest.compose_fallback", subscription_id=info.id, error=error)
                    draft = fallback_draft(analyses)
                    notes.append(EDITING_FAILED)
        except ModelDownError as exc:
            if not await _may_fall_back(services, job):
                await _tell_model_down(services, info, job, str(exc))
                raise
            model_down = True
            await services.admin.notify(
                messages.admin_note(
                    f"#{info.id} {info.repo}: model không phản hồi ({exc}); "
                    "gửi bản tin không kèm phần phân tích còn thiếu"
                )
            )
            analyses = await _analyses(services, digest, analysed)  # those finished earlier
            if draft is None and analyses:
                draft = fallback_draft(analyses)
                notes.append(EDITING_FAILED)
    unanalysed = [g for g in analysed if g.key not in analyses]
    if unanalysed:
        labels = ", ".join(g.links(info.repo)[0].label for g in unanalysed[:10])
        cause = " do model phân tích không phản hồi" if model_down else ""
        more = f" và {len(unanalysed) - 10} khác" if len(unanalysed) > 10 else ""
        notes.insert(
            0,
            f"{len(unanalysed)} thay đổi chưa phân tích được{cause}, chỉ được đếm ({labels}{more})",
        )
    draft = draft or DigestDraft(entries=[], rest=[], rest_hint="")
    info = replace(info, ci=await _current_ci(services, info))
    view = build_view(info, digest, groups, draft, services.clock())
    view.unanalysed = len(unanalysed)
    view.limitations += notes
    texts = render(view)
    kind = "empty" if not groups else "notable" if view.items else "quiet"
    async with services.sessions() as session, session.begin():
        row = await session.get(Digest, digest.id, with_for_update=True)
        assert row is not None  # noqa: S101
        row.draft = draft.model_dump()
        row.kind = kind
        row.status = DigestStatus.RENDERED
        row.rendered_at = services.clock()
        for seq, text in enumerate(texts):
            session.add(Delivery(digest_id=digest.id, seq=seq, text=text))
    digest.status = DigestStatus.RENDERED
    stats |= {"kind": kind, "messages": len(texts), "items": len(view.items)}
    log.info("digest.rendered", subscription_id=info.id, digest_id=digest.id, **stats)
    return stats


def build_view(
    info: SubInfo, digest: Digest, groups: list[ChangeGroup], draft: DigestDraft, now: datetime
) -> DigestView:
    repo, report = info.repo, digest.report
    by_key = {g.key: g for g in groups}
    base = f"https://github.com/{repo}"
    items = []
    for entry in draft.entries:
        links: dict[str, Link] = {}
        for key in entry.groups:
            for link in by_key[key].links(repo) if key in by_key else ():
                links.setdefault(link.url, link)
        items.append(Item(entry.section, entry.text, tuple(links.values()), len(entry.groups)))
    prefiltered = [g for g in groups if g.prefilter]
    shown = {key for entry in draft.entries for key in entry.groups if key in by_key}
    rewrites = []
    if report.get("removed"):
        shas = ", ".join(s[:7] for s in report["removed"][:5])
        rewrites.append(
            f"{len(report['removed'])} commit đã báo trước đây bị loại khỏi nhánh ({shas})"
        )
    if report.get("temporary"):
        shas = ", ".join(s[:7] for s in report["temporary"][:5])
        rewrites.append(f"force-push ghi đè {len(report['temporary'])} commit tạm ({shas})")
    tags = report.get("tags") or {}
    release_names = list(report.get("releases") or [])
    tag_changes = [f"{t['name']} (xóa)" for t in tags.get("deleted", [])]
    tag_changes += [f"{t['name']} (di chuyển)" for t in tags.get("moved", [])]
    hint = draft.rest_hint or ("CI, test" if prefiltered else "")
    return DigestView(
        repo=repo,
        date=f"{now.astimezone(ZoneInfo(info.timezone)):%d/%m/%Y}",
        branch=info.branch,
        changes=len(groups),
        commits=int(report.get("added", 0)),
        compare_url=f"{base}/compare/{digest.from_sha[:12]}...{digest.pending_sha[:12]}"
        if groups
        else None,
        rewrites=rewrites,
        releases=[Link(n, f"{base}/releases/tag/{quote(n, safe='')}") for n in release_names],
        tags=[
            Link(t["name"], f"{base}/tree/{quote(t['name'], safe='')}")
            for t in tags.get("new", [])
            if t["name"] not in release_names
        ],
        tag_changes=tag_changes,
        items=items,
        rest=len(groups) - len(shown),  # counted: rest, prefiltered and unanalysed groups
        rest_hint=hint,
        limitations=list(report.get("limitations") or []),
        **_ci_failing(info.ci),
    )


async def _current_ci(services: "Services", info: SubInfo) -> dict[str, Any] | None:
    """The default branch's CI as GitHub reports it now, so the digest never shows a red
    branch the hourly sync saw before a fix; the last sync's state when GitHub cannot
    answer. Not stored: the monitors compare with what they stored themselves."""
    owner, name = info.repo.split("/", 1)
    try:
        now = await ci_state.read_ci(
            services.github, owner, name, info.branch, now=services.clock()
        )
    except GitHubError as exc:
        log.warning("digest.ci_unreadable", subscription_id=info.id, error=str(exc))
        return info.ci
    return ci_state.kept(info.ci, now)


def _ci_failing(ci: dict[str, Any] | None) -> dict[str, Any]:
    """The digest's CI line: only while the default branch is red (ADR 0025)."""
    if not ci or ci.get("state") != "failing":
        return {}
    if not re.fullmatch(r"[0-9a-f]{40}", str(ci.get("sha"))):
        return {}
    names = [str(f["name"]) for f in ci.get("failing") or [] if isinstance(f, dict)]
    return {"ci_failing_sha": str(ci["sha"]), "ci_failing": names}


async def _deliver_and_ack(
    services: "Services", info: SubInfo, digest: Digest, run_id: int | None
) -> dict[str, Any]:
    """Send the unsent messages in order, then acknowledge in one transaction."""
    async with services.sessions() as session:
        pending = list(
            await session.scalars(
                select(Delivery)
                .where(Delivery.digest_id == digest.id, Delivery.message_id.is_(None))
                .order_by(Delivery.seq)
            )
        )
    for delivery in pending:
        message_id = await _send_chat(services, info, delivery.text, required=True)
        async with services.sessions() as session, session.begin():
            await session.execute(
                update(Delivery)
                .where(Delivery.id == delivery.id)
                .values(message_id=message_id, sent_at=services.clock())
            )
    async with services.sessions() as session, session.begin():
        await session.get(Subscription, info.id, with_for_update=True)  # serialize acks
        seq = await session.scalar(
            select(func.max(Checkpoint.seq)).where(Checkpoint.subscription_id == info.id)
        )
        session.add(
            Checkpoint(
                subscription_id=info.id,
                seq=(seq or 0) + 1,
                sha=digest.pending_sha,
                tree=digest.pending_tree,
                observed_at=digest.pending_observed_at,
                run_id=run_id,
            )
        )
        row = await session.get(Digest, digest.id, with_for_update=True)
        assert row is not None  # noqa: S101
        row.status, row.acked_at = DigestStatus.ACKED, services.clock()
        guide = await _queue_guide_update(session, services, info)
    digest.status = DigestStatus.ACKED
    log.info("digest.acked", subscription_id=info.id, digest_id=digest.id, sha=digest.pending_sha)
    return {
        "sent": len(pending), "checkpoint": (seq or 0) + 1, "sha": digest.pending_sha,
        "guide_update": guide,
    }  # fmt: skip


async def _queue_guide_update(session: AsyncSession, services: "Services", info: SubInfo) -> str:
    """Queue the guide update if acknowledged analyses are newer than the guide."""
    if info.guide_version_id is None:
        return "no guide"
    version = await session.get(GuideVersion, info.guide_version_id)
    if version is None:
        return "no guide"
    behind = await session.scalar(
        select(func.count())
        .select_from(GroupAnalysis)
        .join(Digest, Digest.id == GroupAnalysis.digest_id)
        .where(
            GroupAnalysis.subscription_id == info.id,
            Digest.status == DigestStatus.ACKED,
            Digest.acked_at >= version.created_at,
        )
    )
    if not behind:
        return "nothing new for the guide"
    queued = await queue.enqueue(
        session, info.id, JobKind.GUIDE_UPDATE, scheduled_at=services.clock()
    )
    return "queued" if queued is not None else "already queued"


async def _update_guide(
    services: "Services", ctx: RepoContext, info: SubInfo, digest: Digest
) -> dict[str, Any]:
    if info.guide_version_id is None or services.sandbox is None:
        return {"skipped": "no guide"}
    async with services.sessions() as session:
        version = await session.get(GuideVersion, info.guide_version_id)
        if version is None:
            return {"skipped": "no guide"}
        rows = await session.execute(
            select(GroupAnalysis.group_key, GroupAnalysis.analysis)
            .join(Digest, Digest.id == GroupAnalysis.digest_id)
            .where(
                GroupAnalysis.subscription_id == info.id,
                Digest.status == DigestStatus.ACKED,
                Digest.acked_at >= version.created_at,
            )
            .order_by(GroupAnalysis.id)
        )
        analyses = [{"group": key, **analysis} for key, analysis in rows]
        # Commits that force-pushes removed, from every digest the guide has not seen.
        reports = await session.scalars(
            select(Digest.report).where(
                Digest.subscription_id == info.id,
                Digest.status == DigestStatus.ACKED,
                Digest.acked_at >= version.created_at,
            )
        )
        removed = list(dict.fromkeys(sha for r in reports for sha in r.get("removed") or []))
    if not analyses:
        return {"skipped": "no analysed changes since the guide"}
    sub_dir = services.subscription_dir(info.id)
    sections = parse_guide(read_version(sub_dir, version.path))
    workspace = services.workspaces_dir / f"{info.id}-guide-{digest.pending_sha[:12]}"
    await create_workspace(ctx.mirror, digest.pending_sha, workspace)
    config = services.config
    try:
        # Sections citing paths that were moved or removed must be rewritten (ADR 0009).
        # When that is more than one response can hold, a rebaseline rebuilds the guide.
        stale = await asyncio.to_thread(stale_sections, workspace, sections)
        rewrite = sum(BY_NAME[name].cap for name in {*stale, ALWAYS})
        if rewrite > config.glm_max_tokens // 2:
            return await _rebaseline_instead(services, info, sorted(stale))
        model, settings, label = services.model_factory()("glm")
        deps = CodeDeps(
            sandbox=services.sandbox,
            workspace=workspace.name,
            label="guide-update",
            tool_budget=config.analysis_tool_budget * 2,
            finish="return the updated sections",
        )
        limit = config.guide_update_timeout_seconds  # None: no limit (the default)
        await check_model(model, settings, config)  # a dead model fails fast here

        async def one_update() -> tuple[dict[str, str], list[dict[str, str]]]:
            deps.tools_used = 0
            new_sections, changes = await update_guide(
                model, settings, deps, repo=info.repo, old_sha=version.sha,
                new_sha=digest.pending_sha, sections=sections, analyses=analyses,
                rewritten=removed, root=workspace, stale=stale,
            )  # fmt: skip
            if problems := check_guide(workspace, new_sections):
                raise RuntimeError("updated guide failed its check: " + "; ".join(problems)[:500])
            return new_sections, changes

        try:
            async with asyncio.timeout(limit):
                new_sections, changes = await _retrying(
                    services, model, settings, "guide-update", one_update
                )
        except TimeoutError:
            raise RuntimeError(
                f"no valid update within {limit} s ({deps.stats.requests} responses)"
            ) from None
    finally:
        await remove_workspace(workspace)
    markdown = assemble(info.repo, digest.pending_sha, label, new_sections, services.clock())
    path = await write_version(sub_dir, digest.pending_sha, markdown)
    tokens = sum(len(text) // 4 for text in new_sections.values())
    async with services.sessions() as session, session.begin():
        row = GuideVersion(
            subscription_id=info.id, sha=digest.pending_sha, path=path, model=label,
            kind="update", tokens=tokens, created_at=services.clock(),
            details={"changes": changes, "from": version.sha, "stats": deps.stats.as_dict()},
        )  # fmt: skip
        session.add(row)
        await session.flush()
        sub = await session.get(Subscription, info.id, with_for_update=True)
        if sub is not None:
            sub.guide_version_id, sub.guide_sha = row.id, digest.pending_sha
    log.info("guide.updated", subscription_id=info.id, sha=digest.pending_sha, changes=changes)
    return {"path": path, "tokens": tokens, "changes": changes}


async def _rebaseline_instead(
    services: "Services", info: SubInfo, stale: list[str]
) -> dict[str, Any]:
    """Too many sections went stale for one update: queue a rebaseline and say so."""
    async with services.sessions() as session, session.begin():
        sub = await session.get(Subscription, info.id)
        model = sub.import_model if sub is not None else "glm"
        queued = await queue.enqueue(
            session, info.id, JobKind.REBASELINE, scheduled_at=services.clock(),
            payload={"model": model},
        )  # fmt: skip
    log.warning("guide.rebaseline_queued", subscription_id=info.id, stale=stale)
    await services.admin.notify(
        messages.admin_note(
            f"#{info.id} {info.repo}: {len(stale)} mục guide trích đường dẫn đã bị dời hoặc "
            f"xoá ({', '.join(stale)}), quá nhiều để cập nhật một lần; đã xếp rebaseline."
        )
    )
    return {"skipped": "too many stale sections", "stale": stale, "rebaseline": bool(queued)}


async def _send_chat(
    services: "Services", info: SubInfo, text: str, *, required: bool = False
) -> int | None:
    """Post to the subscription's chat, following a supergroup upgrade once."""
    from repo_digest.jobs.handlers import pause

    chat_id = info.chat_id
    for _ in range(2):
        try:
            return await services.telegram.send_message(chat_id, text, thread_id=info.thread_id)
        except ChatMigratedError as exc:
            chat_id = exc.new_chat_id
            async with services.sessions() as session, session.begin():
                sub = await session.get(Subscription, info.id, with_for_update=True)
                if sub is not None:
                    sub.chat_id = chat_id
        except ChatUnavailableError as exc:
            await pause(services, info.id, f"bot không gửi được tin ({exc.description})")
            if required:
                raise
            return None
    raise RuntimeError("chat migrated twice")


async def _analyse(
    services: "Services",
    ctx: RepoContext,
    info: SubInfo,
    digest: Digest,
    workspace: Path,
    todo: list[ChangeGroup],
    model: Model,
    settings: ModelSettings,
    label: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Analyse ``todo`` (the map step), storing each analysis as it finishes."""
    guide = await _guide_text(services, info)
    if not await asyncio.to_thread(workspace.exists):
        await create_workspace(ctx.mirror, digest.pending_sha, workspace)
    run = AnalysisRun(
        services.sandbox,  # type: ignore[arg-type]
        workspace.name, ctx.mirror, model, settings, services.config,
    )  # fmt: skip

    async def save(group: ChangeGroup, result: GroupAnalysisResult) -> None:
        async with services.sessions() as session, session.begin():
            session.add(
                GroupAnalysis(
                    subscription_id=info.id,
                    digest_id=digest.id,
                    group_key=group.key,
                    group_head=group.last,
                    analysis=result.model_dump(),
                    model=label,
                )
            )

    return await analyze_groups(run, guide, todo, save)


async def _retrying[T](
    services: "Services",
    model: Model,
    settings: ModelSettings,
    label: str,
    run: Callable[[], Awaitable[T]],
) -> T:
    """Run an agent step again after a failure (a dropped connection, an output that
    never passed its checks), up to ``GUIDE_AGENT_ATTEMPTS`` times, probing the model
    in between: a dead model ends it at once (``ModelDownError``)."""
    attempts = services.config.guide_agent_attempts
    for attempt in range(1, attempts + 1):
        try:
            return await run()
        except ModelDownError:
            raise
        except Exception as exc:
            if attempt == attempts:
                raise
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
            log.warning("agent.retried", agent=label, attempt=attempt, error=error)
            await check_model(model, settings, services.config)
    raise AssertionError("unreachable")


async def _is_last(services: "Services", job: Job) -> bool:
    """Whether a failure now would not be retried before the next run."""
    async with services.sessions() as session:
        return not await queue.will_retry(session, job, services.clock())


async def _may_fall_back(services: "Services", job: Job) -> bool:
    """Quality first: a failed agent step is retried, and the digest goes out without
    it only late in the day's attempts, or when no retry is left (it must arrive).
    Decided when the failure happens, since an attempt can run for a long time."""
    if job.attempt >= services.config.digest_fallback_from_attempt:
        return True
    return await _is_last(services, job)


async def _first_time(services: "Services", job: Job, flag: str) -> bool:
    """Set ``flag`` on the job, which keeps it across attempts; True the first time."""
    async with services.sessions() as session, session.begin():
        updated = await session.scalar(
            update(Job)
            .where(Job.id == job.id, ~Job.payload.has_key(flag))
            .values(payload=Job.payload.op("||")(func.jsonb_build_object(flag, True)))
            .returning(Job.id)
        )
    return updated is not None


async def _tell_late(services: "Services", info: SubInfo, job: Job) -> None:
    """Tell the chat once that the digest will be late (an agent step is retried)."""
    if job.attempt >= services.config.digest_held_notice_after and await _first_time(
        services, job, "chat_told"
    ):
        await _send_chat(services, info, messages.digest_late(info.repo))


async def _tell_model_down(services: "Services", info: SubInfo, job: Job, error: str) -> None:
    """The admin channel at once, the chat from the second attempt (a short outage
    should not alarm anyone), each once per digest."""
    if await _first_time(services, job, "admin_model_down"):
        await services.admin.notify(
            messages.admin_note(
                f"#{info.id} {info.repo}: model phân tích không phản hồi ({error}); "
                f"bản tin được thử lại (lần {job.attempt})"
            )
        )
    if job.attempt >= 2 and await _first_time(services, job, "chat_told"):
        await _send_chat(services, info, messages.model_down(info.repo))


async def _analyses(
    services: "Services", digest: Digest, groups: list[ChangeGroup]
) -> dict[str, dict[str, Any]]:
    """This digest's analyses; unchanged groups reuse an earlier digest's analysis."""
    async with services.sessions() as session, session.begin():
        own = {
            row.group_key: row
            for row in await session.scalars(
                select(GroupAnalysis).where(GroupAnalysis.digest_id == digest.id)
            )
        }
        for group in groups:
            if group.key in own:
                continue
            earlier = await session.scalar(
                select(GroupAnalysis)
                .where(
                    GroupAnalysis.subscription_id == digest.subscription_id,
                    GroupAnalysis.group_key == group.key,
                    GroupAnalysis.group_head == group.last,
                )
                .order_by(GroupAnalysis.id.desc())
                .limit(1)
            )
            if earlier is not None:
                copy = GroupAnalysis(
                    subscription_id=digest.subscription_id, digest_id=digest.id,
                    group_key=group.key, group_head=group.last,
                    analysis=earlier.analysis, model=earlier.model,
                )  # fmt: skip
                session.add(copy)
                own[group.key] = copy
    keys = {g.key for g in groups}
    return {key: row.analysis for key, row in own.items() if key in keys}


async def _guide_text(services: "Services", info: SubInfo) -> str:
    if info.guide_version_id is None:
        return "(no project guide yet)"
    async with services.sessions() as session:
        version = await session.get(GuideVersion, info.guide_version_id)
    if version is None:
        return "(no project guide yet)"
    text = read_version(services.subscription_dir(info.id), version.path)
    return f"(describes commit {version.sha})\n{text}"


def _context_line(digest: Digest) -> str:
    report = digest.report
    parts = [f"Changes from {digest.from_sha[:12]} to {digest.pending_sha[:12]}."]
    if report.get("releases"):
        parts.append(f"New releases (shown separately): {report['releases']}.")
    if report.get("removed") or report.get("temporary"):
        parts.append("History was rewritten (a warning is shown separately).")
    return " ".join(parts)


async def _run_id(services: "Services", job: Job) -> int | None:
    async with services.sessions() as session:
        return await session.scalar(
            select(Run.id).where(Run.job_id == job.id).order_by(Run.id.desc()).limit(1)
        )


async def _set_status(services: "Services", digest_id: int, status: DigestStatus) -> None:
    async with services.sessions() as session, session.begin():
        await session.execute(update(Digest).where(Digest.id == digest_id).values(status=status))


def _info(sub: Subscription) -> SubInfo:
    return SubInfo(
        id=sub.id,
        repo=f"{sub.repo_owner}/{sub.repo_name}",
        branch=sub.default_branch,
        chat_id=sub.chat_id,
        thread_id=sub.thread_id,
        timezone=sub.timezone,
        guide_version_id=sub.guide_version_id,
        guide_sha=sub.guide_sha,
        ci=(sub.monitor or {}).get("ci"),
    )


__all__ = ["DigestHeldError", "build_view", "run_digest", "run_guide_update"]
