"""Throwaway git repositories that stand in for GitHub in tests.

``Origin`` is a normal repository served over ``file://`` with partial-clone
support, so mirrors clone it exactly as they clone GitHub (blobless, fetch by SHA).
"""

import os
import subprocess
from pathlib import Path

_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": "/nonexistent",
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Alice",
    "GIT_AUTHOR_EMAIL": "alice@example.com",
    "GIT_COMMITTER_NAME": "Alice",
    "GIT_COMMITTER_EMAIL": "alice@example.com",
}


class Origin:
    def __init__(self, path: Path, branch: str = "main") -> None:
        self.path = path
        self.branch = branch
        self._clock = 1_760_000_000
        path.mkdir(parents=True)
        self.git("init", "--quiet", "--initial-branch", branch)
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")

    @property
    def url(self) -> str:
        return self.path.as_uri()

    def git(self, *args: str, env: dict[str, str] | None = None) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=self.path,
            env=_ENV | (env or {}),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, path: str, content: str | bytes) -> None:
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)

    def commit(self, message: str, files: dict[str, str | bytes | None] | None = None) -> str:
        """Write (or delete, for ``None``) files and commit them; returns the SHA."""
        for path, content in (files or {}).items():
            if content is None:
                self.git("rm", "--quiet", path)
            else:
                self.write(path, content)
                self.git("add", path)
        self._clock += 60
        date = f"@{self._clock} +0000"
        self.git(
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            message,
            env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
        )
        return self.head()

    def head(self, rev: str = "HEAD") -> str:
        return self.git("rev-parse", rev)

    def reset(self, rev: str) -> None:
        """Move the branch back, as a force-push does on GitHub."""
        self.git("reset", "--quiet", "--hard", rev)

    def merge(self, branch: str, message: str) -> str:
        self._clock += 60
        date = f"@{self._clock} +0000"
        self.git(
            "merge",
            "--quiet",
            "--no-ff",
            "-m",
            message,
            branch,
            env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
        )
        return self.head()


def git_version() -> tuple[int, int]:
    out = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout
    major, minor = out.split()[2].split(".")[:2]
    return int(major), int(minor)
