import asyncio
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from repo_digest.guide.workspace import neutralize_symlinks
from repo_digest.sandbox.client import SandboxClient, SandboxUnavailableError, ToolError
from repo_digest.sandbox.server import MAX_OUTPUT, serve


@pytest.fixture
def root() -> Path:
    # Unix socket paths are limited to ~108 bytes: keep them short.
    base = Path(tempfile.mkdtemp(prefix="sb"))
    ws = base / "workspaces" / "1-import-abc"
    (ws / "python" / "pkg").mkdir(parents=True)
    (ws / "python" / "pkg" / "server.py").write_text(
        "class Scheduler:\n    pass\n\n\ndef launch_server():\n    return Scheduler()\n"
    )
    (ws / "README.md").write_text("# Demo\n" + "".join(f"line {i}\n" for i in range(2000)))
    (ws / "logo.png").write_bytes(b"\x89PNG\x00\x01")
    (base / "secret.txt").write_text("outside")
    return base


@pytest.fixture
async def client(root: Path) -> AsyncIterator[SandboxClient]:
    socket = root / "s.sock"
    task = asyncio.create_task(serve(socket, root / "workspaces"))
    for _ in range(100):
        if socket.exists():
            break
        await asyncio.sleep(0.01)
    yield SandboxClient(socket, timeout=10)
    task.cancel()


WS = "1-import-abc"


async def test_list_and_read(client: SandboxClient) -> None:
    listing = await client.call("list_dir", WS, path=".")
    assert "python/\tdir" in listing
    assert "README.md\t" in listing

    text = await client.call("read_file", WS, path="python/pkg/server.py", start=5, end=6)
    assert text.splitlines()[0] == "python/pkg/server.py lines 5-6 of 6"
    assert "5\tdef launch_server():" in text


async def test_reads_are_capped(client: SandboxClient) -> None:
    text = await client.call("read_file", WS, path="README.md")
    assert text.startswith("README.md lines 1-800 of 2001")
    assert "binary file" in await client.call("read_file", WS, path="logo.png")


async def test_search_and_find_symbol(client: SandboxClient) -> None:
    found = await client.call("search_code", WS, pattern="Scheduler", path_glob="python/**")
    assert "python/pkg/server.py:1:class Scheduler:" in found
    assert "python/pkg/server.py:1:" in await client.call("find_symbol", WS, name="Scheduler")
    assert await client.call("search_code", WS, pattern="nothing-like-this") == "no matches"


@pytest.mark.parametrize(
    ("op", "args", "message"),
    [
        ("read_file", {"path": "../secret.txt"}, "outside the repository"),
        ("read_file", {"path": "/etc/passwd"}, "not a file"),
        ("list_dir", {"path": "../.."}, "outside the repository"),
        ("read_file", {"path": "missing.py"}, "not a file"),
        ("search_code", {"pattern": "("}, "search failed"),
        ("find_symbol", {"name": "a b"}, "identifier"),
        ("delete_file", {"path": "README.md"}, "unknown operation"),
        ("read_file", {"nope": 1}, "invalid arguments"),
    ],
)
async def test_tool_errors_are_reported_to_the_model(
    client: SandboxClient, op: str, args: dict[str, object], message: str
) -> None:
    with pytest.raises(ToolError, match=message):
        await client.call(op, WS, **args)


@pytest.mark.parametrize("workspace", ["..", "../workspaces", "missing", "a/b", ""])
async def test_workspaces_are_confined(client: SandboxClient, workspace: str) -> None:
    with pytest.raises(ToolError, match="workspace"):
        await client.call("list_dir", workspace)


async def test_large_outputs_are_truncated(root: Path, client: SandboxClient) -> None:
    (root / "workspaces" / WS / "big.txt").write_text(("x" * 290 + "\n") * 2000)

    found = await client.call("search_code", WS, pattern="x+", path_glob="big.txt")

    assert len(found) < MAX_OUTPUT + 200


async def test_unreachable_sandbox(tmp_path: Path) -> None:
    with pytest.raises(SandboxUnavailableError):
        await SandboxClient(tmp_path / "none.sock", timeout=1).call("list_dir", WS)


def test_symlinks_are_replaced_by_text_files(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "passwd").symlink_to("/etc/passwd")
    (tmp_path / "docs" / "proc").symlink_to("/proc/self")
    (tmp_path / "alias").symlink_to("docs")

    assert neutralize_symlinks(tmp_path) == 3

    assert (tmp_path / "passwd").read_text() == "[symbolic link to /etc/passwd]\n"
    assert not (tmp_path / "docs" / "proc").is_symlink()
    assert (tmp_path / "alias").is_file()
