"""P0 survey: GitHub API facts for one repository, cross-checked with a mirror.

Needs GITHUB_TOKEN in the environment or in .env, and a mirror produced by
measure_mirror.py. Prints one JSON document.

    uv run python scripts/p0/survey_github.py sgl-project/sglang \
        --mirror data/p0/sglang/sglang.git --commits 300
"""

import argparse
import itertools
import json
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

API = "https://api.github.com"
BATCH = 25  # commits per GraphQL query

COMMIT_FIELDS = """
  oid additions deletions changedFilesIfAvailable parents(first: 3) { totalCount }
  associatedPullRequests(first: 5) {
    nodes { number baseRefName mergedAt mergeCommit { oid } commits { totalCount } }
  }
"""


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    github_token: SecretStr


class GitHub:
    def __init__(self, token: str) -> None:
        self.client = httpx.Client(
            base_url=API,
            timeout=60,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        self.rest_calls = 0
        self.graphql_cost = 0

    def get(self, url: str, **params: Any) -> httpx.Response:
        self.rest_calls += 1
        response = self.client.get(url, params=params or None)
        response.raise_for_status()
        return response

    def graphql(self, query: str, **variables: Any) -> dict[str, Any]:
        query = query.replace("RATE", "rateLimit { cost remaining }")
        response = self.client.post("/graphql", json={"query": query, "variables": variables})
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        if body.get("errors"):
            sys.exit(f"GraphQL errors: {body['errors']}")
        self.graphql_cost += body["data"]["rateLimit"]["cost"]
        return body["data"]  # type: ignore[no-any-return]


def git(mirror: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(mirror), *args], check=True, capture_output=True, text=True
    ).stdout


def classify(commit: dict[str, Any], default_branch: str) -> str:
    prs = [
        pr
        for pr in commit["associatedPullRequests"]["nodes"]
        if pr["mergedAt"] and pr["baseRefName"] == default_branch
    ]
    if not prs:
        return "direct_push"
    pr = next((p for p in prs if (p["mergeCommit"] or {}).get("oid") == commit["oid"]), None)
    if pr is None:
        return "rebase_merge_member"
    if commit["parents"]["totalCount"] > 1:
        return "merge_commit"
    return "squash" if pr["commits"]["totalCount"] > 1 else "squash_or_rebase_single_commit"


def merge_styles_and_stats(
    gh: GitHub, owner: str, name: str, mirror: Path, n: int
) -> dict[str, Any]:
    branch = gh.get(f"/repos/{owner}/{name}").json()["default_branch"]
    shas = git(mirror, "rev-list", "--first-parent", f"--max-count={n}", "HEAD").split()
    styles: Counter[str] = Counter()
    stat_mismatches: list[dict[str, Any]] = []
    unavailable = 0
    for start in range(0, len(shas), BATCH):
        chunk = shas[start : start + BATCH]
        aliases = "\n".join(
            f'c{i}: object(oid: "{sha}") {{ ... on Commit {{ {COMMIT_FIELDS} }} }}'
            for i, sha in enumerate(chunk)
        )
        data = gh.graphql(
            "query($o: String!, $n: String!) {"
            f" repository(owner: $o, name: $n) {{ {aliases} }} RATE }}",
            o=owner,
            n=name,
        )
        for i, sha in enumerate(chunk):
            commit = data["repository"][f"c{i}"]
            styles[classify(commit, branch)] += 1
            numstat = [
                r.split("\t")
                for r in git(mirror, "diff", "--numstat", "-M", f"{sha}^1", sha).splitlines()
                if r
            ]
            files = len(numstat)
            net = sum(int(a) - int(d) for a, d, *_ in numstat if a != "-")
            gh_files = commit["changedFilesIfAvailable"]
            if gh_files is None:
                unavailable += 1
            gh_net = commit["additions"] - commit["deletions"]
            if (gh_files is not None and gh_files != files) or gh_net != net:
                stat_mismatches.append(
                    {
                        "sha": sha,
                        "git_files": files,
                        "gh_files": gh_files,
                        "git_net": net,
                        "gh_net": gh_net,
                    }
                )
    return {
        "default_branch": branch,
        "first_parent_commits_checked": len(shas),
        "merge_styles": dict(styles),
        "diff_stat_mismatches": stat_mismatches,
        "changed_files_unavailable": unavailable,
    }


def pr_sizes(gh: GitHub, owner: str, name: str, days: int) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(days=days)
    sizes: list[tuple[int, int]] = []
    cursor = None
    while True:
        data = gh.graphql(
            """query($o: String!, $n: String!, $c: String) { repository(owner: $o, name: $n) {
                 pullRequests(states: MERGED, first: 100, after: $c,
                              orderBy: {field: UPDATED_AT, direction: DESC}) {
                   pageInfo { hasNextPage endCursor }
                   nodes { mergedAt updatedAt changedFiles additions deletions } } } RATE }""",
            o=owner,
            n=name,
            c=cursor,
        )
        page = data["repository"]["pullRequests"]
        for pr in page["nodes"]:
            if datetime.fromisoformat(pr["mergedAt"]) >= since:
                sizes.append((pr["changedFiles"], pr["additions"] + pr["deletions"]))
        oldest_update = (
            datetime.fromisoformat(page["nodes"][-1]["updatedAt"]) if page["nodes"] else since
        )
        if not page["pageInfo"]["hasNextPage"] or oldest_update < since:
            break
        cursor = page["pageInfo"]["endCursor"]
    files = sorted(s[0] for s in sizes)
    lines = sorted(s[1] for s in sizes)

    def pct(values: list[int], q: float) -> int:
        return values[min(len(values) - 1, int(q * len(values)))] if values else 0

    return {
        "window_days": days,
        "merged_prs": len(sizes),
        "files_changed": {q: pct(files, v) for q, v in (("p50", 0.5), ("p90", 0.9), ("p99", 0.99))}
        | {"max": max(files, default=0)},
        "lines_changed": {q: pct(lines, v) for q, v in (("p50", 0.5), ("p90", 0.9), ("p99", 0.99))}
        | {"max": max(lines, default=0)},
    }


def activity_history(gh: GitHub, owner: str, name: str, branch: str) -> dict[str, Any]:
    url: str | None = f"/repos/{owner}/{name}/activity"
    params: dict[str, Any] = {"ref": branch, "direction": "desc", "per_page": 100}
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    while url:
        response = gh.get(url, **params)
        events.extend(response.json())
        url, params = response.links.get("next", {}).get("url"), {}
    types = Counter(e["activity_type"] for e in events)
    broken = sum(
        1 for newer, older in itertools.pairwise(events) if newer["before"] != older["after"]
    )
    return {
        "events": len(events),
        "oldest": events[-1]["timestamp"] if events else None,
        "newest": events[0]["timestamp"] if events else None,
        "by_type": dict(types),
        "ref_chain_breaks": broken,
        "pages_seconds": round(time.monotonic() - started, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", help="owner/name")
    parser.add_argument("--mirror", type=Path, required=True)
    parser.add_argument("--commits", type=int, default=300)
    parser.add_argument("--pr-days", type=int, default=30)
    args = parser.parse_args()
    owner, name = args.repo.split("/")

    gh = GitHub(Env().github_token.get_secret_value())
    report: dict[str, Any] = {"repo": args.repo}
    report["commits"] = merge_styles_and_stats(gh, owner, name, args.mirror, args.commits)
    report["pull_requests"] = pr_sizes(gh, owner, name, args.pr_days)
    report["activity"] = activity_history(gh, owner, name, report["commits"]["default_branch"])
    report["releases"] = len(gh.get(f"/repos/{owner}/{name}/releases", per_page=100).json())
    report["tags"] = len(git(args.mirror, "ls-remote", "--tags", "origin").splitlines())
    report["cost"] = {"rest_calls": gh.rest_calls, "graphql_points": gh.graphql_cost}
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
