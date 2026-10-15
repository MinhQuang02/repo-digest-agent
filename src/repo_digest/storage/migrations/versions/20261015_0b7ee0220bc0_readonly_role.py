"""readonly role

Revision ID: 0b7ee0220bc0
Revises: 42062005ca9f
Create Date: 2026-10-15 17:13:33.572934+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0b7ee0220bc0"
down_revision: str | None = "42062005ca9f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = "subscriptions, jobs, runs, checkpoints"


def upgrade() -> None:
    # Operators browse the data (DataGrip, psql) as a member of `digest_readonly`:
    # SELECT on the agent's tables, and configuration key names without their values
    # (ADR 0005). See `repo-digest-manage ensure-readonly-role`.
    op.execute("CREATE VIEW configuration_keys AS SELECT key, updated_at FROM configuration")
    op.execute(
        "DO $$ BEGIN "
        "IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'digest_readonly') THEN "
        "CREATE ROLE digest_readonly NOLOGIN; "
        "END IF; END $$"
    )
    op.execute(f"GRANT SELECT ON {_TABLES}, configuration_keys TO digest_readonly")


def downgrade() -> None:
    op.execute(f"REVOKE ALL ON {_TABLES} FROM digest_readonly")
    op.execute("DROP VIEW configuration_keys")
    op.execute("DROP ROLE IF EXISTS digest_readonly")
