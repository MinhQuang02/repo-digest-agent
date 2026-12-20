"""Instant alert settings and watch rules (ADR 0025).

Every kind of alert is off until an admin turns it on. A kind has a short list of
options, in the order the group's settings button cycles through them; the first
is always ``off``. Stored settings hold only the kinds that are on.

A watch rule names what makes a pull request worth an alert: a changed path (a glob:
``*`` within a directory, ``**`` across directories, a plain path also matches what
is under it), a label, an author or a keyword of its title or description.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

OFF = "off"
ALERT_OPTIONS: dict[str, tuple[str, ...]] = {
    "release": (OFF, "stable", "all"),
    "tag": (OFF, "changes", "all"),
    "force_push": (OFF, "on"),
    "ci": (OFF, "failures", "changes"),
    "security": (OFF, "critical", "high", "medium", "all"),
    "watch": (OFF, "on"),
}
SEVERITIES = ("low", "medium", "high", "critical")
_SEVERITY_FLOOR = {"critical": "critical", "high": "high", "medium": "medium", "all": "low"}

WATCH_TYPES = ("path", "label", "author", "keyword")
MAX_WATCH_RULES = 20
MAX_RULE_LENGTH = 100


class SettingsError(ValueError):
    """Settings or a rule that cannot be stored; the message says why."""


def option(alerts: Mapping[str, Any], kind: str) -> str:
    """The option ``kind`` is set to (``off`` when unset or unknown)."""
    value = alerts.get(kind)
    return value if isinstance(value, str) and value in ALERT_OPTIONS.get(kind, ()) else OFF


def next_option(alerts: Mapping[str, Any], kind: str) -> str:
    """The option after the current one (the settings button's next state)."""
    choices = ALERT_OPTIONS[kind]
    return choices[(choices.index(option(alerts, kind)) + 1) % len(choices)]


def merged(current: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, str]:
    """``current`` with ``changes`` applied; only the kinds that are on are kept."""
    result = {kind: option(current, kind) for kind in ALERT_OPTIONS}
    for kind, value in changes.items():
        if kind not in ALERT_OPTIONS:
            raise SettingsError(f"unknown alert kind {kind!r}; known: {', '.join(ALERT_OPTIONS)}")
        if value not in ALERT_OPTIONS[kind]:
            raise SettingsError(
                f"{kind} cannot be {value!r}; choose one of {', '.join(ALERT_OPTIONS[kind])}"
            )
        result[kind] = value
    return {kind: value for kind, value in result.items() if value != OFF}


def any_on(alerts: Mapping[str, Any]) -> bool:
    return any(option(alerts, kind) != OFF for kind in ALERT_OPTIONS)


def severity_allowed(alerts: Mapping[str, Any], severity: str) -> bool:
    """Whether a security alert of ``severity`` passes the group's threshold."""
    chosen = option(alerts, "security")
    if chosen == OFF:
        return False
    rank = SEVERITIES.index(severity) if severity in SEVERITIES else 0
    return rank >= SEVERITIES.index(_SEVERITY_FLOOR[chosen])


# Watch rules


@dataclass(frozen=True)
class WatchRule:
    type: str
    value: str

    @property
    def text(self) -> str:
        return f"{self.type}:{self.value}"

    def as_dict(self) -> dict[str, str]:
        return {"type": self.type, "value": self.value}


def parse_rule(text: str) -> WatchRule:
    """``path:src/auth/**``, ``label:security``, ``author:alice``, ``keyword:breaking``."""
    kind, sep, value = text.strip().partition(":")
    kind = kind.strip().lower()
    if not sep or kind not in WATCH_TYPES:
        raise SettingsError(
            f"{text!r} is not a rule; write type:value with type one of {', '.join(WATCH_TYPES)}"
        )
    return checked_rule(kind, value)


def checked_rule(kind: str, value: str) -> WatchRule:
    if kind not in WATCH_TYPES:
        raise SettingsError(f"unknown rule type {kind!r}; known: {', '.join(WATCH_TYPES)}")
    value = " ".join(value.split())
    if kind == "author":
        value = value.lstrip("@")
    if kind == "path":
        value = value.lstrip("/").removeprefix("./")
    if not value:
        raise SettingsError(f"the {kind} rule needs a value")
    if len(value) > MAX_RULE_LENGTH:
        raise SettingsError(f"a rule value has at most {MAX_RULE_LENGTH} characters")
    return WatchRule(kind, value)


def checked_rules(rules: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Rules as stored: valid, without duplicates, at most ``MAX_WATCH_RULES``."""
    result: list[WatchRule] = []
    for raw in rules:
        rule = checked_rule(str(raw.get("type", "")).lower(), str(raw.get("value", "")))
        if not any(r.type == rule.type and r.value.lower() == rule.value.lower() for r in result):
            result.append(rule)
    if len(result) > MAX_WATCH_RULES:
        raise SettingsError(f"at most {MAX_WATCH_RULES} watch rules per repository")
    return [rule.as_dict() for rule in result]


def rules_of(stored: Iterable[Mapping[str, Any]]) -> list[WatchRule]:
    return [
        WatchRule(str(r["type"]), str(r["value"]))
        for r in stored
        if r.get("type") in WATCH_TYPES and r.get("value")
    ]


def path_matches(pattern: str, path: str) -> bool:
    return _glob(pattern.rstrip("/")).fullmatch(path) is not None


@lru_cache(maxsize=256)
def _glob(pattern: str) -> re.Pattern[str]:
    out = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        out.append("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char))
        i += 1
    if not any(c in pattern for c in "*?"):
        out.append("(?:/.*)?")  # a plain path matches itself and everything under it
    return re.compile("".join(out))
