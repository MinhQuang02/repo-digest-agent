"""Live snapshots of the synced HEAD for the chat agent (ADR 0017)."""

import os
import time
from pathlib import Path

from repo_digest.jobs.handlers import Services, handle
from repo_digest.jobs.live import GRACE_SECONDS, live_name
from repo_digest.storage.models import JobKind, Subscription, SubscriptionStatus
from repo_digest.worker import _sweep
from tests.integration.conftest import FakeGitHub, add_subscription
from tests.integration.faketelegram import FakeTelegram
from tests.integration.test_digest import new_job


async def snapshot_of(services: Services, sub_id: int) -> dict[str, str] | None:
    async with services.sessions() as session:
        sub = await session.get(Subscription, sub_id)
    assert sub is not None
    return sub.live_snapshot


def age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


async def test_imports_and_syncs_keep_a_snapshot_of_the_synced_head(
    services: Services, github: FakeGitHub, telegram: FakeTelegram
) -> None:
    sub = await add_subscription(services.sessions, status=SubscriptionStatus.IMPORTING)
    base = github.origin.head()
    outcome = await handle(services, await new_job(services, sub, JobKind.IMPORT))

    first = services.workspaces_dir / live_name(sub.id, base)
    assert outcome.details["live_snapshot"]["name"] == first.name
    assert (first / "python" / "app.py").read_text() == "print(1)\n"
    assert (await snapshot_of(services, sub.id) or {})["sha"] == base

    unchanged = await handle(services, await new_job(services, sub, JobKind.SYNC))
    assert unchanged.details["live_snapshot"] == {"unchanged": first.name}

    head = github.origin.commit("feat: x", {"python/x.py": "x = 1\n"})
    moved = await handle(services, await new_job(services, sub, JobKind.SYNC))

    second = services.workspaces_dir / live_name(sub.id, head)
    assert moved.details["live_snapshot"]["name"] == second.name
    assert (second / "python" / "x.py").is_file()
    assert first.is_dir()  # retired, kept for questions still reading it
    assert (await snapshot_of(services, sub.id) or {})["name"] == second.name

    age(first, GRACE_SECONDS + 60)
    third_head = github.origin.commit("feat: y", {"python/y.py": "y = 1\n"})
    later = await handle(services, await new_job(services, sub, JobKind.SYNC))
    assert later.details["live_snapshot"]["removed"] == [first.name]
    assert not first.exists()
    assert (services.workspaces_dir / live_name(sub.id, third_head)).is_dir()


def test_the_sweep_keeps_current_snapshots_and_removes_retired_ones(tmp_path: Path) -> None:
    workspaces = tmp_path / "workspaces"
    current, retired, fresh, crashed = (
        workspaces / "1-live-aaaaaaaaaaaa",
        workspaces / "1-live-bbbbbbbbbbbb",
        workspaces / "1-live-cccccccccccc",
        workspaces / "1-digest-dddddddddddd",
    )
    for path, seconds in ((current, 48 * 3600), (retired, GRACE_SECONDS + 60), (fresh, 60),
                          (crashed, 13 * 3600)):  # fmt: skip
        path.mkdir(parents=True)
        age(path, seconds)

    _, removed = _sweep(tmp_path / "subscriptions", set(), set(), workspaces, {current.name})

    assert sorted(removed) == sorted([str(retired), str(crashed)])
    assert current.is_dir()
    assert fresh.is_dir()
