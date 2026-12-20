from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse

from repo_digest import __version__
from repo_digest.api.auth import require_credentials
from repo_digest.api.routes import health, subscriptions
from repo_digest.api.services import ApiServices
from repo_digest.config import ApiConfig, get_settings, load_api_config
from repo_digest.github.client import GitHubClient
from repo_digest.startup import wait_for_config
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.telegram.client import TelegramClient

# Synchronous checks run inside an HTTP request: never wait long on rate limits.
CHECK_MAX_WAIT_SECONDS = 10.0

DESCRIPTION = """\
Watches GitHub repositories (public, or private ones the server's token can read) and
posts a Vietnamese digest of the technical changes on each one's default branch to a
Telegram group, on a cron schedule; between digests it sends the instant alerts each
subscription turned on (`alerts`, `watch`).
One **subscription** is one (repository, group) pair with its own schedule.

### Trying it out

1. Add the bot to a Telegram group and get the group's chat id (a negative number).
2. `POST /subscriptions` with the repository, schedule and chat id. The bot posts a
   confirmation to the group and the import starts (`status: importing`, 10 to 30 minutes
   for a large repository).
3. `GET /subscriptions/{id}` until `status` is `active`; `next_run_at` is the first
   digest.
4. `POST /subscriptions/{id}/run` to get a digest now rather than at the cron time,
   then `GET /subscriptions/{id}` to follow it (`last_run`, `last_checkpoint`).

Click an endpoint, then **Try it out**: the request bodies have ready-made examples.

### Good to know

- Every endpoint except `/healthz` needs **HTTP basic authentication** (the
  `API_USERNAME` and `API_PASSWORD` of the configuration): your browser asks for them
  when it opens this page, and **Authorize** sets them for the requests. Basic auth
  sends the password in clear text: use HTTPS or an SSH tunnel on untrusted networks.
- Creating, moving and running **post real messages** to Telegram; `run` and
  `rebaseline` call the LLM.
- Times are UTC (ISO 8601). Errors are `{"detail": "…"}` saying what was wrong.
"""

TAGS = [
    {"name": "subscriptions", "description": "Create, inspect, change and delete subscriptions."},
    {"name": "actions", "description": "Jobs on demand: a digest now, a new guide, a retry."},
    {"name": "health", "description": "Liveness."},
]

SWAGGER_UI = {
    "tryItOutEnabled": True,  # request forms open, ready to send
    "displayRequestDuration": True,
    "defaultModelsExpandDepth": 0,  # schemas are shown with each endpoint
    "docExpansion": "list",
    "persistAuthorization": True,
}
PROTECTED = [Depends(require_credentials)]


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

        async def load() -> ApiConfig:
            async with sessions() as session:
                config = await load_api_config(session)
            config.required_password()  # no credentials, no api (ADR 0019)
            return config

        config = await wait_for_config(load, "api")
        built = ApiServices(
            sessions=sessions,
            github=GitHubClient(
                config.github_token.get_secret_value(), max_wait=CHECK_MAX_WAIT_SECONDS
            ),
            telegram=TelegramClient(
                config.telegram_bot_token.get_secret_value(),
                api_url=config.telegram_api_url,
                max_wait=CHECK_MAX_WAIT_SECONDS,
            ),
            config=config,
        )
        app.state.services = built
        try:
            yield
        finally:
            await built.aclose()
            await engine.dispose()

    app = FastAPI(
        title="Repo Digest Agent",
        version=__version__,
        description=DESCRIPTION,
        openapi_tags=TAGS,
        lifespan=lifespan,
        # The documentation is served below, behind the same authentication.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(health.router)
    app.include_router(subscriptions.router, dependencies=PROTECTED)

    @app.get("/openapi.json", include_in_schema=False, dependencies=PROTECTED)
    async def openapi() -> JSONResponse:
        return JSONResponse(app.openapi())

    @app.get("/docs", include_in_schema=False, dependencies=PROTECTED)
    async def swagger_ui() -> HTMLResponse:
        return get_swagger_ui_html(
            openapi_url="/openapi.json",
            title=f"{app.title} - Swagger UI",
            swagger_ui_parameters=SWAGGER_UI,
        )

    @app.get("/redoc", include_in_schema=False, dependencies=PROTECTED)
    async def redoc() -> HTMLResponse:
        return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")

    return app
