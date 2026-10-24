"""The admin group's own tools (ADR 0020): reports over every group, as its commands give.

They exist only in the admin group's agent; anywhere else ``deps.admin`` is None and
they refuse. They read through the same code as /groups, /subs, /sub, /digests, /jobs,
/chatstats, /health, /config and /memory, one group per transaction, and never see a
protected configuration value. The text is the commands' reply without its markup.
"""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, cast

from pydantic_ai import RunContext

from repo_digest.chat import messages
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.render import to_plain
from repo_digest.chat.scope import OutOfScopeError
from repo_digest.chat.tools.common import Refusal, run_group_tool

if TYPE_CHECKING:  # chat.admin imports the agent, which imports these tools
    from repo_digest.chat.admin import AdminCommands, AdminScope

    Report = Callable[[AdminCommands, AdminScope], Awaitable[str]]


async def admin_groups(ctx: RunContext[ChatDeps]) -> str:
    """Every Telegram group the bot serves: title, chat id, number of subscriptions, the
    bot's membership, questions in the last 24 hours and the last one."""
    return await _report(ctx, lambda admin, every: admin.groups(every))


async def admin_subscriptions(ctx: RunContext[ChatDeps], chat_id: int | None = None) -> str:
    """Every subscription by group (or of one group, ``chat_id``): id, repository, status,
    schedule, next and last run."""
    return await _report(ctx, lambda admin, every: admin.subs(every, chat_id))


async def admin_subscription(ctx: RunContext[ChatDeps], subscription: str) -> str:
    """One subscription by id (or owner/name when only one group follows it): its group,
    status, schedule, last sync and HEAD, commits waiting for the next digest, guide and
    snapshot commits, its last digests and jobs with their errors."""
    return await _report(ctx, lambda admin, every: admin.sub(every, subscription))


async def admin_digests_today(ctx: RunContext[ChatDeps]) -> str:
    """Today's digest of every subscription, in its own time zone: sent (when), running,
    waiting for a retry and why, failed, not due yet."""
    return await _report(ctx, lambda admin, every: admin.digests(every))


async def admin_jobs(ctx: RunContext[ChatDeps]) -> str:
    """Running and queued jobs of every group, and the jobs that failed in the last 24
    hours with their errors."""
    return await _report(ctx, lambda admin, every: admin.jobs(every))


async def admin_chat_stats(ctx: RunContext[ChatDeps], hours: int = 24) -> str:
    """Questions to the bot per group over the last ``hours`` (at most 720): answered,
    timed out, failed; median and 90th percentile seconds; cache hits; output tokens."""
    return await _report(ctx, lambda admin, every: admin.chatstats(every, hours))


async def admin_health(ctx: RunContext[ChatDeps]) -> str:
    """The system now: GLM answering, GitHub quota, free disk space, the worker's last job,
    the chat service, the last configuration change."""
    return await _report(ctx, lambda admin, every: admin.health(every))


async def admin_config(ctx: RunContext[ChatDeps], contains: str = "") -> str:
    """The configuration: without ``contains`` the keys set in the table, otherwise every
    known key containing it (CHAT_, DIGEST_, GLM_, …) with its value or default and the
    services that read it. Credentials, endpoints and the admin chat id show only
    whether they are set."""
    return await _report(ctx, lambda admin, every: admin.config(contains))


async def admin_group_memory(ctx: RunContext[ChatDeps], chat_id: int) -> str:
    """What the bot remembers about one group: its rolling summary, how many messages it
    stores, how many member profiles."""
    return await _report(ctx, lambda admin, every: admin.group_memory(every, chat_id))


async def _report(ctx: RunContext[ChatDeps], report: "Report") -> str:
    deps = ctx.deps

    async def body() -> str:
        if deps.admin is None:  # set only with the admin group's scope
            raise Refusal("only the admin group has this tool")
        try:
            return to_plain(await report(deps.admin, cast("AdminScope", deps.scope)))
        except OutOfScopeError as exc:
            raise Refusal(str(exc)) from None

    return await run_group_tool(ctx, messages.ACTIVITY_DIGESTS, body)


ADMIN_TOOLS = (
    admin_groups, admin_subscriptions, admin_subscription, admin_digests_today, admin_jobs,
    admin_chat_stats, admin_health, admin_config, admin_group_memory,
)  # fmt: skip
