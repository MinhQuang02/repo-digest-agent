# Repo Digest Agent

Repo Digest Agent watches GitHub repositories, public or private (any repository its
token can read), and, on each subscription's cron schedule, posts a Vietnamese digest of
the technical changes on the default branch to a Telegram chat: notable pull requests,
releases and tags, breaking changes, and force-pushes that rewrote history. Between
digests it can alert the group at once about what the group chose: new releases, CI
turning red, security alerts, pull requests touching watched code.

> **Status:** pre-alpha. Phases P0–P4 (daily Vietnamese digests, with the project
> guide updated after each one) and the chat agent (phase C) are built and ran live
> from October 2026; P5 (operations, evaluation set) is next on the
> [roadmap](docs/architecture.md#17-roadmap). The project is self-hostable from the
> published image.

## Features

- **Nothing missed silently.** Changes are derived from the commit graph, never
  from dates, and every digest is cross-checked against GitHub. Any gap is
  reported in the digest and to an admin channel.
- **Force-push aware.** Hourly LLM-free syncs record GitHub activity, so commits
  that were pushed and then overwritten are still reported.
- **Project-aware analysis.** An LLM-written project guide gives the agent
  context about the repository; the agent verifies details with read-only code
  tools in a network-less sandbox.
- **Short, prioritized digests.** Ideally one Telegram message and never more
  than three, covering breaking changes, security fixes, features and
  significant fixes. Everything else becomes a single count with a compare link.
- **Independent subscriptions.** Each (repository, chat) pair has its own
  mirror, guide, checkpoints and schedule.
- **Private repositories.** Anything the server's GitHub token can read can be
  followed; git gets the token only through its environment
  ([ADR 0024](docs/adr/0024-private-repositories.md)).
- **Instant alerts, all opt-in.** `/alerts` shows one button per kind: new releases,
  deleted or moved tags, force-pushes, the default branch's CI turning red (and green
  again), security alerts above a chosen severity (Dependabot, code scanning, secret
  scanning, advisories), and pull requests matching `/watch` rules (paths, labels,
  authors, keywords). Everything is off until a group admin turns it on; each event is
  told once, in one message per hourly sync
  ([ADR 0025](docs/adr/0025-instant-alerts-ci-security-and-watch-rules.md)).
- **Ask the bot.** Members @mention the bot to ask about the group's repositories:
  the digests, the code at the last sync, history, issues and pull requests. Admins
  manage the group's subscriptions with commands (`/subscribe`, `/schedule`, …).
  Each group sees only its own repositories, enforced below the model.
- **An admin group.** The chat that receives the operator notices follows every group
  (subscriptions, today's digests, jobs, question statistics, health), answers
  operators' questions about all of them, changes the configuration and any group's
  subscriptions with its own commands and sends announcements to the groups; credentials
  stay out of Telegram.

## Architecture

```text
   curl, Swagger UI (basic auth)            Telegram groups (questions, commands)
                │                                         │ long polling
                ▼              management commands        ▼
       ┌─────────────────┐◀───────────────────────┌─────────────────┐ GLM, GitHub
       │  api (FastAPI)  │                        │ chat (asyncio)  │──────────▶
       └────────┬────────┘                        │ agent, memory   │
                │ subscriptions, jobs             └───┬────────┬────┘
                ▼                                     │        │ data/ read-only,
       ┌─────────────────┐  row-level security:       │        │ sandbox socket
       │    Postgres     │◀── one chat at a time ─────┘        │
       │ state · queue · │                                     │
       │ configuration   │                                     │
       └────────┬────────┘                                     │
                │ claim jobs (FOR UPDATE SKIP LOCKED)          │
                ▼                                              │
       ┌─────────────────┐  git + REST/GraphQL ──▶ GitHub      │
       │ worker (asyncio)│  Anthropic / GLM    ──▶ LLMs        │
       │ scheduler, jobs │  Bot API            ──▶ Telegram    │
       └───┬─────────┬───┘                                     │
Unix socket│         │files                                    ▼
           ▼         ▼
┌─────────────┐   $DATA_DIR/subscriptions/<id>/  mirror.git · guide/ · staging/
│  sandbox    │   $DATA_DIR/workspaces/  (digest runs, live snapshots)
│ no network  │◀─ (mounted read-only)
└─────────────┘
```

Read more in [docs/architecture.md](docs/architecture.md), the
[architecture decision records](docs/adr/README.md) and
[docs/deployment.md](docs/deployment.md).

## Run with Docker

CI publishes a public image for `linux/amd64` and `linux/arm64`:
`ghcr.io/minhquang02/repo-digest-agent` (`latest` follows master; `sha-<commit>` and
release versions are fixed). The image prints the two files that run it; the
configuration keys go into `.env`, and the stack writes them to its database at every
start ([ADR 0023](docs/adr/0023-configuration-from-the-environment.md)):

```bash
image=ghcr.io/minhquang02/repo-digest-agent:latest
docker run --rm "$image" print-compose > compose.yaml
docker run --rm "$image" print-env > .env && chmod 600 .env   # fresh passwords
# fill in GITHUB_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_CHAT_ID, GLM_BASE_URL and
# GLM_API_KEY at the end of .env, then:
docker compose up -d
```

`docker run --rm "$image"` lists the other operator commands. The full steps, updates
and changing keys are in
[docs/deployment.md](docs/deployment.md#running-the-published-image).

## Quickstart (development)

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), GNU make, Docker,
git 2.40 or later.

```bash
make install          # install dependencies and pre-commit hooks
cp .env.example .env  # bootstrap settings
make db-up            # Postgres in Docker
make migrate          # database schema
uv run repo-digest-manage set-config TELEGRAM_BOT_TOKEN   # see Configuration
uv run repo-digest-manage set-config API_PASSWORD         # the API's login
make check-all        # lint, type-check, unit and integration tests
make run-sandbox      # the code tools' sandbox (socket data/sandbox.sock)
make run-api          # http://127.0.0.1:8000/docs (user admin)
make run-worker
make run-chat         # the chat service (polls the bot: one poller per token)
```

`make help` lists every target.

## Configuration

Bootstrap settings come from the environment (or `.env`); see
[`.env.example`](.env.example):

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | SQLAlchemy async URL of Postgres |
| `DATA_DIR` | Root of per-subscription data |
| `LOG_LEVEL`, `LOG_FORMAT` | `INFO` / `json` by default |
| `API_HOST`, `API_PORT` | API bind address |

Credentials and tunables (GitHub token, Telegram bot token and admin chat, LLM
endpoints and keys, model ids) are stored in the `configuration` table in
Postgres and loaded at startup
([ADR 0005](docs/adr/0005-secrets-in-configuration-table.md)). They are never
read from files in the repository. With the published stack they come from its `.env`,
which `migrate` writes to the table at every start
([ADR 0023](docs/adr/0023-configuration-from-the-environment.md)); otherwise set them
with `repo-digest-manage set-config KEY` (value from stdin or a hidden prompt), or on
the VM with `make vm-config KEY=...`. `repo-digest-manage list-config` shows the keys
that are set, never their values, and `check-config` names the required ones missing.

## API

Interactive documentation with ready-made request examples ("Try it out") is
served by the API itself: Swagger UI at `http://<host>:8000/docs`, ReDoc at
`/redoc`, the OpenAPI document at `/openapi.json` (importable into Postman or
Insomnia).

Every endpoint but `/healthz` needs HTTP basic authentication: `API_USERNAME`
(default `admin`) and `API_PASSWORD` from the configuration
([ADR 0019](docs/adr/0019-http-basic-auth-for-the-api.md)). The browser asks for
them when it opens `/docs`. Basic auth sends the password in clear text: use TLS or
an SSH tunnel outside a trusted network.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/subscriptions` | Create a subscription (`202`, state `IMPORTING`) |
| `GET` | `/subscriptions` | List subscriptions |
| `GET` | `/subscriptions/{id}` | State, next run, last checkpoint, last result |
| `PATCH` | `/subscriptions/{id}` | Change cron, time zone or chat |
| `DELETE` | `/subscriptions/{id}` | Stop and delete all data of a subscription |
| `POST` | `/subscriptions/{id}/rebaseline` | Rebuild the project guide (`opus` / `glm`) |
| `POST` | `/subscriptions/{id}/retry` | Retry a failed import |
| `POST` | `/subscriptions/{id}/run` | Run a digest now (testing) |
| `GET` | `/healthz` | Liveness probe |

```bash
# Subscribe a Telegram group to sglang, every day at 08:00 Vietnam time
curl -u "admin:$API_PASSWORD" -X POST http://<host>/subscriptions \
  -H 'Content-Type: application/json' -d '{
  "repo_url": "https://github.com/sgl-project/sglang",
  "cron": "0 8 * * *",
  "timezone": "Asia/Ho_Chi_Minh",
  "telegram_chat_id": "-1001234567890",
  "import_model": "opus"
}'

# Check its state
curl -u "admin:$API_PASSWORD" http://<host>/subscriptions/<id>

# Rebuild its project guide with GLM
curl -u "admin:$API_PASSWORD" -X POST http://<host>/subscriptions/<id>/rebaseline \
  -H 'Content-Type: application/json' -d '{"model": "glm"}'
```

The schedule may run at most once per local day: the minute and hour fields must
be single values ([ADR 0006](docs/adr/0006-cron-at-most-once-per-local-day.md)).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).
Report security issues as described in [SECURITY.md](SECURITY.md).

## License

[Apache License 2.0](LICENSE).
