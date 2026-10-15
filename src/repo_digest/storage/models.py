"""SQLAlchemy models: every piece of structured state lives in Postgres (ADR 0003)."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Deterministic constraint names keep Alembic autogenerate diffs stable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class SubscriptionStatus(StrEnum):
    IMPORTING = "importing"
    ACTIVE = "active"
    FAILED = "failed"
    PAUSED = "paused"


class ImportModel(StrEnum):
    GLM = "glm"
    OPUS = "opus"


class JobKind(StrEnum):
    IMPORT = "import"
    SYNC = "sync"
    DIGEST = "digest"
    REBASELINE = "rebaseline"


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunResult(StrEnum):
    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"


def _values(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class Configuration(Base):
    """Application secrets and tunables, loaded at startup (ADR 0005)."""

    __tablename__ = "configuration"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Subscription(Base):
    """One (repository, Telegram chat) pair, independent of every other one."""

    __tablename__ = "subscriptions"
    __table_args__ = (
        UniqueConstraint("repo_id", "chat_id", name="uq_subscriptions_repo_chat"),
        CheckConstraint(f"status IN ({_values(SubscriptionStatus)})", name="status"),
        CheckConstraint(f"import_model IN ({_values(ImportModel)})", name="import_model"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    repo_owner: Mapped[str] = mapped_column(Text)
    repo_name: Mapped[str] = mapped_column(Text)
    repo_id: Mapped[int] = mapped_column(BigInteger)
    repo_node_id: Mapped[str] = mapped_column(Text)
    default_branch: Mapped[str] = mapped_column(Text)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    thread_id: Mapped[int | None] = mapped_column(BigInteger)
    cron: Mapped[str] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text)
    import_model: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default=SubscriptionStatus.IMPORTING)
    status_reason: Mapped[str | None] = mapped_column(Text)
    base_sha: Mapped[str | None] = mapped_column(Text)
    base_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    guide_sha: Mapped[str | None] = mapped_column(Text)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_digest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Job(Base):
    """Queued work, claimed with SELECT … FOR UPDATE SKIP LOCKED."""

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_values(JobKind)})", name="kind"),
        CheckConstraint(f"state IN ({_values(JobState)})", name="state"),
        Index("ix_jobs_due", "state", "scheduled_at"),
        # At most one running job per subscription: the per-subscription lock.
        Index(
            "uq_jobs_one_running_per_subscription",
            "subscription_id",
            unique=True,
            postgresql_where=text("state = 'running'"),
        ),
        # At most one queued job of each kind per subscription: enqueueing is idempotent.
        Index(
            "uq_jobs_one_queued_per_kind",
            "subscription_id",
            "kind",
            unique=True,
            postgresql_where=text("state = 'queued'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, default=JobState.QUEUED)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    locked_by: Mapped[str | None] = mapped_column(Text)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class Run(Base):
    """One execution of a job, kept for status reporting and metrics."""

    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_values(JobKind)})", name="kind"),
        CheckConstraint(f"result IS NULL OR result IN ({_values(RunResult)})", name="result"),
        Index("ix_runs_subscription_started", "subscription_id", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    job_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("jobs.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class Checkpoint(Base):
    """Acknowledged positions of the default branch; #0 is the import's base SHA."""

    __tablename__ = "checkpoints"
    __table_args__ = (UniqueConstraint("subscription_id", "seq", name="uq_checkpoints_seq"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    seq: Mapped[int] = mapped_column(Integer)
    sha: Mapped[str] = mapped_column(Text)
    tree: Mapped[str | None] = mapped_column(Text)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("runs.id", ondelete="SET NULL")
    )
    acked_at: Mapped[datetime] = _now()
