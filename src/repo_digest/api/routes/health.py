from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from repo_digest import __version__

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str


@router.get("/healthz", summary="Liveness")
async def healthz() -> HealthResponse:
    """Liveness probe: the process is up and serving requests."""
    return HealthResponse(status="ok", version=__version__)
