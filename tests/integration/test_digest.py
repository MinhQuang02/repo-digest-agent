import time
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from repo_digest.agent.models import ModelDownError
from repo_digest.digest.pipeline import DigestHeldError
from repo_digest.jobs.handlers import Outcome, Services, handle
from repo_digest.scheduler import queue
from repo_digest.storage.models import (
    Checkpoint,
    Delivery,
    Digest,
    DigestStatus,
    GuideVersion,
    Job,
    JobKind,
    JobState,
    Subscription,
    SubscriptionStatus,
    TagSnapshot,
)
from repo_digest.telegram.client import TelegramError
from tests.agents import SECTION_TEXT, ScriptedGuideModel
from tests.integration.conftest import (
    ADMIN_CHAT,
    TELEGRAM,
    Clock,
    FakeGitHub,
    add_subscription,
    sent_texts,
    telegram_ok,
)

CHAT = -1001


async def new_job(services: Services, sub: Subscription, kind: JobKind, attempt: int = 1) -> Job:
    async with services.sessions() as session, session.begin():
        job = Job(subscription_id=sub.id, kind=kind, scheduled_at=services.clock(), attempt=attempt,
                  max_attempts=12, payload={}, state="done")  # fmt: skip
        session.add(job)
    return job


async def imported(services: Services, mock_http: respx.MockRouter) -> Subscription:
    """An active subscription with a guide, as an import leaves it."""
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok())
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    await handle(services, await new_job(services, sub, JobKind.IMPORT))
    async with services.sessions() as session:
        active = await session.get(Subscription, sub.id)
    assert active is not None
    assert active.status == SubscriptionStatus.ACTIVE
    return active


async def update_guide(services: Services) -> Outcome:
    """Run the queued guide update, as the worker does after the due digests."""
    async with services.sessions() as session, session.begin():
        job = await session.scalar(
            select(Job).where(Job.kind == JobKind.GUIDE_UPDATE, Job.state == JobState.QUEUED)
        )
        assert job is not None, "no guide update was queued"
        job.state, job.attempt = JobState.RUNNING, job.attempt + 1
    outcome = await handle(services, job)
    async with services.sessions() as session, session.begin():
        await queue.complete(session, job.id, services.clock())
    return outcome


async def rows[T](services: Services, model: type[T]) -> list[T]:
    async with services.sessions() as session:
        return list(await session.scalars(select(model)))


async def test_digest_sends_acknowledges_and_updates_the_guide(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    origin = github.origin
    feature = origin.commit("feat: new sampler (#1)", {"python/sampler.py": "x = 1\n"})
    ci = origin.commit("ci: bump action (#2)", {".github/workflows/ci.yml": "on: push\n"})
    github.pull_request(1, feature)
    github.pull_request(2, ci)

    outcome = await handle(services, await new_job(services, sub, JobKind.DIGEST))
    assert outcome.details["delivery"]["guide_update"] == "queued"
    assert "update" not in {v.kind for v in await rows(services, GuideVersion)}  # not yet
    guide = await update_guide(services)

    text = sent_texts(mock_http, CHAT)[-1]
    assert text.startswith("📰 <b>sgl-project/sglang</b>")
    assert "2 thay đổi (2 commit)" in text
    assert "✨ <b>Tính năng mới</b>" in text
    assert 'href="https://github.com/sgl-project/sglang/pull/1">#1</a>' in text
    assert "➕ Còn 1 thay đổi khác" in text  # the CI change is only counted
    assert guide_model.requests["analysis"] == 1  # the CI group was prefiltered
    assert guide_model.requests["compose"] == 1
    [digest] = await rows(services, Digest)
    assert (digest.status, digest.kind, digest.pending_sha) == (DigestStatus.ACKED, "notable", ci)
    [delivery] = await rows(services, Delivery)
    assert delivery.message_id is not None
    checkpoints = sorted((c.seq, c.sha) for c in await rows(services, Checkpoint))
    assert checkpoints[-1] == (1, ci)
    versions = {v.kind: v for v in await rows(services, GuideVersion)}
    assert versions["update"].sha == ci
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert updated.guide_sha == ci
    assert guide.details["changes"] == [{"section": "recent_changes", "reason": "new changes"}]
    again = await handle(services, await new_job(services, sub, JobKind.GUIDE_UPDATE))
    assert again.details == {"skipped": "the guide is current"}


async def test_a_slow_guide_update_gives_up_and_keeps_the_guide(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    config = services.config.model_copy(update={"guide_update_timeout_seconds": 0.2})
    guide_model.update_delay = 5

    slow = replace(services, config=config)
    await handle(slow, await new_job(services, sub, JobKind.DIGEST))

    with pytest.raises(RuntimeError, match="no valid update within"):
        await update_guide(slow)  # failed: the worker retries the job
    [digest] = await rows(services, Digest)
    assert digest.status == DigestStatus.ACKED  # the digest itself is unaffected
    assert "update" not in {v.kind for v in await rows(services, GuideVersion)}
    async with services.sessions() as session:
        kept = await session.get(Subscription, sub.id)
    assert kept is not None
    assert kept.guide_sha == sub.guide_sha


async def test_sections_citing_a_moved_path_are_rewritten_beyond_the_cap(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)  # every section cites python/app.py
    moved = github.origin.commit(
        "refactor: move the app (#4)", {"python/app.py": None, "python/main.py": "print(1)\n"}
    )
    github.pull_request(4, moved)
    guide_model.update_text = SECTION_TEXT.replace("python/app.py", "python/main.py")
    roomy = replace(services, config=services.config.model_copy(update={"glm_max_tokens": 40_000}))
    await handle(roomy, await new_job(services, sub, JobKind.DIGEST))

    guide = await update_guide(roomy)

    replaced = {c["section"] for c in guide.details["changes"]}
    assert len(replaced) == 10  # recent_changes and the nine stale sections, in one update
    async with services.sessions() as session:
        updated = await session.get(Subscription, sub.id)
    assert updated is not None
    assert updated.guide_sha == moved


async def test_too_many_stale_sections_queue_a_rebaseline(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    moved = github.origin.commit(
        "refactor: move the app (#4)", {"python/app.py": None, "python/main.py": "print(1)\n"}
    )
    github.pull_request(4, moved)
    await handle(services, await new_job(services, sub, JobKind.DIGEST))

    guide = await update_guide(services)  # nine sections: more than one response holds

    assert guide.details["skipped"] == "too many stale sections"
    assert len(guide.details["stale"]) == 9
    assert guide_model.requests["guide-update"] == 0  # no doomed agent run
    async with services.sessions() as session:
        queued = await session.scalar(
            select(Job).where(Job.kind == JobKind.REBASELINE, Job.state == JobState.QUEUED)
        )
    assert queued is not None
    assert queued.payload == {"model": "glm"}
    assert any("đã xếp rebaseline" in t for t in sent_texts(mock_http, ADMIN_CHAT))


async def test_a_failed_delivery_resumes_without_redoing_the_analysis(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    job = await new_job(services, sub, JobKind.DIGEST)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(500, json={"ok": False, "error_code": 500})

    with pytest.raises(TelegramError, match="sendMessage"):  # Telegram is down
        await handle(services, job)

    [digest] = await rows(services, Digest)
    assert digest.status == DigestStatus.RENDERED
    assert [d.message_id for d in await rows(services, Delivery)] == [None]
    analysed = guide_model.requests["analysis"]
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(json=telegram_ok(99))

    await handle(services, job)  # the job's retry

    assert guide_model.requests["analysis"] == analysed  # nothing analysed twice
    [digest] = await rows(services, Digest)
    assert digest.status == DigestStatus.ACKED
    assert [d.message_id for d in await rows(services, Delivery)] == [99]


async def test_quiet_and_empty_digests(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    base = github.origin.head()

    await handle(services, await new_job(services, sub, JobKind.DIGEST))
    assert "Không có commit hay thay đổi gì mới." in sent_texts(mock_http, CHAT)[-1]

    ci = github.origin.commit("ci: lint", {".github/workflows/lint.yml": "on: push\n"})
    await handle(services, await new_job(services, sub, JobKind.DIGEST))
    quiet = sent_texts(mock_http, CHAT)[-1]
    assert "1 thay đổi (1 commit), nhưng không có gì đáng chú ý" in quiet
    assert guide_model.requests["analysis"] == 0
    checkpoints = sorted((c.seq, c.sha) for c in await rows(services, Checkpoint))
    assert checkpoints == [(0, base), (1, base), (2, ci)]


async def test_the_digest_reads_the_ci_state_when_it_is_rendered(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    head = github.origin.head()
    red = {"state": "failing", "sha": "b" * 40, "failing": [{"name": "CI / old"}]}
    async with services.sessions() as session, session.begin():
        row = await session.get(Subscription, sub.id)
        assert row is not None
        row.monitor = {"ci": red}  # the hourly sync saw the branch red
    github.rollups = [(head, github.rollup("SUCCESS"))]  # fixed since

    await handle(services, await new_job(services, sub, JobKind.DIGEST))
    github.rollups = [(head, github.rollup("FAILURE", "tests"))]
    clock = services.clock
    services = replace(services, clock=lambda: clock() + timedelta(days=1))
    await handle(services, await new_job(services, sub, JobKind.DIGEST))

    fixed, broken = sent_texts(mock_http, CHAT)[-2:]
    assert "CI nhánh" not in fixed
    assert (
        f'CI nhánh main đang đỏ</b> ở <a href="https://github.com/sgl-project/sglang/commit/{head}">'
        in broken
    )
    assert broken.endswith("CI / tests")
    async with services.sessions() as session:
        stored = await session.get(Subscription, sub.id)
    assert stored is not None
    assert stored.monitor == {"ci": red}  # the monitors keep comparing with their own reads


async def test_a_mismatch_holds_the_digest_and_tells_the_chat_on_the_third_attempt(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub
) -> None:
    sub = await imported(services, mock_http)
    github.origin.commit("feat: x", {"python/x.py": "x\n"})
    github.compare_override = {"status": "ahead", "ahead_by": 5, "behind_by": 0}
    before = len(sent_texts(mock_http, CHAT))

    with pytest.raises(DigestHeldError, match="số commit lệch"):
        await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=1))
    assert len(sent_texts(mock_http, CHAT)) == before  # no notice yet
    with pytest.raises(DigestHeldError):
        await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=3))

    assert "đang bị hoãn" in sent_texts(mock_http, CHAT)[-1]
    assert any("giữ bản tin lại" in t for t in sent_texts(mock_http, ADMIN_CHAT))
    assert await rows(services, Digest) == []  # nothing was started or acknowledged
    assert len(await rows(services, Checkpoint)) == 1


async def test_a_new_cron_run_finishes_the_earlier_digest_first(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    mock_http.post(f"{TELEGRAM}/sendMessage").respond(500, json={"ok": False, "error_code": 500})
    with pytest.raises(TelegramError, match="sendMessage"):
        await handle(services, await new_job(services, sub, JobKind.DIGEST))
    mock_http.post(f"{TELEGRAM}/sendMessage").mock(
        side_effect=lambda request: httpx.Response(200, json=telegram_ok())
    )
    later = github.origin.commit("fix: y (#2)", {"python/y.py": "y = 1\n"})
    github.pull_request(2, later)

    outcome = await handle(services, await new_job(services, sub, JobKind.DIGEST))
    await update_guide(services)

    assert outcome.details["finished_earlier"]["sha"] == feature
    texts = sent_texts(mock_http, CHAT)
    assert "1 thay đổi (1 commit)" in texts[-2]  # the earlier digest: feature only
    assert "#2</a>" in texts[-1] or "1 thay đổi (1 commit)" in texts[-1]  # then the new one
    checkpoints = sorted((c.seq, c.sha) for c in await rows(services, Checkpoint))
    assert [sha for _, sha in checkpoints[-2:]] == [feature, later]
    # One guide update covers both digests.
    assert guide_model.requests["guide-update"] == 1
    assert {v.sha for v in await rows(services, GuideVersion) if v.kind == "update"} == {later}


async def test_a_tag_first_seen_after_head_was_read_is_reported_once(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    sub = await imported(services, mock_http)
    origin = github.origin
    first = origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, first)
    origin.git("tag", "v9.9", first)
    # The digest's own sync sees the tag 30 s after reading HEAD (the test clock is
    # frozen, so that snapshot is stored directly).
    async with services.sessions() as session, session.begin():
        session.add(
            TagSnapshot(
                subscription_id=sub.id,
                taken_at=clock() + timedelta(seconds=30),
                tags={"v9.9": {"sha": first, "commit": first}},
                changes={"new": [{"name": "v9.9", "commit": first}], "deleted": [], "moved": []},
                baseline=False,
            )
        )
    texts = []
    for number in (2, 3):
        await handle(services, await new_job(services, sub, JobKind.DIGEST))
        texts.append(sent_texts(mock_http, CHAT)[-1])
        clock.advance(timedelta(days=1))
        sha = origin.commit(f"fix: y{number} (#{number})", {f"python/y{number}.py": "y = 1\n"})
        github.pull_request(number, sha)
    await handle(services, await new_job(services, sub, JobKind.DIGEST))
    texts.append(sent_texts(mock_http, CHAT)[-1])

    assert ["v9.9" in text for text in texts] == [False, True, False]


async def test_a_group_that_cannot_be_analysed_is_counted_after_retries(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    good = github.origin.commit("feat: good (#1)", {"python/good.py": "x = 1\n"})
    bad = github.origin.commit("feat: bad (#2)", {"python/bad.py": "x = 1\n"})
    github.pull_request(1, good)
    github.pull_request(2, bad)
    guide_model.failing_groups = {"pr-2"}

    # Retried first (quality before time): one notice to the chat from attempt 3, one
    # to the admin channel, whatever the number of attempts of the job.
    job = await new_job(services, sub, JobKind.DIGEST)
    for attempt in (1, 2, 3, 4):
        job.attempt = attempt
        with pytest.raises(RuntimeError, match="analysis failed for 1 of 2 groups"):
            await handle(services, job)
    late = [t for t in sent_texts(mock_http, CHAT) if "sẽ đến muộn hơn thường lệ" in t]
    assert len(late) == 1
    job.attempt = 5
    outcome = await handle(services, job)

    text = sent_texts(mock_http, CHAT)[-1]
    assert "#1</a>" in text
    assert "➕ Còn 1 thay đổi khác" in text
    assert "1 thay đổi chưa phân tích được, chỉ được đếm (#2)" in text
    assert outcome.details["delivery"]["sha"] == bad
    admin = [t for t in sent_texts(mock_http, ADMIN_CHAT) if "không phân tích được" in t]
    assert len(admin) == 1


async def test_composition_falls_back_to_the_analyses_after_retries(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    guide_model.compose_failures = 1000

    with pytest.raises(RuntimeError, match="scripted compose failure"):
        await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=4))
    await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=5))

    text = sent_texts(mock_http, CHAT)[-1]
    assert "✨ <b>Tính năng mới</b>\n• Thêm một tính năng mới cho ứng dụng demo." in text
    assert "bước biên tập lỗi" in text
    [digest] = [d for d in await rows(services, Digest) if d.status == DigestStatus.ACKED]
    assert digest.pending_sha == feature


async def test_the_last_attempt_before_the_next_run_always_delivers(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
    clock: Clock,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    guide_model.compose_failures = 1000
    async with services.sessions() as session, session.begin():
        row = await session.get(Subscription, sub.id)
        assert row is not None
        row.next_run_at = clock() + timedelta(hours=1)  # no time left for a retry

    await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=1))

    assert "bước biên tập lỗi" in sent_texts(mock_http, CHAT)[-1]


async def test_a_commit_count_github_cannot_confirm_is_sent_with_a_note_later(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    github.compare_status = 404  # e.g. GitHub dropped the old commit after a force-push

    with pytest.raises(DigestHeldError, match="không đối chiếu được"):
        await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=1))
    await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=3))

    text = sent_texts(mock_http, CHAT)[-1]
    assert "#1</a>" in text
    assert "ℹ️ Giới hạn của lần review này: không đối chiếu được số commit với GitHub" in text
    [digest] = [d for d in await rows(services, Digest) if d.status == DigestStatus.ACKED]
    assert digest.report["verdict"] == "warn"


async def test_a_real_commit_count_mismatch_is_never_sent(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub
) -> None:
    sub = await imported(services, mock_http)
    github.origin.commit("feat: x", {"python/x.py": "x\n"})
    github.compare_override = {"status": "ahead", "ahead_by": 5, "behind_by": 0}

    for attempt in (3, 5, 12):
        with pytest.raises(DigestHeldError, match="số commit lệch"):
            await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=attempt))
    assert await rows(services, Digest) == []


async def test_a_dead_model_is_reported_at_once_and_the_digest_still_arrives(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    guide_model.down = True
    job = await new_job(services, sub, JobKind.DIGEST)

    def model_down_notices(chat: int) -> list[str]:
        return [t for t in sent_texts(mock_http, chat) if "không phản hồi" in t]

    job.attempt = 1  # found by the probe: no agent ever starts
    with pytest.raises(ModelDownError):
        await handle(services, job)
    assert guide_model.requests["analysis"] == 0
    assert len(model_down_notices(ADMIN_CHAT)) == 1
    assert model_down_notices(CHAT) == []  # a short outage does not alarm the chat
    for attempt in (2, 3, 4):
        job.attempt = attempt
        with pytest.raises(ModelDownError):
            await handle(services, job)
    assert len(model_down_notices(ADMIN_CHAT)) == 1
    [notice] = model_down_notices(CHAT)
    assert "model phân tích đang không phản hồi" in notice

    job.attempt = 5  # time to deliver anyway
    outcome = await handle(services, job)

    text = sent_texts(mock_http, CHAT)[-1]
    assert "1 thay đổi (1 commit), chưa phân tích được hết nội dung" in text
    assert "không có gì đáng chú ý" not in text
    assert "1 thay đổi chưa phân tích được do model phân tích không phản hồi" in text
    assert outcome.details["delivery"]["sha"] == feature
    assert outcome.details["delivery"]["guide_update"] == "nothing new for the guide"


async def test_a_model_that_recovers_gives_the_full_digest_quietly(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    guide_model.down = True
    job = await new_job(services, sub, JobKind.DIGEST)
    with pytest.raises(ModelDownError):
        await handle(services, job)

    guide_model.down = False
    job.attempt = 2
    await handle(services, job)

    texts = sent_texts(mock_http, CHAT)
    assert "✨ <b>Tính năng mới</b>" in texts[-1]
    assert not any("không phản hồi" in t for t in texts)


async def test_a_silent_model_is_found_within_the_probe_time_limit(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    guide_model.hang = True
    config = services.config.model_copy(update={"llm_idle_timeout_seconds": 0.2})
    started = time.monotonic()

    with pytest.raises(ModelDownError, match="no answer within"):
        await handle(replace(services, config=config), await new_job(services, sub, JobKind.DIGEST))

    assert time.monotonic() - started < 10


async def test_a_model_dying_mid_digest_stops_every_group_at_once(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    for number in (1, 2, 3):
        sha = github.origin.commit(f"feat: f{number} (#{number})", {f"python/f{number}.py": "x\n"})
        github.pull_request(number, sha)
    guide_model.before_analysis = lambda: setattr(guide_model, "down", True)

    with pytest.raises(ModelDownError):
        await handle(services, await new_job(services, sub, JobKind.DIGEST))

    # Not three attempts per group: the first failure's probe ends the attempt.
    assert guide_model.requests["refused"] <= 3 * 3
    assert [d.status for d in await rows(services, Digest)] == [DigestStatus.COLLECTING]


async def test_the_last_attempt_is_decided_when_the_failure_happens(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
    clock: Clock,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    async with services.sessions() as session, session.begin():
        row = await session.get(Subscription, sub.id)
        assert row is not None
        row.next_run_at = clock() + timedelta(hours=3)  # retries left when the attempt starts
    guide_model.failing_groups = {"pr-1"}
    guide_model.before_analysis = lambda: clock.advance(timedelta(hours=1))  # a slow model

    await handle(services, await new_job(services, sub, JobKind.DIGEST))

    text = sent_texts(mock_http, CHAT)[-1]
    assert "1 thay đổi (1 commit), chưa phân tích được hết nội dung" in text
    assert "1 thay đổi chưa phân tích được, chỉ được đếm (#1)" in text


async def test_a_dropped_connection_is_retried_at_once_in_compose_and_guide_update(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    guide_model.compose_failures = 1
    guide_model.update_failures = 1

    await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=1))
    guide = await update_guide(services)

    assert "✨ <b>Tính năng mới</b>" in sent_texts(mock_http, CHAT)[-1]  # same attempt
    assert guide_model.requests["compose"] == 2
    assert guide_model.requests["guide-update"] == 2  # within the same job
    assert guide.details["changes"][0]["section"] == "recent_changes"


async def test_digest_retries_stop_an_hour_before_the_next_run(
    services: Services, clock: Clock
) -> None:
    sub = await add_subscription(
        services.sessions, next_run_at=clock() + timedelta(hours=2, minutes=59)
    )
    job = await new_job(services, sub, JobKind.DIGEST, attempt=1)

    async with services.sessions() as session, session.begin():
        assert await queue.fail(session, job, "boom", clock())
    async with services.sessions() as session:
        retried = await session.get(Job, job.id)
    assert retried is not None
    assert retried.scheduled_at == clock() + timedelta(minutes=15)

    job.attempt = 4  # the next delay (2 h) would end less than an hour before the next run
    async with services.sessions() as session, session.begin():
        assert not await queue.fail(session, job, "boom", clock())


async def test_two_days_with_a_force_push_that_drops_a_reported_commit(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
    clock: Clock,
) -> None:
    sub = await imported(services, mock_http)
    origin = github.origin
    base = origin.head()
    reported = origin.commit("feat: risky (#1)", {"python/risky.py": "x = 1\n"})
    github.pull_request(1, reported)
    await handle(services, await new_job(services, sub, JobKind.DIGEST))
    assert "#1</a>" in sent_texts(mock_http, CHAT)[-1]

    # Day 2: the branch is force-pushed back to the base, then a fix lands.
    clock.advance(timedelta(hours=20))
    origin.git("reset", "--hard", base)
    fixed = origin.commit("fix: safer (#2)", {"python/safe.py": "x = 2\n"})
    github.pull_request(2, fixed)
    github.event(reported, fixed, clock() - timedelta(hours=1), kind="force_push")
    clock.advance(timedelta(hours=4))
    outcome = await handle(services, await new_job(services, sub, JobKind.DIGEST))
    assert outcome.details["delivery"]["guide_update"] == "already queued"  # day 1's
    guide = await update_guide(services)  # one update for both days

    text = sent_texts(mock_http, CHAT)[-1]
    assert "⚠️ <b>Lịch sử nhánh main bị viết lại</b>" in text
    assert f"1 commit đã báo trước đây bị loại khỏi nhánh ({reported[:7]})" in text
    assert "#2</a>" in text
    digest = next(d for d in await rows(services, Digest) if d.pending_sha == fixed)
    assert digest.report["verdict"] == "ok"  # GitHub agrees: 1 ahead, 1 behind
    assert digest.report["checks"]["commit_count"]["status"] == "diverged"
    assert guide.details["changes"][0]["section"] == "recent_changes"
    checkpoints = sorted((c.seq, c.sha) for c in await rows(services, Checkpoint))
    assert [sha for _, sha in checkpoints] == [base, reported, fixed]
