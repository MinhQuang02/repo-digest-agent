"""HTTP basic authentication of the api (ADR 0019).

Every endpoint but ``/healthz`` (the container's liveness probe) needs the
``API_USERNAME`` and ``API_PASSWORD`` of the configuration, the documentation pages
included. Both values are compared in constant time, and a failure never says which
one was wrong.
"""

import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from repo_digest.api.services import get_services

REALM = "repo-digest"
_basic = HTTPBasic(realm=REALM, auto_error=False, description="`API_USERNAME` / `API_PASSWORD`")


def _same(given: str, expected: str) -> bool:
    return secrets.compare_digest(given.encode(), expected.encode())


async def require_credentials(
    request: Request, credentials: Annotated[HTTPBasicCredentials | None, Depends(_basic)]
) -> None:
    config = get_services(request).config
    password = config.api_password.get_secret_value() if config.api_password else ""
    if credentials is not None and password:
        # Both comparisons run, so the time taken does not tell which one failed.
        user_ok = _same(credentials.username, config.api_username)
        password_ok = _same(credentials.password, password)
        if user_ok and password_ok:
            return
    raise HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "authentication required" if credentials is None else "wrong username or password",
        headers={"WWW-Authenticate": f'Basic realm="{REALM}"'},
    )
