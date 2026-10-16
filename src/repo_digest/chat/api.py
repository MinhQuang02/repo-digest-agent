"""Client of the internal HTTP API for management commands (plan D8).

Subscription writes from Telegram go through the same endpoints as ``curl``, so
every existing check (repository, cron, chat confirmation, states) applies with no
duplicated logic, and the chat service's database role stays read-only on the core
tables. The chat service authorizes first (the group's own subscriptions, admins
for writes); the API itself stays unauthenticated by design.
"""

from typing import Any

import httpx


class ApiUnavailableError(RuntimeError):
    """The API did not answer."""


class ManagementApi:
    def __init__(self, base_url: str, *, http: httpx.AsyncClient | None = None) -> None:
        self._base = base_url.rstrip("/")
        # Creating a subscription checks GitHub and posts to Telegram synchronously.
        self._http = http or httpx.AsyncClient(timeout=60.0)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        """The status code and the JSON body (``{"detail": …}`` for errors)."""
        try:
            response = await self._http.request(method, f"{self._base}{path}", json=body)
        except httpx.HTTPError as exc:
            raise ApiUnavailableError(f"API unreachable ({type(exc).__name__})") from None
        if response.status_code == 204 or not response.content:
            return response.status_code, None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, {"detail": response.text[:300]}
