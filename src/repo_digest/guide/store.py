"""Guide versions on disk: immutable files under ``guide/versions/`` (architecture §8)."""

import asyncio
from pathlib import Path


def version_file(subscription_dir: Path, sha: str) -> Path:
    """A new file for a version of ``sha``: ``<sha>.md``, then ``<sha>.2.md``, …"""
    versions = subscription_dir / "guide" / "versions"
    candidate = versions / f"{sha}.md"
    count = 1
    while candidate.exists():
        count += 1
        candidate = versions / f"{sha}.{count}.md"
    return candidate


async def write_version(subscription_dir: Path, sha: str, markdown: str) -> str:
    """Write a guide version once; returns its path relative to ``subscription_dir``."""

    def write() -> str:
        path = version_file(subscription_dir, sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(markdown)
        tmp.replace(path)
        path.chmod(0o444)
        return str(path.relative_to(subscription_dir))

    return await asyncio.to_thread(write)


def read_version(subscription_dir: Path, relative: str) -> str:
    return (subscription_dir / relative).read_text()
