"""Scripted models and an in-process sandbox for tests of agent runs."""

import asyncio
import json
import re
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.settings import ModelSettings

from repo_digest.sandbox.client import SandboxClient
from repo_digest.sandbox.server import serve

# Long enough (>= 120 tokens) and citing two paths of the test origin repository.
SECTION_TEXT = (
    "The project is a small demo application. Its entry point is `python/app.py`, which "
    "prints a value, and the documentation starts in `README.md`. "
    + "This sentence adds detail about how the pieces fit together and why. "
    * 8
)


class ScriptedGuideModel:
    """A streamed model that searches once, then writes every section it owns.

    ``fail`` names agents (``overview+architecture``) whose first request raises, to
    exercise retries and staging.
    """

    def __init__(self, fail: set[str] | None = None) -> None:
        self.fail = set(fail or ())
        self.requests: Counter[str] = Counter()
        self.gate: asyncio.Event | None = None  # when set, every request waits for it

    def factory(self) -> Callable[[str], tuple[Model, ModelSettings, str]]:
        return lambda kind: (FunctionModel(stream_function=self.stream), {}, f"scripted {kind}")

    async def stream(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        prompt = _prompt(messages)
        owned = re.findall(r"^- (\w+) \(", prompt, re.MULTILINE)
        agent = "+".join(owned)
        self.requests[agent] += 1
        if self.gate is not None:
            await self.gate.wait()
        if agent in self.fail:
            self.fail.discard(agent)
            raise RuntimeError(f"scripted failure of {agent}")
        saved = set()
        searched = False
        for message in messages:
            if isinstance(message, ModelRequest):
                for part in message.parts:
                    if isinstance(part, ToolReturnPart) and part.tool_name == "write_section":
                        saved.update(re.findall(r"Saved '(\w+)'", str(part.content)))
                    if isinstance(part, ToolReturnPart) and part.tool_name == "search_code":
                        searched = True
        done_before = re.search(r"Already saved by an earlier attempt[^\[]*\[([^\]]*)\]", prompt)
        if done_before:
            saved.update(re.findall(r"'(\w+)'", done_before.group(1)))
        todo = [name for name in owned if name not in saved]
        if not todo:
            yield f"Saved {agent}."
            return
        calls: DeltaToolCalls = {}
        if not searched:
            calls[0] = DeltaToolCall(
                "search_code", json.dumps({"pattern": "print"}), tool_call_id="s"
            )
        for index, name in enumerate(todo, start=1):
            calls[index] = DeltaToolCall(
                "write_section",
                json.dumps({"section": name, "markdown": SECTION_TEXT}),
                tool_call_id=f"w-{name}-{len(messages)}",
            )
        yield calls


def _prompt(messages: list[ModelMessage]) -> str:
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    return part.content
    return ""


@asynccontextmanager
async def sandbox_service(workspaces: Path) -> AsyncIterator[SandboxClient]:
    """The sandbox server on a short socket path (Unix sockets allow ~108 bytes)."""
    socket = Path(tempfile.mkdtemp(prefix="sb")) / "s.sock"
    await asyncio.to_thread(workspaces.mkdir, parents=True, exist_ok=True)
    task = asyncio.create_task(serve(socket, workspaces))
    for _ in range(200):
        if socket.exists():
            break
        await asyncio.sleep(0.01)
    try:
        yield SandboxClient(socket, timeout=10)
    finally:
        task.cancel()
