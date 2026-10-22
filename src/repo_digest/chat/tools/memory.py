"""The group's stored conversation, searchable also after compaction (architecture §13.3)."""

from pydantic_ai import RunContext
from sqlalchemy import select

from repo_digest.chat import messages
from repo_digest.chat.deps import ChatDeps
from repo_digest.chat.tools.common import clip, local_stamp, run_group_tool
from repo_digest.storage.models import ChatMessage


async def search_chat_history(ctx: RunContext[ChatDeps], query: str, limit: int = 10) -> str:
    """Search this group's earlier questions and your answers (newest first) for a word or
    phrase, for example to find what was concluded about a topic before."""

    async def body() -> str:
        deps = ctx.deps
        pattern = (
            "%"
            + query.strip()[:100].replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
            + "%"
        )
        async with deps.db() as session:
            rows = list(
                await session.scalars(
                    select(ChatMessage)
                    .where(
                        ChatMessage.chat_id == deps.scope.chat_id,
                        ChatMessage.text.ilike(pattern, escape="\\"),
                    )
                    .order_by(ChatMessage.id.desc())
                    .limit(max(1, min(limit, 20)))
                )
            )
        if not rows:
            return f"Nothing in this group's history matches {query!r}."
        lines = [f"Messages of this group matching {query!r} (newest first):"]
        for row in rows:
            who = "you (the bot)" if row.role == "assistant" else row.sender_name or "?"
            lines.append(
                f"- [{local_stamp(row.created_at, deps.timezone)}] {who}: {clip(row.text, 600)}"
            )
        return "\n".join(lines)

    return await run_group_tool(ctx, messages.ACTIVITY_MEMORY, body)
