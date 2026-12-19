"""telegram api url in the api and chat configuration views

Revision ID: 6c1e9d4b7a20
Revises: 0bfe36b59bc1
Create Date: 2026-12-19 03:00:00.000000+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "6c1e9d4b7a20"
down_revision: str | None = "0bfe36b59bc1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

API_KEYS = (
    "'GITHUB_TOKEN', 'TELEGRAM_BOT_TOKEN', 'IMPORT_MODEL_DEFAULT', 'API_USERNAME', 'API_PASSWORD'"
)
CHAT_KEYS = (
    "'TELEGRAM_BOT_TOKEN', 'TELEGRAM_ADMIN_CHAT_ID', 'GITHUB_TOKEN', 'GLM_BASE_URL', "
    "'GLM_API_KEY', 'GLM_API_FORMAT', 'GLM_MODEL_ID', 'GLM_REASONING', 'GLM_MAX_TOKENS', "
    "'AGENT_PLANNING_MAX_TOKENS', 'LLM_IDLE_TIMEOUT_SECONDS', 'MODEL_PROBE_ATTEMPTS', "
    "'MODEL_PROBE_PAUSE_SECONDS', 'API_USERNAME', 'API_PASSWORD'"
)
# A local Bot API server (or a stand-in) instead of api.telegram.org: every service
# that talks to Telegram reads it.
NEW_KEY = "'TELEGRAM_API_URL'"


def _views(api_keys: str, chat_keys: str) -> None:
    # CREATE OR REPLACE keeps the grants; the columns stay the same.
    select = "SELECT key, value FROM configuration WHERE"
    op.execute(f"CREATE OR REPLACE VIEW api_configuration AS {select} key IN ({api_keys})")
    op.execute(
        f"CREATE OR REPLACE VIEW chat_configuration AS {select} "
        f"left(key, 5) = 'CHAT_' OR key IN ({chat_keys})"
    )


def upgrade() -> None:
    _views(f"{API_KEYS}, {NEW_KEY}", f"{CHAT_KEYS}, {NEW_KEY}")


def downgrade() -> None:
    _views(API_KEYS, CHAT_KEYS)
