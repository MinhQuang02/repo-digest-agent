"""scripts/deploy.sh against stand-ins for ssh and rsync that record every call."""

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pytest

ROOT = Path(__file__).parents[2]
IMAGE = "ghcr.io/owner/repo-digest-agent:sha-" + "a" * 40
TOKEN = "ghs_registry-token"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None or sys.platform == "win32", reason="needs bash")

# Answers like the VM: the Postgres container id for `compose ps`, the running job
# count for psql; every other command succeeds silently.
FAKE_TOOL = """#!{python}
import json, os, sys

name = os.path.basename(sys.argv[0])
data = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({{"tool": name, "args": sys.argv[1:], "stdin": data}}) + "\\n")
if name == "ssh":
    command = sys.argv[-1]
    if "ps -q --status running postgres" in command:
        print(os.environ.get("FAKE_POSTGRES", ""))
    elif "psql" in command:
        print(os.environ.get("FAKE_RUNNING_JOBS", "0"))
"""


@dataclass
class Run:
    code: int
    output: str
    calls: list[dict[str, Any]]

    def tools(self) -> list[str]:
        return [call["tool"] for call in self.calls]

    def remote(self) -> list[str]:
        return [call["args"][-1] for call in self.calls if call["tool"] == "ssh"]

    def call_with(self, text: str) -> dict[str, Any]:
        return next(c for c in self.calls if c["tool"] == "ssh" and text in c["args"][-1])


class Deploy(Protocol):
    def __call__(self, **env: str) -> Run: ...


@pytest.fixture
def deploy(tmp_path: Path) -> Deploy:
    # A copy of the scripts, so that a developer's .deploy.env is never read.
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for name in ("deploy.sh", "deploy.exclude"):
        shutil.copy(ROOT / "scripts" / name, repo / "scripts" / name)
    (repo / "compose.yaml").write_text("name: repo-digest\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("ssh", "rsync"):
        path = bin_dir / tool
        path.write_text(FAKE_TOOL.format(python=sys.executable))
        path.chmod(0o755)
    log = tmp_path / "calls.jsonl"

    def run(**env: str) -> Run:
        log.write_text("")
        result = subprocess.run(
            [str(BASH), str(repo / "scripts" / "deploy.sh")],
            env={
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_LOG": str(log),
                "DEPLOY_HOST": "vm.example",
                "DEPLOY_USER": "deployer",
                **env,
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        return Run(result.returncode, result.stdout + result.stderr, calls)

    return run


def test_builds_the_image_on_the_vm_by_default(deploy: Deploy) -> None:
    run = deploy()

    assert run.code == 0, run.output
    assert run.tools() == ["ssh", "ssh", "rsync", "ssh"]
    start = run.remote()[-1]
    assert "up -d --build --remove-orphans" in start
    assert "docker tag" not in start


def test_runs_a_published_image_pulled_with_a_short_login(deploy: Deploy) -> None:
    run = deploy(
        DEPLOY_IMAGE=IMAGE,
        DEPLOY_REGISTRY_USER="alice",
        DEPLOY_REGISTRY_TOKEN=TOKEN,
        DEPLOY_SERVICES="migrate chat",
    )

    assert run.code == 0, run.output
    pull = run.call_with("--password-stdin")
    assert "sudo docker login 'ghcr.io' -u 'alice' --password-stdin" in pull["args"][-1]
    assert f"sudo docker pull -q '{IMAGE}'" in pull["args"][-1]
    assert "sudo docker logout 'ghcr.io'" in pull["args"][-1]
    assert pull["stdin"] == TOKEN
    assert all(TOKEN not in arg for call in run.calls for arg in call["args"])
    # Nothing changes on the VM before the pull succeeded.
    assert run.calls.index(pull) < run.tools().index("rsync")
    start = run.remote()[-1]
    assert f"sudo docker tag '{IMAGE}' repo-digest:latest" in start
    assert f"sudo docker rmi '{IMAGE}'" in start
    assert "up -d --no-build --remove-orphans migrate chat" in start
    assert "image prune -f" in start


def test_pulls_without_a_login_when_no_token_is_given(deploy: Deploy) -> None:
    run = deploy(DEPLOY_IMAGE=IMAGE)

    assert run.code == 0, run.output
    assert f"sudo docker pull -q '{IMAGE}'" in run.remote()
    assert not any("docker login" in command for command in run.remote())


def test_counts_running_jobs_when_postgres_runs(deploy: Deploy) -> None:
    run = deploy(FAKE_POSTGRES="0123abcd", FAKE_RUNNING_JOBS="0")

    assert run.code == 0, run.output
    query = run.call_with("psql")
    assert query["stdin"].strip() == "SELECT count(*) FROM jobs WHERE state = 'running';"
    assert "up -d --build" in run.remote()[-1]


def test_refuses_to_restart_the_worker_during_a_job(deploy: Deploy) -> None:
    run = deploy(DEPLOY_IMAGE=IMAGE, FAKE_POSTGRES="0123abcd", FAKE_RUNNING_JOBS="2")

    assert run.code == 1
    assert "Running jobs: 2." in run.output
    assert "DEPLOY_FORCE=1" in run.output
    assert "rsync" not in run.tools()
    assert not any("pull" in command or "up -d" in command for command in run.remote())


def test_force_skips_the_job_check(deploy: Deploy) -> None:
    run = deploy(DEPLOY_FORCE="1", FAKE_POSTGRES="0123abcd", FAKE_RUNNING_JOBS="2")

    assert run.code == 0, run.output
    assert not any("psql" in command for command in run.remote())
    assert "up -d --build" in run.remote()[-1]


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"DEPLOY_SERVICES": "chat; reboot"}, "invalid DEPLOY_SERVICES"),
        ({"DEPLOY_IMAGE": "ghcr.io/x/y:z' && reboot '"}, "invalid DEPLOY_IMAGE"),
        ({"DEPLOY_IMAGE": IMAGE, "DEPLOY_REGISTRY_USER": "a'b"}, "invalid DEPLOY_REGISTRY_USER"),
        ({"DEPLOY_REGISTRY_TOKEN": TOKEN}, "needs DEPLOY_IMAGE and DEPLOY_REGISTRY_USER"),
        ({"DEPLOY_ROOT": "/srv"}, "DEPLOY_ROOT must be an absolute path"),
    ],
)
def test_rejects_unsafe_settings_before_connecting(
    deploy: Deploy, env: dict[str, str], message: str
) -> None:
    run = deploy(**env)

    assert run.code == 1
    assert message in run.output
    assert run.calls == []
