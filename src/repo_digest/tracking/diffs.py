"""Commit diffs from the mirror (architecture §6.3).

Each commit is diffed against its first parent with ``git diff --raw --numstat
-M``: status, renames, submodule pointers and line counts, without any file-count
ceiling. The blobs of a whole batch of commits are fetched in one request first,
then every diff runs locally.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from repo_digest.gitmirror.mirror import ZERO_OID, CommitInfo, FileChange, Mirror
from repo_digest.tracking import noise

BATCH = 100  # commits whose blobs are fetched together
PATCH_LIMIT = 200_000  # characters of patch stored for a commit that left the branch


@dataclass
class CommitDiffData:
    info: CommitInfo
    files: list[dict[str, Any]]
    patch: str | None = None

    @property
    def file_count(self) -> int:
        return len(self.files)

    @property
    def additions(self) -> int:
        return sum(f["additions"] or 0 for f in self.files)

    @property
    def deletions(self) -> int:
        return sum(f["deletions"] or 0 for f in self.files)


async def compute_diffs(
    mirror: Mirror, shas: Sequence[str], *, max_bytes: int, with_patch: bool = False
) -> list[CommitDiffData]:
    """Diffs of ``shas`` (in their order), each against its first parent."""
    results = []
    for start in range(0, len(shas), BATCH):
        results += await _batch(mirror, shas[start : start + BATCH], max_bytes, with_patch)
    return results


async def _batch(
    mirror: Mirror, shas: Sequence[str], max_bytes: int, with_patch: bool
) -> list[CommitDiffData]:
    infos = await mirror.commits(shas)
    missing = [sha for sha in shas if sha not in infos]
    if missing:
        raise ValueError(f"commits not in the mirror: {', '.join(missing[:3])}")

    # 1. Blobs both sides of every changed file need, from the trees alone.
    wanted: set[str] = set()
    trees: list[str] = []
    for sha in shas:
        parent = _first_parent(infos[sha])
        for change in await mirror.raw_changes(parent, sha):
            if not change.is_submodule:
                wanted.update({change.old_blob, change.new_blob} - {ZERO_OID})
        trees.append(f"{sha}^{{tree}}")
        if parent:
            trees.append(f"{parent}^{{tree}}")
    await mirror.prefetch_trees(trees, wanted)

    # 2. Local diffs with rename detection and line counts, then classification.
    results = []
    for sha in shas:
        info = infos[sha]
        parent = _first_parent(info)
        changes = await mirror.changes(parent, sha)
        attributes = await mirror.attributes(
            sha, [c.raw.path for c in changes], noise.LINGUIST_ATTRIBUTES
        )
        sizes = await mirror.blob_sizes(c.raw.new_blob for c in changes if not c.raw.is_submodule)
        files = [_file(c, attributes, sizes, max_bytes) for c in changes]
        patch = None
        if with_patch:
            paths = [f["path"] for f in files if not f["noise"]]
            patch = (await mirror.patch(parent, sha, paths))[:PATCH_LIMIT] if paths else ""
        results.append(CommitDiffData(info=info, files=files, patch=patch))
    return results


def _first_parent(info: CommitInfo) -> str | None:
    return info.parents[0] if info.parents else None


def _file(
    change: FileChange, attributes: dict[str, set[str]], sizes: dict[str, int], max_bytes: int
) -> dict[str, Any]:
    raw = change.raw
    submodule = (
        {"old": raw.old_blob if raw.old_blob != ZERO_OID else None,
         "new": raw.new_blob if raw.new_blob != ZERO_OID else None}
        if raw.is_submodule
        else None
    )  # fmt: skip
    reason = None
    if not raw.is_submodule:
        reason = noise.classify(
            raw.path,
            attributes=attributes.get(raw.path, ()),
            binary=change.additions is None,
            size=sizes.get(raw.new_blob),
            max_bytes=max_bytes,
        )
    return {
        "path": raw.path,
        "old_path": raw.old_path,
        "status": raw.status,
        "additions": change.additions,
        "deletions": change.deletions,
        "submodule": submodule,
        "noise": reason,
    }
