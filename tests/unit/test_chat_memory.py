from datetime import UTC, datetime, timedelta

from repo_digest.chat.memory import (
    Memory,
    MemoryUpdate,
    ProfileNote,
    StoredTurn,
    _problems,
    prompt_turns,
)
from repo_digest.chat.prompt import Turn

NOW = datetime(2026, 10, 16, tzinfo=UTC)


def stored(index: int, tokens: int) -> StoredTurn:
    turn = Turn(NOW + timedelta(minutes=index), "Alice", f"q{index}", f"a{index}")
    return StoredTurn(turn, 1, index, tokens)


def test_a_failing_compaction_cannot_let_the_prompt_grow_without_bound() -> None:
    memory = Memory("", 0, [stored(i, 1000) for i in range(40)])

    turns = prompt_turns(memory, max_tokens=16_000)

    assert len(turns) == 24  # 1.5 times the budget, newest kept
    assert turns[-1].question == "q39"
    assert prompt_turns(Memory("", 0, [stored(0, 99_999)]), 1000)[0].question == "q0"


def test_summary_and_profile_caps_are_rewrites_not_cuts() -> None:
    good = MemoryUpdate(
        summary="Nhóm hỏi về sampler.", profiles=[ProfileNote(user_id=1, profile="Backend.")]
    )
    assert _problems(good, 100, 50, {1}) == []

    long = MemoryUpdate(summary="x. " * 100, profiles=[ProfileNote(user_id=2, profile="y" * 80)])
    problems = _problems(long, 100, 50, {1})
    assert "the summary has 300 characters, more than 100: rewrite it shorter" in problems[0]
    assert "member 2 did not ask in these turns" in problems
    assert any("the profile of 2 has 80 characters" in p for p in problems)
    assert "looks cut off" in _problems(MemoryUpdate(summary="Kết luận: (", profiles=[]), 100,
                                        50, set())[0]  # fmt: skip
