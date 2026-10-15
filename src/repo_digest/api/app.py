from fastapi import FastAPI

from repo_digest import __version__
from repo_digest.api.routes import health


def create_app() -> FastAPI:
    app = FastAPI(title="Repo Digest Agent", version=__version__)
    app.include_router(health.router)
    return app
