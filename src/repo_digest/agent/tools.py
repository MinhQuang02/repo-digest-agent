"""Read-only code tools (architecture §9), executed by the sandbox service.

Tool results are repository content, wrapped in markers that label them as data
(architecture §11). A tool error becomes a retry prompt for the model.

Without a planning step, a model can keep exploring instead of answering. A run can
therefore get a tool budget: past it, every result reminds the model to finish; at
twice the budget, the tools refuse, so the run converges on its output.
"""

from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import ModelRetry, RunContext

from repo_digest.agent.harness import AgentStats
from repo_digest.sandbox.client import SandboxClient, ToolError


@dataclass
class CodeDeps:
    sandbox: SandboxClient
    workspace: str  # name of the workspace under the sandbox's root
    label: str
    stats: AgentStats = field(default_factory=AgentStats)
    tool_budget: int | None = None
    tools_used: int = 0
    # What the budget messages ask for: each agent finishes in its own way.
    finish: str = "save your remaining sections with write_section"


BUDGET_REMINDER = (
    "[You have used {used} of your {budget} exploration calls. Now {finish}; explore "
    "further only to fill a specific gap.]"
)
BUDGET_EXHAUSTED = (
    "Exploration budget used up ({used} calls). Now {finish}, from what you have learned."
)


async def _call(ctx: RunContext[Any], op: str, **args: Any) -> str:
    return await sandbox_call(ctx.deps, ctx.deps.workspace, op, **args)


async def sandbox_call(deps: CodeDeps, workspace: str, op: str, **args: Any) -> str:
    """One sandbox tool on ``workspace``, counted against the run's tool budget."""
    spend(deps)
    try:
        output = await deps.sandbox.call(op, workspace, **args)
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None
    return wrap_data(output) + budget_note(deps)


def spend(deps: CodeDeps) -> None:
    """Count one tool call; past twice the budget, the tools refuse."""
    deps.tools_used += 1
    budget = deps.tool_budget
    if budget and deps.tools_used > 2 * budget:
        raise ModelRetry(BUDGET_EXHAUSTED.format(used=deps.tools_used - 1, finish=deps.finish))


def budget_note(deps: CodeDeps) -> str:
    """The reminder appended to a tool result once the budget is used."""
    budget = deps.tool_budget
    if budget and deps.tools_used > budget:
        return "\n" + BUDGET_REMINDER.format(
            used=deps.tools_used, budget=budget, finish=deps.finish
        )
    return ""


def wrap_data(text: str) -> str:
    """Repository content, labelled as data for the model."""
    return f"<repository_data>\n{text}\n</repository_data>"


async def list_dir(ctx: RunContext[Any], path: str = ".") -> str:
    """List a directory of the repository: entries with their size in bytes."""
    return await _call(ctx, "list_dir", path=path)


async def read_file(ctx: RunContext[Any], path: str, start: int = 1, end: int | None = None) -> str:
    """Read lines start..end (1-based, inclusive, at most 800) of a repository file."""
    return await _call(ctx, "read_file", path=path, start=start, end=end)


async def search_code(ctx: RunContext[Any], pattern: str, path_glob: str | None = None) -> str:
    """Search the repository with a ripgrep regular expression, optionally within a glob."""
    return await _call(ctx, "search_code", pattern=pattern, path_glob=path_glob)


async def find_symbol(ctx: RunContext[Any], name: str) -> str:
    """Find where a class, function, struct or type with exactly this name is defined."""
    return await _call(ctx, "find_symbol", name=name)


CODE_TOOLS = (list_dir, read_file, search_code, find_symbol)
