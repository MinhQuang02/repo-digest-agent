"""Workspaces: repository snapshots that the sandbox's tools read (architecture §6.6).

A workspace is ``git archive`` of one SHA, extracted under the workspaces
directory that the sandbox mounts read-only, and deleted when the run ends.
Symbolic links from the repository are replaced by small text files naming their
target, so no reader (the sandbox, the preprocessing, the path checks) can be
led outside the snapshot.
"""

import asyncio
import os
import shutil
from pathlib import Path

from repo_digest.gitmirror.mirror import Mirror


async def create_workspace(mirror: Mirror, sha: str, path: Path) -> Path:
    await asyncio.to_thread(shutil.rmtree, path, True)
    await mirror.snapshot(sha, path)
    await asyncio.to_thread(neutralize_symlinks, path)
    return path


def neutralize_symlinks(root: Path) -> int:
    """Replace every symbolic link under ``root`` by a text file; returns how many."""
    replaced = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        directory = Path(dirpath)
        for name in [*dirnames, *filenames]:
            link = directory / name
            if link.is_symlink():
                target = link.readlink()
                link.unlink()
                link.write_text(f"[symbolic link to {target}]\n")
                replaced += 1
        dirnames[:] = [d for d in dirnames if (directory / d).is_dir()]
    return replaced


async def remove_workspace(path: Path) -> None:
    await asyncio.to_thread(shutil.rmtree, path, True)
