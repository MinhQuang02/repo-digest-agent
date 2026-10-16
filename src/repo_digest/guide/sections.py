"""Structure and validation of the project guide (architecture §8).

Ten sections are written by agents (ADR 0011); section 11 (metadata) is written
by code. Each section has a token cap (estimated as characters / 4), a minimum
size and a minimum number of cited paths. Cited paths are the backticked tokens
that look like repository paths; they must be full paths from the repository
root that exist in the snapshot. Routes (``POST /generate``), URLs, flags,
package specs and dotted identifiers are not paths.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Section:
    name: str
    title: str
    guidance: str
    cap: int  # tokens


SECTIONS = (
    Section("overview", "1. Overview",
            "What the project is, who uses it, its main capabilities.", 600),
    Section("architecture", "2. Architecture",
            "Main components and how a request or data flows through them.", 2000),
    Section("module_map", "3. Module map",
            "Per module or package: responsibility, entry points, key files and classes, "
            "dependencies on other modules.", 4000),
    Section("public_surface", "4. Public surface",
            "Public APIs, CLI commands, configuration files, flags, environment variables.", 2500),
    Section("core_concepts", "5. Core concepts and glossary",
            "Core domain concepts and a glossary of project terms.", 1500),
    Section("conventions", "6. Conventions",
            "Code conventions, testing, and how a typical feature is added end to end.", 1500),
    Section("dependencies", "7. Dependencies and integrations",
            "Key third-party dependencies and external integrations.", 1000),
    Section("hot_spots", "8. Hot spots",
            "Areas that change often or are risky, with evidence from recent history.", 1000),
    Section("direction", "9. Direction of development",
            "Where development is heading, based on recent activity and releases.", 800),
    Section("recent_changes", "10. Recent major changes",
            "Recent major changes, newest first: a sliding window of the last weeks.", 1500),
)  # fmt: skip
BY_NAME = {section.name: section for section in SECTIONS}
METADATA_TITLE = "11. Metadata"
# One agent per one or two sections (ADR 0011).
AGENTS: tuple[tuple[str, ...], ...] = (
    ("overview", "architecture"),
    ("module_map",),
    ("public_surface",),
    ("core_concepts", "conventions"),
    ("dependencies", "hot_spots"),
    ("direction", "recent_changes"),
)
MIN_TOKENS = 120
MIN_PATHS = 2

_BACKTICKED = re.compile(r"`([^`\n]+)`")
_ROUTE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s")
_DOTTED = re.compile(r"^[A-Za-z_][\w]*(\.[A-Za-z_][\w]*)+(\(\))?$")
_FILE_SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_SOURCE_FILE = re.compile(
    r"\.(py|pyi|rs|go|ts|tsx|js|jsx|mjs|java|kt|scala|c|cc|cpp|cxx|h|hpp|cu|cuh|rb|php|swift)$"
)


def tokens(text: str) -> int:
    return len(text) // 4


def cited_paths(text: str, workspace: Path) -> tuple[set[str], set[str], set[str]]:
    """Cited, missing and abbreviated paths of a section."""
    cited: set[str] = set()
    missing: set[str] = set()
    abbreviated: set[str] = set()
    for token in _BACKTICKED.findall(text):
        token = token.strip()
        if "/" in token and " " not in token and any(c in token for c in "{}<>"):
            abbreviated.add(token)
            continue
        if (
            " " in token
            or _ROUTE.match(token)
            or token.startswith(("/", "http://", "https://", "-", "$", "~", "@"))
            or "..." in token
            or "://" in token
            or any(c in token for c in "=()[]@,;'\"")
        ):
            continue  # routes, URLs, flags, shell snippets, calls, package specs
        path = re.split(r"[:#]", token)[0].rstrip("/")
        if not path:
            continue
        if "/" not in path:
            # A bare name is an identifier unless it is a file or directory at the root;
            # a directory (`name/`) or a source file (`name.py`) elsewhere is abbreviated.
            if _exists(workspace, path):
                cited.add(path)
            elif token.split(":")[0].endswith("/") or _SOURCE_FILE.search(path):
                abbreviated.add(token)
            continue
        if _DOTTED.match(path) and not _FILE_SUFFIX.search(path):
            continue
        if any(c in path for c in "{}<>") or path.startswith("./"):
            abbreviated.add(path)
            continue
        if "*" in path:
            continue  # globs describe sets of files
        cited.add(path)
        if not _exists(workspace, path):
            missing.add(path)
    return cited, missing, abbreviated


def check_section(workspace: Path, name: str, text: str) -> tuple[list[str], dict[str, Any]]:
    """Problems that keep a section from being saved, and its statistics."""
    section = BY_NAME[name]
    size = tokens(text)
    cited, missing, abbreviated = cited_paths(text, workspace)
    problems = []
    if size < MIN_TOKENS:
        problems.append(f"too short ({size} tokens, minimum {MIN_TOKENS})")
    if size > section.cap:
        problems.append(f"too long ({size} tokens, cap {section.cap}): tighten it")
    if len(cited) - len(missing) < MIN_PATHS:
        problems.append(f"cites fewer than {MIN_PATHS} existing paths (in backticks)")
    if missing:
        problems.append(
            "these paths do not exist; use full paths from the repository root: "
            + ", ".join(sorted(missing)[:30])
        )
    if abbreviated:
        problems.append(
            "write these paths in full from the repository root (no bare file or "
            "directory names, no {a,b}, <placeholder> or ./ forms): "
            + ", ".join(sorted(abbreviated)[:20])
        )
    if re.search(r"^#{1,2} ", text, re.MULTILINE):
        problems.append("use ### or deeper headings inside a section (## is the section title)")
    stats = {"tokens": size, "paths": len(cited), "missing": len(missing)}
    return problems, stats


def check_guide(workspace: Path, sections: dict[str, str]) -> list[str]:
    """Problems of the assembled guide: every section present and still valid."""
    problems = [f"section {s.name} is missing" for s in SECTIONS if s.name not in sections]
    for name, text in sections.items():
        issues, _ = check_section(workspace, name, text)
        problems += [f"{name}: {issue}" for issue in issues]
    return problems


def assemble(
    repo: str, sha: str, model: str, sections: dict[str, str], created_at: datetime
) -> str:
    body = "\n\n".join(f"## {s.title}\n\n{sections[s.name].strip()}" for s in SECTIONS)
    metadata = (
        f"## {METADATA_TITLE}\n\n"
        f"- Repository: `{repo}`\n"
        f"- Describes commit: `{sha}`\n"
        f"- Written by: {model}\n"
        f"- Created: {created_at.isoformat(timespec='seconds')}\n"
    )
    return f"# Project guide: {repo}\n\n{body}\n\n{metadata}"


def _exists(workspace: Path, path: str) -> bool:
    root = workspace.resolve()
    candidate = (root / path).resolve()
    return (candidate == root or root in candidate.parents) and candidate.exists()
