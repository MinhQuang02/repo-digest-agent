"""guide update jobs and api credentials

Revision ID: 3f6d2a9c1b8e
Revises: 525c1446a7de
Create Date: 2026-10-17 02:30:00.000000+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "3f6d2a9c1b8e"
down_revision: str | None = "525c1446a7de"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_KINDS = "'import', 'sync', 'digest', 'rebaseline'"
NEW_KINDS = OLD_KINDS + ", 'guide_update'"
API_KEYS = "'GITHUB_TOKEN', 'TELEGRAM_BOT_TOKEN', 'IMPORT_MODEL_DEFAULT'"
CHAT_KEYS = (
    "'TELEGRAM_BOT_TOKEN', 'TELEGRAM_ADMIN_CHAT_ID', 'GITHUB_TOKEN', 'GLM_BASE_URL', "
    "'GLM_API_KEY', 'GLM_API_FORMAT', 'GLM_MODEL_ID', 'GLM_REASONING', 'GLM_MAX_TOKENS', "
    "'AGENT_PLANNING_MAX_TOKENS', 'LLM_IDLE_TIMEOUT_SECONDS', 'MODEL_PROBE_ATTEMPTS', "
    "'MODEL_PROBE_PAUSE_SECONDS'"
)
# The api checks the credentials (ADR 0019); the chat service sends them.
AUTH_KEYS = "'API_USERNAME', 'API_PASSWORD'"


def _kinds(kinds: str) -> None:
    for table in ("jobs", "runs"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT ck_{table}_kind")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_kind CHECK (kind IN ({kinds}))")


def _views(api_keys: str, chat_keys: str) -> None:
    # CREATE OR REPLACE keeps the grants; the columns stay the same.
    select = "SELECT key, value FROM configuration WHERE"
    op.execute(f"CREATE OR REPLACE VIEW api_configuration AS {select} key IN ({api_keys})")
    op.execute(
        f"CREATE OR REPLACE VIEW chat_configuration AS {select} "
        f"left(key, 5) = 'CHAT_' OR key IN ({chat_keys})"
    )


def upgrade() -> None:
    _kinds(NEW_KINDS)
    _views(f"{API_KEYS}, {AUTH_KEYS}", f"{CHAT_KEYS}, {AUTH_KEYS}")


def downgrade() -> None:
    op.execute("DELETE FROM runs WHERE kind = 'guide_update'")
    op.execute("DELETE FROM jobs WHERE kind = 'guide_update'")
    _kinds(OLD_KINDS)
    _views(API_KEYS, CHAT_KEYS)
