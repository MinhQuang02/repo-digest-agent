"""Database access of the chat service under row-level security (ADR 0016).

The chat service's role sees only the rows of the chat named by the
transaction-local setting ``repo_digest.chat_id``. Code sets it from the Telegram
update, never from text a member or the model wrote; ``scoped`` is the only way
the chat service opens a transaction on chat data.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

Sessions = async_sessionmaker[AsyncSession]


@asynccontextmanager
async def scoped(sessions: Sessions, chat_id: int) -> AsyncIterator[AsyncSession]:
    """A transaction that sees and writes only ``chat_id``'s rows."""
    async with sessions() as session, session.begin():
        await session.execute(
            text("SELECT set_config('repo_digest.chat_id', :chat, true)"), {"chat": str(chat_id)}
        )
        yield session


@asynccontextmanager
async def unscoped(sessions: Sessions) -> AsyncIterator[AsyncSession]:
    """A transaction for what belongs to no chat: the update offset, the narrow
    ``chat_*`` functions (crash recovery, retention, supergroup migration)."""
    async with sessions() as session, session.begin():
        yield session
