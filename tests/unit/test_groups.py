from typing import Any

from repo_digest.tracking.groups import build_groups, duplicated_commits


def pr(number: int, merge_commit: str | None = None) -> dict[str, Any]:
    return {"number": number, "title": f"PR {number}", "url": f"u/{number}",
            "merge_commit": merge_commit}  # fmt: skip


def test_squash_rebase_and_direct_pushes() -> None:
    # c0 <- s1 (squash of #1) <- r1 <- r2 (rebase of #2) <- d1 (direct) <- s2 (squash of #3)
    added = ["s1", "r1", "r2", "d1", "s2"]
    parents = {"s1": ["c0"], "r1": ["s1"], "r2": ["r1"], "d1": ["r2"], "s2": ["d1"]}
    prs = {"s1": [pr(1, "s1")], "r1": [pr(2, "r2")], "r2": [pr(2, "r2")], "s2": [pr(3, "s2")]}

    groups, uncovered = build_groups(added, added, parents, prs, {})

    assert [(g.key, g.style, g.commits, g.base, g.head) for g in groups] == [
        ("pr-1", "squash", ["s1"], "c0", "s1"),
        ("pr-2", "rebase", ["r1", "r2"], "s1", "r2"),
        ("direct", "direct", ["d1"], None, None),
        ("pr-3", "squash", ["s2"], "d1", "s2"),
    ]
    assert uncovered == []


def test_merge_commits_take_the_commits_they_brought_in() -> None:
    # main: c0 <- m1 (merge of #7: f1, f2 ; f0 was already on main before the checkpoint)
    added = ["f1", "f2", "m1"]
    parents = {"m1": ["c0", "f2"], "f1": ["f0"], "f2": ["f1"]}
    prs = {"m1": [pr(7, "m1")], "f1": [pr(7, "m1")], "f2": [pr(7, "m1")]}

    groups, uncovered = build_groups(added, ["m1"], parents, prs, {"m1": ["f0", "f1", "f2"]})

    assert [(g.key, g.style, g.commits, g.base, g.head) for g in groups] == [
        ("pr-7", "merge", ["f1", "f2", "m1"], "c0", "m1")
    ]
    assert uncovered == []


def test_merge_without_pull_request_and_uncovered_commits() -> None:
    added = ["x", "m"]
    groups, uncovered = build_groups(added, ["m"], {"m": ["c0", "y"]}, {}, {"m": ["y"]})

    assert [g.key for g in groups] == ["merge-m"]
    assert uncovered == ["x"]


def test_the_same_pull_request_twice_gets_distinct_keys() -> None:
    added = ["a", "b", "c"]
    parents = {"a": ["0"], "b": ["a"], "c": ["b"]}
    prs = {"a": [pr(5, "a")], "b": [pr(6, "b")], "c": [pr(5, "c")]}

    groups, _ = build_groups(added, added, parents, prs, {})

    assert [g.key for g in groups] == ["pr-5", "pr-6", "pr-5#2"]
    assert duplicated_commits(groups) == []
