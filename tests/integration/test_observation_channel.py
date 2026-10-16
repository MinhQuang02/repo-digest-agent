"""The user's observation channel is never a target of tests or local runs (plan §2.3).

The live system posts its digests to -5430344969 and answers questions there; nothing
run while developing may send anything to it.
"""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from repo_digest.config import Settings
from tests.integration.conftest import ADMIN_CHAT, CHAT_ROWS

OBSERVATION_CHAT = -5430344969
ROOT = Path(__file__).parents[2]


def test_no_test_targets_the_observation_channel() -> None:
    assert ADMIN_CHAT != OBSERVATION_CHAT
    assert str(OBSERVATION_CHAT) not in CHAT_ROWS.values()
    for path in (ROOT / "tests").rglob("*.py"):
        if path.name != Path(__file__).name:
            assert str(OBSERVATION_CHAT) not in path.read_text(), path


def test_local_chat_runs_are_limited_to_other_chats() -> None:
    env = ROOT / ".env"
    if not env.is_file():
        pytest.skip("no local .env")
    settings = Settings(_env_file=env)
    if settings.only_chats:
        assert OBSERVATION_CHAT not in settings.only_chats


async def test_the_local_database_does_not_target_the_observation_channel() -> None:
    env = ROOT / ".env"
    if not env.is_file():
        pytest.skip("no local .env")
    url = next(
        (line.split("=", 1)[1].strip() for line in env.read_text().splitlines()
         if line.startswith("DATABASE_URL=")),
        None,
    )  # fmt: skip
    if not url:
        pytest.skip("no local DATABASE_URL")
    engine = create_async_engine(url, hide_parameters=True)
    try:
        async with asyncio.timeout(5), engine.connect() as conn:
            admin = await conn.scalar(
                text("SELECT value FROM configuration WHERE key = 'TELEGRAM_ADMIN_CHAT_ID'")
            )
            targeted = await conn.scalar(
                text("SELECT count(*) FROM subscriptions WHERE chat_id = :chat"),
                {"chat": OBSERVATION_CHAT},
            )
    except (OSError, TimeoutError) as exc:
        pytest.skip(f"local database not reachable ({type(exc).__name__})")
    finally:
        await engine.dispose()
    assert admin is None or int(admin) != OBSERVATION_CHAT
    assert targeted == 0
