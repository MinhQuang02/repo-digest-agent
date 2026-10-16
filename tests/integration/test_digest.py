from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from repo_digest.digest.pipeline import DigestHeldError
from repo_digest.jobs.handlers import Services, handle
from repo_digest.scheduler import queue
from repo_digest.storage.models import (
    Checkpoint,
    Delivery,
    Digest,
    DigestStatus,
    GuideVersion,
    Job,
    JobKind,
    Subscription,
    SubscriptionStatus,
    TagSnapshot,
)
from tests.agents import ScriptedGuideModel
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
    assert outcome.details["guide"]["changes"] == [
        {"section": "recent_changes", "reason": "new changes"}
    ]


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

    outcome = await handle(
        replace(services, config=config), await new_job(services, sub, JobKind.DIGEST)
    )

    assert "no valid update within" in outcome.details["guide"]["error"]
    [digest] = await rows(services, Digest)
    assert digest.status == DigestStatus.ACKED  # the digest itself is unaffected
    assert "update" not in {v.kind for v in await rows(services, GuideVersion)}
    async with services.sessions() as session:
        kept = await session.get(Subscription, sub.id)
    assert kept is not None
    assert kept.guide_sha == sub.guide_sha
    assert any("cập nhật guide thất bại" in t for t in sent_texts(mock_http, ADMIN_CHAT))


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

    with pytest.raises(Exception):  # noqa: B017, PT011 - Telegram is down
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
    with pytest.raises(Exception):  # noqa: B017, PT011
        await handle(services, await new_job(services, sub, JobKind.DIGEST))
    mock_http.post(f"{TELEGRAM}/sendMessage").mock(
        side_effect=lambda request: httpx.Response(200, json=telegram_ok())
    )
    later = github.origin.commit("fix: y (#2)", {"python/y.py": "y = 1\n"})
    github.pull_request(2, later)

    outcome = await handle(services, await new_job(services, sub, JobKind.DIGEST))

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

    # Retried first (quality before time), with one notice to the chat on attempt 3.
    for attempt in (1, 3, 4):
        with pytest.raises(RuntimeError, match="analysis failed for 1 of 2 groups"):
            await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=attempt))
    late = [t for t in sent_texts(mock_http, CHAT) if "sẽ đến muộn hơn thường lệ" in t]
    assert len(late) == 1
    outcome = await handle(services, await new_job(services, sub, JobKind.DIGEST, attempt=5))

    text = sent_texts(mock_http, CHAT)[-1]
    assert "#1</a>" in text
    assert "➕ Còn 1 thay đổi khác" in text
    assert "1 thay đổi không phân tích được, chỉ được đếm (#2)" in text
    assert outcome.details["delivery"]["sha"] == bad
    assert any("không phân tích được" in t for t in sent_texts(mock_http, ADMIN_CHAT))


async def test_composition_falls_back_to_the_analyses_after_retries(
    services: Services,
    mock_http: respx.MockRouter,
    github: FakeGitHub,
    guide_model: ScriptedGuideModel,
) -> None:
    sub = await imported(services, mock_http)
    feature = github.origin.commit("feat: x (#1)", {"python/x.py": "x = 1\n"})
    github.pull_request(1, feature)
    guide_model.compose_fails = True

    with pytest.raises(Exception):  # noqa: B017, PT011 - the model keeps failing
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
    guide_model.compose_fails = True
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

    text = sent_texts(mock_http, CHAT)[-1]
    assert "⚠️ <b>Lịch sử nhánh main bị viết lại</b>" in text
    assert f"1 commit đã báo trước đây bị loại khỏi nhánh ({reported[:7]})" in text
    assert "#2</a>" in text
    digest = next(d for d in await rows(services, Digest) if d.pending_sha == fixed)
    assert digest.report["verdict"] == "ok"  # GitHub agrees: 1 ahead, 1 behind
    assert digest.report["checks"]["commit_count"]["status"] == "diverged"
    assert outcome.details["guide"]["changes"][0]["section"] == "recent_changes"
    checkpoints = sorted((c.seq, c.sha) for c in await rows(services, Checkpoint))
    assert [sha for _, sha in checkpoints] == [base, reported, fixed]
