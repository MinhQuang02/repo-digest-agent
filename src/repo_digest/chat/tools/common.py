"""What every chat tool shares (architecture §13.2, ADR 0016).

``run_tool`` is the only way a tool reaches data: it counts the call against the
question's tool budget, reports the activity for the progress message, resolves
the repository argument inside the group's scope (anything else gets a plain
"this group does not follow it" answer, never data), and wraps the result as
data. Failures of git, GitHub or the sandbox become short notes the model can
work around; a bad argument becomes a retry prompt. Once the question's tools are
closed (``ChatDeps.closed``), calls are refused without running.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from pydantic_ai import ModelRetry, RunContext

from repo_digest.agent.tools import budget_note, spend, wrap_data
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.scope import OutOfScopeError, RepoScope
from repo_digest.github.client import GitHubError, NotFoundError
from repo_digest.gitmirror.mirror import GitError
from repo_digest.sandbox.client import SandboxUnavailableError, ToolError

log = structlog.get_logger(__name__)

MAX_RESULT = 30_000  # characters of one tool result
LAST_ROUND = "\n[That was your last round of tool calls: write your answer now.]"
CLOSED = (
    "[The tools are closed for this question: write your answer now from what they "
    "returned, and say what you could not check.]"
)


class Refusal(Exception):  # noqa: N818 - a refusal, not an error
    """The tool declines (budget, quota, missing data); the message is for the model."""


async def run_tool(
    ctx: RunContext[ChatDeps],
    repo: str | None,
    activity: str,
    body: Callable[[RepoScope], Awaitable[str]],
) -> str:
    deps = ctx.deps
    if deps.closed:
        return CLOSED
    spend(deps)
    deps.activity(activity)
    try:
        target = deps.scope.resolve(repo)
    except OutOfScopeError as exc:
        return f"[refused: {exc}. Tell the asker which repositories the group follows.]"
    deps.touch(target)
    return await guarded(deps, lambda: body(target))


async def run_group_tool(
    ctx: RunContext[ChatDeps], activity: str, body: Callable[[], Awaitable[str]]
) -> str:
    """A tool about the whole group rather than one repository."""
    deps = ctx.deps
    if deps.closed:
        return CLOSED
    spend(deps)
    deps.activity(activity)
    return await guarded(deps, body)


async def guarded(deps: ChatDeps, body: Callable[[], Awaitable[str]]) -> str:
    try:
        text = await body()
    except Refusal as exc:
        return f"[{exc}]" + note(deps)
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None
    except NotFoundError as exc:
        return f"[not found on GitHub: {exc}]" + note(deps)
    except (GitError, GitHubError, SandboxUnavailableError, TimeoutError) as exc:
        return f"[unavailable: {type(exc).__name__}: {str(exc)[:300]}]" + note(deps)
    except Exception as exc:  # one broken tool must not end the whole answer
        log.exception("chat.tool_failed", agent=deps.label)
        return f"[the tool failed ({type(exc).__name__}); try another way]" + note(deps)
    if len(text) > MAX_RESULT:
        text = text[:MAX_RESULT] + f"\n[truncated: {len(text) - MAX_RESULT} more characters]"
    return wrap_data(text) + note(deps)


def note(deps: ChatDeps) -> str:
    """The budget reminder, and in the last round of tool calls the note that says so."""
    text = budget_note(deps)
    if deps.rounds >= deps.runtime.settings.chat_tool_rounds:
        text += LAST_ROUND
    return text


def when(at: datetime | None, timezone: str, now: datetime) -> str:
    """``2026-10-16 08:00 +07 (3 h 20 min ago)``: absolute and relative."""
    if at is None:
        return "never"
    local = at.astimezone(ZoneInfo(timezone))
    return f"{local:%Y-%m-%d %H:%M %Z} ({relative(at - now)})"


def local_stamp(at: datetime, timezone: str) -> str:
    """``2026-10-16 14:03 +07``: the absolute time stamped on memory lines (cache-stable)."""
    return f"{at.astimezone(ZoneInfo(timezone)):%Y-%m-%d %H:%M %Z}"


def relative(delta: timedelta) -> str:
    minutes = int(abs(delta).total_seconds() // 60)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [f"{days} d"] if days else []
    if hours:
        parts.append(f"{hours} h")
    if mins and not days:
        parts.append(f"{mins} min")
    span = " ".join(parts) or "less than a minute"
    return f"in {span}" if delta.total_seconds() > 0 else f"{span} ago"


def short(sha: str | None, length: int = 12) -> str:
    return sha[:length] if sha else "-"


def clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"
