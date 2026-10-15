"""Request and response bodies of the HTTP API."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from repo_digest.storage.models import ImportModel


class SubscriptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_url: str = Field(examples=["https://github.com/sgl-project/sglang"])
    cron: str = Field(examples=["0 8 * * *"])
    timezone: str = Field(examples=["Asia/Ho_Chi_Minh"])
    telegram_chat_id: int = Field(examples=[-1001234567890])
    telegram_thread_id: int | None = Field(default=None, description="Forum topic, optional")
    import_model: ImportModel | None = Field(
        default=None, description="Defaults to the server's IMPORT_MODEL_DEFAULT"
    )


class SubscriptionPatch(BaseModel):
    """Only the fields that are present change; `telegram_thread_id: null` clears it."""

    model_config = ConfigDict(extra="forbid")

    cron: str | None = None
    timezone: str | None = None
    telegram_chat_id: int | None = None
    telegram_thread_id: int | None = None


class RebaselineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ImportModel | None = None


class CheckpointOut(BaseModel):
    seq: int
    sha: str
    acked_at: datetime


class RunOut(BaseModel):
    kind: str
    result: str | None
    started_at: datetime
    finished_at: datetime | None
    error: str | None


class SubscriptionOut(BaseModel):
    id: int
    repo: str
    repo_url: str
    default_branch: str
    telegram_chat_id: int
    telegram_thread_id: int | None
    cron: str
    timezone: str
    import_model: str
    status: str
    status_reason: str | None
    next_run_at: datetime | None
    last_checkpoint: CheckpointOut | None
    last_run: RunOut | None
    created_at: datetime


class JobOut(BaseModel):
    id: int
    kind: str
    state: str
    scheduled_at: datetime
