from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import ModelRetry
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.usage import RequestUsage

from repo_digest.agent.harness import AgentStats, ResponseLogger
from repo_digest.config import WorkerConfig, config_from_rows
from repo_digest.gitmirror.mirror import GitLimits, Mirror
from repo_digest.guide import preprocess
from repo_digest.guide.builder import GuideBuildError, GuideRequest, build_guide
from repo_digest.guide.sections import AGENTS, SECTIONS, assemble, check_section, cited_paths
from repo_digest.guide.store import write_version
from tests.agents import SECTION_TEXT, ScriptedGuideModel, sandbox_service
from tests.gitrepo import Origin

CONFIG = config_from_rows(
    WorkerConfig,
    {"GITHUB_TOKEN": "x", "TELEGRAM_BOT_TOKEN": "0:x", "TELEGRAM_ADMIN_CHAT_ID": "1",
     "GUIDE_AGENT_ATTEMPTS": "1"},
)  # fmt: skip
NOW = datetime(2026, 10, 16, tzinfo=UTC)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "python" / "sglang" / "srt").mkdir(parents=True)
    (root / "python" / "sglang" / "srt" / "server.py").write_text("class Server:\n    pass\n")
    (root / "README.md").write_text("# Demo\n")
    (root / "docs").mkdir()
    return root


# Section checks


def test_cited_paths_ignore_routes_urls_flags_and_identifiers(workspace: Path) -> None:
    text = (
        "See `python/sglang/srt/server.py`, `python/sglang/srt/server.py:12`, `README.md`, "
        "`docs/`, `POST /generate`, `/v1/chat`, `https://x.org/a/b`, `--port`, "
        "`sglang.srt.server`, `torch>=2.4`, `Server.run()`, `python/**/*.py`, `Server`, "
        "`python/missing.py`, `python/{a,b}.py`, `./README.md`, `srt/`, `server.py`, "
        "`config.json`, `~/.cache/x`"
    )

    cited, missing, abbreviated = cited_paths(text, workspace)

    assert cited == {
        "python/sglang/srt/server.py", "README.md", "docs", "python/missing.py",
    }  # fmt: skip
    assert missing == {"python/missing.py"}
    assert abbreviated == {"python/{a,b}.py", "./README.md", "srt/", "server.py"}


def test_check_section_bounds(workspace: Path) -> None:
    good = SECTION_TEXT.replace("python/app.py", "python/sglang/srt/server.py")
    assert check_section(workspace, "overview", good)[0] == []

    problems, _ = check_section(workspace, "overview", "Too short, `README.md`.")
    assert any("too short" in p for p in problems)
    problems, _ = check_section(workspace, "overview", good * 10)
    assert any("too long" in p for p in problems)
    problems, _ = check_section(workspace, "overview", "## Title\n" + good)
    assert any("### or deeper" in p for p in problems)
    problems, _ = check_section(workspace, "overview", good.replace("README.md", "nope/x.py"))
    assert any("do not exist" in p and "nope/x.py" in p for p in problems)


def test_every_section_has_one_agent() -> None:
    owned = [name for agent in AGENTS for name in agent]
    assert sorted(owned) == sorted(s.name for s in SECTIONS)
    assert all(1 <= len(agent) <= 2 for agent in AGENTS)
    assert set(preprocess.AGENT_CONTEXT) == set(AGENTS)


def test_assemble_adds_titles_and_metadata() -> None:
    guide = assemble("o/r", "a" * 40, "glm z-ai/glm-5.3", {s.name: "body" for s in SECTIONS}, NOW)

    assert guide.startswith("# Project guide: o/r\n")
    assert "## 1. Overview\n\nbody" in guide
    assert "## 11. Metadata" in guide
    assert f"`{'a' * 40}`" in guide


async def test_versions_are_never_overwritten(tmp_path: Path) -> None:
    first = await write_version(tmp_path, "a" * 40, "one")
    second = await write_version(tmp_path, "a" * 40, "two")

    assert (first, second) == (f"guide/versions/{'a' * 40}.md", f"guide/versions/{'a' * 40}.2.md")
    assert (tmp_path / first).read_text() == "one"


# Preprocessing


def test_preprocessing_parts(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "python" / "pkg").mkdir(parents=True)
    (root / "python" / "pkg" / "engine.py").write_text(
        "class Engine:\n    pass\n\ndef run():\n    pass\n\ndef _private():\n    pass\n"
    )
    (root / "python" / "pkg" / "broken.py").write_text("def (:\n")
    (root / "router" / "src").mkdir(parents=True)
    (root / "router" / "src" / "lib.rs").write_text("pub struct Router {}\npub fn route() {}\n")
    (root / "web").mkdir()
    (root / "web" / "app.ts").write_text("export class App {}\nexport const start = 1\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_engine.py").write_text("def test_it():\n    pass\n")
    (root / "README.md").write_text("# Engine\nFast.\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'engine'\n")

    parts = preprocess.scan(root)

    assert "python/pkg/engine.py: Engine, run" in parts["outline"]
    assert "_private" not in parts["outline"]
    assert "router/src/lib.rs: Router, route" in parts["outline"]
    assert "web/app.ts: App, start" in parts["outline"]
    assert "test_it" not in parts["outline"]
    assert "python/ (2 files)" in parts["tree"]
    assert "# Engine" in parts["docs"]
    assert "### pyproject.toml" in parts["manifests"]
    history = preprocess.history_parts(
        ["2026-10-15 feat: x (#1)"], ["python/pkg/engine.py"] * 3, ["v1 (2026-10-01)"]
    )
    assert history["churn"] == "python/pkg/engine.py: 3"
    context = preprocess.context_for(parts | history, ("direction", "recent_changes"))
    assert "feat: x (#1)" in context
    assert "Symbol outline" not in context


# Harness


def response(*parts: Any, finish: str | None = None) -> ModelResponse:
    return ModelResponse(
        parts=list(parts), usage=RequestUsage(input_tokens=10, output_tokens=16000),
        finish_reason=finish,  # type: ignore[arg-type]
    )  # fmt: skip


async def test_runaway_responses_are_retried_alone() -> None:
    deps = SimpleNamespace(label="test", stats=AgentStats())
    ctx: Any = SimpleNamespace(deps=deps)
    request: Any = None  # not used by the logger
    logger = ResponseLogger()

    runaway = response(ThinkingPart("..." * 99), finish="length")
    with pytest.raises(ModelRetry, match="whole output budget"):
        await logger.after_model_request(ctx, request_context=request, response=runaway)
    ok = response(ToolCallPart("list_dir", {"path": "."}), finish="tool_call")
    assert await logger.after_model_request(ctx, request_context=request, response=ok) is ok
    text = response(TextPart("done"), finish="length")  # a long answer is not a runaway
    assert await logger.after_model_request(ctx, request_context=request, response=text) is text
    assert (deps.stats.runaway, deps.stats.requests) == (1, 3)
    assert deps.stats.tool_calls == {"list_dir": 1}
    empty = response(ThinkingPart("hmm"), finish="stop")  # GLM sometimes stops empty
    with pytest.raises(ModelRetry):
        await logger.after_model_request(ctx, request_context=request, response=empty)


async def test_planning_requests_get_a_small_output_cap() -> None:
    logger = ResponseLogger(planning_max_tokens=4096)
    ctx: Any = SimpleNamespace(deps=None)

    def context(*messages: Any) -> Any:
        return ModelRequestContext(
            model=None,  # type: ignore[arg-type]
            messages=list(messages),
            model_settings={"max_tokens": 16000},
            model_request_parameters=None,  # type: ignore[arg-type]
        )

    first = await logger.before_model_request(ctx, context())
    assert first.model_settings == {"max_tokens": 4096}
    after_runaway = await logger.before_model_request(ctx, context(response(ThinkingPart("x"))))
    assert after_runaway.model_settings == {"max_tokens": 4096}
    working = await logger.before_model_request(
        ctx, context(response(ToolCallPart("list_dir", {"path": "."})))
    )
    assert working.model_settings == {"max_tokens": 16000}


async def test_the_planning_cap_ignores_the_answers_of_earlier_turns() -> None:
    logger = ResponseLogger(planning_max_tokens=4096)
    ctx: Any = SimpleNamespace(deps=None)
    memory: list[ModelMessage] = [ask("Có commit nào về Gemma?"), response(TextPart("Có, hai."))]

    def context(*messages: Any) -> Any:
        return ModelRequestContext(
            model=None,  # type: ignore[arg-type]
            messages=[*memory, ask("Còn DeepSeek?"), *messages],
            model_settings={"max_tokens": 16000},
            model_request_parameters=None,  # type: ignore[arg-type]
        )

    first = await logger.before_model_request(ctx, context())
    assert first.model_settings == {"max_tokens": 4096}
    working = await logger.before_model_request(
        ctx, context(response(ToolCallPart("git_log", {"query": "deepseek"})))
    )
    assert working.model_settings == {"max_tokens": 16000}


async def test_the_planning_cap_leaves_room_for_a_thinking_budget() -> None:
    logger = ResponseLogger(planning_max_tokens=4096)
    ctx: Any = SimpleNamespace(deps=None)
    thinking = {"type": "enabled", "budget_tokens": 8000}
    settings: Any = {"max_tokens": 16000, "anthropic_thinking": thinking}
    request = ModelRequestContext(
        model=None,  # type: ignore[arg-type]
        messages=[ask("Câu hỏi?")],
        model_settings=settings,
        model_request_parameters=None,  # type: ignore[arg-type]
    )

    capped = await logger.before_model_request(ctx, request)

    assert capped.model_settings == {"max_tokens": 12096, "anthropic_thinking": thinking}


def ask(text: str) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(text)])


# Building a guide


@pytest.fixture
async def origin(tmp_path: Path) -> Origin:
    repo = Origin(tmp_path / "origin")
    repo.commit("initial", {"README.md": "# Demo\n", "python/app.py": "print(1)\n"})
    return repo


async def test_build_guide_writes_every_section_through_the_sandbox(
    tmp_path: Path, origin: Origin
) -> None:
    mirror = Mirror(tmp_path / "m.git", origin.url, GitLimits(), protocols="file")
    await mirror.clone("main")
    model = ScriptedGuideModel()
    request = GuideRequest(
        repo="o/r", sha=origin.head(), model="glm", staging=tmp_path / "staging",
        workspace=tmp_path / "workspaces" / "1-import-abc", mirror=mirror,
        releases=["v1 (2026-10-01)"],
    )  # fmt: skip

    async with sandbox_service(tmp_path / "workspaces") as sandbox:
        result = await build_guide(
            request, sandbox=sandbox, models=model.factory(), config=CONFIG, clock=lambda: NOW
        )

    assert set(result.sections) == {s.name for s in SECTIONS}
    assert result.markdown.count("\n## ") == 11
    assert "scripted glm" in result.markdown
    assert len(result.agents) == len(AGENTS)
    assert all(agent["tool_calls"]["search_code"] == 1 for agent in result.agents)
    assert not request.workspace.exists()  # removed after the run
    assert (request.staging / "preprocessing.json").is_file()


async def test_failed_agents_resume_from_staging(tmp_path: Path, origin: Origin) -> None:
    mirror = Mirror(tmp_path / "m.git", origin.url, GitLimits(), protocols="file")
    await mirror.clone("main")
    request = GuideRequest(
        repo="o/r", sha=origin.head(), model="glm", staging=tmp_path / "staging",
        workspace=tmp_path / "workspaces" / "1-import-abc", mirror=mirror,
    )  # fmt: skip
    model = ScriptedGuideModel(fail={"module_map"})

    async with sandbox_service(tmp_path / "workspaces") as sandbox:
        with pytest.raises(GuideBuildError, match="module_map"):
            await build_guide(
                request, sandbox=sandbox, models=model.factory(), config=CONFIG, clock=lambda: NOW
            )
        staged = {p.stem for p in (request.staging / "sections").glob("*.md")}
        assert staged == {s.name for s in SECTIONS} - {"module_map"}

        first_round = sum(n for kind, n in model.requests.items() if kind != "probe")
        result = await build_guide(
            request, sandbox=sandbox, models=model.factory(), config=CONFIG, clock=lambda: NOW
        )

    assert set(result.sections) == {s.name for s in SECTIONS}
    assert [a["agent"] for a in result.agents] == ["module_map"]  # nothing else was redone
    agent_requests = sum(n for kind, n in model.requests.items() if kind != "probe")
    assert agent_requests - first_round == model.requests["module_map"] - 1


async def test_tool_budget_reminds_then_refuses(tmp_path: Path) -> None:
    from repo_digest.agent.tools import CodeDeps, list_dir

    (tmp_path / "workspaces" / "ws").mkdir(parents=True)
    async with sandbox_service(tmp_path / "workspaces") as sandbox:
        deps = CodeDeps(sandbox=sandbox, workspace="ws", label="t", tool_budget=2)
        ctx: Any = SimpleNamespace(deps=deps)
        assert "exploration calls" not in await list_dir(ctx)
        assert "exploration calls" not in await list_dir(ctx)
        assert "Now save your remaining sections" in await list_dir(ctx)
        await list_dir(ctx)
        with pytest.raises(ModelRetry, match="budget used up"):
            await list_dir(ctx)
        # Other agents are asked to finish their own way.
        deps = CodeDeps(sandbox=sandbox, workspace="ws", label="t", tool_budget=1,
                        finish="give your final analysis")  # fmt: skip
        ctx = SimpleNamespace(deps=deps)
        await list_dir(ctx)
        reminder = await list_dir(ctx)
        assert "Now give your final analysis" in reminder
        assert "write_section" not in reminder
