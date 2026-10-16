"""LLM-free preprocessing of a snapshot: the map the guide agents start from (§8).

The map has named parts (directory tree, file types, symbol outline, docs,
manifests, ``.gitattributes``, recent history, churn, releases). Each agent gets
only the parts its sections need (``AGENT_CONTEXT``), which keeps its first
request small. Files are read with size limits and never executed; parsing
errors are skipped.
"""

import ast
import os
import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

SKIP_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".tox",
     ".mypy_cache", ".pytest_cache", "target", "site-packages"}
)  # fmt: skip
# The outline covers product code; agents reach the rest with tools (P0 report §4).
OUTLINE_SKIP = frozenset(
    {"3rdparty", "third_party", "thirdparty", "vendor", "benchmark", "benchmarks", "docs",
     "doc", "examples", "example", "test", "tests", "testing", "scripts"}
)  # fmt: skip
OUTLINE_FILES = 700
OUTLINE_NAMES = 8
BRIEF_FILES = 300
MAX_PARSE_BYTES = 1_000_000
TREE_LINES = 600

_OUTLINE_PATTERNS: dict[str, re.Pattern[str]] = {
    ".go": re.compile(r"^(?:func\s+(?:\([^)]*\)\s*)?|type\s+)([A-Z]\w*)", re.MULTILINE),
    ".rs": re.compile(
        r"^\s*pub(?:\([^)]*\))?\s+(?:async\s+)?(?:fn|struct|enum|trait|type|mod)\s+(\w+)",
        re.MULTILINE,
    ),
    ".ts": re.compile(
        r"^export\s+(?:default\s+)?(?:abstract\s+)?(?:async\s+)?"
        r"(?:function|class|const|interface|type|enum)\s+(\w+)",
        re.MULTILINE,
    ),
    ".java": re.compile(
        r"^\s*public\s+(?:final\s+|abstract\s+|static\s+|sealed\s+)*"
        r"(?:class|interface|enum|record)\s+(\w+)",
        re.MULTILINE,
    ),
    ".cpp": re.compile(r"^(?:class|struct|namespace)\s+(\w+)\s*[:{]?", re.MULTILINE),
}
for _ext in (".tsx", ".js", ".jsx", ".mjs"):
    _OUTLINE_PATTERNS[_ext] = _OUTLINE_PATTERNS[".ts"]
for _ext in (".kt", ".scala"):
    _OUTLINE_PATTERNS[_ext] = _OUTLINE_PATTERNS[".java"]
for _ext in (".cc", ".cxx", ".h", ".hpp", ".cu", ".cuh"):
    _OUTLINE_PATTERNS[_ext] = _OUTLINE_PATTERNS[".cpp"]

DOC_NAMES = ("README.md", "README.rst", "README.txt", "README", "CONTRIBUTING.md")
MANIFESTS = (
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "package.json",
    "Cargo.toml", "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "CMakeLists.txt",
    "Makefile",
)  # fmt: skip

AGENT_CONTEXT: dict[tuple[str, ...], tuple[str, ...]] = {
    ("overview", "architecture"): ("tree", "languages", "docs", "manifests", "outline_brief"),
    ("module_map",): ("tree", "outline", "manifests"),
    ("public_surface",): ("tree", "docs", "manifests", "outline_brief"),
    ("core_concepts", "conventions"): ("tree", "docs", "manifests", "attributes",
                                       "outline_brief"),
    ("dependencies", "hot_spots"): ("tree", "manifests", "churn", "recent_commits"),
    ("direction", "recent_changes"): ("docs", "recent_commits", "releases", "churn"),
}  # fmt: skip
PART_TITLES = {
    "tree": "Directory tree (depth 3, file counts)",
    "languages": "File types",
    "outline": "Symbol outline (public top-level names per file)",
    "outline_brief": "Symbol outline, abridged",
    "docs": "Documentation",
    "manifests": "Build and dependency manifests",
    "attributes": ".gitattributes",
    "recent_commits": "Recent first-parent commits (newest first)",
    "churn": "Most changed paths, last 90 days (first three path levels)",
    "releases": "Recent releases",
}


def scan(workspace: Path) -> dict[str, str]:
    """The parts that come from the snapshot itself."""
    files = list(_files(workspace))
    return {
        "tree": _tree(files),
        "languages": _languages(files),
        "outline": _outline(workspace, files, OUTLINE_FILES, OUTLINE_NAMES),
        "outline_brief": _outline(workspace, files, BRIEF_FILES, 3),
        "docs": _docs(workspace, files),
        "manifests": _manifests(workspace),
        "attributes": _head(workspace / ".gitattributes", 60) or "(none)",
    }


def history_parts(
    recent_commits: list[str], changed_paths: list[str], releases: list[str]
) -> dict[str, str]:
    churn = Counter("/".join(path.split("/")[:3]) for path in changed_paths)
    return {
        "recent_commits": "\n".join(recent_commits) or "(none)",
        "churn": "\n".join(f"{path}: {n}" for path, n in churn.most_common(40)) or "(none)",
        "releases": "\n".join(releases) or "(no releases)",
    }


def context_for(parts: dict[str, str], sections: tuple[str, ...]) -> str:
    """The map given to the agent that owns ``sections``."""
    names = AGENT_CONTEXT[sections]
    return "\n\n".join(f"## {PART_TITLES[name]}\n{parts.get(name, '(none)')}" for name in names)


def _files(workspace: Path) -> Iterable[Path]:
    for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_file() and not path.is_symlink():
                yield path.relative_to(workspace)


def _tree(files: list[Path]) -> str:
    counts: Counter[tuple[str, ...]] = Counter()
    for rel in files:
        for depth in range(1, min(len(rel.parts), 4)):
            counts[rel.parts[:depth]] += 1
    lines = [f"{'  ' * (len(d) - 1)}{d[-1]}/ ({n} files)" for d, n in sorted(counts.items())]
    roots = sorted(str(rel) for rel in files if len(rel.parts) == 1)
    shown = lines[:TREE_LINES]
    more = f"\n[{len(lines) - TREE_LINES} more directories]" if len(lines) > TREE_LINES else ""
    return "\n".join(shown) + more + "\nFiles at the root: " + ", ".join(roots[:60])


def _languages(files: list[Path]) -> str:
    kinds = Counter(rel.suffix or rel.name for rel in files)
    return "\n".join(f"{kind}: {n}" for kind, n in kinds.most_common(25))


def _outline(workspace: Path, files: list[Path], max_files: int, max_names: int) -> str:
    lines = []
    for rel in files:
        if any(part in OUTLINE_SKIP or part.startswith(("test_", ".")) for part in rel.parts[:-1]):
            continue
        if rel.name.startswith("test_") or rel.stem.endswith(("_test", ".test", ".spec")):
            continue
        names = _symbols(workspace / rel)
        if names:
            lines.append(f"{rel}: {', '.join(names[:max_names])}")
        if len(lines) >= max_files:
            lines.append("[outline truncated]")
            break
    return "\n".join(lines) or "(no symbols found)"


def _symbols(path: Path) -> list[str]:
    suffix = path.suffix
    if suffix != ".py" and suffix not in _OUTLINE_PATTERNS:
        return []
    try:
        if path.stat().st_size > MAX_PARSE_BYTES:
            return []
        text = path.read_text(errors="replace")
        if suffix == ".py":
            module = ast.parse(text)
            return [
                node.name
                for node in module.body
                if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and not node.name.startswith("_")
            ]
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    return list(dict.fromkeys(_OUTLINE_PATTERNS[suffix].findall(text)))


def _docs(workspace: Path, files: list[Path]) -> str:
    parts = []
    candidates = [rel for rel in files if rel.name in DOC_NAMES and len(rel.parts) <= 2]
    for rel in sorted(candidates, key=lambda r: (len(r.parts), str(r)))[:4]:
        lines = 150 if len(rel.parts) == 1 else 60
        parts.append(f"### {rel} (first {lines} lines)\n{_head(workspace / rel, lines)}")
    doc_files = [str(rel) for rel in files if rel.parts[0] in ("docs", "doc")]
    if doc_files:
        parts.append(f"### Documentation files ({len(doc_files)})\n" + "\n".join(doc_files[:80]))
    return "\n\n".join(parts) or "(no README)"


def _manifests(workspace: Path) -> str:
    parts = []
    candidates = [workspace / name for name in MANIFESTS]
    for child in sorted(workspace.iterdir()):
        if child.is_dir() and child.name not in SKIP_DIRS and not child.name.startswith("."):
            candidates += [child / name for name in MANIFESTS]
    for path in candidates:
        if path.is_file() and not path.is_symlink():
            parts.append(f"### {path.relative_to(workspace)}\n{_head(path, 120)}")
        if len(parts) >= 8:
            break
    return "\n\n".join(parts) or "(none)"


def _head(path: Path, lines: int) -> str:
    try:
        if not path.is_file() or path.is_symlink():
            return ""
        with path.open(errors="replace") as handle:
            return "".join(line for _, line in zip(range(lines), handle, strict=False)).rstrip()
    except OSError:
        return ""
