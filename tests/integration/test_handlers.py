from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.agent.models import ModelDownError
from repo_digest.guide.builder import GuideBuildError
from repo_digest.jobs.handlers import Services, handle, on_final_failure
from repo_digest.storage.models import (
    ActivityEvent,
    Checkpoint,
    CommitDiff,
    CommitFacts,
    Digest,
    GuideVersion,
    Job,
    JobKind,
    Release,
    RunResult,
    Subscription,
    SubscriptionStatus,
    TagSnapshot,
)
from tests.agents import ScriptedGuideModel
from tests.integration.conftest import (
    ADMIN_CHAT,
    GITHUB_API,
    TELEGRAM,
    Clock,
    FakeGitHub,
    Origin,
    add_active,
    add_subscription,
    sent_texts,
    telegram_ok,
)


def job_for(sub: Subscription, kind: JobKind, **payload: object) -> Job:
    return Job(id=1, subscription_id=sub.id, kind=kind, attempt=1, max_attempts=3, payload=payload)


def chat_ok(router: respx.MockRouter) -> None:
    router.post(f"{TELEGRAM}/getChatMember").respond(
        json={"ok": True, "result": {"status": "member"}}
    )
    router.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())


# Import


async def test_import_records_base_clones_and_activates_in_one_step(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    head = github.origin.head()
    github.origin.git("tag", "v0.1")
    github.release(1, "v0.1", clock() - timedelta(days=30))
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    outcome = await handle(services, job_for(sub, JobKind.IMPORT))

    assert outcome.result == RunResult.OK
    assert outcome.details["cloned"] is True
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
        checkpoint = await session.scalar(select(Checkpoint))
        snapshot = await session.scalar(select(TagSnapshot))
        release = await session.scalar(select(Release))
    assert updated is not None
    assert updated.status == SubscriptionStatus.ACTIVE
    assert updated.base_sha == head
    assert updated.next_run_at == datetime(2026, 10, 16, 1, 0, tzinfo=UTC)  # tomorrow 08:00
    assert checkpoint is not None
    assert (checkpoint.seq, checkpoint.sha, checkpoint.observed_at) == (0, head, clock())
    assert (services.subscription_dir(sub.id) / "mirror.git" / "HEAD").exists()
    assert snapshot is not None
    assert snapshot.baseline
    assert list(snapshot.tags) == ["v0.1"]
    assert release is not None
    assert release.baseline  # published before the import: never reported
    async with services.sessions() as session:
        version = await session.scalar(select(GuideVersion))
    assert version is not None
    assert (updated.guide_version_id, updated.guide_sha) == (version.id, head)
    assert (version.sha, version.kind, version.model) == (head, "import", "scripted glm")
    guide_file = services.subscription_dir(sub.id) / version.path
    assert guide_file.read_text().count("\n## ") == 11
    assert not (services.subscription_dir(sub.id) / "staging").exists() or not any(
        (services.subscription_dir(sub.id) / "staging").iterdir()
    )
    assert outcome.details["guide"]["tokens"] == version.tokens
    [ready] = sent_texts(mock_http, -1001)
    assert "đã sẵn sàng" in ready
    assert "08:00 16/10/2026" in ready


async def test_retried_import_keeps_its_original_base(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    base = github.origin.head()
    github.origin.commit("later", {"python/app.py": "print(2)\n"})
    observed = clock() - timedelta(hours=2)
    sub = await add_subscription(
        services.sessions,
        status=SubscriptionStatus.IMPORTING,
        base_sha=base,
        base_observed_at=observed,
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    await handle(services, job_for(sub, JobKind.IMPORT))

    async with services.sessions() as session:
        checkpoint = await session.scalar(select(Checkpoint))
    assert checkpoint is not None
    assert (checkpoint.sha, checkpoint.observed_at) == (base, observed)


async def test_final_import_failure_marks_failed_and_tells_everyone(
    services: Services, mock_http: respx.MockRouter
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    await on_final_failure(services, job_for(sub, JobKind.IMPORT), "GitHubError: boom")

    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert (updated.status, updated.status_reason) == (
        SubscriptionStatus.FAILED,
        "GitHubError: boom",
    )
    assert "Import thất bại" in sent_texts(mock_http, ADMIN_CHAT)[0]
    assert "thất bại" in sent_texts(mock_http, -1001)[0]


async def test_import_pauses_when_the_bot_was_removed(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    kicked = {"ok": False, "error_code": 403, "description": "Forbidden: bot was kicked"}
    mock_http.post(f"{TELEGRAM}/sendMessage").mock(
        side_effect=lambda request: httpx.Response(
            403 if b'"chat_id":-1001' in request.content else 200,
            json=kicked if b'"chat_id":-1001' in request.content else telegram_ok(),
        )
    )

    await handle(services, job_for(sub, JobKind.IMPORT))

    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert updated.status == SubscriptionStatus.PAUSED
    assert "Tạm dừng" in sent_texts(mock_http, ADMIN_CHAT)[0]


# Sync: probes


async def test_sync_pauses_when_the_repository_disappears(
    services: Services, mock_http: respx.MockRouter
) -> None:
    sub = await add_subscription(services.sessions)
    mock_http.get(f"{GITHUB_API}/repositories/123").respond(404, json={"message": "Not Found"})
    chat_ok(mock_http)

    outcome = await handle(services, job_for(sub, JobKind.SYNC))

    assert outcome.details["transition"] == "paused"
    assert "collection" not in outcome.details
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert updated.status == SubscriptionStatus.PAUSED
    assert updated.last_sync_at is not None


async def test_sync_resumes_a_paused_subscription(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    sub = await add_active(
        services.sessions,
        github.origin.head(),
        clock() - timedelta(hours=1),
        status=SubscriptionStatus.PAUSED,
        status_reason="bot removed",
    )
    chat_ok(mock_http)

    outcome = await handle(services, job_for(sub, JobKind.SYNC))

    assert outcome.details["transition"] == "resumed"
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert (updated.status, updated.status_reason) == (SubscriptionStatus.ACTIVE, None)
    assert updated.next_run_at is not None
    assert updated.next_run_at > clock()
    assert "Đã tự bật lại" in sent_texts(mock_http, ADMIN_CHAT)[0]


async def test_sync_follows_renames_and_supergroup_upgrades(
    services: Services, mock_http: respx.MockRouter, origin: Origin, clock: Clock
) -> None:
    origin.git("branch", "-m", "main", "trunk")
    origin.branch = "trunk"
    FakeGitHub(mock_http, origin, name="sglang-new")
    sub = await add_active(services.sessions, origin.head(), clock() - timedelta(hours=1))
    mock_http.post(f"{TELEGRAM}/getChatMember").respond(
        400,
        json={
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: group chat was upgraded to a supergroup chat",
            "parameters": {"migrate_to_chat_id": -1009999},
        },
    )
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    outcome = await handle(services, job_for(sub, JobKind.SYNC))

    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert (updated.repo_name, updated.default_branch, updated.chat_id) == (
        "sglang-new",
        "trunk",
        -1009999,
    )
    assert updated.status == SubscriptionStatus.ACTIVE
    assert len(outcome.details["notes"]) == 3
    assert len(sent_texts(mock_http, ADMIN_CHAT)) == 3
    assert outcome.details["collection"]["head"] == origin.head()


# Sync: collection


async def test_sync_collects_commits_force_pushes_tags_and_releases(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    origin = github.origin
    base = origin.head()
    start = clock() - timedelta(hours=3)
    sub = await add_active(services.sessions, base, start)
    chat_ok(mock_http)
    await handle(services, job_for(sub, JobKind.SYNC))  # nothing new: baselines only

    first = origin.commit("feat: add server flag (#1)", {"python/server.py": "FLAG = 1\n"})
    temporary = origin.commit("wip", {"python/server.py": "FLAG = 'wip'\n"})
    origin.reset(first)
    second = origin.commit("fix: handle empty input (#2)", {"python/app.py": "print(2)\n"})
    github.event(base, first, start + timedelta(minutes=10))
    github.event(first, temporary, start + timedelta(minutes=20))
    github.event(temporary, second, start + timedelta(minutes=30), kind="force_push")
    github.pull_request(1, first)
    github.pull_request(2, second)
    origin.git("tag", "-a", "v1.0", "-m", "release 1.0", first)
    github.release(7, "v1.0", start + timedelta(minutes=40))

    outcome = await handle(services, job_for(sub, JobKind.SYNC))

    collection = outcome.details["collection"]
    assert collection["head"] == second
    assert collection["fetched"]
    assert collection["activity"]["new"] == 3
    assert collection["force_pushes"] == {"processed": 1, "removed": 1, "limitations": []}
    assert collection["diffs_computed"] == 2
    assert collection["facts_fetched"] == 2
    assert collection["tags"] == {
        "new": [{"name": "v1.0", "commit": first}],
        "deleted": [],
        "moved": [],
    }
    assert collection["releases"] == {"new": ["v1.0"], "deleted": []}
    async with services.sessions() as session:
        removed = await session.get(CommitDiff, (sub.id, temporary))
        force_push = await session.scalar(
            select(ActivityEvent).where(ActivityEvent.activity_type == "force_push")
        )
        facts = await session.get(CommitFacts, (sub.id, second))
        updated = await session.get(Subscription, sub.id)
    assert removed is not None
    assert removed.patch is not None
    assert "+FLAG = 'wip'" in removed.patch  # stored before GitHub can collect it
    assert force_push is not None
    assert force_push.removed_commits == [temporary]
    assert facts is not None
    assert [pr["number"] for pr in facts.pull_requests] == [2]
    assert updated is not None
    assert (updated.head_sha, updated.head_observed_at) == (second, clock())

    again = await handle(services, job_for(sub, JobKind.SYNC))
    assert again.details["collection"]["activity"]["overlap"] is True
    assert again.details["collection"]["diffs_computed"] == 0
    assert again.details["collection"]["tags"] is None


# Digest: collection and cross-checks (the full pipeline is in test_digest.py)


async def persisted(services: Services, sub: Subscription, kind: JobKind, **payload: object) -> Job:
    async with services.sessions() as session, session.begin():
        job = Job(subscription_id=sub.id, kind=kind, scheduled_at=services.clock(), attempt=1,
                  max_attempts=3, payload=payload, state="done")  # fmt: skip
        session.add(job)
    return job


async def test_digest_groups_and_cross_checks(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    origin = github.origin
    base = origin.head()
    start = clock() - timedelta(hours=3)
    sub = await add_active(services.sessions, base, start)
    chat_ok(mock_http)
    squash = origin.commit("feat: new sampler (#1)", {"python/sampler.py": "x = 1\n"})
    rebase1 = origin.commit("refactor: split (#2)", {"python/a.py": "a = 1\n"})
    rebase2 = origin.commit("refactor: tidy (#2)", {"python/b.py": "b = 1\n"})
    ci = origin.commit("ci: bump action (#3)", {".github/workflows/ci.yml": "on: push\n"})
    direct = origin.commit("docs: typo", {"README.md": "hello!\n"})
    github.event(base, squash, start + timedelta(minutes=5))
    github.event(squash, rebase2, start + timedelta(minutes=6))
    github.event(rebase2, direct, start + timedelta(minutes=7))  # ci is folded in this push
    github.pull_request(1, squash)
    github.pull_request(2, rebase1, rebase2)
    github.pull_request(3, ci)

    outcome = await handle(services, await persisted(services, sub, JobKind.DIGEST))

    assert outcome.result == RunResult.OK
    async with services.sessions() as session:
        digest = await session.scalar(select(Digest))
    assert digest is not None
    report = digest.report
    assert report["verdict"] == "ok", report["checks"]
    assert report["added"] == 5
    assert [(g["key"], g["style"], len(g["commits"])) for g in report["groups"]] == [
        ("pr-1", "squash", 1),
        ("pr-2", "rebase", 2),
        ("pr-3", "squash", 1),
        ("direct", "direct", 1),
    ]
    assert [g["prefilter"] for g in report["groups"]] == [None, None, "ci", None]
    assert report["groups"][1]["files"] == 2  # the rebase group's diff spans both commits
    checks = report["checks"]
    assert checks["commit_count"]["mismatch"] is False
    assert checks["diff_stats"] == {"checked": 5, "unavailable": 0, "mismatches": []}
    assert checks["ref_chain"]["warnings"] == 0
    assert checks["group_coverage"] == {"uncovered": [], "duplicated": []}
    assert outcome.details["analysed"] == 3  # the CI group is only counted
    assert sent_texts(mock_http, ADMIN_CHAT) == []  # clean checks: no admin alert


async def test_digest_from_an_older_commit(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    origin = github.origin
    old = origin.head()
    for i in range(3):
        origin.commit(f"feat: step {i}", {f"python/step{i}.py": f"{i}\n"})
    sub = await add_active(services.sessions, origin.head(), clock())
    chat_ok(mock_http)

    await handle(services, await persisted(services, sub, JobKind.DIGEST, from_sha=old))

    async with services.sessions() as session:
        digest = await session.scalar(select(Digest))
    assert digest is not None
    assert (digest.from_sha, digest.report["added"]) == (old, 3)
    assert digest.report["checks"]["diff_stats"]["checked"] == 3


async def test_digest_skips_inactive_subscriptions(
    services: Services, sessions: async_sessionmaker[AsyncSession]
) -> None:
    sub = await add_subscription(sessions, status=SubscriptionStatus.PAUSED)

    outcome = await handle(services, job_for(sub, JobKind.DIGEST))

    assert outcome.result == RunResult.SKIPPED


async def test_many_annotated_tags_are_peeled_with_git(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    origin = github.origin
    for i in range(12):
        origin.git("tag", "-a", f"v{i}", "-m", f"v{i}")
    sub = await add_active(services.sessions, origin.head(), clock())
    chat_ok(mock_http)

    await handle(services, job_for(sub, JobKind.SYNC))

    peels = [c for c in mock_http.calls if "/git/tags/" in c.request.url.path]
    assert peels == []
    async with services.sessions() as session:
        snapshot = await session.scalar(select(TagSnapshot))
    assert snapshot is not None
    assert {tag["commit"] for tag in snapshot.tags.values()} == {origin.head()}


async def test_failed_guide_keeps_the_subscription_importing_and_resumes(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    guide_model.fail = {"module_map"}
    flaky = Services(**{**services.__dict__, "config": services.config.model_copy(
        update={"guide_agent_attempts": 1})})  # fmt: skip

    with pytest.raises(GuideBuildError, match="module_map"):
        await handle(flaky, job_for(sub, JobKind.IMPORT))
    async with services.sessions() as session:
        pending = await session.get(Subscription, sub.id)
        checkpoints = list(await session.scalars(select(Checkpoint)))
    assert pending is not None
    assert pending.status == SubscriptionStatus.IMPORTING
    assert checkpoints == []  # nothing is activated before the guide exists

    def agent_requests() -> int:
        return sum(n for kind, n in guide_model.requests.items() if kind != "probe")

    before = agent_requests()

    outcome = await handle(services, job_for(sub, JobKind.IMPORT))  # the job's next attempt

    assert outcome.result == RunResult.OK
    assert [a["agent"] for a in outcome.details["guide"]["agents"]] == ["module_map"]
    assert agent_requests() - before == 2  # module_map only: write, finish


async def test_an_import_with_a_dead_model_fails_at_once(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    guide_model.down = True

    with pytest.raises(ModelDownError):
        await handle(services, job_for(sub, JobKind.IMPORT))

    assert guide_model.requests["refused"] == services.config.model_probe_attempts  # no agent ran
    async with services.sessions() as session:
        pending = await session.get(Subscription, sub.id)
    assert pending is not None
    assert pending.status == SubscriptionStatus.IMPORTING  # the job's retries carry on


async def test_rebaseline_swaps_in_a_guide_at_the_checkpoint(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    origin = github.origin
    base = origin.head()
    sub = await add_active(services.sessions, base, clock() - timedelta(hours=1))
    origin.commit("feat: later work", {"python/later.py": "x = 1\n"})  # HEAD moves on
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())

    outcome = await handle(services, job_for(sub, JobKind.REBASELINE, model="opus"))

    assert outcome.result == RunResult.OK
    assert outcome.details["sha"] == base  # the checkpoint, not HEAD (ADR 0009)
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
        version = await session.scalar(select(GuideVersion))
    assert updated is not None
    assert version is not None
    assert (updated.guide_version_id, updated.guide_sha) == (version.id, base)
    assert (version.kind, version.model) == ("rebaseline", "scripted opus")
    assert "guide mới" in sent_texts(mock_http, ADMIN_CHAT)[0]
