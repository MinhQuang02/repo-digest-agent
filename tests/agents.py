"""Scripted models and an in-process sandbox for tests of agent runs."""

import asyncio
import json
import re
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    RetryPromptPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.settings import ModelSettings

from repo_digest.agent.models import PROBE_PROMPT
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
        self.update_delay = 0.0  # seconds each guide-update request takes
        self.failing_groups: set[str] = set()  # group keys whose analysis always fails
        self.compose_failures = 0  # composition requests that fail before one succeeds
        self.update_failures = 0  # guide-update requests that fail before one succeeds
        self.update_text = SECTION_TEXT  # what a guide update writes in every section it replaces
        self.down = False  # every request fails, as with an unreachable endpoint
        self.hang = False  # every request waits forever, as with a silent endpoint
        self.before_analysis: Callable[[], object] | None = None  # runs on analysis requests

    def factory(self) -> Callable[[str], tuple[Model, ModelSettings, str]]:
        return lambda kind: (FunctionModel(stream_function=self.stream), {}, f"scripted {kind}")

    async def stream(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        prompt = _prompt(messages)
        if self.before_analysis and info.output_tools and "<change_group>" in prompt:
            self.before_analysis()
        if self.hang:
            await asyncio.sleep(3600)
        if self.down:
            self.requests["refused"] += 1
            raise ConnectionError("model unreachable")
        if prompt == PROBE_PROMPT:
            self.requests["probe"] += 1
            yield "OK"
            return
        if info.output_tools and "<change_group>" in prompt:
            self.requests["analysis"] += 1
            if any(f"`{key}`" in prompt for key in self.failing_groups):
                raise RuntimeError("scripted analysis failure")
            files = re.findall(r"^- (\S+?)(?: \(from \S+\))? \[", prompt, re.MULTILINE)
            category = "tests" if all(".github/" in f or "test" in f for f in files) else "feature"
            yield _final(info, {
                "importance": "low" if category == "tests" else "high",
                "category": category,
                "breaking": False,
                "summary": "Thêm một tính năng mới cho ứng dụng demo.",
                "key_files": files[:1],
            })  # fmt: skip
            return
        if info.output_tools and "<current_guide>" in prompt:
            self.requests["guide-update"] += 1
            await asyncio.sleep(self.update_delay)
            if self.update_failures > 0:
                self.update_failures -= 1
                raise ConnectionError("peer closed connection")
            stale = re.findall(r"^- (\w+): ", prompt.partition("<stale_sections>")[2], re.MULTILINE)
            text = self.update_text
            yield _final(info, {"updates": [
                {"section": "recent_changes", "markdown": text, "reason": "new changes"},
                *({"section": name, "markdown": text, "reason": "paths moved"} for name in stale),
            ]})  # fmt: skip
            return
        if info.output_tools and "<analyses>" in prompt:
            self.requests["compose"] += 1
            if self.compose_failures > 0:
                self.compose_failures -= 1
                raise RuntimeError("scripted compose failure")
            rows = json.loads(prompt.split("<analyses>")[1].split("</analyses>")[0])
            notable = [r["key"] for r in rows if r["importance"] != "low"]
            yield _final(info, {
                "entries": [{"section": "feature", "groups": notable[:1],
                             "text": "Thêm tính năng mới cho ứng dụng demo"}] if notable else [],
                "rest": [r["key"] for r in rows if r["key"] not in notable[:1]],
                "rest_hint": "thay đổi nhỏ",
            })  # fmt: skip
            return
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


def _final(info: AgentInfo, args: dict[str, object]) -> DeltaToolCalls:
    """A call of the run's output tool (structured output)."""
    name = info.output_tools[0].name
    return {0: DeltaToolCall(name, json.dumps(args, ensure_ascii=False), tool_call_id="out")}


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


class ScriptedChatModel:
    """A streamed GLM stand-in for the chat agent.

    The first request of a question calls the tools in ``calls`` (all in one turn,
    like parallel tool calls), then the next request answers with the next text of
    ``answers`` (the last one repeats). Tool results are kept in ``results``. A
    compaction request gets ``summary`` and one profile per member it names.
    Knobs: ``hang`` (a silent endpoint), ``down`` (refused requests), ``fail_runs``
    (runs that fail before one succeeds), ``delay`` (seconds per request), ``explore``
    (call the tools again at every request while ``tool_choice`` allows it),
    ``stops_when_told`` (with ``explore``: answer once a tool result says to),
    ``compaction_gate`` (compaction requests wait for it). ``compaction_settings``
    records the model settings of compaction requests.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.answers: list[str] = ["Đây là câu trả lời ngắn."]
        self.summary = "The group asked about the sampler."
        self.profile = "Asks about the sampler; prefers Vietnamese."
        self.results: list[str] = []
        self.prompts: list[str] = []  # the last user prompt of each question run
        self.histories: list[list[ModelMessage]] = []
        self.requests: Counter[str] = Counter()
        self.hang = False
        self.down = False
        self.fail_runs = 0
        self.delay = 0.0
        self.gate: asyncio.Event | None = None
        self.explore = False
        self.stops_when_told = False
        self.tool_choices: list[object] = []  # tool_choice of each request after tool results
        self.compaction_gate: asyncio.Event | None = None
        self.compaction_settings: list[dict[str, object]] = []

    def factory(self) -> Callable[[str], tuple[Model, ModelSettings, str]]:
        return lambda kind: (FunctionModel(stream_function=self.stream), {}, f"scripted {kind}")

    async def stream(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        if self.hang:
            await asyncio.sleep(3600)
        if self.down:
            self.requests["refused"] += 1
            raise ConnectionError("model unreachable")
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.gate is not None:
            await self.gate.wait()
        last = _last_prompt(messages)
        if last == PROBE_PROMPT:
            self.requests["probe"] += 1
            yield "OK"
            return
        if "<transcript>" in last:
            self.requests["compaction"] += 1
            self.compaction_settings.append(dict(info.model_settings or {}))
            if self.compaction_gate is not None:
                await self.compaction_gate.wait()
            members = re.findall(r'"member_id": (\d+)', last)
            yield _final(info, {
                "summary": self.summary,
                "profiles": [{"user_id": int(m), "profile": self.profile}
                             for m in dict.fromkeys(members)],
            })  # fmt: skip
            return
        tail = messages[-1]
        returned = [
            p for p in getattr(tail, "parts", [])
            if isinstance(p, ToolReturnPart | RetryPromptPart)
        ]  # fmt: skip
        if not returned:
            self.requests["question"] += 1
            self.prompts.append(last)
            self.histories.append(list(messages[:-1]))
            if self.fail_runs > 0:
                self.fail_runs -= 1
                raise RuntimeError("scripted run failure")
            if self.calls:
                yield {
                    index: DeltaToolCall(name, json.dumps(args), tool_call_id=f"c{index}")
                    for index, (name, args) in enumerate(self.calls)
                }
                return
        else:
            self.results += [str(getattr(p, "content", p)) for p in returned]
            choice = (info.model_settings or {}).get("tool_choice")
            self.tool_choices.append(choice)
            told = any("write your answer now" in str(getattr(p, "content", "")) for p in returned)
            exploring = self.explore and not (self.stops_when_told and told)
            if exploring and self.calls and choice != "none":
                turn = len(self.tool_choices)
                yield {
                    index: DeltaToolCall(name, json.dumps(args), tool_call_id=f"e{turn}-{index}")
                    for index, (name, args) in enumerate(self.calls)
                }
                return
        self.requests["answer"] += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        yield answer


def _last_prompt(messages: list[ModelMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    return part.content
    return ""
