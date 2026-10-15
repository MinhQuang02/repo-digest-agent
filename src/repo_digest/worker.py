"""Worker process entry point.

The worker owns the scheduler, every job (import, sync, digest, rebaseline) and
every outbound integration with LLMs and the sandbox. The scheduler loop lands
in phase P1; for now the process starts, logs and stops cleanly on SIGINT or
SIGTERM.
"""

import asyncio
import signal

import structlog

from repo_digest.config import get_settings
from repo_digest.logs import configure_logging

log = structlog.get_logger(__name__)


async def run(stop: asyncio.Event) -> None:
    log.info("worker.started")
    await stop.wait()
    log.info("worker.stopped")


async def _serve() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await run(stop)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
