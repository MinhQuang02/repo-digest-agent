"""Run the chat service: ``python -m repo_digest.chat`` (ADR 0014).

Its database role sees only the ``chat_configuration`` view and, under row-level
security, the rows of the chat it is working for (ADR 0016). Only one process may
poll a bot token: stop the VM's ``chat`` service before running one locally.
"""

import asyncio
import signal

import structlog

from repo_digest import __version__
from repo_digest.chat.api import ManagementApi
from repo_digest.chat.runtime import AdminNotes, ChatRuntime, ConfigHolder
from repo_digest.chat.service import ChatService
from repo_digest.config import ChatConfig, ConfigError, get_settings, load_chat_config
from repo_digest.github.client import GitHubClient
from repo_digest.logs import configure_logging
from repo_digest.sandbox.client import SandboxClient
from repo_digest.startup import wait_for_config
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.telegram import messages as telegram_messages
from repo_digest.telegram.admin import AdminNotifier
from repo_digest.telegram.client import TelegramClient, TelegramError

log = structlog.get_logger("repo_digest.chat")

# A question must not hang on GitHub's rate limits; the sync's client may wait an hour.
GITHUB_MAX_WAIT = 20.0
TELEGRAM_MAX_WAIT = 30.0


async def check_bot(config: ChatConfig) -> None:
    """Raise ``ConfigError`` unless Telegram accepts the bot token: polling with a rejected
    token would fail at every request."""
    telegram = TelegramClient(
        config.telegram_bot_token.get_secret_value(),
        api_url=config.telegram_api_url,
        max_attempts=1,
    )
    try:
        await telegram.get_me()
    except TelegramError as exc:
        if exc.error_code in (401, 404):
            raise ConfigError("TELEGRAM_BOT_TOKEN is rejected by Telegram") from None
        raise ConfigError(f"Telegram cannot be reached: {exc.description}") from None
    finally:
        await telegram.aclose()


async def _serve() -> None:
    settings = get_settings()
    engine = create_engine(settings)
    sessions = session_factory(engine)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def load() -> ChatConfig:
        async with sessions() as session:
            config = await load_chat_config(session)
        await check_bot(config)
        return config

    config = await wait_for_config(load, "chat", stop=stop)
    if config is None:
        await engine.dispose()
        return
    token = config.question_github_token
    github = GitHubClient(
        token.get_secret_value() if token else None, max_wait=GITHUB_MAX_WAIT, concurrency=4
    )
    telegram = TelegramClient(
        config.telegram_bot_token.get_secret_value(),
        api_url=config.telegram_api_url,
        max_wait=TELEGRAM_MAX_WAIT,
    )
    holder = ConfigHolder(config)
    api = ManagementApi(settings.chat_api_url, credentials=holder.api_credentials)
    admin = AdminNotifier(telegram, config.telegram_admin_chat_id)
    runtime = ChatRuntime(
        sessions=sessions,
        telegram=telegram,
        github=github,
        sandbox=SandboxClient(settings.sandbox_socket),
        api=api,
        config=holder,
        notes=AdminNotes(admin),
        data_dir=settings.data_dir,
        workspaces_dir=settings.data_dir / "workspaces",
    )
    await admin.notify(telegram_messages.admin_note(f"chat {__version__} started"))
    try:
        if settings.only_chats:
            log.warning("chat.only_chats", chats=sorted(settings.only_chats))
        await ChatService(runtime, only_chats=settings.only_chats).run(stop)
    finally:
        await github.aclose()
        await telegram.aclose()
        await api.aclose()
        await engine.dispose()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
