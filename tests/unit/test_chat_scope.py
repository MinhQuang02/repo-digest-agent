from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart

from repo_digest.chat import prompt
from repo_digest.chat.scope import ChatScope, OutOfScopeError, RepoScope

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)
SGLANG = RepoScope(
    subscription_id=5, owner="sgl-project", name="sglang", repo_id=1, default_branch="main",
    status="active", status_reason=None, thread_id=None, cron="0 8 * * *",
    timezone="Asia/Ho_Chi_Minh", next_run_at=NOW, last_digest_at=NOW, last_sync_at=NOW,
    head_sha="a" * 40, head_observed_at=NOW, guide_version_id=1, guide_sha="b" * 40,
    live_snapshot=None, created_at=NOW,
)  # fmt: skip
FLASK = replace(SGLANG, subscription_id=3, owner="pallets", name="flask", repo_id=2)
SCOPE = ChatScope(-100, (SGLANG, FLASK))


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("sgl-project/sglang", 5),
        ("SGL-Project/SGLang", 5),
        ("flask", 3),
        ("https://github.com/pallets/flask", 3),
        ("https://github.com/pallets/flask/pull/12", 3),
        ("github.com/sgl-project/sglang.git", 5),
        ("3", 3),
        ("#5", 5),
        ("`pallets/flask`", 3),
    ],
)
def test_resolve_inside_the_scope(ref: str, expected: int) -> None:
    assert SCOPE.resolve(ref).subscription_id == expected


@pytest.mark.parametrize(
    "ref",
    [
        "other/secret",
        "secret",
        "https://github.com/other/secret",
        "7",  # another group's subscription id
        "pallets/flask/../../other/secret",
        "../flask",
        "pallets/flask2",
        "sgl-project/sglang-evil",
    ],
)
def test_anything_else_is_out_of_scope(ref: str) -> None:
    with pytest.raises(OutOfScopeError, match="does not follow"):
        SCOPE.resolve(ref)


def test_the_repository_may_be_omitted_only_with_one() -> None:
    assert ChatScope(-1, (SGLANG,)).resolve(None) is SGLANG
    with pytest.raises(OutOfScopeError, match="say which repository"):
        SCOPE.resolve(None)
    with pytest.raises(OutOfScopeError, match="follows no repository"):
        ChatScope(-1, ()).resolve("sglang")


def test_ambiguous_names_need_the_owner() -> None:
    fork = replace(SGLANG, subscription_id=9, owner="fork")
    with pytest.raises(OutOfScopeError, match="ambiguous"):
        ChatScope(-1, (SGLANG, fork)).resolve("sglang")


def test_group_time_zone() -> None:
    berlin = replace(FLASK, timezone="Europe/Berlin")
    assert ChatScope(-1, (SGLANG, FLASK)).timezone == "Asia/Ho_Chi_Minh"
    assert ChatScope(-1, (SGLANG, berlin)).timezone is None  # a tie: the default applies


def turn(minutes: int, question: str) -> prompt.Turn:
    return prompt.Turn(NOW + timedelta(minutes=minutes), "Alice (@alice)", question, "Trả lời.")


def test_the_prompt_prefix_stays_identical_between_questions() -> None:
    cards = [prompt.RepoCard(SGLANG, "A fast serving framework.", NOW)]
    head = prompt.memory_head(prompt.group_context(SCOPE, cards, "Asia/Ho_Chi_Minh"), "Tóm tắt.")
    turns = [turn(0, "Câu 1"), turn(5, "Câu 2")]
    first = prompt.history(head, turns, "Asia/Ho_Chi_Minh")
    second = prompt.history(head, [*turns, turn(9, "Câu 3")], "Asia/Ho_Chi_Minh")

    assert second[: len(first)] == first  # each question only appends to the cached prefix
    assert isinstance(first[0], ModelRequest)
    assert isinstance(first[1], ModelResponse)
    part = first[0].parts[0]
    assert isinstance(part, UserPromptPart)
    opening = part.content
    assert isinstance(opening, str)
    assert opening.startswith("<group_context>")
    assert "<memory_summary>\nTóm tắt.\n</memory_summary>" in opening
    assert opening.endswith("[2026-10-16 19:00 +07] Alice (@alice): Câu 1")


def test_the_new_turn_carries_the_time_and_the_asker() -> None:
    text = prompt.new_turn(
        now=NOW,
        asked_at=NOW - timedelta(seconds=20),
        timezone="Asia/Ho_Chi_Minh",
        latest="sgl-project/sglang 2026-10-16 08:05 +07 (project guide at commit bbbbbbb)",
        asker="Alice (@alice)",
        profile="Works on the scheduler.",
        question="Hôm nay có bản tin chưa?",
        replied="Your digest: …",
        head=None,
    )

    assert "Now: 2026-10-16 19:00 (Friday), Asia/Ho_Chi_Minh (UTC+0700)." in text
    assert "Last digest delivered: sgl-project/sglang 2026-10-16 08:05 +07" in text
    assert "What you know about them: Works on the scheduler." in text
    assert "replies to this message of yours:\nYour digest: …" in text
    assert text.endswith("[2026-10-16 18:59 +07] Alice (@alice): Hôm nay có bản tin chưa?")


def test_group_context_lists_only_the_groups_repositories() -> None:
    cards = [prompt.RepoCard(SGLANG, "Serving.", None), prompt.RepoCard(FLASK, "", NOW)]

    text = prompt.group_context(SCOPE, cards, "Asia/Ho_Chi_Minh")

    assert "follows 2 repositories" in text
    assert "sgl-project/sglang" in text
    assert "pallets/flask" in text
    assert "About: (no guide yet)" in text


def test_a_delivered_digest_changes_the_new_turn_not_the_cached_prefix() -> None:
    before = [prompt.RepoCard(SGLANG, "Serving.", None)]
    after = [prompt.RepoCard(replace(SGLANG, guide_sha="c" * 40), "Serving.", NOW)]

    context = prompt.group_context(SCOPE, before, "Asia/Ho_Chi_Minh")

    assert prompt.group_context(SCOPE, after, "Asia/Ho_Chi_Minh") == context
    assert prompt.latest(before) == (
        "sgl-project/sglang none yet (project guide at commit bbbbbbb)"
    )
    assert prompt.latest(after) == (
        "sgl-project/sglang 2026-10-16 19:00 +07 (project guide at commit ccccccc)"
    )


def test_the_admin_context_lists_every_group_and_subscription_by_id() -> None:
    other = replace(FLASK, subscription_id=9)
    chats = [(-100, "Team A", "member"), (-200, None, "administrator"), (-9, "Ops", "member")]

    text = prompt.admin_context(-9, chats, (SGLANG, other), {5: -100, 9: -200}, "Asia/Ho_Chi_Minh")

    assert text.startswith("<admin_context>\nThis is the admin group (Telegram chat -9).")
    assert "- Team A (chat -100): bot member; subscriptions #5" in text
    assert "- Ops (chat -9, the admin group): bot member; subscriptions none" in text
    assert "- #9 pallets/flask (https://github.com/pallets/flask) of (no title) (chat -200)" in text
    assert prompt.latest([prompt.RepoCard(other, "", None)], ids=True).startswith(
        "#9 pallets/flask none yet"
    )
