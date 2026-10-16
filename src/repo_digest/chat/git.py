"""Read-only git on the worker's mirrors (plan §6.5, ADR 0017).

The chat service mounts the data directory read-only and never fetches: lazy
fetching is disabled (``GIT_NO_LAZY_FETCH``) and no transport protocol is allowed,
so a blob the blobless mirror lacks makes the command fail fast instead of going to
the network; the tools then read it from GitHub's API. History, trees and the blobs
the hourly sync already downloaded (the diffs of new commits) are local.
Commands are bounded by a short time limit, and every model-supplied value is
checked before it reaches git (no value can be taken for an option).
"""

import re
from pathlib import Path

from repo_digest.gitmirror.mirror import GitError, GitLimits, Mirror

_SHA_PREFIX = re.compile(r"[0-9a-f]{7,40}")
_DATE = re.compile(r"[\w][\w :.,+-]{0,39}")
_TEXT = re.compile(r"[^\x00-\x1f\-][^\x00-\x1f]{0,99}")
_PATH = re.compile(r"[^\x00-\x1f\-][^\x00-\x1f]{0,299}")
TIME_LIMIT = 30.0
FIELD, RECORD = "\x1f", "\x1e"


class ReadOnlyMirror(Mirror):
    def __init__(self, path: Path) -> None:
        super().__init__(path, url="", limits=GitLimits(), protocols="none")
        self._env |= {"GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"}

    async def resolve(self, sha: str) -> str | None:
        """The full SHA of a commit prefix, or None if the mirror has no such commit."""
        if not _SHA_PREFIX.fullmatch(sha):
            return None
        code, out, _ = await self._exec(
            ["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], time_limit=TIME_LIMIT
        )
        full = out.decode().strip()
        return full if code == 0 and len(full) == 40 else None

    async def log(
        self,
        head: str,
        *,
        path: str | None = None,
        since: str | None = None,
        until: str | None = None,
        author: str | None = None,
        grep: str | None = None,
        limit: int = 20,
        skip: int = 0,
    ) -> list[tuple[str, str, str, str]]:
        """``(sha, author, ISO date, subject)`` of commits reachable from ``head``, newest first."""
        args = [
            "log", f"--max-count={max(1, min(limit, 100))}", f"--skip={max(0, skip)}",
            f"--format=%H{FIELD}%an{FIELD}%aI{FIELD}%s{RECORD}",
        ]  # fmt: skip
        if since:
            args.append(f"--since={_checked(_DATE, since, 'since')}")
        if until:
            args.append(f"--until={_checked(_DATE, until, 'until')}")
        if author:
            args.append(f"--author={_checked(_TEXT, author, 'author')}")
        if grep:
            args += [f"--grep={_checked(_TEXT, grep, 'grep')}", "--regexp-ignore-case"]
        args += [_full_sha(head), "--"]
        if path:
            args.append(_checked(_PATH, path.strip().lstrip("/"), "path"))
        out = await self._run(args, time_limit=TIME_LIMIT)
        rows = []
        for record in out.decode(errors="replace").split(RECORD):
            fields = record.strip("\n").split(FIELD)
            if len(fields) == 4:
                rows.append((fields[0], fields[1], fields[2], fields[3]))
        return rows

    async def name_status(self, sha: str) -> list[str]:
        """``M\tpath`` lines of a commit against its first parent (trees only, no blobs)."""
        out = await self._run(
            ["show", "--no-renames", "--name-status", "--format=", "--first-parent",
             _full_sha(sha), "--"],
            time_limit=TIME_LIMIT,
        )  # fmt: skip
        return [line for line in out.decode(errors="replace").splitlines() if line]

    async def count(self, head: str, exclude: str) -> int:
        out = await self._run(
            ["rev-list", "--count", _full_sha(head), f"^{_full_sha(exclude)}", "--"],
            time_limit=TIME_LIMIT,
        )
        return int(out.decode().strip() or 0)


def _checked(pattern: re.Pattern[str], value: str, what: str) -> str:
    if not pattern.fullmatch(value):
        raise GitError(f"invalid {what}: {value[:40]!r}")
    return value


def _full_sha(sha: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise GitError(f"not a full commit SHA: {sha[:40]!r}")
    return sha
