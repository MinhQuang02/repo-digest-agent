"""Run the sandbox service: ``python -m repo_digest.sandbox [--socket P] [--workspaces D]``.

It reads no configuration from Postgres and holds no credentials: only the socket
path and the workspaces directory (environment ``SANDBOX_SOCKET`` and
``SANDBOX_WORKSPACES`` by default).
"""

import argparse
import asyncio
import os
from pathlib import Path

from repo_digest.logs import configure_logging
from repo_digest.sandbox.server import serve


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="repo_digest.sandbox", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "--socket", type=Path, default=Path(os.environ.get("SANDBOX_SOCKET", "data/sandbox.sock"))
    )
    parser.add_argument(
        "--workspaces",
        type=Path,
        default=Path(os.environ.get("SANDBOX_WORKSPACES", "data/workspaces")),
    )
    args = parser.parse_args()
    configure_logging(
        "INFO", "json" if os.environ.get("LOG_FORMAT", "json") == "json" else "console"
    )
    args.workspaces.mkdir(parents=True, exist_ok=True)
    asyncio.run(serve(args.socket, args.workspaces))


if __name__ == "__main__":
    main()
