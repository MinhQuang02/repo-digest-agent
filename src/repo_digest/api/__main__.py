"""Run the API with uvicorn, using the project's structured logging."""

import uvicorn

from repo_digest.api.app import create_app
from repo_digest.config import get_settings
from repo_digest.logs import configure_logging


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    uvicorn.run(create_app(), host=settings.api_host, port=settings.api_port, log_config=None)


if __name__ == "__main__":
    main()
