from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from repo_digest import __version__
from repo_digest.api.routes import health, subscriptions
from repo_digest.api.services import ApiServices
from repo_digest.config import get_settings, load_api_config
from repo_digest.github.client import GitHubClient
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.telegram.client import TelegramClient

# Synchronous checks run inside an HTTP request: never wait long on rate limits.
CHECK_MAX_WAIT_SECONDS = 10.0


def create_app(services: ApiServices | None = None) -> FastAPI:
    """Build the app; tests pass prepared `services`, production builds them at startup."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if services is not None:
            app.state.services = services
            yield
            return
        engine = create_engine(get_settings())
        sessions = session_factory(engine)
        async with sessions() as session:
            config = await load_api_config(session)
        built = ApiServices(
            sessions=sessions,
            github=GitHubClient(
                config.github_token.get_secret_value(), max_wait=CHECK_MAX_WAIT_SECONDS
            ),
            telegram=TelegramClient(
                config.telegram_bot_token.get_secret_value(), max_wait=CHECK_MAX_WAIT_SECONDS
            ),
            config=config,
        )
        app.state.services = built
        try:
            yield
        finally:
            await built.aclose()
            await engine.dispose()

    app = FastAPI(title="Repo Digest Agent", version=__version__, lifespan=lifespan)
    app.include_router(health.router)
    app.include_router(subscriptions.router)
    return app
