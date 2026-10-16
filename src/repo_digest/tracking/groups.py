"""Pull-request grouping (architecture §6.3 and §6.4).

The first-parent chain of the default branch is walked from the checkpoint to
HEAD. Each mainline commit opens or extends a group:

- a merge commit: its pull request (or the merge itself) with the commits it
  brought in; group diff = the merge against its first parent;
- a squash or single-commit merge: its pull request; group diff = the commit
  against its first parent;
- consecutive commits of one pull request (rebase merge): that pull request;
  group diff = parent of the first commit → the last commit;
- no pull request: the single "direct push" group; diffs per commit.

Every new commit must end up in exactly one group; the rest is reported as
uncovered (a cross-check, architecture §7).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DIRECT = "direct"


@dataclass
class Group:
    key: str
    style: str  # merge, squash, rebase, direct
    pull_request: dict[str, Any] | None
    commits: list[str] = field(default_factory=list)
    base: str | None = None  # group diff: base..head (None for direct pushes)
    head: str | None = None

    def summary(self) -> dict[str, Any]:
        pr = self.pull_request
        return {
            "key": self.key,
            "style": self.style,
            "pr": {"number": pr["number"], "title": pr["title"], "url": pr["url"]} if pr else None,
            "commits": self.commits,
            "base": self.base,
            "head": self.head,
        }


def build_groups(
    added: Sequence[str],
    mainline: Sequence[str],
    parents: Mapping[str, Sequence[str]],
    pull_requests: Mapping[str, Sequence[dict[str, Any]]],
    side_commits: Mapping[str, Sequence[str]],
) -> tuple[list[Group], list[str]]:
    """Groups of the new commits and the commits no group covers.

    ``added`` and ``mainline`` (first-parent chain) are oldest first;
    ``side_commits`` maps each mainline merge to the commits it brought in.
    """
    added_set = set(added)
    groups: list[Group] = []
    direct: Group | None = None
    keys: dict[str, int] = {}

    def new_group(key: str, style: str, pr: dict[str, Any] | None) -> Group:
        count = keys[key] = keys.get(key, 0) + 1
        group = Group(key if count == 1 else f"{key}#{count}", style, pr)
        groups.append(group)
        return group

    for sha in mainline:
        commit_parents = list(parents.get(sha, ()))
        prs = list(pull_requests.get(sha, ()))
        if len(commit_parents) >= 2:
            pr = _merged_by(prs, sha) or _first_pr(side_commits.get(sha, ()), pull_requests)
            group = new_group(f"pr-{pr['number']}" if pr else f"merge-{sha[:12]}", "merge", pr)
            group.commits = [c for c in side_commits.get(sha, ()) if c in added_set] + [sha]
            group.base, group.head = commit_parents[0], sha
            continue
        pr = _merged_by(prs, sha) or (prs[0] if prs else None)
        if pr is None:
            if direct is None:
                direct = new_group(DIRECT, "direct", None)
            direct.commits.append(sha)
            continue
        last = groups[-1] if groups else None
        if (
            last is not None
            and last.pull_request is not None
            and last.pull_request["number"] == pr["number"]
            and last.style in ("squash", "rebase")
            and commit_parents[:1] == [last.head]
        ):
            last.commits.append(sha)
            last.style, last.head = "rebase", sha
            continue
        group = new_group(f"pr-{pr['number']}", "squash", pr)
        group.commits = [sha]
        group.base, group.head = (commit_parents[0] if commit_parents else None), sha

    covered = [sha for group in groups for sha in group.commits]
    uncovered = [sha for sha in added if sha not in set(covered)]
    return groups, uncovered


def duplicated_commits(groups: Sequence[Group]) -> list[str]:
    seen: set[str] = set()
    duplicates = []
    for group in groups:
        for sha in group.commits:
            if sha in seen:
                duplicates.append(sha)
            seen.add(sha)
    return duplicates


def _merged_by(prs: Sequence[dict[str, Any]], sha: str) -> dict[str, Any] | None:
    return next((pr for pr in prs if pr.get("merge_commit") == sha), None)


def _first_pr(
    commits: Sequence[str], pull_requests: Mapping[str, Sequence[dict[str, Any]]]
) -> dict[str, Any] | None:
    for sha in commits:
        if prs := pull_requests.get(sha):
            return prs[0]
    return None
