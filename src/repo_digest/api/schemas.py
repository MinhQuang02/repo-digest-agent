"""Request and response bodies of the HTTP API.

Descriptions and examples here are what the interactive docs (``/docs``) show.
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from repo_digest.monitor.settings import ALERT_OPTIONS, MAX_WATCH_RULES, WATCH_TYPES
from repo_digest.storage.models import ImportModel

_OPTIONS = "; ".join(
    f"`{kind}`: {', '.join(f'`{o}`' for o in options)}" for kind, options in ALERT_OPTIONS.items()
)
ALERTS_DESCRIPTION = (
    f"Instant alerts, all `off` by default; only the kinds given change. {_OPTIONS}"
    ". `release`: `stable` skips pre-releases. `tag`: `changes` is deleted or moved tags, "
    "`all` adds new ones. `ci`: `failures` when the default branch turns red, `changes` also "
    "when it turns green again. `security`: the lowest severity told (`all` includes low). "
    "`watch`: pull requests matching the watch rules."
)


class SubscriptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_url: str = Field(
        description="A GitHub repository the server's token can read, public or private: "
        "`https://github.com/owner/name` or `owner/name`.",
        examples=["https://github.com/sgl-project/sglang"],
    )
    cron: str = Field(
        description="Five-field cron expression. Minute and hour must be single numbers: "
        "at most one digest per local day (`0 8 * * *`, `30 17 * * 1-5`).",
        examples=["0 8 * * *"],
    )
    timezone: str = Field(
        description="IANA time zone the cron expression is read in.",
        examples=["Asia/Ho_Chi_Minh"],
    )
    telegram_chat_id: int = Field(
        description="The Telegram group the digests go to (negative for groups). Add the bot "
        "to the group first: the API checks it can post there.",
        examples=[-1001234567890],
    )
    telegram_thread_id: int | None = Field(
        default=None, description="Forum topic id, for groups with topics; optional."
    )
    import_model: ImportModel | None = Field(
        default=None,
        description="Model that writes the project guide during the import; defaults to the "
        "server's `IMPORT_MODEL_DEFAULT` (`glm`).",
    )


class WatchRuleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(
        description=f"One of {', '.join(f'`{t}`' for t in WATCH_TYPES)}: a changed path (glob; "
        "`**` across directories), a label, an author's login, or a keyword of the title or "
        "description.",
        examples=["path"],
    )
    value: str = Field(examples=["src/auth/**"])


class SubscriptionPatch(BaseModel):
    """Only the fields that are present change; `telegram_thread_id: null` clears it."""

    model_config = ConfigDict(extra="forbid")

    cron: str | None = Field(default=None, description="New cron expression (same rules).")
    timezone: str | None = Field(default=None, description="New IANA time zone.")
    telegram_chat_id: int | None = Field(
        default=None, description="Move the digests to another group (the bot must be in it)."
    )
    telegram_thread_id: int | None = Field(
        default=None, description="Forum topic id; `null` clears it."
    )
    alerts: dict[str, str] | None = Field(
        default=None, description=ALERTS_DESCRIPTION, examples=[{"ci": "changes", "release": "all"}]
    )
    watch: list[WatchRuleIn] | None = Field(
        default=None,
        description=f"Watch rules for pull requests (replaces the list; at most "
        f"{MAX_WATCH_RULES}). An opened or merged pull request matching one is an alert when "
        "`alerts.watch` is `on`.",
    )


class RebaselineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ImportModel | None = Field(
        default=None, description="Model that writes the new guide; defaults to the import model."
    )


class CheckpointOut(BaseModel):
    seq: int = Field(description="0 is the import; each delivered digest adds one.")
    sha: str = Field(description="Commit of the default branch the digests have covered up to.")
    acked_at: datetime


class RunOut(BaseModel):
    kind: str = Field(
        description="`import`, `sync`, `digest`, `rebaseline` or `guide_update` (after a "
        "digest is delivered, the project guide catches up)."
    )
    result: str | None = Field(description="`ok`, `skipped` or `failed`; null while running.")
    started_at: datetime
    finished_at: datetime | None
    error: str | None = Field(description="Why the run failed, if it did.")


class SubscriptionOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": 7,
                    "repo": "sgl-project/sglang",
                    "repo_url": "https://github.com/sgl-project/sglang",
                    "default_branch": "main",
                    "telegram_chat_id": -1001234567890,
                    "telegram_thread_id": None,
                    "cron": "0 15 * * *",
                    "timezone": "Asia/Ho_Chi_Minh",
                    "import_model": "glm",
                    "status": "active",
                    "status_reason": None,
                    "next_run_at": "2026-10-17T08:00:00Z",
                    "last_checkpoint": {
                        "seq": 1,
                        "sha": "3420baea8c7a4812b6a35aebd33d9946fad475f7",
                        "acked_at": "2026-10-16T08:07:12Z",
                    },
                    "last_run": {
                        "kind": "digest",
                        "result": "ok",
                        "started_at": "2026-10-16T08:00:05Z",
                        "finished_at": "2026-10-16T08:21:40Z",
                        "error": None,
                    },
                    "created_at": "2026-10-16T04:29:50Z",
                }
            ]
        }
    )

    id: int
    repo: str = Field(description="`owner/name`, following renames.")
    repo_url: str
    default_branch: str = Field(description="The only branch that is tracked.")
    telegram_chat_id: int
    telegram_thread_id: int | None
    cron: str
    timezone: str
    import_model: str
    status: str = Field(
        description="`importing` (first import running; cron times are skipped), `active`, "
        "`paused` (bot removed or repository gone; resumes by itself), `failed` (import "
        "failed; see `status_reason`, then `POST …/retry`)."
    )
    status_reason: str | None
    next_run_at: datetime | None = Field(description="Next digest (UTC); null until active.")
    last_checkpoint: CheckpointOut | None
    last_run: RunOut | None = Field(description="The latest job run of any kind.")
    private: bool = Field(default=False, description="The repository is private (ADR 0024).")
    alerts: dict[str, str] = Field(
        default_factory=dict, description="Every alert kind with its option (ADR 0025)."
    )
    watch: list[WatchRuleIn] = Field(default_factory=list, description="Watch rules.")
    ci: dict[str, Any] | None = Field(
        default=None,
        description="The default branch's CI as the last sync read it: `state` (`passing`, "
        "`failing`, `pending`, `none`, `unavailable`), `sha`, `failing` checks, `checked_at`.",
    )
    security: dict[str, Any] | None = Field(
        default=None,
        description="Open security alerts by source and severity, and the sources the token "
        "cannot read; present while security alerts are on.",
    )
    created_at: datetime


class JobOut(BaseModel):
    id: int
    kind: str = Field(description="`digest`, `rebaseline` or `import`.")
    state: str = Field(description="`queued` until the worker picks it up (within a minute).")
    scheduled_at: datetime


class ErrorOut(BaseModel):
    detail: str = Field(description="What was wrong, in plain words.")
