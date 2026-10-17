from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from repo_digest.api.app import create_app
from repo_digest.api.services import ApiServices
from repo_digest.config import ApiConfig, ConfigError

LOGIN = ("operator", "s3cret-pass")
PROTECTED = ["/docs", "/redoc", "/openapi.json", "/subscriptions"]


def app_with_login(**config: Any) -> FastAPI:
    """The app with a configuration, no database: only routes that fail before it."""
    values = {"github_token": "gh", "telegram_bot_token": "tg"}
    values |= {"api_username": LOGIN[0], "api_password": LOGIN[1]} | config
    services = ApiServices(
        sessions=None,  # type: ignore[arg-type]
        github=None,  # type: ignore[arg-type]
        telegram=None,  # type: ignore[arg-type]
        config=ApiConfig.model_validate(values),
    )
    app = create_app(services)
    app.state.services = services  # ASGITransport does not run the lifespan
    return app


async def get(app: FastAPI, path: str, auth: tuple[str, str] | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path, auth=auth)


@pytest.mark.parametrize("path", PROTECTED)
async def test_every_endpoint_but_healthz_needs_credentials(path: str) -> None:
    app = app_with_login()

    missing = await get(app, path)
    wrong_password = await get(app, path, (LOGIN[0], "nope"))
    wrong_user = await get(app, path, ("admin", LOGIN[1]))

    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == 'Basic realm="repo-digest"'
    assert missing.json() == {"detail": "authentication required"}
    for response in (wrong_password, wrong_user):
        assert response.status_code == 401
        assert response.json() == {"detail": "wrong username or password"}
        assert LOGIN[1] not in response.text


async def test_the_documentation_opens_with_the_right_credentials() -> None:
    app = app_with_login()

    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await get(app, path, LOGIN)).status_code == 200, path


async def test_healthz_stays_open_for_the_liveness_probe() -> None:
    assert (await get(app_with_login(), "/healthz")).status_code == 200


async def test_without_a_configured_password_nothing_gets_in() -> None:
    app = app_with_login(api_password=None)

    assert (await get(app, "/docs", LOGIN)).status_code == 401
    assert (await get(app, "/docs", (LOGIN[0], ""))).status_code == 401


def test_the_api_refuses_to_start_without_a_password() -> None:
    config = ApiConfig.model_validate({"github_token": "gh", "telegram_bot_token": "tg"})

    with pytest.raises(ConfigError, match="API_PASSWORD is not set"):
        config.required_password()
    assert config.api_username == "admin"
