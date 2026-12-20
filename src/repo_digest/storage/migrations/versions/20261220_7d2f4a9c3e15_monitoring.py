"""private repositories, instant alerts, watch rules and monitor state

Revision ID: 7d2f4a9c3e15
Revises: 6c1e9d4b7a20
Create Date: 2026-12-20 03:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7d2f4a9c3e15"
down_revision: str | None = "6c1e9d4b7a20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Private repositories (ADR 0024) and instant alerts (ADR 0025). The new subscription
# columns inherit the table's grants: the api sets alerts and watch rules, the chat
# reads them under its row-level security, the worker writes monitor and private.
JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("private", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    for name, default in (("alerts", "'{}'::jsonb"), ("watch", "'[]'::jsonb"),
                          ("monitor", "'{}'::jsonb")):  # fmt: skip
        op.add_column(
            "subscriptions",
            sa.Column(name, JSONB, server_default=sa.text(default), nullable=False),
        )
    op.create_table(
        "alerts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("subscription_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("line", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('release', 'tag', 'force_push', 'ci', 'security', 'watch')",
            name=op.f("ck_alerts_kind"),
        ),
        sa.CheckConstraint("state IN ('pending', 'sent', 'expired')", name=op.f("ck_alerts_state")),
        sa.ForeignKeyConstraint(
            ["subscription_id"],
            ["subscriptions.id"],
            name=op.f("fk_alerts_subscription_id_subscriptions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alerts")),
        sa.UniqueConstraint("subscription_id", "key", name="uq_alerts_key"),
    )
    op.create_index(
        "ix_alerts_pending",
        "alerts",
        ["subscription_id"],
        unique=False,
        postgresql_where=sa.text("state = 'pending'"),
    )
    # Like the other subscription tables (ADR 0016): operators read every row; the chat
    # service has no grant (it never reads alerts).
    op.execute("ALTER TABLE alerts ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY operators ON alerts TO digest_api, digest_readonly "
        "USING (true) WITH CHECK (true)"
    )
    op.execute("GRANT SELECT ON alerts TO digest_readonly")


def downgrade() -> None:
    op.drop_index("ix_alerts_pending", table_name="alerts", postgresql_where="state = 'pending'")
    op.drop_table("alerts")
    for name in ("monitor", "watch", "alerts", "private"):
        op.drop_column("subscriptions", name)
