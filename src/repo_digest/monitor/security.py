"""Security alerts (ADR 0025).

Four sources, each read only when the group turned security alerts on: Dependabot,
code scanning and secret scanning alerts (open ones, newest first), which the token
can read only with the matching permission and only where the repository enabled
them, and the security advisories the repository published (readable by anyone for
a public repository). A source GitHub refuses (403: disabled on the repository, or a
token without the permission) or does not have (404) is reported as unavailable, with
GitHub's own reason when it gave one, never as an error of the sync.

New means created after the previous check (minus a few minutes of clock skew); the
first check after security alerts are turned on is a baseline and reports nothing.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog

from repo_digest.github.client import GitHubClient, GitHubError, NotFoundError

log = structlog.get_logger(__name__)

SKEW = timedelta(minutes=10)
PAGE = 100
SOURCES = ("dependabot", "code_scanning", "secret_scanning", "advisory")
_PATHS = {
    "dependabot": ("dependabot/alerts", {"state": "open", "sort": "created", "direction": "desc"}),
    "code_scanning": (
        "code-scanning/alerts",
        {"state": "open", "sort": "created", "direction": "desc"},
    ),
    "secret_scanning": (
        "secret-scanning/alerts",
        {"state": "open", "sort": "created", "direction": "desc"},
    ),
    "advisory": (
        "security-advisories",
        {"state": "published", "sort": "published", "direction": "desc"},
    ),
}
_RULE_SEVERITY = {"error": "high", "warning": "medium", "note": "low"}
_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


@dataclass(frozen=True)
class SecurityAlert:
    source: str
    key: str  # number, or GHSA id for advisories
    severity: str  # low, medium, high, critical (unknown is low)
    title: str
    detail: str | None  # package, file or secret type
    url: str | None
    created_at: datetime | None


async def read_security(
    github: GitHubClient, owner: str, name: str
) -> tuple[list[SecurityAlert], dict[str, Any]]:
    """Every source's alerts (newest first) and a summary for the status commands."""
    alerts: list[SecurityAlert] = []
    open_counts: dict[str, dict[str, int]] = {}
    unavailable: dict[str, str] = {}
    for source in SOURCES:
        path, params = _PATHS[source]
        try:
            rows = await github.get_json(
                f"/repos/{owner}/{name}/{path}", params=params | {"per_page": PAGE}
            )
        except NotFoundError as exc:
            reason = exc.detail if exc.detail and exc.detail != "Not Found" else None
            unavailable[source] = reason or "not enabled or not visible"
            continue
        except GitHubError as exc:
            if exc.status in (401, 403):
                unavailable[source] = exc.detail or "disabled, or the token lacks the permission"
                continue
            log.warning("security.read_failed", source=source, error=str(exc))
            unavailable[source] = str(exc)
            continue
        found = [_alert(source, row) for row in rows if isinstance(row, dict)]
        alerts += found
        if source != "advisory":
            counts: dict[str, int] = {}
            for alert in found:
                counts[alert.severity] = counts.get(alert.severity, 0) + 1
            open_counts[source] = counts
    summary = {"open": open_counts, "unavailable": unavailable, "full_page": PAGE}
    return alerts, summary


def new_since(alerts: list[SecurityAlert], since: datetime) -> list[SecurityAlert]:
    """Alerts created since the previous check, the most severe first."""
    new = [a for a in alerts if a.created_at is not None and a.created_at > since - SKEW]
    return sorted(new, key=lambda a: _RANK.get(a.severity, len(_RANK)))


def _alert(source: str, row: dict[str, Any]) -> SecurityAlert:
    if source == "dependabot":
        advisory = row.get("security_advisory") or {}
        package = ((row.get("dependency") or {}).get("package")) or {}
        detail = package.get("name")
        if detail and package.get("ecosystem"):
            detail = f"{package['ecosystem']}: {detail}"
        return SecurityAlert(
            source, str(row.get("number")), _severity(advisory.get("severity")),
            str(advisory.get("summary") or advisory.get("ghsa_id") or "?"), detail,
            row.get("html_url"), _time(row.get("created_at")),
        )  # fmt: skip
    if source == "code_scanning":
        rule = row.get("rule") or {}
        level = rule.get("security_severity_level") or _RULE_SEVERITY.get(
            str(rule.get("severity")), "low"
        )
        location = ((row.get("most_recent_instance") or {}).get("location")) or {}
        return SecurityAlert(
            source, str(row.get("number")), _severity(level),
            str(rule.get("description") or rule.get("id") or "?"), location.get("path"),
            row.get("html_url"), _time(row.get("created_at")),
        )  # fmt: skip
    if source == "secret_scanning":
        return SecurityAlert(
            source, str(row.get("number")), "critical",
            str(row.get("secret_type_display_name") or row.get("secret_type") or "secret"), None,
            row.get("html_url"), _time(row.get("created_at")),
        )  # fmt: skip
    return SecurityAlert(
        source, str(row.get("ghsa_id")), _severity(row.get("severity")),
        str(row.get("summary") or row.get("ghsa_id") or "?"), row.get("ghsa_id"),
        row.get("html_url"), _time(row.get("published_at")),
    )  # fmt: skip


def _severity(value: Any) -> str:
    text = str(value or "").lower()
    if text == "moderate":  # GitHub's advisories say moderate for medium
        return "medium"
    return text if text in ("low", "medium", "high", "critical") else "low"


def _time(value: Any) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
