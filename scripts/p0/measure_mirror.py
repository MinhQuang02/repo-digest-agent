"""P0 survey: cost of a blobless git mirror for one repository.

Clones the repository the way the worker will (ADR 0002), then measures size,
time and peak memory of the operations the worker depends on. Prints one JSON
document. Nothing outside --workdir is touched.

    uv run python scripts/p0/measure_mirror.py https://github.com/sgl-project/sglang \
        --workdir data/p0/sglang --diff-commits 200
"""

import argparse
import json
import os
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Settings the worker will use for clones and fetches (ADR 0002).
GIT_CONFIG = ["-c", "pack.threads=1", "-c", "gc.auto=0", "-c", "fetch.writeCommitGraph=true"]


def run(cmd: list[str], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run a command; return its stdout and wall-clock time."""
    started = time.monotonic()
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = proc.communicate()
    elapsed = time.monotonic() - started
    if proc.returncode != 0:
        sys.exit(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{stderr.decode()}")
    return {"stdout": stdout.decode(), "seconds": round(elapsed, 2)}


def peak_rss_mib() -> float:
    """Largest peak RSS of any child process so far (Linux reports KiB)."""
    return round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1)


def dir_size_mib(path: Path) -> float:
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink())
    return round(total / 1024 / 1024, 1)


def percentiles(values: list[int]) -> dict[str, Any]:
    if len(values) < 2:
        return {"values": values}
    qs = statistics.quantiles(values, n=100, method="inclusive")
    return {"p50": qs[49], "p90": qs[89], "p99": qs[98], "max": max(values), "n": len(values)}


def git(mirror: Path, *args: str) -> list[str]:
    return ["git", *GIT_CONFIG, "--git-dir", str(mirror), *args]


def history_stats(mirror: Path) -> dict[str, Any]:
    out = run(git(mirror, "log", "--first-parent", "--format=%H %P|%ct"))["stdout"].splitlines()
    now = datetime.now(UTC)
    first_parent, merges = 0, 0
    per_day: Counter[str] = Counter()
    for line in out:
        shas, ts = line.rsplit("|", 1)
        first_parent += 1
        if len(shas.split()) > 2:
            merges += 1
        when = datetime.fromtimestamp(int(ts), UTC)
        if now - when <= timedelta(days=90):
            per_day[when.date().isoformat()] += 1
    all_count = int(run(git(mirror, "rev-list", "--count", "HEAD"))["stdout"])
    days = [per_day.get((now - timedelta(days=d)).date().isoformat(), 0) for d in range(90)]
    return {
        "commits_total": all_count,
        "commits_first_parent": first_parent,
        "merge_commits_on_first_parent": merges,
        "first_parent_commits_per_day_last_90d": {
            "mean": round(statistics.mean(days), 1),
            "p90": statistics.quantiles(days, n=10)[8],
            "max": max(days),
        },
    }


def diff_stats(mirror: Path, commits: int) -> dict[str, Any]:
    """Diff the last N first-parent commits against their first parent."""
    shas = run(git(mirror, "rev-list", "--first-parent", f"--max-count={commits}", "HEAD"))
    shas_list = [s for s in shas["stdout"].split() if s]
    raw_seconds, numstat_seconds = 0.0, 0.0
    files, lines = [], []
    for sha in shas_list:
        # --raw needs only trees: no blob download.
        raw_seconds += run(git(mirror, "diff", "--raw", "--no-renames", f"{sha}^1", sha))["seconds"]
        # --numstat -M needs blobs: triggers lazy, batched blob fetches.
        result = run(git(mirror, "diff", "--numstat", "-M", f"{sha}^1", sha))
        numstat_seconds += result["seconds"]
        rows = [r for r in result["stdout"].splitlines() if r]
        files.append(len(rows))
        lines.append(
            sum(
                int(a) + int(d)
                for a, d, *_ in (r.split("\t") for r in rows)
                if a != "-" and d != "-"
            )
        )
    n = max(len(shas_list), 1)
    return {
        "commits_diffed": len(shas_list),
        "raw_seconds_per_commit": round(raw_seconds / n, 3),
        "numstat_with_lazy_fetch_seconds_per_commit": round(numstat_seconds / n, 3),
        "files_changed": percentiles(files),
        "lines_changed": percentiles(lines),
    }


def snapshot_stats(mirror: Path, workdir: Path) -> dict[str, Any]:
    """Materialise HEAD for the sandbox: batched checkout vs git archive."""
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(dir=workdir) as ws:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(ws) / ".index")}
        cmd = git(mirror, "--work-tree", ws, "read-tree", "-u", "--reset", "HEAD")
        results["checkout_seconds"] = run(cmd, env=env)["seconds"]
        Path(env["GIT_INDEX_FILE"]).unlink()
        results["snapshot_size_mib"] = dir_size_mib(Path(ws))
    with tempfile.TemporaryDirectory(dir=workdir) as ws:
        # All blobs of HEAD are now local, so this measures archive + extract only.
        archive = run(["sh", "-c", f"git --git-dir '{mirror}' archive HEAD | tar -x -C '{ws}'"])
        results["archive_extract_seconds_blobs_local"] = archive["seconds"]
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--diff-commits", type=int, default=200)
    args = parser.parse_args()

    args.workdir.mkdir(parents=True, exist_ok=True)
    mirror = args.workdir / (args.url.rstrip("/").rsplit("/", 1)[-1] + ".git")
    if mirror.exists():
        sys.exit(f"{mirror} already exists; pick an empty --workdir")

    report: dict[str, Any] = {"url": args.url, "git": run(["git", "--version"])["stdout"].strip()}
    clone = run(
        [
            "git", *GIT_CONFIG, "clone", "--bare", "--filter=blob:none", "--single-branch",
            "--no-tags", args.url, str(mirror),
        ]
    )  # fmt: skip
    report["clone"] = {
        "seconds": clone["seconds"],
        "size_mib": dir_size_mib(mirror),
        "peak_rss_mib": peak_rss_mib(),
    }
    graph = run(git(mirror, "commit-graph", "write", "--reachable"))
    report["commit_graph_write_seconds"] = graph["seconds"]
    report["rev_list_count_seconds"] = run(git(mirror, "rev-list", "--count", "HEAD"))["seconds"]
    report["ls_remote_seconds"] = run(["git", "ls-remote", args.url, "HEAD"])["seconds"]
    branch = run(git(mirror, "symbolic-ref", "--short", "HEAD"))["stdout"].strip()
    report["noop_fetch_seconds"] = run(git(mirror, "fetch", "origin", branch))["seconds"]
    report["history"] = history_stats(mirror)
    report["diffs"] = diff_stats(mirror, args.diff_commits)
    report["size_after_diffs_mib"] = dir_size_mib(mirror)
    report["snapshot"] = snapshot_stats(mirror, args.workdir)
    report["size_after_snapshot_mib"] = dir_size_mib(mirror)
    report["peak_rss_mib"] = peak_rss_mib()
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
