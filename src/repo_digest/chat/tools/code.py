"""Guide and code tools: the project guide and the live snapshot (plan §8.5, ADR 0017).

The code tools read the repository at the HEAD of the last hourly sync through the
sandbox. The workspace comes from the group's scope (``live_snapshot`` of the
subscription), never from the model, which only gives paths inside it.
"""

import asyncio
import re

from pydantic_ai import RunContext

from repo_digest.chat import messages
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.scope import RepoScope
from repo_digest.chat.tools.common import Refusal, run_tool, short, when
from repo_digest.guide.sections import BY_NAME, SECTIONS
from repo_digest.guide.store import read_version
from repo_digest.guide.update import parse_guide
from repo_digest.storage.models import GuideVersion


async def read_guide(
    ctx: RunContext[ChatDeps], repo: str | None = None, section: str | None = None
) -> str:
    """The project guide (a handbook of the repository written at import and kept up to date
    after each digest). Without ``section``: the list of sections and the overview. With
    ``section`` (a name such as module_map, a title or a number 1-10): that section."""

    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        if target.guide_version_id is None:
            raise Refusal(f"{target.full_name} has no project guide yet")
        async with deps.db() as session:
            version = await session.get(GuideVersion, target.guide_version_id)
        if version is None:
            raise Refusal(f"{target.full_name} has no project guide yet")
        sub_dir = deps.runtime.subscription_dir(target.subscription_id)
        sections = parse_guide(await asyncio.to_thread(read_version, sub_dir, version.path))
        header = (
            f"Project guide of {target.full_name}, describing commit {short(version.sha)} "
            f"(written {when(version.created_at, deps.timezone, deps.now())}). An index for "
            "orientation: verify with the code tools before asserting."
        )
        if not section:
            listing = "\n".join(
                f"{s.title} [{s.name}]: ~{len(sections.get(s.name, '')) // 4} tokens"
                for s in SECTIONS
            )
            return f"{header}\nSections:\n{listing}\n\n{sections.get('overview', '')}"
        name = _section_name(section)
        if name is None or name not in sections:
            raise Refusal(f"no guide section {section!r}; sections: {', '.join(BY_NAME)}")
        return f"{header}\n\n## {BY_NAME[name].title}\n\n{sections[name]}"

    return await run_tool(ctx, repo, messages.ACTIVITY_READING_CODE, body)


async def list_dir(ctx: RunContext[ChatDeps], path: str = ".", repo: str | None = None) -> str:
    """List a directory of the repository at the last synced commit: entries with sizes."""
    return await _sandbox(ctx, repo, "list_dir", path=path)


async def read_file(
    ctx: RunContext[ChatDeps],
    path: str,
    start: int = 1,
    end: int | None = None,
    repo: str | None = None,
) -> str:
    """Read lines start..end (1-based, inclusive, at most 800) of a file of the repository at
    the last synced commit."""
    return await _sandbox(ctx, repo, "read_file", path=path, start=start, end=end)


async def search_code(
    ctx: RunContext[ChatDeps], pattern: str, path_glob: str | None = None, repo: str | None = None
) -> str:
    """Search the repository at the last synced commit with a ripgrep regular expression,
    optionally within a glob such as 'python/**/*.py'."""
    return await _sandbox(ctx, repo, "search_code", pattern=pattern, path_glob=path_glob)


async def find_symbol(ctx: RunContext[ChatDeps], name: str, repo: str | None = None) -> str:
    """Find where a class, function, struct or type with exactly this name is defined, at the
    last synced commit."""
    return await _sandbox(ctx, repo, "find_symbol", name=name)


async def _sandbox(ctx: RunContext[ChatDeps], repo: str | None, op: str, **args: object) -> str:
    async def body(target: RepoScope) -> str:
        deps = ctx.deps
        live = target.live_snapshot or {}
        name = live.get("name")
        exists = bool(name) and await asyncio.to_thread(
            (deps.runtime.workspaces_dir / str(name)).is_dir
        )
        if not exists:
            raise Refusal(
                f"no code snapshot of {target.full_name} yet; use github_file for current files"
            )
        output = await deps.sandbox.call(op, str(name), **args)
        return (
            f"(code of {target.full_name} at {short(live.get('sha'))}, the HEAD synced "
            f"{when(target.head_observed_at, deps.timezone, deps.now())})\n{output}"
        )

    return await run_tool(ctx, repo, messages.ACTIVITY_READING_CODE, body)


def _section_name(value: str) -> str | None:
    value = value.strip().lower()
    if value in BY_NAME:
        return value
    if match := re.match(r"^(\d{1,2})\b", value):
        number = int(match.group(1))
        return SECTIONS[number - 1].name if 1 <= number <= len(SECTIONS) else None
    for section in SECTIONS:
        title = section.title.split(". ", 1)[1].lower()
        if value in (title, section.title.lower()) or value.replace(" ", "_") == section.name:
            return section.name
    return None
