from dataclasses import replace
from datetime import UTC, datetime

import pytest

from repo_digest.chat.admin import AdminScope, KnownChat, _p90
from repo_digest.chat.scope import OutOfScopeError, RepoScope

NOW = datetime(2026, 10, 24, tzinfo=UTC)
SGLANG = RepoScope(
    subscription_id=5, owner="sgl-project", name="sglang", repo_id=1, default_branch="main",
    status="active", status_reason=None, thread_id=None, cron="0 8 * * *",
    timezone="Asia/Ho_Chi_Minh", next_run_at=NOW, last_digest_at=NOW, last_sync_at=NOW,
    head_sha=None, head_observed_at=None, guide_version_id=None, guide_sha=None,
    live_snapshot=None, created_at=NOW,
)  # fmt: skip
SCOPE = AdminScope(
    -9,
    (SGLANG, replace(SGLANG, subscription_id=7),
     replace(SGLANG, subscription_id=9, owner="pallets", name="flask")),
    chats=(KnownChat(-1, "Team A", "group", "member"), KnownChat(-2, "Team B", "group", "member")),
    owners={5: -1, 7: -2, 9: -2},
)  # fmt: skip


def test_ids_come_first_and_a_repeated_name_must_be_an_id() -> None:
    assert SCOPE.resolve("7").subscription_id == 7
    assert SCOPE.resolve("#5").subscription_id == 5
    assert SCOPE.resolve("pallets/flask").subscription_id == 9
    assert SCOPE.chat(SCOPE.resolve("9")).title == "Team B"
    with pytest.raises(OutOfScopeError, match=r"#5 \(Team A\), #7 \(Team B\); dùng số id"):
        SCOPE.resolve("sgl-project/sglang")
    with pytest.raises(OutOfScopeError, match="không có subscription 8"):
        SCOPE.resolve("8")
    with pytest.raises(OutOfScopeError, match="cần số id"):
        SCOPE.resolve(None)


def test_p90_is_a_nearest_rank() -> None:
    assert _p90([7.0, 21.0]) == 21
    assert _p90([5.0]) == 5
    assert _p90([float(i) for i in range(1, 11)]) == 9
