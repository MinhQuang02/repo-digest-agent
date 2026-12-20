"""SQLAlchemy models: every piece of structured state lives in Postgres (ADR 0003)."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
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


class AlertKind(StrEnum):
    """Instant alerts (ADR 0025): what a subscription can be told about between digests."""

    RELEASE = "release"
    TAG = "tag"
    FORCE_PUSH = "force_push"
    CI = "ci"
    SECURITY = "security"
    WATCH = "watch"


class AlertState(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    EXPIRED = "expired"  # Telegram refused it for a day


class JobKind(StrEnum):
    IMPORT = "import"
    SYNC = "sync"
    DIGEST = "digest"
    REBASELINE = "rebaseline"
    GUIDE_UPDATE = "guide_update"  # after an acknowledged digest (ADR 0018)


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DigestStatus(StrEnum):
    COLLECTING = "collecting"  # pending fixed; analyses and composition in progress
    RENDERED = "rendered"  # messages stored in deliveries; sending in progress
    ACKED = "acked"  # every message sent, checkpoint advanced
    ABANDONED = "abandoned"  # superseded before it was rendered


class RunResult(StrEnum):
    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"


class QuestionState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    ANSWERED = "answered"
    TIMED_OUT = "timed_out"  # no answer within CHAT_ANSWER_TIMEOUT_SECONDS
    FAILED = "failed"  # the agent failed, or the model did not answer
    REFUSED = "refused"  # the group's queue was full ("busy")
    STALE = "stale"  # too old when processing started (after an outage)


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
    # The current guide (ADR 0009: it describes guide_sha, which may lag the checkpoint).
    guide_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("guide_versions.id", ondelete="SET NULL", use_alter=True)
    )
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_digest_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Last HEAD fetched into the mirror by a sync, and when it was read (§7, invariant 1).
    head_sha: Mapped[str | None] = mapped_column(Text)
    head_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Workspace of the last synced HEAD that the chat agent reads (ADR 0017):
    # {"name", "sha", "created_at"}; written by the worker only.
    live_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Followed with the GitHub token's access (ADR 0024); refreshed by every sync.
    private: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    # Instant alerts (ADR 0025), all off by default: {kind: option}, set through the API.
    alerts: Mapped[dict[str, str]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    # Watch rules for pull requests: [{"type": "path"|"label"|"author"|"keyword", "value"}].
    watch: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), default=list
    )
    # What the worker's monitors last saw: {"ci": {...}, "security": {...}, "refs_at",
    # "security_at", "watch_at"}; written by the worker only.
    monitor: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Alert(Base):
    """One line of an instant alert (ADR 0025); ``key`` keeps it from being sent twice."""

    __tablename__ = "alerts"
    __table_args__ = (
        UniqueConstraint("subscription_id", "key", name="uq_alerts_key"),
        CheckConstraint(f"kind IN ({_values(AlertKind)})", name="kind"),
        CheckConstraint(f"state IN ({_values(AlertState)})", name="state"),
        Index(
            "ix_alerts_pending",
            "subscription_id",
            postgresql_where=text("state = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(Text)
    key: Mapped[str] = mapped_column(Text)
    line: Mapped[str] = mapped_column(Text)  # Telegram HTML, built by code
    state: Mapped[str] = mapped_column(Text, default=AlertState.PENDING)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[int | None] = mapped_column(BigInteger)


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


class ActivityEvent(Base):
    """One event of the default branch from the Activity API (pushes, force-pushes, merges)."""

    __tablename__ = "activity_events"
    __table_args__ = (
        UniqueConstraint("subscription_id", "event_id", name="uq_activity_events_event"),
        Index("ix_activity_events_subscription_time", "subscription_id", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    event_id: Mapped[int] = mapped_column(BigInteger)
    activity_type: Mapped[str] = mapped_column(Text)
    ref: Mapped[str] = mapped_column(Text)
    before: Mapped[str] = mapped_column(Text)
    after: Mapped[str] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Same (before, after) as an earlier event: GitHub sometimes records a push twice.
    duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    # Force-pushes: commits that left the branch (diffs stored); null until processed.
    removed_commits: Mapped[list[str] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()


class CommitDiff(Base):
    """A commit and its diff against its first parent; immutable once computed."""

    __tablename__ = "commit_diffs"

    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE"), primary_key=True
    )
    sha: Mapped[str] = mapped_column(Text, primary_key=True)
    parents: Mapped[list[str]] = mapped_column(JSONB, default=list)
    tree: Mapped[str] = mapped_column(Text)
    author_name: Mapped[str] = mapped_column(Text)
    author_email: Mapped[str] = mapped_column(Text)
    authored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    committed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    subject: Mapped[str] = mapped_column(Text)
    # [{path, old_path, status, additions, deletions, submodule, noise}], see tracking.diffs
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    file_count: Mapped[int] = mapped_column(Integer)
    additions: Mapped[int] = mapped_column(Integer)
    deletions: Mapped[int] = mapped_column(Integer)
    # Unified diff of the non-noise files, stored only for commits that left the
    # branch (force-pushes): GitHub may garbage-collect them (architecture §6.2).
    patch: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, default="git")  # git, or api when git failed
    computed_at: Mapped[datetime] = _now()


class CommitFacts(Base):
    """GitHub's statistics of a commit and the pull requests that merged it."""

    __tablename__ = "commit_prs"

    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE"), primary_key=True
    )
    sha: Mapped[str] = mapped_column(Text, primary_key=True)
    additions: Mapped[int] = mapped_column(Integer)
    deletions: Mapped[int] = mapped_column(Integer)
    changed_files: Mapped[int | None] = mapped_column(Integer)
    pull_requests: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    fetched_at: Mapped[datetime] = _now()


class TagSnapshot(Base):
    """The repository's tags when they last changed, with the changes against the previous one."""

    __tablename__ = "tag_snapshots"
    __table_args__ = (Index("ix_tag_snapshots_subscription_taken", "subscription_id", "taken_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    tags: Mapped[dict[str, Any]] = mapped_column(JSONB)  # name -> {sha, commit}
    changes: Mapped[dict[str, Any]] = mapped_column(JSONB)  # new, deleted, moved
    baseline: Mapped[bool] = mapped_column(Boolean, default=False)


class Release(Base):
    """A GitHub release as first seen; ``baseline`` ones existed before the subscription."""

    __tablename__ = "releases"

    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE"), primary_key=True
    )
    release_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tag_name: Mapped[str] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    draft: Mapped[bool] = mapped_column(Boolean)
    prerelease: Mapped[bool] = mapped_column(Boolean)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    baseline: Mapped[bool] = mapped_column(Boolean, default=False)


class GuideVersion(Base):
    """An immutable guide version: the file it is stored in and how it was built."""

    __tablename__ = "guide_versions"
    __table_args__ = (Index("ix_guide_versions_subscription", "subscription_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    sha: Mapped[str] = mapped_column(Text)
    path: Mapped[str] = mapped_column(Text)  # relative to the subscription's data directory
    model: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)  # import, rebaseline, update
    tokens: Mapped[int] = mapped_column(Integer)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = _now()


class Digest(Base):
    """One digest from a checkpoint to a fixed ``pending`` HEAD, across job attempts (ADR 0007)."""

    __tablename__ = "digests"
    __table_args__ = (
        CheckConstraint(f"status IN ({_values(DigestStatus)})", name="status"),
        Index("ix_digests_subscription_created", "subscription_id", "created_at"),
        # At most one digest in progress per subscription.
        Index(
            "uq_digests_one_open_per_subscription",
            "subscription_id",
            unique=True,
            postgresql_where=text("status IN ('collecting', 'rendered')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    job_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("jobs.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(Text, default=DigestStatus.COLLECTING)
    from_seq: Mapped[int | None] = mapped_column(Integer)  # checkpoint the range starts at
    from_sha: Mapped[str] = mapped_column(Text)
    # pending = {sha, tree, observed_at}: what the ack will write, never re-read (§7).
    pending_sha: Mapped[str] = mapped_column(Text)
    pending_tree: Mapped[str] = mapped_column(Text)
    pending_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str | None] = mapped_column(Text)  # notable, quiet, empty
    report: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)  # collection
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # composition output
    created_at: Mapped[datetime] = _now()
    rendered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GroupAnalysis(Base):
    """The analysis of one pull-request group (map step); reused by retries."""

    __tablename__ = "group_analyses"
    __table_args__ = (
        UniqueConstraint("digest_id", "group_key", name="uq_group_analyses_group"),
        Index("ix_group_analyses_lookup", "subscription_id", "group_key", "group_head"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    digest_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("digests.id", ondelete="CASCADE"))
    group_key: Mapped[str] = mapped_column(Text)
    group_head: Mapped[str] = mapped_column(Text)  # last commit of the group
    analysis: Mapped[dict[str, Any]] = mapped_column(JSONB)
    model: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class Delivery(Base):
    """A rendered Telegram message of a digest; ``message_id`` once it was sent."""

    __tablename__ = "deliveries"
    __table_args__ = (UniqueConstraint("digest_id", "seq", name="uq_deliveries_seq"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    digest_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("digests.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# Chat service (phase C). Every row belongs to one Telegram chat; the chat
# service's role sees only the rows of the chat it is working for (ADR 0016).


class Chat(Base):
    """A Telegram group the bot was added to."""

    __tablename__ = "chats"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    type: Mapped[str] = mapped_column(Text)  # group, supergroup
    title: Mapped[str | None] = mapped_column(Text)
    is_forum: Mapped[bool] = mapped_column(Boolean, default=False)
    # The bot's status: member, administrator, left, kicked, migrated.
    bot_status: Mapped[str] = mapped_column(Text)
    added_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ChatMessage(Base):
    """A message that addressed the bot, or one of its answers: the group's memory."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="role"),
        UniqueConstraint("chat_id", "message_id", "role", name="uq_chat_messages_message"),
        Index("ix_chat_messages_chat", "chat_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE")
    )
    thread_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)  # Telegram's (the first, for answers)
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
    sender_id: Mapped[int | None] = mapped_column(BigInteger)
    sender_name: Mapped[str | None] = mapped_column(Text)
    sender_username: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    for_user_id: Mapped[int | None] = mapped_column(BigInteger)  # whom an answer is for
    question_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ChatQuestion(Base):
    """One question to the agent, from arrival to answer, with its statistics."""

    __tablename__ = "chat_questions"
    __table_args__ = (
        CheckConstraint(f"state IN ({_values(QuestionState)})", name="state"),
        UniqueConstraint("chat_id", "message_id", name="uq_chat_questions_message"),
        Index(
            "ix_chat_questions_open",
            "chat_id",
            "id",
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE")
    )
    thread_id: Mapped[int | None] = mapped_column(BigInteger)
    asker_id: Mapped[int] = mapped_column(BigInteger)
    asker_name: Mapped[str] = mapped_column(Text)
    asker_username: Mapped[str | None] = mapped_column(Text)
    anonymous_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    message_id: Mapped[int] = mapped_column(BigInteger)
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
    # Text of the bot's message the question replies to (kept for crash recovery).
    reply_to_text: Mapped[str | None] = mapped_column(Text)
    placeholder_message_id: Mapped[int | None] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text, default=QuestionState.QUEUED)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answer_message_ids: Mapped[list[int]] = mapped_column(JSONB, default=list)
    # tokens, cached tokens, requests, tool calls, seconds, GitHub requests, attempts
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None] = mapped_column(Text)


class ChatMemory(Base):
    """A group's rolling summary of the turns folded out of the verbatim history."""

    __tablename__ = "chat_memory"

    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), primary_key=True
    )
    summary: Mapped[str] = mapped_column(Text, default="")
    # chat_messages.id up to which turns are folded into the summary.
    covers_message_id: Mapped[int] = mapped_column(BigInteger, default=0)
    version: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ChatMember(Base):
    """A member who addressed the bot, and what the bot learned about them."""

    __tablename__ = "chat_members"

    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.chat_id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    display_name: Mapped[str] = mapped_column(Text)
    username: Mapped[str | None] = mapped_column(Text)
    profile: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TelegramState(Base):
    """Small values of the chat service, such as the update offset of long polling."""

    __tablename__ = "telegram_state"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
