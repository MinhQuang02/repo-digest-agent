# ADR 0005: Secrets in the `configuration` table

- Status: Accepted
- Date: 2026-10-15
- Amended by [ADR 0023](0023-configuration-from-the-environment.md) (2026-12-19): keys set
  in the `.env` of the published stack are written to the table by `migrate` at every start.

## Context

Project policy: every key the service uses is stored in a Postgres table named
`configuration` and loaded each time the service starts; nothing is hard-coded
or committed. Separately, the brief says the worker holds all credentials, yet
the api must call GitHub and Telegram synchronously when a subscription is
created.

## Decision

**Bootstrap settings** come from the environment (`.env` on the VM, `chmod 600`,
never committed): `DATABASE_URL`, `POSTGRES_*`, `DATA_DIR`, `LOG_*`, `API_*`.
These are only what a process needs to reach Postgres and start.

**Everything else** lives in `configuration(key text primary key, value text not
null, updated_at timestamptz not null)`:

| Key | Used by |
|---|---|
| `GITHUB_TOKEN` (fine-grained, read-only) | api, worker |
| `TELEGRAM_BOT_TOKEN` | api, worker |
| `TELEGRAM_ADMIN_CHAT_ID` | worker |
| `ANTHROPIC_API_KEY`, `OPUS_MODEL_ID` | worker |
| `GLM_BASE_URL`, `GLM_API_KEY`, `GLM_API_FORMAT` (`openai` / `anthropic`), `GLM_MODEL_ID` | worker |
| `IMPORT_MODEL_DEFAULT` (`glm` by default, or `opus`; ADR 0011) | api, worker |
| Tunables (concurrency limits, thresholds, size caps) | worker |

- Each process loads the keys it needs once at startup into typed settings
  (secret values wrapped so they never print). Missing required keys stop the
  process with the list of missing **names**. Changes take effect after a
  restart.
- The api loads only `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN` and the non-secret
  `IMPORT_MODEL_DEFAULT`, through the `api_configuration` view. Its database role
  (a member of `digest_api`) can read that view but not the `configuration` table.
  Operators browse the data as a member of `digest_readonly`, which can read the
  agent's tables and the `configuration_keys` view (key names and update times)
  but no configuration values.
- The operator inserts and rotates values with `psql`. Values never appear in
  migrations, fixtures, logs or the repository.

## Consequences

- No secrets in files on disk other than the bootstrap `.env`, and none in images.
- Rotation means updating a row and restarting.
- Anyone with superuser access to the database can read the secrets, and so can
  anyone holding a backup. Postgres is never exposed outside the VM, and backups
  must be protected accordingly.
- Encrypting values at rest (for example with a key from the environment) is
  possible later without changing the table's interface.

## Alternatives considered

- **`.env` for all secrets, as in the brief:** replaced by the project policy.
- **api asks the worker to perform the checks:** keeps all credentials in the
  worker but makes `POST` depend on the worker being up and adds a round trip
  through the job queue. Rejected.
