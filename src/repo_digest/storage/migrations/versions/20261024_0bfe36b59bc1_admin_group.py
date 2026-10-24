"""admin group: cross-chat listing and configuration for the chat service

Revision ID: 0bfe36b59bc1
Revises: 3f6d2a9c1b8e
Create Date: 2026-10-24 02:00:00.000000+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0bfe36b59bc1"
down_revision: str | None = "3f6d2a9c1b8e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The admin group's commands (ADR 0020) run in the chat service, whose role sees one
# chat's rows at a time (ADR 0016). It reads every other chat one transaction per chat;
# what spans chats or the configuration table goes through these functions. Keys
# holding credentials, the endpoints they are sent to and the operators' identity are
# never returned nor written here, whatever the caller asks (`config.PROTECTED_KEY`).
PROTECTED = """
CREATE FUNCTION chat_config_protected(k text) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT upper(k) ~ '(TOKEN|_KEY|PASSWORD|SECRET|_URL)$'
    OR upper(k) IN ('TELEGRAM_ADMIN_CHAT_ID', 'API_USERNAME')
$$
"""
FUNCTIONS = {
    # Every chat the bot knows, and every chat a subscription posts to.
    "chat_admin_chats()": """
CREATE FUNCTION chat_admin_chats()
RETURNS TABLE (chat_id bigint, title text, type text, bot_status text,
               added_at timestamptz, removed_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT ids.chat_id, c.title, c.type, c.bot_status, c.added_at, c.removed_at
  FROM (SELECT ch.chat_id FROM chats ch UNION SELECT s.chat_id FROM subscriptions s) ids
  LEFT JOIN chats c ON c.chat_id = ids.chat_id
  ORDER BY ids.chat_id
$$
""",
    "chat_admin_config()": """
CREATE FUNCTION chat_admin_config()
RETURNS TABLE (key text, value text, updated_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT c.key, CASE WHEN chat_config_protected(c.key) THEN NULL ELSE c.value END,
         c.updated_at
  FROM configuration c ORDER BY c.key
$$
""",
    "chat_admin_set_config(text, text)": """
CREATE FUNCTION chat_admin_set_config(k text, v text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  IF k !~ '^[A-Z][A-Z0-9_]{0,63}$' OR chat_config_protected(k) THEN
    RAISE EXCEPTION 'configuration key % cannot be set from the chat service', k;
  END IF;
  IF v IS NULL OR length(v) = 0 OR length(v) > 4000 THEN
    RAISE EXCEPTION 'invalid configuration value for %', k;
  END IF;
  INSERT INTO configuration (key, value, updated_at) VALUES (k, v, now())
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
END $$
""",
    "chat_admin_unset_config(text)": """
CREATE FUNCTION chat_admin_unset_config(k text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  IF k !~ '^[A-Z][A-Z0-9_]{0,63}$' OR chat_config_protected(k) THEN
    RAISE EXCEPTION 'configuration key % cannot be unset from the chat service', k;
  END IF;
  DELETE FROM configuration WHERE key = k;
  RETURN FOUND;
END $$
""",
}


def upgrade() -> None:
    op.execute(PROTECTED)
    for signature, body in FUNCTIONS.items():
        op.execute(body)
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO digest_chat")


def downgrade() -> None:
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP FUNCTION chat_config_protected(text)")
