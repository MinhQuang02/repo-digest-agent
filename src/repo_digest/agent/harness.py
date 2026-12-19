"""Harness rules shared by every agent run (ADR 0010).

- Every request is streamed (``drain`` as the event handler).
- Every response is logged as it arrives (``ResponseLogger``): duration, tokens,
  reasoning size, tool calls.
- A response with no text and no tool call (GLM's runaway reasoning ends with
  ``finish_reason == "length"``; it sometimes stops empty) is retried alone, with a
  nudge.
- Until a run has produced a useful response, requests get a small output cap: the
  planning request should only call tools, and GLM's runaways happen there (P0
  report §4), so one costs about a minute instead of several.
- Old tool outputs are replaced by stubs (``trim_old_tool_results``), keeping the
  prompt prefix stable for provider caching. Long runs that should stay on the
  cache trim only past a size, and then all at once (``history_chars``).
"""

import dataclasses
import time
from collections import Counter
from collections.abc import AsyncIterable
from dataclasses import dataclass, field
from typing import Any, Protocol

import structlog
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext

log = structlog.get_logger(__name__)

KEEP_RECENT_MESSAGES = 10
STUB_MIN_CHARS = 600
RUNAWAY_NUDGE = (
    "Your previous attempt spent its whole output budget reasoning and produced no answer. "
    "Keep reasoning short: decide on the next tool calls now, or save a section."
)


@dataclass
class AgentStats:
    requests: int = 0
    runaway: int = 0
    stubbed: int = 0
    rejected_writes: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_chars: int = 0
    tool_calls: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data["tool_calls"] = dict(self.tool_calls)
        return data


class HasStats(Protocol):
    label: str
    stats: AgentStats


@dataclass
class RunDeps:
    """Deps of a run without tools: what the response logger needs."""

    label: str
    stats: AgentStats = field(default_factory=AgentStats)


@dataclass
class ResponseLogger(AbstractCapability[Any]):
    """Logs every model response and retries runaway ones (ADR 0010, rules 2 and 6)."""

    planning_max_tokens: int | None = None
    started: float = 0.0

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        self.started = time.monotonic()
        if self.planning_max_tokens and not _productive(request_context.messages):
            settings: dict[str, Any] = dict(request_context.model_settings or {})
            # A thinking budget must stay below max_tokens; it bounds the reasoning then.
            thinking = settings.get("anthropic_thinking") or {}
            cap = self.planning_max_tokens + int(thinking.get("budget_tokens", 0))
            settings["max_tokens"] = min(int(settings.get("max_tokens", cap)), cap)
            request_context = dataclasses.replace(request_context, model_settings=settings)  # type: ignore[arg-type]
        return request_context

    async def after_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        deps: HasStats = ctx.deps
        stats = deps.stats
        usage = response.usage
        reasoning = sum(len(p.content) for p in response.parts if isinstance(p, ThinkingPart))
        text = sum(len(p.content) for p in response.parts if isinstance(p, TextPart))
        calls = [p.tool_name for p in response.parts if isinstance(p, ToolCallPart)]
        stats.requests += 1
        stats.input_tokens += usage.input_tokens
        stats.cached_tokens += usage.cache_read_tokens
        stats.output_tokens += usage.output_tokens
        stats.reasoning_chars += reasoning
        stats.tool_calls.update(calls)
        log.info(
            "agent.response",
            agent=deps.label,
            seconds=round(time.monotonic() - self.started, 1),
            input_tokens=usage.input_tokens,
            cached_tokens=usage.cache_read_tokens,
            output_tokens=usage.output_tokens,
            reasoning_chars=reasoning,
            text_chars=text,
            tool_calls=calls,
            finish=response.finish_reason,
        )
        if not calls and not text:
            stats.runaway += 1
            log.warning(
                "agent.runaway",
                agent=deps.label,
                finish=response.finish_reason,
                output_tokens=usage.output_tokens,
            )
            raise ModelRetry(RUNAWAY_NUDGE)
        return response


def _productive(messages: list[ModelMessage]) -> bool:
    """Whether the model already answered with text or tool calls in this run.

    The run starts at the last user prompt: earlier turns (a chat's memory) hold
    answers too, and must not lift the planning cap.
    """
    start = 0
    for index, message in enumerate(messages):
        if isinstance(message, ModelRequest) and any(
            isinstance(part, UserPromptPart) for part in message.parts
        ):
            start = index
    return any(
        isinstance(message, ModelResponse)
        and any(isinstance(part, TextPart | ToolCallPart) for part in message.parts)
        for message in messages[start:]
    )


def trim_old_tool_results(ctx: RunContext[Any], messages: list[ModelMessage]) -> list[ModelMessage]:
    """Replace large tool outputs older than the last few messages with a short stub.

    The processed history is kept by the agent, so stubbing is incremental and the
    prompt prefix stays stable for the provider's cache.
    """
    deps: HasStats = ctx.deps
    cutoff = len(messages) - KEEP_RECENT_MESSAGES
    trimmed: list[ModelMessage] = []
    for index, message in enumerate(messages):
        if index == 0 or index >= cutoff or not isinstance(message, ModelRequest):
            trimmed.append(message)
            continue
        parts = []
        for part in message.parts:
            if (
                isinstance(part, ToolReturnPart)
                and isinstance(part.content, str)
                and len(part.content) > STUB_MIN_CHARS
                and not part.content.startswith("[earlier output")
            ):
                deps.stats.stubbed += 1
                part = stubbed(
                    part,
                    f"[earlier output of {part.tool_name} removed to save context "
                    f"({len(part.content)} characters); call the tool again if you need it]",
                )
            parts.append(part)
        trimmed.append(dataclasses.replace(message, parts=parts))
    return trimmed


def stubbed(part: Any, text: str) -> Any:
    """The tool output ``part`` with ``text`` as its content. Untyped on purpose: newer
    Pydantic AI releases make ``ToolReturnPart`` generic and add subclasses with
    structured content, but only text outputs get here."""
    return dataclasses.replace(part, content=text)


def history_chars(messages: list[ModelMessage]) -> int:
    """The characters of a history's text, tool arguments and tool outputs."""
    total = 0
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart | TextPart | ThinkingPart):
                content = part.content
            elif isinstance(part, ToolReturnPart | RetryPromptPart):
                content = part.content if isinstance(part.content, str) else str(part.content)
            elif isinstance(part, ToolCallPart):
                content = part.args if isinstance(part.args, str) else str(part.args)
            else:
                continue
            total += len(content) if isinstance(content, str) else len(str(content))
    return total


async def drain(_ctx: RunContext[Any], events: AsyncIterable[Any]) -> None:
    """Consume stream events; passing a handler makes every model request streamed."""
    async for _ in events:
        pass
