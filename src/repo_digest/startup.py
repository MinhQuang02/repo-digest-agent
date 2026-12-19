"""Waiting for a usable configuration at startup (ADR 0023).

A service started before its keys are set (a fresh install, a missing key, a token the
service rejects) waits and tries again instead of exiting: a restart loop would bury the
reason under tracebacks. The first problem and every different one are logged, by key
name only; the service starts within ``RETRY_SECONDS`` of the configuration being fixed.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import overload

import structlog

from repo_digest.config import ConfigError

log = structlog.get_logger(__name__)

RETRY_SECONDS = 30.0


@overload
async def wait_for_config[T](
    load: Callable[[], Awaitable[T]],
    service: str,
    *,
    stop: None = None,
    retry_seconds: float = RETRY_SECONDS,
) -> T: ...


@overload
async def wait_for_config[T](
    load: Callable[[], Awaitable[T]],
    service: str,
    *,
    stop: asyncio.Event,
    retry_seconds: float = RETRY_SECONDS,
) -> T | None: ...


async def wait_for_config[T](
    load: Callable[[], Awaitable[T]],
    service: str,
    *,
    stop: asyncio.Event | None = None,
    retry_seconds: float = RETRY_SECONDS,
) -> T | None:
    """``load()`` once it stops raising ``ConfigError``; None if ``stop`` is set first."""
    last: str | None = None
    while True:
        try:
            value = await load()
        except ConfigError as exc:
            if str(exc) != last:
                last = str(exc)
                log.error(
                    "config.waiting", service=service, error=last, retry_seconds=retry_seconds
                )
        else:
            if last is not None:
                log.info("config.ready", service=service)
            return value
        if stop is None:
            await asyncio.sleep(retry_seconds)
            continue
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), retry_seconds)
        if stop.is_set():
            return None
