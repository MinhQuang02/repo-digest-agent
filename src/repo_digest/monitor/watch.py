"""Pull requests that match the watch rules (ADR 0025).

The pull requests updated last are read in one GraphQL query; one is an event when
it was opened, or merged into the default branch, after the previous check (minus a
few minutes of clock skew) and matches at least one rule. The first check after
watch alerts are turned on is a baseline and reports nothing.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from repo_digest.github.client import GitHubClient
from repo_digest.monitor.settings import WatchRule, path_matches

SKEW = timedelta(minutes=10)
MAX_BODY = 5000


@dataclass(frozen=True)
class Pull:
    number: int
    title: str
    url: str
    body: str
    author: str | None
    labels: tuple[str, ...]
    files: tuple[str, ...]
    draft: bool
    created_at: datetime | None
    merged_at: datetime | None
    base: str | None


@dataclass(frozen=True)
class WatchEvent:
    pull: Pull
    event: str  # opened, merged
    rules: tuple[WatchRule, ...]


async def read_pulls(github: GitHubClient, owner: str, name: str) -> list[Pull]:
    return [_pull(node) for node in await github.recent_pulls(owner, name)]


def events(
    pulls: list[Pull], rules: list[WatchRule], *, since: datetime, branch: str
) -> list[WatchEvent]:
    found: list[WatchEvent] = []
    for pull in pulls:
        matched = tuple(rule for rule in rules if matches(rule, pull))
        if not matched:
            continue
        if pull.created_at is not None and pull.created_at > since - SKEW:
            found.append(WatchEvent(pull, "opened", matched))
        if pull.merged_at is not None and pull.merged_at > since - SKEW and pull.base == branch:
            found.append(WatchEvent(pull, "merged", matched))
    return found


def matches(rule: WatchRule, pull: Pull) -> bool:
    value = rule.value.lower()
    if rule.type == "path":
        return any(path_matches(rule.value, path) for path in pull.files)
    if rule.type == "label":
        return any(label.lower() == value for label in pull.labels)
    if rule.type == "author":
        return (pull.author or "").lower() == value
    return value in pull.title.lower() or value in pull.body.lower()


def _pull(node: dict[str, Any]) -> Pull:
    return Pull(
        number=int(node["number"]),
        title=str(node.get("title") or ""),
        url=str(node.get("url") or ""),
        body=str(node.get("body") or "")[:MAX_BODY],
        author=(node.get("author") or {}).get("login"),
        labels=tuple(str(n["name"]) for n in (node.get("labels") or {}).get("nodes") or [] if n),
        files=tuple(str(n["path"]) for n in (node.get("files") or {}).get("nodes") or [] if n),
        draft=bool(node.get("isDraft")),
        created_at=_time(node.get("createdAt")),
        merged_at=_time(node.get("mergedAt")),
        base=node.get("baseRefName"),
    )


def _time(value: Any) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
