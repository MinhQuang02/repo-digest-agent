"""CI status of the default branch (ADR 0025).

GitHub's own rollup of a commit's checks and statuses (the green tick or red cross
on github.com) is read for the newest commits of the default branch. The newest
commit whose rollup has concluded gives the branch's state, so a HEAD whose checks
are still running keeps the previous answer. A state that could not be read (no
permission, GitHub down) never replaces a concluded one. Only a change between
``passing`` and ``failing`` is an event: a branch that stays red alerts once.
"""

from datetime import datetime
from typing import Any

from repo_digest.github.client import GitHubClient

PASSING, FAILING, PENDING = "passing", "failing", "pending"
NONE, UNAVAILABLE = "none", "unavailable"
CONCLUDED = (PASSING, FAILING)
_ROLLUP = {"SUCCESS": PASSING, "FAILURE": FAILING, "ERROR": FAILING}
_FAILED_RUNS = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "CANCELLED"}
_FAILED_STATUSES = {"FAILURE", "ERROR"}
MAX_FAILING = 5


async def read_ci(
    github: GitHubClient, owner: str, name: str, branch: str, *, now: datetime
) -> dict[str, Any]:
    return evaluate(await github.ci_rollups(owner, name, branch), now=now)


def evaluate(nodes: list[dict[str, Any]], *, now: datetime) -> dict[str, Any]:
    """The branch's state from its newest commits (newest first)."""
    checked_at = now.isoformat()
    head = str(nodes[0]["oid"]) if nodes else None
    with_rollup = [n for n in nodes if n.get("statusCheckRollup")]
    if not with_rollup:
        return {"state": NONE, "head": head, "checked_at": checked_at}
    for node in with_rollup:
        rollup = node["statusCheckRollup"]
        state = _ROLLUP.get(str(rollup.get("state")))
        if state is None:
            continue  # still running (PENDING) or waiting for a required check (EXPECTED)
        return {
            "state": state,
            "sha": str(node["oid"]),
            "at": node.get("committedDate"),
            "head": head,
            "failing": _failing(rollup) if state == FAILING else [],
            "checked_at": checked_at,
        }
    return {"state": PENDING, "head": head, "checked_at": checked_at}


def _failing(rollup: dict[str, Any]) -> list[dict[str, str | None]]:
    failing: list[dict[str, str | None]] = []
    for context in (rollup.get("contexts") or {}).get("nodes") or []:
        if not context:
            continue
        if context.get("__typename") == "CheckRun":
            if str(context.get("conclusion")) not in _FAILED_RUNS:
                continue
            suite = context.get("checkSuite") or {}
            workflow = ((suite.get("workflowRun") or {}).get("workflow") or {}).get("name")
            label = f"{workflow} / {context.get('name')}" if workflow else str(context.get("name"))
            failing.append({"name": label, "url": context.get("detailsUrl")})
        elif str(context.get("state")) in _FAILED_STATUSES:
            failing.append({"name": str(context.get("context")), "url": context.get("targetUrl")})
    return failing[:MAX_FAILING]


def kept(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """What to store: a pending or unreadable state keeps the last concluded one."""
    if (
        previous
        and previous.get("state") in CONCLUDED
        and current["state"]
        in (
            PENDING,
            UNAVAILABLE,
        )
    ):
        return previous | {
            "checked_at": current["checked_at"],
            "head": current.get("head") or previous.get("head"),
            "note": current["state"],
            **({"error": current["error"]} if current.get("error") else {}),
        }
    return current


def transition(previous: dict[str, Any] | None, current: dict[str, Any]) -> str | None:
    """``failed`` or ``recovered`` when the concluded state changed, else None."""
    before = (previous or {}).get("state")
    after = current.get("state")
    if before not in CONCLUDED or after not in CONCLUDED or before == after:
        return None
    return "failed" if after == FAILING else "recovered"
