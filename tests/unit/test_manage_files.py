"""print-compose, print-env and the image's entrypoint: what a user runs before any database."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from repo_digest.manage import GENERATED_SECRETS, UsageError, deploy_file, starter_env

ROOT = Path(__file__).parents[2]


def test_starter_env_fills_only_the_empty_generated_passwords() -> None:
    template = "\n".join(
        [
            "# POSTGRES_PASSWORD= in a comment stays",
            "POSTGRES_USER=repo_digest",
            "POSTGRES_PASSWORD=",
            "API_DATABASE_PASSWORD=kept-as-given",
            "CHAT_DATABASE_PASSWORD=",
            "API_PASSWORD=",
            "READONLY_DATABASE_PASSWORD=",
            "TELEGRAM_BOT_TOKEN=",
        ]
    )
    tokens = iter(["p1", "p2", "p3"])

    env = starter_env(template, token=lambda _: next(tokens))

    assert env.splitlines() == [
        "# POSTGRES_PASSWORD= in a comment stays",
        "POSTGRES_USER=repo_digest",
        "POSTGRES_PASSWORD=p1",
        "API_DATABASE_PASSWORD=kept-as-given",
        "CHAT_DATABASE_PASSWORD=p2",
        "API_PASSWORD=p3",
        "READONLY_DATABASE_PASSWORD=",  # optional role: left to the user
        "TELEGRAM_BOT_TOKEN=",
    ]


def test_the_published_env_template_gets_url_safe_passwords() -> None:
    env = starter_env(deploy_file("compose.env.example"))

    values = dict(line.split("=", 1) for line in env.splitlines() if re.match(r"^[A-Z_]+=", line))
    for key in GENERATED_SECRETS:
        assert re.fullmatch(r"[0-9a-f]{48}", values[key]), key
    assert values["APP_IMAGE"].startswith("ghcr.io/")
    assert values["TELEGRAM_BOT_TOKEN"] == ""


def test_deploy_files_come_from_the_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "services:" in deploy_file("compose.yaml")
    monkeypatch.setattr("repo_digest.manage.DEPLOY_FILES", Path("/nonexistent"))
    with pytest.raises(UsageError, match=r"compose\.yaml is not part of"):
        deploy_file("compose.yaml")


SH = shutil.which("sh")


@pytest.mark.skipif(SH is None or sys.platform == "win32", reason="needs sh")
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], "manage --help"),
        (["print-env"], "manage print-env"),
        (["set-config", "GITHUB_TOKEN"], "manage set-config GITHUB_TOKEN"),
        (["python", "-m", "repo_digest.worker"], "python -m repo_digest.worker"),
        (["sh", "-c", "alembic upgrade head"], "sh -c alembic upgrade head"),
    ],
)
def test_entrypoint_runs_operator_commands_and_passes_the_rest(
    tmp_path: Path, args: list[str], expected: str
) -> None:
    for tool in ("repo-digest-manage", "python", "sh"):
        stub = tmp_path / tool
        name = "manage" if tool == "repo-digest-manage" else tool
        stub.write_text(f'#!/bin/sh\necho {name} "$@"\n')
        stub.chmod(0o755)
    entrypoint = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "\r" not in entrypoint
    result = subprocess.run(  # noqa: S603 - a fixed script with stub tools
        [str(SH), str(ROOT / "docker" / "entrypoint.sh"), *args],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == expected
