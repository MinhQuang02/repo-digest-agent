from dataclasses import dataclass

from repo_digest.tracking.chain import check_ref_chain


@dataclass
class E:
    event_id: int
    before: str
    after: str


ANCESTRY = {("b", "c"), ("a", "b"), ("a", "c"), ("c", "d")}


async def is_ancestor(old: str, new: str) -> bool | None:
    if "?" in (old, new):
        return None
    return (old, new) in ANCESTRY


async def test_unbroken_chain() -> None:
    events = [E(1, "x", "a"), E(2, "a", "b"), E(3, "b", "c")]

    report = await check_ref_chain(events, "a", "c", is_ancestor)

    assert report.gaps == []


async def test_fast_forward_gap_is_recorded_without_warning() -> None:
    events = [E(2, "a", "b"), E(3, "c", "d")]  # the push b -> c was not recorded

    report = await check_ref_chain(events, "a", "d", is_ancestor)

    assert report.gaps == [{"from": "b", "to": "c", "event_id": 3, "fast_forward": True}]
    assert report.warnings == []


async def test_rewrite_gap_warns() -> None:
    events = [E(2, "a", "b"), E(3, "z", "d")]  # z is not a descendant of b

    report = await check_ref_chain(events, "a", "d", is_ancestor)

    assert len(report.warnings) == 1
    assert report.as_dict()["warnings"] == 1


async def test_missing_tail_and_unknown_commits() -> None:
    report = await check_ref_chain([E(2, "a", "?")], "a", "c", is_ancestor)

    assert report.gaps == [{"from": "?", "to": "c", "event_id": None, "fast_forward": False}]


async def test_events_after_head_was_read_are_ignored() -> None:
    events = [E(2, "a", "b"), E(3, "b", "c"), E(4, "c", "d")]

    report = await check_ref_chain(events, "a", "c", is_ancestor)

    assert report.gaps == []
