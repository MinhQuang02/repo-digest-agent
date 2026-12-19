"""The chat agent's run (architecture §13.2).

- GLM through the harness of ADR 0010: streamed requests with the idle timeout,
  runaway responses retried alone, per-response logs. Old tool outputs are stubbed
  only once the question's history passes ``CHAT_TRIM_ABOVE_TOKENS``, then all at
  once: stubbing one output per request would change the prompt in the middle and
  lose the provider's cache for everything after it at every request.
- The tools are read-only and bound to the group's scope (``chat.tools``). Past
  ``CHAT_TOOL_BUDGET`` calls or ``CHAT_TOOL_ROUNDS`` rounds of calls (each round costs a
  request, a few seconds, however many calls it makes) the tools are closed: the last
  results say so and further calls are refused without running. Only a model that
  calls them again anyway gets ``tool_choice`` none: the gateway then leaves the tool
  definitions out of the prompt, which loses its whole cached prefix (they come first)
  and makes GLM write tool calls as text.
- The answer is checked before it is accepted: not empty, not a tool call written
  as text (GLM's own syntax, seen once the tools are closed), no HTML, not cut off,
  within ``CHAT_MAX_ANSWER_CHARS`` unless the asker wants detail, and always within
  three Telegram messages. A failing answer is sent back to be rewritten, never cut.
- A failed run is run again while time remains, after a model probe: a dead model
  ends the question at once (``ModelDownError``). The caller bounds everything by
  the question's deadline.
- In the admin group (ADR 0020) the run has its own system prompt, every group's
  subscriptions in its scope (each read under its own group) and ``ADMIN_TOOLS`` too.
"""

import asyncio
import dataclasses
import re
from collections.abc import AsyncIterable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from pydantic_ai import Agent, ModelRetry, RunContext, UsageLimits
from pydantic_ai.capabilities import AbstractCapability, ProcessHistory
from pydantic_ai.messages import ModelMessage, ModelResponse, PartStartEvent, TextPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.settings import ModelSettings

from repo_digest.agent.harness import ResponseLogger, history_chars, trim_old_tool_results
from repo_digest.agent.models import ModelDownError, probe_model
from repo_digest.chat import messages
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.prompt import ADMIN_SYSTEM_PROMPT, SYSTEM_PROMPT
from repo_digest.chat.render import MAX_MESSAGES, LinkPolicy, render_answer
from repo_digest.chat.runtime import ChatRuntime
from repo_digest.chat.scope import ChatScope
from repo_digest.chat.tools import ADMIN_TOOLS, TOOLS
from repo_digest.digest.text import looks_cut

if TYPE_CHECKING:
    from repo_digest.chat.admin import AdminCommands

log = structlog.get_logger(__name__)

RUNS = 3
MIN_RETRY_SECONDS = 30.0  # left before the deadline for another run to be worth it
_FENCED = re.compile(r"```.*?(```|\Z)", re.DOTALL)
_CODE_SPAN = re.compile(r"`[^`\n]+`")
_HTML = re.compile(
    r"</?(b|i|u|s|a|code|pre|br|p|div|span|table|tr|td|th|ul|ol|li|h[1-6]|blockquote)\b[^>]*>",
    re.IGNORECASE,
)
_TOOL_CALL_TEXT = re.compile(r"</?(tool_call|arg_key|arg_value)\b", re.IGNORECASE)
_DETAIL = re.compile(
    r"chi tiết|cụ thể|đầy đủ|kỹ|liệt kê|tất cả|từng bước|toàn bộ|"
    r"\b(detail|detailed|in depth|full|complete|list all|step by step|everything)\b",
    re.IGNORECASE,
)


@dataclass
class Question:
    """What one run needs, assembled by the service from the database."""

    scope: ChatScope
    timezone: str
    label: str
    prompt: str
    history: list[ModelMessage]
    prefix_chars: int  # length of the asker's mention in front of the answer
    detailed: bool
    # The admin group only: its reports, and the group of each subscription in scope.
    admin: "AdminCommands | None" = None
    owners: dict[int, int] = field(default_factory=dict)


@dataclass
class Answer:
    text: str
    focus: str | None
    stats: dict[str, Any]


def wants_detail(question: str) -> bool:
    return bool(_DETAIL.search(question))


async def answer(
    runtime: ChatRuntime,
    question: Question,
    *,
    deadline: float,
    activity: Callable[[str], None],
) -> Answer:
    """The validated answer; raises ``ModelDownError`` for a dead model."""
    config = runtime.settings
    model, settings, label = runtime.model_factory()("glm")
    settings = with_thinking(settings, config.chat_thinking_budget, config.glm_api_format)
    deps = ChatDeps(
        sandbox=runtime.sandbox,
        workspace="",
        label=question.label,
        tool_budget=config.chat_tool_budget,
        finish="write your answer now",
        runtime=runtime,
        scope=question.scope,
        timezone=question.timezone,
        activity=activity,
        detailed=question.detailed,
        owners=question.owners,
        admin=question.admin,
    )
    agent = Agent(
        model,
        deps_type=ChatDeps,
        output_type=str,
        instructions=ADMIN_SYSTEM_PROMPT if question.admin else SYSTEM_PROMPT,
        tools=[*TOOLS, *ADMIN_TOOLS] if question.admin else list(TOOLS),
        model_settings=settings,
        retries={"tools": 3, "output": 4},
        capabilities=[
            ProcessHistory(trim_when_large),
            ResponseLogger(planning_max_tokens=config.agent_planning_max_tokens),
            AnswerPastBudget(),
        ],
    )

    @agent.output_validator
    def acceptable(ctx: RunContext[ChatDeps], text: str) -> str:
        problems = answer_problems(
            text,
            policy=LinkPolicy(
                ctx.deps.scope.names, ctx.deps.focus, bare_refs=question.admin is None
            ),
            prefix_chars=question.prefix_chars,
            soft_limit=config.chat_max_answer_chars,
            lenient=ctx.deps.detailed or ctx.deps.length_retries > 0,
        )
        if any("characters" in p for p in problems):
            ctx.deps.length_retries += 1
        if problems:
            log.warning("agent.output_rejected", agent=ctx.deps.label, problems=problems)
            raise ModelRetry("; ".join(problems))
        return text.strip()

    loop = asyncio.get_running_loop()
    last_error: Exception | None = None
    for attempt in range(1, RUNS + 1):
        deps.tools_used, deps.trim_at, deps.rounds, deps.closed = 0, 0, 0, False
        try:
            result = await agent.run(
                question.prompt,
                message_history=question.history,
                deps=deps,
                usage_limits=UsageLimits(
                    request_limit=40, tool_calls_limit=3 * config.chat_tool_budget
                ),
                event_stream_handler=_progress,
            )
        except ModelDownError:
            raise
        except Exception as exc:
            last_error = exc
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
            log.warning("chat.run_failed", agent=deps.label, attempt=attempt, error=error)
            remaining = deadline - loop.time()
            if attempt == RUNS or remaining < MIN_RETRY_SECONDS:
                break
            # A dead model is not worth another run; a bad answer is.
            await probe_model(
                model,
                settings,
                time_limit=min(config.llm_idle_timeout_seconds, remaining / 2),
                attempts=1,
            )
            continue
        stats = deps.stats.as_dict() | {
            "attempts": attempt,
            "tools_used": deps.tools_used,
            "github_requests": deps.github_used,
            "model": label,
        }
        return Answer(result.output, deps.focus, stats)
    assert last_error is not None  # noqa: S101
    raise last_error


def trim_when_large(ctx: RunContext[ChatDeps], messages: list[ModelMessage]) -> list[ModelMessage]:
    """Stub the old tool outputs only past the size limit, and then every one of them:
    the cache breaks once instead of at every request. The run keeps the stubbed
    history; reasoning is never stubbed and can keep it over the limit, so the next
    stubbing waits until the history has grown by a third of the limit again."""
    limit = ctx.deps.runtime.settings.chat_trim_above_tokens * 3  # characters, as estimated
    if history_chars(messages) <= max(limit, ctx.deps.trim_at):
        return messages
    trimmed = trim_old_tool_results(ctx, messages)
    ctx.deps.trim_at = history_chars(trimmed) + limit // 3
    return trimmed


@dataclass
class AnswerPastBudget(AbstractCapability[ChatDeps]):
    """Past the tool budget or the rounds of tool calls, the tools are closed.

    The request stays as it is, so its prefix and the cache hold; the tools refuse
    (``chat.tools.common``). A model that calls them once more gets ``tool_choice`` none.
    """

    async def before_model_request(
        self, ctx: RunContext[ChatDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        deps = ctx.deps
        if not deps.past_limits():
            return request_context
        if not deps.closed:
            deps.closed = True
            log.info(
                "chat.tools_closed", agent=deps.label, tools_used=deps.tools_used,
                rounds=deps.rounds,
            )  # fmt: skip
            return request_context
        log.info("chat.tools_forced_off", agent=deps.label, rounds=deps.rounds)
        settings: dict[str, Any] = dict(request_context.model_settings or {})
        settings["tool_choice"] = "none"
        return dataclasses.replace(request_context, model_settings=settings)  # type: ignore[arg-type]

    async def after_model_request(
        self,
        ctx: RunContext[ChatDeps],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        if any(isinstance(part, ToolCallPart) for part in response.parts):
            ctx.deps.rounds += 1
        return response


def answer_problems(
    text: str, *, policy: LinkPolicy, prefix_chars: int, soft_limit: int, lenient: bool
) -> list[str]:
    """What keeps an answer from being sent, phrased as instructions for the model."""
    body = text.strip()
    if not body:
        return ["the answer is empty: write the answer to the question"]
    problems = []
    prose = _CODE_SPAN.sub("[code]", _FENCED.sub("[code]", body))
    if _TOOL_CALL_TEXT.search(prose):
        return [
            "this is a tool call written as text, and no tool can be called now: write the "
            "answer to the question from what the tools returned, and say what you could "
            "not check"
        ]
    if _HTML.search(prose):
        problems.append("do not write HTML tags; use the markdown subset (**bold**, `code`, …)")
    if looks_cut(prose):
        problems.append(f"the answer looks cut off ({prose[-40:]!r}): finish it")
    if any(len(line) > 3000 for line in body.splitlines()):
        problems.append("a line is too long: split it into paragraphs")
    if len(render_answer(body, prefix="x" * prefix_chars, policy=policy)) > MAX_MESSAGES:
        problems.append(
            f"the answer has {len(body)} characters, more than three Telegram messages hold: "
            "rewrite it shorter, keeping the essentials; never cut it off"
        )
    elif len(body) > soft_limit and not lenient:
        problems.append(
            f"the answer has {len(body)} characters, more than {soft_limit}: the asker did not "
            "ask for detail, so rewrite it shorter, keeping the essentials; never cut it off"
        )
    return problems


async def _progress(ctx: RunContext[ChatDeps], events: AsyncIterable[Any]) -> None:
    """Streams every request (ADR 0010) and reports when the answer is being written."""
    async for event in events:
        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
            ctx.deps.activity(messages.ACTIVITY_WRITING)


def with_thinking(settings: ModelSettings, budget: int, api_format: str) -> ModelSettings:
    """A ``thinking`` parameter when ``CHAT_THINKING_BUDGET`` is set: GLM then answers almost
    without reasoning (ADR 0013 amendment)."""
    if budget <= 0 or api_format != "anthropic":
        return settings
    merged: dict[str, Any] = dict(settings)
    merged["anthropic_thinking"] = {"type": "enabled", "budget_tokens": budget}
    merged["max_tokens"] = max(int(merged.get("max_tokens", 0)), budget + 4096)
    return merged  # type: ignore[return-value]
