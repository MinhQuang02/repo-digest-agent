"""Instant alerts after the hourly sync (ADR 0025): releases, tags, force-pushes, CI,
security alerts and watched pull requests; private repositories (ADR 0024)."""

from datetime import datetime, timedelta
from typing import Any

import respx
from sqlalchemy import select

from repo_digest.jobs.handlers import Services, handle
from repo_digest.monitor.alerts import deliver
from repo_digest.storage.models import Alert, AlertState, Job, JobKind, Subscription
from tests.integration.conftest import (
    ADMIN_CHAT,
    TELEGRAM,
    Clock,
    FakeGitHub,
    add_active,
    sent_texts,
    telegram_ok,
)

GROUP = -1001


def job_for(sub: Subscription) -> Job:
    return Job(id=1, subscription_id=sub.id, kind=JobKind.SYNC, attempt=1, max_attempts=3)


def chat_ok(router: respx.MockRouter) -> respx.Route:
    router.post(f"{TELEGRAM}/getChatMember").respond(
        json={"ok": True, "result": {"status": "member"}}
    )
    send = router.post(f"{TELEGRAM}/sendMessage")
    send.respond(json=telegram_ok())
    return send


async def sync(services: Services, sub: Subscription) -> dict[str, Any]:
    return (await handle(services, job_for(sub))).details


def alerts_sent(router: respx.MockRouter) -> list[str]:
    return [text for text in sent_texts(router, GROUP) if text.startswith("🔔")]


async def stored(services: Services, sub: Subscription) -> Subscription:
    async with services.sessions() as session:
        row = await session.get(Subscription, sub.id)
    assert row is not None
    return row


def dependabot(number: int, severity: str, created: datetime) -> dict[str, Any]:
    return {
        "number": number,
        "html_url": f"https://github.com/sgl-project/sglang/security/dependabot/{number}",
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "security_advisory": {"severity": severity, "summary": f"Bad thing {number}"},
        "dependency": {"package": {"name": "lodash", "ecosystem": "npm"}},
    }


def code_scanning(number: int, title: str, created: datetime) -> dict[str, Any]:
    return {
        "number": number,
        "html_url": f"https://github.com/sgl-project/sglang/security/code-scanning/{number}",
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "rule": {"security_severity_level": "high", "description": title},
        "most_recent_instance": {"location": {"path": "python/db.py"}},
    }


async def test_alerts_are_off_by_default_and_ci_is_read_anyway(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    head = github.origin.head()
    sub = await add_active(services.sessions, head, clock() - timedelta(hours=1))
    chat_ok(mock_http)
    github.rollups = [(head, github.rollup("FAILURE", "tests"))]
    await sync(services, sub)
    github.release(7, "v1.0", clock())
    github.rollups = [(head, github.rollup("SUCCESS"))]
    clock.advance(timedelta(hours=1))

    details = await sync(services, sub)

    assert details["monitors"]["ci"] == {"state": "passing", "event": "recovered"}
    assert details["monitors"]["recorded"] == 0
    assert alerts_sent(mock_http) == []
    row = await stored(services, sub)
    assert row.monitor["ci"]["state"] == "passing"
    assert "security" not in row.monitor  # read only while security alerts are on


async def test_releases_tags_and_force_pushes_are_told_once(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    origin = github.origin
    base = origin.head()
    start = clock() - timedelta(hours=3)
    sub = await add_active(
        services.sessions, base, start, alerts={"release": "all", "tag": "all", "force_push": "on"}
    )
    chat_ok(mock_http)
    await sync(services, sub)  # baselines: nothing to tell
    first = origin.commit("feat: a (#1)", {"python/a.py": "A = 1\n"})
    temporary = origin.commit("wip", {"python/a.py": "A = 2\n"})
    origin.reset(first)
    second = origin.commit("fix: b (#2)", {"python/b.py": "B = 1\n"})
    github.event(base, first, start + timedelta(minutes=10))
    github.event(first, temporary, start + timedelta(minutes=20))
    github.event(temporary, second, start + timedelta(minutes=30), kind="force_push")
    origin.git("tag", "v1.0", first)
    github.release(7, "v1.0", start + timedelta(minutes=40))
    clock.advance(timedelta(hours=1))

    details = await sync(services, sub)
    clock.advance(timedelta(hours=1))
    await sync(services, sub)

    assert details["alerts"]["sent"] == 3
    [alert] = alerts_sent(mock_http)  # one message, and never again
    assert alert.startswith("🔔 <b>sgl-project/sglang</b>")
    assert 'Release mới <a href="https://github.com/sgl-project/sglang/releases/tag/v1.0">' in alert
    assert "🏷 Tag mới <code>v1.0</code>" in alert
    assert "⚠️ Force-push trên <code>main</code> bỏ 1 commit khỏi nhánh (bởi alice)" in alert
    assert "/alerts" in alert
    async with services.sessions() as session:
        rows = list(await session.scalars(select(Alert).order_by(Alert.id)))
    assert [(r.kind, r.state) for r in rows] == [
        ("release", AlertState.SENT), ("tag", AlertState.SENT), ("force_push", AlertState.SENT),
    ]  # fmt: skip


async def test_ci_alerts_follow_the_branch_turning_red_and_green(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    head = github.origin.head()
    sub = await add_active(
        services.sessions, head, clock() - timedelta(hours=1), alerts={"ci": "changes"}
    )
    chat_ok(mock_http)
    red, green = "b" * 40, "c" * 40
    github.rollups = [(head, github.rollup("SUCCESS"))]
    await sync(services, sub)  # baseline: green, nothing to tell

    github.rollups = [
        ("d" * 40, github.rollup("PENDING")),
        (red, github.rollup("FAILURE", "tests")),
    ]
    await sync(services, sub)
    await sync(services, sub)  # still red: no second alert
    github.rollups = [("e" * 40, github.rollup("PENDING"))]  # nothing concluded: kept
    await sync(services, sub)
    github.rollups = [(green, github.rollup("SUCCESS"))]
    await sync(services, sub)

    failed, recovered = alerts_sent(mock_http)
    assert "❌ CI nhánh <code>main</code> đỏ ở" in failed
    assert f"/commit/{red}" in failed
    assert '<a href="https://github.com/sgl-project/sglang/actions/runs/1">CI / tests</a>' in failed
    assert "✅ CI nhánh <code>main</code> xanh lại ở" in recovered
    assert (await stored(services, sub)).monitor["ci"]["sha"] == green

    async with services.sessions() as session, session.begin():
        row = await session.get(Subscription, sub.id)
        assert row is not None
        row.alerts = {"ci": "failures"}  # recoveries are not told
    github.rollups = [(red, github.rollup("FAILURE", "tests"))]
    await sync(services, sub)
    github.rollups = [(green, github.rollup("SUCCESS"))]
    await sync(services, sub)
    assert len(alerts_sent(mock_http)) == 2  # the red key was told already: no repeat either


async def test_security_alerts_start_from_a_baseline_and_respect_the_threshold(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    sub = await add_active(
        services.sessions, github.origin.head(), clock() - timedelta(hours=1),
        alerts={"security": "high"},
    )  # fmt: skip
    chat_ok(mock_http)
    old = dependabot(1, "high", clock() - timedelta(days=3))
    github.security = {"dependabot": [old], "code_scanning": 403}
    details = await sync(services, sub)
    assert details["monitors"]["security"] == {"baseline": 1}
    summary = (await stored(services, sub)).monitor["security"]
    assert summary["open"] == {"dependabot": {"high": 1}}
    assert summary["unavailable"] == {
        "code_scanning": "code_scanning is disabled for this repository.",
        "secret_scanning": "not enabled or not visible",
        "advisory": "not enabled or not visible",
    }

    clock.advance(timedelta(hours=1))
    github.security["dependabot"] = [
        dependabot(3, "critical", clock()), dependabot(2, "moderate", clock()), old,
    ]  # fmt: skip
    github.security["code_scanning"] = [code_scanning(1, "SQL injection", clock())]  # turned on
    details = await sync(services, sub)

    [alert] = alerts_sent(mock_http)
    assert "🛡 Dependabot <b>critical</b>:" in alert
    assert '/security/dependabot/3">Bad thing 3</a> (npm: lodash)' in alert
    assert "Bad thing 2" not in alert  # medium is under the threshold
    assert "Bad thing 1" not in alert  # open before security alerts were turned on
    assert "SQL injection" not in alert  # existing alerts of a source that just became readable
    assert details["monitors"]["security"]["baseline_sources"] == ["code_scanning"]

    clock.advance(timedelta(hours=1))
    github.security["code_scanning"] = [
        code_scanning(2, "Path traversal", clock()), code_scanning(1, "SQL injection", clock()),
    ]  # fmt: skip
    await sync(services, sub)
    assert "Path traversal" in alerts_sent(mock_http)[-1]


async def test_watch_rules_tell_matching_pull_requests(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    sub = await add_active(
        services.sessions, github.origin.head(), clock() - timedelta(hours=1),
        alerts={"watch": "on"},
        watch=[{"type": "path", "value": "src/auth/**"}, {"type": "label", "value": "security"}],
    )  # fmt: skip
    chat_ok(mock_http)
    github.pull(1, files=("src/auth/old.py",), created=clock() - timedelta(days=2))
    await sync(services, sub)  # baseline

    clock.advance(timedelta(hours=1))
    github.pull(2, title="Rework login", files=("src/auth/login.py",), created=clock())
    github.pull(3, title="Docs", files=("docs/index.md",), created=clock())
    github.pull(4, title="Pin deps", labels=("Security",), author="bob",
                created=clock() - timedelta(days=3), merged=clock())  # fmt: skip
    await sync(services, sub)

    [alert] = alerts_sent(mock_http)
    assert '👀 PR <a href="https://github.com/sgl-project/sglang/pull/2">#2</a> mới mở' in alert
    assert "khớp <code>path:src/auth/**</code>" in alert
    assert "#4</a> vừa merge của bob: Pin deps · khớp <code>label:security</code>" in alert
    assert "#1<" not in alert
    assert "#3<" not in alert


async def test_alerts_wait_while_telegram_refuses_and_expire_after_a_day(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    sub = await add_active(
        services.sessions, github.origin.head(), clock() - timedelta(hours=1),
        alerts={"release": "stable"},
    )  # fmt: skip
    send = chat_ok(mock_http)
    await sync(services, sub)
    github.release(7, "v1.0", clock())
    send.respond(500, json={"ok": False, "error_code": 500, "description": "Internal"})
    clock.advance(timedelta(hours=1))

    refused = await sync(services, sub)
    send.respond(json=telegram_ok())
    sent = await deliver(services.sessions, services.telegram, sub.id, now=clock())

    assert refused["alerts"] == {"sent": 0, "pending": 1, "error": "sendMessage: Internal"}
    assert sent["sent"] == 1
    async with services.sessions() as session, session.begin():
        session.add(Alert(subscription_id=sub.id, kind="release", key="release:8",
                          line="old", state=AlertState.PENDING,
                          created_at=clock() - timedelta(days=2)))  # fmt: skip
    assert (await deliver(services.sessions, services.telegram, sub.id, now=clock())) == {"sent": 0}
    async with services.sessions() as session:
        expired = await session.scalar(select(Alert).where(Alert.key == "release:8"))
    assert expired is not None
    assert expired.state == AlertState.EXPIRED


async def test_a_private_repository_is_followed_and_its_visibility_recorded(
    services: Services, mock_http: respx.MockRouter, github: FakeGitHub, clock: Clock
) -> None:
    github.private = True
    sub = await add_active(services.sessions, github.origin.head(), clock() - timedelta(hours=1))
    chat_ok(mock_http)

    details = await sync(services, sub)

    assert details["transition"] is None
    assert "collection" in details
    row = await stored(services, sub)
    assert (row.status, row.private) == ("active", True)
    assert any("chuyển sang private" in text for text in sent_texts(mock_http, ADMIN_CHAT))
