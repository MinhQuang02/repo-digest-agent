"""Sandbox service: read-only code tools over a Unix socket (ADR 0004).

The service runs without network, credentials or write access, next to the
worker. It serves a fixed set of operations on workspaces (repository snapshots)
under its root, one JSON request and one JSON response per line:

    {"op": "search_code", "workspace": "5-import-4cca7fcd", "args": {"pattern": "def main"}}
    {"ok": true, "output": "..."}   or   {"ok": false, "error": "..."}

Every path is resolved inside its workspace; every call has a timeout and an
output cap, and ripgrep runs under ``prlimit`` CPU and memory limits. Errors are
written for the model that called the tool (they become retry prompts).
"""

import asyncio
import json
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger(__name__)

MAX_OUTPUT = 40_000  # characters per tool result (P0 report §5)
MAX_READ_LINES = 800
MAX_LIST_ENTRIES = 500
MAX_SEARCH_LINES = 200
SEARCH_TIMEOUT = 30.0
STREAM_LIMIT = 2**20  # longest request or response line
_WORKSPACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,199}")
_DEFINITION = r"(class|def|struct|enum|fn|func|function|interface|type|union|trait|impl)"


class ToolError(Exception):
    """A tool call the model should correct (bad path, bad pattern, no such file)."""


class Sandbox:
    def __init__(self, root: Path, *, concurrency: int = 4) -> None:
        self.root = root.resolve()
        self.rg = shutil.which("rg") or "rg"
        self.prlimit = shutil.which("prlimit")
        self._slots = asyncio.Semaphore(concurrency)

    async def handle(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {"ok": False, "error": "malformed request"}
        op, args = request.get("op"), request.get("args") or {}
        handlers: dict[str, Callable[..., Awaitable[str]]] = {
            "list_dir": self.list_dir,
            "read_file": self.read_file,
            "search_code": self.search_code,
            "find_symbol": self.find_symbol,
        }
        handler = handlers.get(str(op))
        if handler is None or not isinstance(args, dict):
            return {"ok": False, "error": f"unknown operation {op!r}"}
        try:
            workspace = self._workspace(request.get("workspace"))
            async with self._slots:
                output = await handler(workspace, **args)
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}
        except TypeError:
            return {"ok": False, "error": f"invalid arguments for {op}"}
        return {"ok": True, "output": _cap(output)}

    # Operations

    async def list_dir(self, workspace: Path, path: str = ".") -> str:
        target = self._resolve(workspace, path)
        if not target.is_dir():
            raise ToolError(f"{path!r} is not a directory")
        rows = []
        entries = sorted(target.iterdir(), key=lambda p: p.name)
        for entry in entries[:MAX_LIST_ENTRIES]:
            rel = entry.relative_to(workspace)
            rows.append(f"{rel}/\tdir" if entry.is_dir() else f"{rel}\t{entry.stat().st_size}")
        if len(entries) > MAX_LIST_ENTRIES:
            rows.append(f"[{len(entries) - MAX_LIST_ENTRIES} more entries]")
        return "\n".join(rows) or "(empty directory)"

    async def read_file(
        self, workspace: Path, path: str, start: int = 1, end: int | None = None
    ) -> str:
        target = self._resolve(workspace, path)
        if not target.is_file():
            raise ToolError(f"{path!r} is not a file")
        if not isinstance(start, int) or (end is not None and not isinstance(end, int)):
            raise ToolError("start and end must be line numbers")
        data = await asyncio.to_thread(target.read_bytes)
        if b"\0" in data[:8192]:
            return f"{path} is a binary file ({len(data)} bytes)"
        lines = data.decode(errors="replace").splitlines()
        first = max(start, 1)
        last = min(end or len(lines), len(lines), first + MAX_READ_LINES - 1)
        body = "\n".join(f"{n}\t{lines[n - 1]}" for n in range(first, last + 1))
        return f"{path} lines {first}-{last} of {len(lines)}\n{body}"

    async def search_code(self, workspace: Path, pattern: str, path_glob: str | None = None) -> str:
        if not isinstance(pattern, str) or not pattern or len(pattern) > 500:
            raise ToolError("pattern must be a non-empty regular expression")
        if path_glob is not None and (not isinstance(path_glob, str) or len(path_glob) > 200):
            raise ToolError("path_glob must be a glob such as 'python/**/*.py'")
        command = [
            self.rg, "--line-number", "--no-heading", "--color=never", "--max-columns=300",
            "--max-columns-preview", "--max-count=20", "--max-filesize=2M", "--threads=2",
            "-e", pattern,
        ]  # fmt: skip
        if path_glob:
            command += ["--glob", path_glob]
        if self.prlimit:
            # No --nproc: RLIMIT_NPROC counts every process of the uid, worker included.
            command = [self.prlimit, "--as=2147483648", "--cpu=30", "--", *command]
        lines, error = await _run_search(command, workspace)
        if error:
            raise ToolError(f"search failed: {error}")
        if not lines:
            return "no matches"
        shown = "\n".join(lines[:MAX_SEARCH_LINES])
        more = len(lines) - MAX_SEARCH_LINES
        return shown + (f"\n[{more} more matching lines; narrow the search]" if more > 0 else "")

    async def find_symbol(self, workspace: Path, name: str) -> str:
        if not isinstance(name, str) or not _SYMBOL.fullmatch(name):
            raise ToolError("name must be an identifier such as 'Scheduler'")
        return await self.search_code(workspace, rf"\b{_DEFINITION}\s+{name}\b")

    # Confinement

    def _workspace(self, name: Any) -> Path:
        if not isinstance(name, str) or not _WORKSPACE.fullmatch(name):
            raise ToolError("invalid workspace")
        workspace = (self.root / name).resolve()
        if workspace.parent != self.root or not workspace.is_dir():
            raise ToolError("unknown workspace")
        return workspace

    @staticmethod
    def _resolve(workspace: Path, path: Any) -> Path:
        if not isinstance(path, str):
            raise ToolError("path must be a string")
        candidate = (workspace / path.strip().lstrip("/")).resolve()
        if candidate != workspace and workspace not in candidate.parents:
            raise ToolError(f"{path!r} is outside the repository")
        return candidate


async def _run_search(command: list[str], cwd: Path) -> tuple[list[str], str | None]:
    """Run ripgrep, keeping at most MAX_OUTPUT characters of its output."""
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"},
    )
    stdout, stderr = process.stdout, process.stderr
    assert stdout is not None  # noqa: S101
    assert stderr is not None  # noqa: S101
    chunks: list[bytes] = []
    size = 0
    truncated = False

    async def read() -> None:
        nonlocal size, truncated
        while chunk := await stdout.read(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_OUTPUT * 2:
                truncated = True
                process.kill()
                return

    try:
        await asyncio.wait_for(read(), SEARCH_TIMEOUT)
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise ToolError("search timed out; narrow the pattern or the path_glob") from None
    message = (await stderr.read()).decode(errors="replace").strip()
    lines = b"".join(chunks).decode(errors="replace").splitlines()
    if not truncated and process.returncode not in (0, 1):
        return [], message.splitlines()[-1] if message else "search error"
    return lines, None


def _cap(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return text[:MAX_OUTPUT] + f"\n[truncated: {len(text) - MAX_OUTPUT} more characters]"


async def serve(socket_path: Path, root: Path) -> None:
    sandbox = Sandbox(root)

    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                try:
                    request = json.loads(line)
                except ValueError:
                    response: dict[str, Any] = {"ok": False, "error": "malformed request"}
                else:
                    response = await sandbox.handle(request)
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            writer.close()

    await asyncio.to_thread(socket_path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(socket_path.unlink, missing_ok=True)
    server = await asyncio.start_unix_server(client, path=str(socket_path), limit=STREAM_LIMIT)
    await asyncio.to_thread(socket_path.chmod, 0o660)
    log.info("sandbox.listening", socket=str(socket_path), workspaces=str(root))
    async with server:
        await server.serve_forever()
