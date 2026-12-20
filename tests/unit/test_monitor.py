"""Alert settings, watch rules, CI evaluation and alert texts (ADR 0025)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from repo_digest.monitor import ci
from repo_digest.monitor.security import SecurityAlert, new_since
from repo_digest.monitor.settings import (
    SettingsError,
    WatchRule,
    checked_rules,
    merged,
    next_option,
    option,
    parse_rule,
    path_matches,
    severity_allowed,
)
from repo_digest.monitor.watch import Pull, events
from repo_digest.telegram import messages
from repo_digest.telegram.render import DigestView, render

NOW = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
REPO = "sgl-project/sglang"


def test_every_kind_is_off_until_set_and_buttons_cycle() -> None:
    assert option({}, "ci") == "off"
    assert option({"ci": "loud"}, "ci") == "off"  # unknown values read as off
    cycle = []
    settings: dict[str, str] = {}
    for _ in range(4):
        settings = merged(settings, {"ci": next_option(settings, "ci")})
        cycle.append(option(settings, "ci"))
    assert cycle == ["failures", "changes", "off", "failures"]


def test_merged_settings_keep_only_kinds_that_are_on_and_reject_unknown_values() -> None:
    assert merged({"ci": "changes", "tag": "all"}, {"tag": "off", "release": "stable"}) == {
        "ci": "changes",
        "release": "stable",
    }
    with pytest.raises(SettingsError, match="ci cannot be 'loud'"):
        merged({}, {"ci": "loud"})
    with pytest.raises(SettingsError, match="unknown alert kind 'fire'"):
        merged({}, {"fire": "on"})


@pytest.mark.parametrize(
    ("chosen", "allowed"),
    [
        ("critical", {"critical"}),
        ("high", {"high", "critical"}),
        ("medium", {"medium", "high", "critical"}),
        ("all", {"low", "medium", "high", "critical"}),
        ("off", set()),
    ],
)
def test_security_threshold(chosen: str, allowed: set[str]) -> None:
    passed = {s for s in ("low", "medium", "high", "critical") if
              severity_allowed({"security": chosen}, s)}  # fmt: skip
    assert passed == allowed


def test_new_security_alerts_come_most_severe_first() -> None:
    def alert(key: str, severity: str, minutes_ago: int) -> SecurityAlert:
        created = NOW - timedelta(minutes=minutes_ago)
        return SecurityAlert("dependabot", key, severity, key, None, None, created)

    found = [alert("a", "medium", 1), alert("b", "critical", 2), alert("old", "critical", 120),
             alert("c", "low", 3), alert("d", "high", 4)]  # fmt: skip
    assert [a.key for a in new_since(found, NOW - timedelta(hours=1))] == ["b", "d", "a", "c"]


def test_rules_are_parsed_cleaned_and_limited() -> None:
    assert parse_rule("path:/src/auth/**") == WatchRule("path", "src/auth/**")
    assert parse_rule("author:@Alice") == WatchRule("author", "Alice")
    assert parse_rule("keyword:breaking   change").value == "breaking change"
    with pytest.raises(SettingsError, match="not a rule"):
        parse_rule("colour:red")
    with pytest.raises(SettingsError, match="needs a value"):
        parse_rule("label:")
    assert checked_rules(
        [{"type": "label", "value": "Bug"}, {"type": "label", "value": "bug"}]
    ) == [{"type": "label", "value": "Bug"}]
    with pytest.raises(SettingsError, match="at most 20"):
        checked_rules({"type": "label", "value": f"l{i}"} for i in range(21))


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("src/auth/**", "src/auth/login.py", True),
        ("src/auth/**", "src/auth/deep/a/b.py", True),
        ("src/auth/**", "src/authz/a.py", False),
        ("src/auth", "src/auth/login.py", True),  # a plain path covers what is under it
        ("src/auth", "src/auth", True),
        ("*.md", "README.md", True),
        ("*.md", "docs/README.md", False),
        ("**/*.md", "docs/README.md", True),
        ("**/*.md", "README.md", True),
        ("docs/?.txt", "docs/a.txt", True),
        ("Cargo.toml", "Cargo.toml.bak", False),
    ],
)
def test_path_globs(pattern: str, path: str, matches: bool) -> None:
    assert path_matches(pattern, path) is matches


def pull(**fields: Any) -> Pull:
    values: dict[str, Any] = {
        "number": 1, "title": "Fix login", "url": f"https://github.com/{REPO}/pull/1",
        "body": "", "author": "alice", "labels": (), "files": (), "draft": False,
        "created_at": NOW, "merged_at": None, "base": "main",
    } | fields  # fmt: skip
    return Pull(**values)


def test_watch_events_are_opened_or_merged_pull_requests_that_match() -> None:
    rules = [WatchRule("path", "src/auth/**"), WatchRule("keyword", "BREAKING")]
    since = NOW - timedelta(hours=1)
    found = events(
        [
            pull(number=1, files=("src/auth/a.py",)),
            pull(number=2, body="this is a breaking change", created_at=NOW - timedelta(days=2),
                 merged_at=NOW),
            pull(number=3, files=("src/auth/a.py",), created_at=NOW - timedelta(days=2)),
            pull(number=4, files=("docs/a.md",)),
            pull(number=5, title="breaking", created_at=NOW - timedelta(days=2), merged_at=NOW,
                 base="release-1.0"),
        ],
        rules,
        since=since,
        branch="main",
    )  # fmt: skip
    assert [(e.pull.number, e.event, [r.text for r in e.rules]) for e in found] == [
        (1, "opened", ["path:src/auth/**"]),
        (2, "merged", ["keyword:BREAKING"]),
    ]


def rollup(state: str, failing: tuple[str, ...] = ()) -> dict[str, Any]:
    suite = {"workflowRun": {"workflow": {"name": "CI"}}}
    nodes: list[dict[str, Any]] = [
        {"__typename": "CheckRun", "name": n, "conclusion": "FAILURE", "checkSuite": suite}
        for n in failing
    ]
    nodes.append({"__typename": "StatusContext", "context": "ci/legacy", "state": "SUCCESS"})
    return {"state": state, "contexts": {"nodes": nodes}}


def test_ci_state_is_the_newest_concluded_rollup() -> None:
    assert ci.evaluate([], now=NOW)["state"] == "none"
    assert ci.evaluate([{"oid": "a", "statusCheckRollup": None}], now=NOW)["state"] == "none"
    nodes: list[dict[str, Any]] = [
        {"oid": "c", "statusCheckRollup": rollup("PENDING")},
        {"oid": "b", "statusCheckRollup": None},
        {"oid": "a", "statusCheckRollup": rollup("FAILURE", ("tests", "lint"))},
    ]
    state = ci.evaluate(nodes, now=NOW)
    assert (state["state"], state["sha"], state["head"]) == ("failing", "a", "c")
    assert [f["name"] for f in state["failing"]] == ["CI / tests", "CI / lint"]
    pending = ci.evaluate(nodes[:2], now=NOW)
    assert pending["state"] == "pending"


def test_only_a_change_between_passing_and_failing_is_an_event() -> None:
    passing = {"state": "passing", "sha": "a"}
    failing = {"state": "failing", "sha": "b"}
    assert ci.transition(None, failing) is None  # the first read is a baseline
    assert ci.transition(passing, failing) == "failed"
    assert ci.transition(failing, {"state": "failing", "sha": "c"}) is None
    assert ci.transition(failing, passing) == "recovered"
    assert ci.transition({"state": "none"}, failing) is None
    kept = ci.kept(failing, {"state": "unavailable", "checked_at": "now", "error": "403"})
    assert (kept["state"], kept["sha"], kept["note"]) == ("failing", "b", "unavailable")
    assert ci.kept(failing, {"state": "none", "checked_at": "now"})["state"] == "none"


def test_alert_texts_escape_and_link_only_into_the_repository() -> None:
    line = messages.alert_security(
        REPO, "code_scanning", "high", "<script>", "src/db.py", "https://evil.example/x"
    )
    assert "&lt;script&gt;" in line
    assert "evil.example" not in line
    watch = messages.alert_watch(
        REPO, 7, "Fix <b>", f"https://github.com/{REPO}/pull/7", "bob", "merged", ["label:x"]
    )
    assert f'<a href="https://github.com/{REPO}/pull/7">#7</a> vừa merge của bob' in watch
    assert "Fix &lt;b&gt;" in watch
    many = messages.alert_message(REPO, [f"line {i}" for i in range(15)])
    assert many.count("\n• line") == 12
    assert "… và 3 cảnh báo khác" in many


def test_a_red_default_branch_shows_in_the_digest() -> None:
    sha = "a" * 40
    view = DigestView(
        repo=REPO, date="20/12/2026", branch="main", changes=0, commits=0, compare_url=None,
        ci_failing_sha=sha, ci_failing=["CI / tests"],
    )  # fmt: skip
    [text] = render(view)
    assert (
        f'❌ <b>CI nhánh main đang đỏ</b> ở <a href="https://github.com/{REPO}/commit/{sha}">'
        "<code>aaaaaaa</code></a>: CI / tests"
    ) in text
