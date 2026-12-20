"""Per-subscription git mirrors (ADR 0002).

A mirror is a bare, blobless, single-branch clone without tags. Git answers
history, ancestry, diffs, attributes and snapshots; blobs are downloaded only
when a diff or a snapshot needs them, and then in one request per batch instead
of one round trip per commit. The load on the VM is bounded by process-wide
limits on concurrent clones and fetches, low CPU and I/O priority, small pack
memory settings and no automatic garbage collection.

Git processes untrusted data. Mirrors are bare (no checkout, no hooks, no
submodules), user and system git configuration is ignored, and only the
protocols given to ``Mirror`` (HTTPS in production) are allowed.

A token (private repositories, ADR 0024) reaches git only through its environment,
as an HTTP header for github.com: never in the URL, the mirror's configuration, the
command line or an error message.
"""

import asyncio
import base64
import os
import re
import secrets
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZERO_OID = "0" * 40
# Revisions and refs passed to git come from GitHub; they are checked so that no
# value can be taken for an option.
_SHA = re.compile(r"[0-9a-f]{40}")
_REV = re.compile(r"\^?[0-9a-f]{40}(?:\^\{tree\})?")
_REF = re.compile(r"refs/digest/[A-Za-z0-9/_.-]+")
GITLINK_MODE = "160000"
MIRROR_CONFIG = {
    "gc.auto": "0",
    "maintenance.auto": "false",
    "fetch.writeCommitGraph": "true",
    "pack.threads": "1",
    "pack.windowMemory": "64m",
    "core.packedGitLimit": "128m",
    "core.hooksPath": "/dev/null",
}
_PREFETCH_CHUNK = 2000
_LOW_PRIORITY = (
    ["nice", "-n", "10", "ionice", "-c3"] if shutil.which("ionice") and shutil.which("nice") else []
)


class GitError(Exception):
    """A git command failed. The message names the command and git's last error line."""


class ObjectUnavailableError(GitError):
    """The remote refused to serve an object by SHA (for example a force-pushed commit)."""


class DiskSpaceError(GitError):
    """Not enough free disk space to clone a mirror; retried later."""


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    parents: tuple[str, ...]
    tree: str
    author_name: str
    author_email: str
    authored_at: datetime
    committed_at: datetime
    subject: str


@dataclass(frozen=True)
class RawChange:
    """One entry of ``git diff --raw``: modes and blob ids of both sides."""

    status: str  # A, M, D, R, T (renames carry a score: R086 -> "R")
    path: str
    old_path: str | None
    old_mode: str
    new_mode: str
    old_blob: str
    new_blob: str

    @property
    def is_submodule(self) -> bool:
        return GITLINK_MODE in (self.old_mode, self.new_mode)


@dataclass(frozen=True)
class FileChange:
    """A changed file with its line counts (``None`` for binary files)."""

    raw: RawChange
    additions: int | None
    deletions: int | None


def auth_env(token: str) -> dict[str, str]:
    """Git configuration from the environment: the token as basic auth for github.com."""
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credentials}",
    }


class GitLimits:
    """Process-wide limits on concurrent clones and fetches (ADR 0002, item 3)."""

    def __init__(self, clones: int = 1, fetches: int = 2) -> None:
        self.clones = asyncio.Semaphore(clones)
        self.fetches = asyncio.Semaphore(fetches)


class Mirror:
    def __init__(
        self,
        path: Path,
        url: str,
        limits: GitLimits,
        *,
        protocols: str = "https",
        min_free_bytes: int = 0,
        token: str | None = None,
    ) -> None:
        self.path = path
        self.url = url
        self.limits = limits
        self.min_free_bytes = min_free_bytes
        self._env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(path.parent),
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": protocols,
        }
        if token:
            self._env |= auth_env(token)

    def exists(self) -> bool:
        return (self.path / "HEAD").is_file()

    # Clone and fetch

    async def clone(self, branch: str) -> None:
        """Clone into a temporary directory, then move it into place."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(self.path.parent).free
        if free < self.min_free_bytes:
            raise DiskSpaceError(
                f"only {free // 2**20} MiB free, need {self.min_free_bytes // 2**20} MiB to clone"
            )
        tmp = self.path.with_name(f"{self.path.name}.tmp-{secrets.token_hex(4)}")
        config = [arg for key, value in MIRROR_CONFIG.items() for arg in ("-c", f"{key}={value}")]
        try:
            async with self.limits.clones:
                await self._run(
                    ["clone", "--quiet", "--bare", "--filter=blob:none", "--single-branch",
                     "--no-tags", "--branch", branch, *config, self.url, str(tmp)],
                    git_dir=None,
                    time_limit=3600,
                )  # fmt: skip
            await self._run(["commit-graph", "write", "--reachable"], git_dir=tmp)
            if self.path.exists():
                shutil.rmtree(self.path)
            tmp.rename(self.path)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
        log.info("mirror.cloned", path=str(self.path))

    async def ensure_url(self) -> None:
        """Point ``origin`` at the current URL (the repository may have been renamed)."""
        code, out, _ = await self._exec(["config", "remote.origin.url"])
        if code != 0 or out.decode().strip() != self.url:
            await self._run(["config", "remote.origin.url", self.url])

    async def fetch(self, sha: str, ref: str) -> None:
        """Fetch one commit by SHA (with its history and trees) and point ``ref`` at it."""
        _check(_SHA, sha)
        _check(_REF, ref)
        async with self.limits.fetches:
            try:
                await self._run(
                    ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                     "--recurse-submodules=no", "--filter=blob:none", "origin", f"+{sha}:{ref}"],
                    time_limit=1800,
                )  # fmt: skip
            except GitError as exc:
                text = str(exc).lower()
                if "not our ref" in text or "remote error" in text or "couldn't find" in text:
                    raise ObjectUnavailableError(f"remote refused to serve {sha}") from None
                raise

    async def missing_blobs(self, trees: Iterable[str]) -> set[str]:
        """Blobs reachable from ``trees`` (tree-ish: ``<commit>^{tree}``) not present locally.

        ``rev-list --missing=print`` never fetches. (``cat-file`` cannot be used: with
        lazy fetching disabled it dies on the first missing object.)
        """
        tips = [_check(_REV, tip) for tip in dict.fromkeys(trees)]
        if not tips:
            return set()
        out = await self._run(
            ["rev-list", "--objects", "--no-object-names", "--missing=print", "--stdin"],
            stdin="\n".join(tips).encode() + b"\n",
        )
        return {line[1:] for line in out.decode().splitlines() if line.startswith("?")}

    async def prefetch_trees(
        self, trees: Iterable[str], wanted: Iterable[str] | None = None
    ) -> int:
        """Download the missing blobs of ``trees`` (only those in ``wanted`` if given)."""
        missing = await self.missing_blobs(trees)
        if wanted is not None:
            missing &= set(wanted)
        return await self.prefetch(sorted(missing))

    async def prefetch(self, missing: Sequence[str]) -> int:
        """Download blobs known to be missing, in as few requests as possible."""
        for oid in missing:
            _check(_SHA, oid)
        for start in range(0, len(missing), _PREFETCH_CHUNK):
            chunk = missing[start : start + _PREFETCH_CHUNK]
            async with self.limits.fetches:
                await self._run(
                    ["-c", "fetch.negotiationAlgorithm=noop", "fetch", "--quiet", "--no-tags",
                     "--no-write-fetch-head", "--recurse-submodules=no", "--filter=blob:none",
                     "--stdin", "origin"],
                    stdin="\n".join(chunk).encode() + b"\n",
                    time_limit=1800,
                )  # fmt: skip
        return len(missing)

    # Refs and history

    async def update_ref(self, ref: str, sha: str) -> None:
        await self._run(["update-ref", _check(_REF, ref), _check(_SHA, sha)])

    async def has_commit(self, sha: str) -> bool:
        if not _SHA.fullmatch(sha):
            return False
        code, _, _ = await self._exec(
            ["cat-file", "-e", f"{sha}^{{commit}}"], env={"GIT_NO_LAZY_FETCH": "1"}
        )
        return code == 0

    async def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        code, _, error = await self._exec(
            ["merge-base", "--is-ancestor", _check(_SHA, ancestor), _check(_SHA, descendant)]
        )
        if code in (0, 1):
            return code == 0
        raise GitError(f"git merge-base failed: {error}")

    async def rev_list(self, *revs: str, first_parent: bool = False) -> list[str]:
        """Commits of ``revs`` (``a``, ``^b``), oldest first in topological order."""
        args = ["rev-list", "--topo-order", "--reverse"]
        if first_parent:
            args.append("--first-parent")
        out = await self._run([*args, *(_check(_REV, rev) for rev in revs), "--"])
        return out.decode().split()

    async def commits(self, shas: Sequence[str]) -> dict[str, CommitInfo]:
        if not shas:
            return {}
        for sha in shas:
            _check(_SHA, sha)
        out = await self._run(
            ["log", "--no-walk=unsorted", "--stdin",
             "--format=%H%x1f%P%x1f%T%x1f%an%x1f%ae%x1f%aI%x1f%cI%x1f%s%x1e"],
            stdin="\n".join(shas).encode() + b"\n",
        )  # fmt: skip
        result = {}
        for record in out.decode(errors="replace").split("\x1e"):
            fields = record.strip("\n").split("\x1f")
            if len(fields) != 8:
                continue
            sha, parents, tree, name, email, authored, committed, subject = fields
            result[sha] = CommitInfo(
                sha=sha,
                parents=tuple(parents.split()),
                tree=tree,
                author_name=name,
                author_email=email,
                authored_at=datetime.fromisoformat(authored),
                committed_at=datetime.fromisoformat(committed),
                subject=subject,
            )
        return result

    # Diffs

    async def raw_changes(self, base: str | None, head: str) -> list[RawChange]:
        """Changed entries without rename detection: needs trees only, no blobs."""
        out = await self._run(
            [
                "diff-tree",
                "-r",
                "-z",
                "--raw",
                "--no-abbrev",
                "--no-renames",
                _check(_SHA, base or EMPTY_TREE),
                _check(_SHA, head),
            ]
        )
        return _parse_raw(out)

    async def changes(self, base: str | None, head: str) -> list[FileChange]:
        """Changed files with renames (``-M``) and line counts; blobs must be present."""
        left, head = _check(_SHA, base or EMPTY_TREE), _check(_SHA, head)
        raw = _parse_raw(await self._run(["diff", "-z", "--raw", "--no-abbrev", "-M", left, head]))
        numstat = _parse_numstat(await self._run(["diff", "-z", "--numstat", "-M", left, head]))
        if len(raw) != len(numstat):
            raise GitError("git diff --raw and --numstat disagree on the file list")
        changes = []
        for entry, (path, additions, deletions) in zip(raw, numstat, strict=True):
            if path != entry.path:
                raise GitError(f"git diff output out of order at {path!r}")
            changes.append(FileChange(entry, additions, deletions))
        return changes

    async def patch(
        self, base: str | None, head: str, paths: Sequence[str] = (), *, context: int = 3
    ) -> str:
        out = await self._run(
            ["diff", "-M", "--no-color", "--no-ext-diff", f"--unified={context}",
             _check(_SHA, base or EMPTY_TREE), _check(_SHA, head), "--", *paths]
        )  # fmt: skip
        return out.decode(errors="replace")

    async def attributes(
        self, commit: str, paths: Sequence[str], names: Sequence[str]
    ) -> dict[str, set[str]]:
        """Attributes in ``names`` that are set for each path, as of ``commit``."""
        if not paths:
            return {}
        out = await self._run(
            ["check-attr", f"--source={_check(_SHA, commit)}", "-z", "--stdin", *names],
            stdin=b"\0".join(_encode(path) for path in paths) + b"\0",
        )
        fields = out.split(b"\0")
        result: dict[str, set[str]] = {}
        for i in range(0, len(fields) - 2, 3):
            path, name, value = (_decode(field) for field in fields[i : i + 3])
            if value in ("set", "true"):
                result.setdefault(path, set()).add(name)
        return result

    async def blob_sizes(self, oids: Iterable[str]) -> dict[str, int]:
        """Sizes of blobs; call after prefetching (missing blobs are fetched one by one)."""
        wanted = list(dict.fromkeys(oid for oid in oids if oid != ZERO_OID))
        if not wanted:
            return {}
        out = await self._run(
            ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            stdin="\n".join(wanted).encode() + b"\n",
        )
        sizes = {}
        for line in out.decode().splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1] == "blob":
                sizes[parts[0]] = int(parts[2])
        return sizes

    async def message(self, sha: str) -> str:
        """The full commit message."""
        out = await self._run(["log", "-1", "--format=%B", _check(_SHA, sha), "--"])
        return out.decode(errors="replace").strip()

    async def first_parent_log(self, sha: str, limit: int) -> list[str]:
        """``YYYY-MM-DD subject`` of the latest first-parent commits up to ``sha``."""
        out = await self._run(
            ["log", "--first-parent", f"-n{limit}", "--format=%as %s", _check(_SHA, sha), "--"]
        )
        return out.decode(errors="replace").splitlines()

    async def changed_paths(self, sha: str, days: int) -> list[str]:
        """Paths changed by first-parent commits of the last ``days`` (trees only, no blobs)."""
        out = await self._run(
            ["log", "--first-parent", f"--since={days}.days", "--name-only", "--format=",
             _check(_SHA, sha), "--"],
            time_limit=300,
        )  # fmt: skip
        return [line for line in _decode(out).splitlines() if line]

    async def remote_tags(self) -> dict[str, tuple[str, str]]:
        """``git ls-remote --tags``: name -> (object SHA, peeled commit SHA)."""
        out = await self._run(["ls-remote", "--tags", "origin"], time_limit=120)
        objects: dict[str, str] = {}
        peeled: dict[str, str] = {}
        for line in out.decode().splitlines():
            sha, _, ref = line.partition("\t")
            name = ref.removeprefix("refs/tags/")
            if name.endswith("^{}"):
                peeled[name[:-3]] = sha
            else:
                objects[name] = sha
        return {name: (sha, peeled.get(name, sha)) for name, sha in objects.items()}

    # Snapshots

    async def snapshot(self, sha: str, dest: Path) -> None:
        """Extract the tree of ``sha`` into ``dest`` (architecture §6.6)."""
        _check(_SHA, sha)
        await self.prefetch_trees([f"{sha}^{{tree}}"])
        await asyncio.to_thread(dest.mkdir, parents=True, exist_ok=True)
        read_fd, write_fd = os.pipe()
        try:
            archive = await asyncio.create_subprocess_exec(
                *_LOW_PRIORITY, "git", f"--git-dir={self.path}", "archive", "--format=tar", sha,
                stdout=write_fd, stderr=asyncio.subprocess.PIPE, env=self._env,
            )  # fmt: skip
            tar = await asyncio.create_subprocess_exec(
                "tar", "-x", "--no-same-owner", "--no-same-permissions", "-C", str(dest),
                stdin=read_fd, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
        finally:
            os.close(read_fd)
            os.close(write_fd)
        _, archive_err = await archive.communicate()
        _, tar_err = await tar.communicate()
        if archive.returncode or tar.returncode:
            detail = (archive_err or tar_err).decode(errors="replace").strip().splitlines()
            raise GitError(f"snapshot failed: {detail[-1] if detail else 'unknown error'}")

    # Process handling

    async def _run(
        self,
        args: list[str],
        *,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
        git_dir: Path | str | None = "",
        time_limit: float = 600,
    ) -> bytes:
        code, out, error = await self._exec(
            args, stdin=stdin, env=env, git_dir=git_dir, time_limit=time_limit
        )
        if code != 0:
            name = args[2] if args[0] == "-c" else args[0]
            raise GitError(f"git {name} failed: {error}")
        return out

    async def _exec(
        self,
        args: list[str],
        *,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
        git_dir: Path | str | None = "",
        time_limit: float = 600,
    ) -> tuple[int, bytes, str]:
        """Run git; returns the exit code, stdout and the last line of stderr."""
        location = self.path if git_dir == "" else git_dir
        command = ["git", *([f"--git-dir={location}"] if location else []), *args]
        process = await asyncio.create_subprocess_exec(
            *_LOW_PRIORITY,
            *command,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env | (env or {}),
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(stdin), time_limit)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise GitError(f"git {args[0]} timed out after {int(time_limit)} s") from None
        lines = stderr.decode(errors="replace").strip().splitlines()
        return process.returncode or 0, stdout, lines[-1] if lines else ""


def _check(pattern: re.Pattern[str], value: str) -> str:
    if not pattern.fullmatch(value):
        raise GitError(f"refusing unexpected git argument {value[:60]!r}")
    return value


def _encode(path: str) -> bytes:
    return path.encode(errors="surrogateescape")


def _decode(raw: bytes) -> str:
    """Paths keep undecodable bytes (surrogate escapes), so they round-trip to git."""
    return raw.decode(errors="surrogateescape")


def _parse_raw(out: bytes) -> list[RawChange]:
    fields = _decode(out).split("\0")
    changes = []
    i = 0
    while i < len(fields) and fields[i].startswith(":"):
        old_mode, new_mode, old_blob, new_blob, status = fields[i][1:].split(" ")
        kind = status[0]
        if kind in ("R", "C"):
            old_path, path = fields[i + 1], fields[i + 2]
            i += 3
        else:
            old_path, path = None, fields[i + 1]
            i += 2
        changes.append(RawChange(kind, path, old_path, old_mode, new_mode, old_blob, new_blob))
    return changes


def _parse_numstat(out: bytes) -> list[tuple[str, int | None, int | None]]:
    fields = _decode(out).split("\0")
    entries = []
    i = 0
    while i < len(fields) and fields[i]:
        additions, deletions, path = fields[i].split("\t", 2)
        if path == "":  # rename: old and new paths follow
            path = fields[i + 2]
            i += 3
        else:
            i += 1
        binary = additions == "-"
        entries.append(
            (path, None if binary else int(additions), None if binary else int(deletions))
        )
    return entries
