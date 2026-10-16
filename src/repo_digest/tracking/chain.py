"""Ref-chain cross-check (architecture §7, P0 report §6 item 3).

The Activity API events of the default branch must link the checkpoint SHA to
HEAD: each event's ``before`` equals the previous event's ``after``. A gap that
git shows to be a fast-forward is only recorded (the commit graph covers its
commits; GitHub sometimes does not record a push). A gap that is not a
fast-forward means a history rewrite the Activity API did not show, and warns.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol


class Event(Protocol):
    event_id: int
    before: str
    after: str


@dataclass
class ChainReport:
    gaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def warnings(self) -> list[dict[str, Any]]:
        return [gap for gap in self.gaps if not gap["fast_forward"]]

    def as_dict(self) -> dict[str, Any]:
        return {"gaps": self.gaps, "warnings": len(self.warnings)}


async def check_ref_chain(
    events: Sequence[Event],
    start: str,
    end: str,
    is_ancestor: Callable[[str, str], Awaitable[bool | None]],
) -> ChainReport:
    """Walk ``events`` (oldest first, duplicates removed) from ``start`` to ``end``.

    ``is_ancestor`` returns None when git cannot tell (a commit is unknown), which
    counts as a non-fast-forward gap.
    """
    report = ChainReport()
    # Events up to the last one that produced the start SHA are history already covered.
    for index in range(len(events) - 1, -1, -1):
        if events[index].after == start:
            events = events[index + 1 :]
            break
    cursor = start
    for event in events:
        if cursor == end:
            break  # later events happened after HEAD was read
        if event.before != cursor:
            await _gap(report, cursor, event.before, event.event_id, is_ancestor)
        cursor = event.after
    if cursor != end:
        await _gap(report, cursor, end, None, is_ancestor)
    return report


async def _gap(
    report: ChainReport,
    old: str,
    new: str,
    event_id: int | None,
    is_ancestor: Callable[[str, str], Awaitable[bool | None]],
) -> None:
    fast_forward = await is_ancestor(old, new)
    report.gaps.append(
        {"from": old, "to": new, "event_id": event_id, "fast_forward": bool(fast_forward)}
    )
