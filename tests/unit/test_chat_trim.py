from types import SimpleNamespace
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from repo_digest.chat.agent import trim_when_large

OUTPUT = "x" * 3000  # one large tool output


def context(limit_tokens: int) -> Any:
    settings = SimpleNamespace(chat_trim_above_tokens=limit_tokens)
    runtime = SimpleNamespace(settings=settings)
    deps = SimpleNamespace(stats=SimpleNamespace(stubbed=0), runtime=runtime, trim_at=0)
    return SimpleNamespace(deps=deps)


def question(rounds: int, reasoning: int = 0) -> list[ModelMessage]:
    """A question, then ``rounds`` tool calls each with a large output."""
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart("Câu hỏi?")])]
    for n in range(rounds):
        call = ToolCallPart("read_file", {"path": f"f{n}.py"}, f"c{n}")
        messages.append(ModelResponse(parts=[ThinkingPart("y" * reasoning), call]))
        messages.append(ModelRequest(parts=[ToolReturnPart("read_file", OUTPUT, f"c{n}")]))
    return messages


def stubbed(messages: list[ModelMessage]) -> int:
    return sum(
        1
        for m in messages
        for p in m.parts
        if isinstance(p, ToolReturnPart) and str(p.content).startswith("[earlier output")
    )


def test_under_the_limit_the_history_is_left_as_it_is() -> None:
    ctx = context(limit_tokens=60_000)
    messages = question(12)  # ~36k characters, ~12k tokens

    assert trim_when_large(ctx, messages) is messages
    assert ctx.deps.stats.stubbed == 0


def test_past_the_limit_every_old_output_is_stubbed_at_once_then_the_prefix_holds() -> None:
    ctx = context(limit_tokens=10_000)  # 30k characters
    messages = question(12)

    trimmed = trim_when_large(ctx, messages)

    assert stubbed(trimmed) == 7  # all but the outputs among the last ten messages
    # The next request adds one round: the history is under the limit again, so the
    # stubbed prefix is sent unchanged (the provider's cache holds).
    more = [*trimmed, *question(13)[-2:]]
    assert trim_when_large(ctx, more) is more


def test_over_the_limit_after_stubbing_the_next_stubbing_waits_for_growth() -> None:
    ctx = context(limit_tokens=10_000)  # 30k characters
    messages = question(12, reasoning=3000)  # the reasoning is never stubbed

    trimmed = trim_when_large(ctx, messages)
    assert stubbed(trimmed) == 7

    # Still over the limit, but grown by less than a third of it: the prefix holds.
    more = [*trimmed, *question(13, reasoning=3000)[-2:]]
    assert trim_when_large(ctx, more) is more
    # Grown by more than a third of the limit since the stubbing: stubbed again, once.
    grown = [*more, *question(15, reasoning=3000)[-4:]]
    again = trim_when_large(ctx, grown)
    assert stubbed(again) == 10
    assert ctx.deps.stats.stubbed == 10


def test_zero_keeps_the_per_request_stubbing_of_the_digest_agents() -> None:
    ctx = context(limit_tokens=0)
    first = trim_when_large(ctx, question(12))
    second = trim_when_large(ctx, [*first, *question(13)[-2:]])

    assert stubbed(first) == 7
    assert stubbed(second) == 8  # one more at the next request
