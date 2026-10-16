"""Noise filter and path globs (architecture §6.3 and §10, ADR 0008).

Noise files keep their statistics but their content never reaches an LLM:
lockfiles, generated or vendored files (``linguist-generated`` /
``linguist-vendored`` attributes at that commit, plus common conventions),
binaries and files above a size threshold. The CI/build and test globs decide
which pull-request groups are prefiltered before the LLM step.
"""

import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import PurePosixPath

LOCKFILES = frozenset(
    {
        "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock",
        "bun.lockb", "poetry.lock", "Pipfile.lock", "uv.lock", "pdm.lock", "pixi.lock",
        "Cargo.lock", "go.sum", "Gemfile.lock", "composer.lock", "mix.lock", "pubspec.lock",
        "Podfile.lock", "Package.resolved", "packages.lock.json", "flake.lock",
        "gradle.lockfile", "conda-lock.yml",
    }
)  # fmt: skip
VENDOR_DIRS = frozenset(
    {"vendor", "vendors", "third_party", "third-party", "thirdparty", "3rdparty",
     "node_modules", "bower_components"}
)  # fmt: skip
GENERATED_GLOBS = (
    "**/*.min.js", "**/*.min.css", "**/*.js.map", "**/*.css.map", "**/*_pb2.py",
    "**/*_pb2.pyi", "**/*_pb2_grpc.py", "**/*.pb.go", "**/*.pb.cc", "**/*.pb.h",
    "**/*.generated.*", "**/*_generated.*",
)  # fmt: skip
LINGUIST_ATTRIBUTES = ("linguist-generated", "linguist-vendored")

DEFAULT_CI_GLOBS = (
    ".github/**", ".gitlab-ci.yml", ".circleci/**", ".buildkite/**", "azure-pipelines.yml",
    "Jenkinsfile", ".pre-commit-config.yaml", "**/Dockerfile*", "**/*.dockerfile",
    ".dockerignore",
)  # fmt: skip
DEFAULT_TEST_GLOBS = (
    "test/**", "tests/**", "**/test/**", "**/tests/**", "**/test_*.py", "**/*_test.py",
    "**/*_test.go", "**/*.test.*", "**/*.spec.*", "**/conftest.py",
)  # fmt: skip


def classify(
    path: str, *, attributes: Iterable[str], binary: bool, size: int | None, max_bytes: int
) -> str | None:
    """Why a changed file is noise (``lockfile``, ``vendored``, …), or None if it is not."""
    name = PurePosixPath(path).name
    attrs = set(attributes)
    if name in LOCKFILES:
        return "lockfile"
    if "linguist-vendored" in attrs or VENDOR_DIRS.intersection(PurePosixPath(path).parts[:-1]):
        return "vendored"
    if "linguist-generated" in attrs or matches_any(path, GENERATED_GLOBS):
        return "generated"
    if binary:
        return "binary"
    if size is not None and size > max_bytes:
        return "large"
    return None


def matches_any(path: str, globs: Iterable[str]) -> bool:
    return any(_compile(glob).match(path) for glob in globs)


def parse_globs(value: str) -> tuple[str, ...]:
    """Globs from a comma-separated configuration value."""
    return tuple(part.strip() for part in value.split(",") if part.strip())


@lru_cache(maxsize=256)
def _compile(glob: str) -> re.Pattern[str]:
    """``**`` spans directories, ``*`` and ``?`` stay within one path segment."""
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")
