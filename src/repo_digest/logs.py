"""Structured logging shared by the API, the worker and migrations.

Everything (our loggers, uvicorn, SQLAlchemy, Alembic) goes through the stdlib
root logger and is rendered by structlog, as one JSON object per line by
default. Values under credential-like keys are masked before rendering.
"""

import logging
import re
import sys
from datetime import date

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from repo_digest.config import LogFormat, LogLevel

REDACTED = "***"
# Credential-like keys (github_token, glm_api_key, Authorization), but not counters
# such as input_tokens.
_SENSITIVE_KEY = re.compile(
    r"(^|[-_])(token|secret|password|passwd|api[-_]?key|authorization|cookies?|credentials?)"
    r"($|[-_])",
    re.IGNORECASE,
)


def redact_secrets(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """Mask values whose key looks like a credential, so they never reach a log sink."""
    for key in event_dict:
        if key != "event" and _SENSITIVE_KEY.search(key):
            event_dict[key] = REDACTED
    return event_dict


def _json_default(value: object) -> str:
    """Render dates as ISO 8601 instead of structlog's default ``repr()``."""
    if isinstance(value, date):
        return value.isoformat()
    return repr(value)


def configure_logging(level: LogLevel = "INFO", fmt: LogFormat = "json") -> None:
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact_secrets,
    ]
    renderer: Processor
    if fmt == "json":
        shared.append(structlog.processors.dict_tracebacks)
        renderer = structlog.processors.JSONRenderer(default=_json_default)
    else:
        renderer = structlog.dev.ConsoleRenderer()

    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Let uvicorn loggers propagate to the root handler instead of their own.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).propagate = True
    # HTTP clients log request URLs at INFO; Telegram URLs contain the bot token.
    for name in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
