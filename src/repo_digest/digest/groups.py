"""What the digest's agents and the renderer know about one change group.

Built from the collection report (group keys, styles, ranges) and the stored
commit diffs and pull-request facts, so every attempt of a digest sees the same
groups, whatever happened on GitHub since.
"""

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from repo_digest.storage.models import CommitDiff, CommitFacts
from repo_digest.telegram.render import Link

PR_BODY_LIMIT = 3000
FILES_SHOWN = 150


@dataclass
class ChangeGroup:
    key: str
    style: str  # squash, rebase, merge, direct
    commits: list[str]
    base: str | None
    head: str | None
    prefilter: str | None  # ci or tests: counted, never analysed
    pull_request: dict[str, Any] | None = None
    subjects: dict[str, str] = field(default_factory=dict)  # sha -> subject
    files: list[dict[str, Any]] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0

    @property
    def last(self) -> str:
        return self.head or self.commits[-1]

    def links(self, repo: str) -> tuple[Link, ...]:
        if self.pull_request:
            number = self.pull_request["number"]
            return (Link(f"#{number}", f"https://github.com/{repo}/pull/{number}"),)
        return tuple(
            Link(sha[:7], f"https://github.com/{repo}/commit/{sha}") for sha in self.commits[:3]
        )

    def describe(self) -> str:
        """The group as the analysis prompt presents it."""
        lines = [f"Change group `{self.key}` ({self.style} merge)."]
        pr = self.pull_request
        if pr:
            lines.append(f"Pull request #{pr['number']}: {pr['title']}")
            if pr.get("labels"):
                lines.append("Labels: " + ", ".join(pr["labels"]))
            body = (pr.get("body") or "").strip()
            if body:
                lines.append("Description:\n" + body[:PR_BODY_LIMIT])
        lines.append(f"Commits ({len(self.commits)}):")
        lines += [f"- {sha[:10]} {self.subjects.get(sha, '')}" for sha in self.commits[:40]]
        lines.append(f"Files changed ({len(self.files)}, +{self.additions} -{self.deletions}):")
        for f in self.files[:FILES_SHOWN]:
            counts = "binary" if f["additions"] is None else f"+{f['additions']} -{f['deletions']}"
            noise = f", {f['noise']}: content not shown" if f.get("noise") else ""
            old = f" (from {f['old_path']})" if f.get("old_path") else ""
            lines.append(f"- {f['path']}{old} [{f['status']}, {counts}{noise}]")
        if len(self.files) > FILES_SHOWN:
            lines.append(f"- … and {len(self.files) - FILES_SHOWN} more files")
        return "\n".join(lines)


async def load_groups(
    sessions: async_sessionmaker[AsyncSession], subscription_id: int, report: dict[str, Any]
) -> list[ChangeGroup]:
    summaries = report.get("groups", [])
    shas = [sha for g in summaries for sha in g["commits"]]
    async with sessions() as session:
        diffs = {
            row.sha: row
            for row in await session.scalars(
                select(CommitDiff).where(
                    CommitDiff.subscription_id == subscription_id, CommitDiff.sha.in_(shas)
                )
            )
        }
        facts = {
            row.sha: row
            for row in await session.scalars(
                select(CommitFacts).where(
                    CommitFacts.subscription_id == subscription_id, CommitFacts.sha.in_(shas)
                )
            )
        }
    groups = []
    for summary in summaries:
        commits = list(summary["commits"])
        pr = None
        if summary.get("pr"):
            number = summary["pr"]["number"]
            for sha in reversed(commits):
                pr = next(
                    (p for p in (facts[sha].pull_requests if sha in facts else [])
                     if p["number"] == number),
                    None,
                )  # fmt: skip
                if pr:
                    break
            pr = pr or dict(summary["pr"])
        group = ChangeGroup(
            key=summary["key"],
            style=summary["style"],
            commits=commits,
            base=summary.get("base"),
            head=summary.get("head"),
            prefilter=summary.get("prefilter"),
            pull_request=pr,
            subjects={sha: diffs[sha].subject for sha in commits if sha in diffs},
        )
        # Files: the group diff for single-diff styles, otherwise every commit's files.
        if group.style in ("squash", "merge") and group.head in diffs:
            group.files = list(diffs[group.head].files)
        else:
            merged: dict[str, dict[str, Any]] = {}
            for sha in commits:
                for f in diffs[sha].files if sha in diffs else []:
                    entry = merged.setdefault(f["path"], dict(f))
                    if entry is not f and f["additions"] is not None:
                        entry["additions"] = (entry["additions"] or 0) + f["additions"]
                        entry["deletions"] = (entry["deletions"] or 0) + (f["deletions"] or 0)
            group.files = list(merged.values())
        group.additions = sum(f["additions"] or 0 for f in group.files)
        group.deletions = sum(f["deletions"] or 0 for f in group.files)
        groups.append(group)
    return groups
