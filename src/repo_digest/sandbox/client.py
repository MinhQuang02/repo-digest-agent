"""Worker side of the sandbox service (ADR 0004)."""

import asyncio
import json
from pathlib import Path
from typing import Any

from repo_digest.sandbox.server import STREAM_LIMIT, ToolError

__all__ = ["SandboxClient", "SandboxUnavailableError", "ToolError"]


class SandboxUnavailableError(Exception):
    """The sandbox service cannot be reached; the job fails and is retried."""


class SandboxClient:
    def __init__(self, socket_path: Path, *, timeout: float = 60.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout

    async def call(self, op: str, workspace: str, **args: Any) -> str:
        """Run one tool; raises ToolError with a message meant for the model."""
        request = json.dumps({"op": op, "workspace": workspace, "args": args}).encode() + b"\n"
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path), limit=STREAM_LIMIT),
                self.timeout,
            )
        except (OSError, TimeoutError) as exc:
            raise SandboxUnavailableError(f"sandbox unreachable ({type(exc).__name__})") from None
        try:
            writer.write(request)
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), self.timeout)
        except (OSError, TimeoutError, asyncio.LimitOverrunError, ValueError) as exc:
            raise SandboxUnavailableError(f"sandbox call failed ({type(exc).__name__})") from None
        finally:
            writer.close()
        if not line:
            raise SandboxUnavailableError("sandbox closed the connection")
        response = json.loads(line)
        if not response.get("ok"):
            raise ToolError(str(response.get("error", "tool failed")))
        return str(response["output"])
