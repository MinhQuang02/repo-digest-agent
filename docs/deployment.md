# Deployment

GitHub Actions checks every change, smoke-tests the app image and publishes a public
image of each tested master commit and release to GHCR
([ADR 0022](adr/0022-public-image-without-deploys-from-ci.md)): anyone can run the
agent from it with a `.env` of their own
([Running the published image](#running-the-published-image),
[ADR 0023](adr/0023-configuration-from-the-environment.md)). The project's own instance
runs on a single VM with Docker Compose, which code reaches through `make deploy` over
SSH; development happens locally against its own Compose stack.

## Environments

| | Local development | VM (production) |
|---|---|---|
| Postgres | `compose.dev.yaml` (`make db-up`), published on `127.0.0.1:5432` | `compose.yaml` service, published only on the VM's loopback (`127.0.0.1:5432`) |
| api, worker, chat | `make run-api`, `make run-worker`, `make run-chat` on the host (uv) | `compose.yaml` services on the app image (`docker/app.Dockerfile`, built by CI or on the VM) |
| sandbox | `make run-sandbox` (socket `data/sandbox.sock`) | `compose.yaml` service from the app image, `network_mode: none` |
| Bootstrap settings | `.env` at the repository root (from `.env.example`) | `/srv/repo-digest/.env` (`chmod 600`) |
| Secrets | `configuration` table in the dev database | `configuration` table on the VM ([ADR 0005](adr/0005-secrets-in-configuration-table.md)) |

## Reference VM

**2 vCPU, 3.8 GiB RAM, 4 GiB swap, 20 GB system disk and a 60 GB data disk**,
Ubuntu 22.04, Docker Engine and the Compose plugin from Docker's apt repository. The
deploy user runs Docker through `sudo`; it is not in the `docker` group.
Outbound HTTPS to GitHub, Telegram, Anthropic, Docker Hub and PyPI works.
Network exposure (security groups, firewall) is managed by the operator.

### Resource budget

| Service | Memory limit | Notes |
|---|---|---|
| postgres | 512 MiB | Small dataset |
| api | 256 MiB | |
| worker | 1.5 GiB | git, HTTP, LLM calls; one clone and two fetches at a time ([ADR 0002](adr/0002-git-mirrors-for-history-and-diffs.md)) |
| sandbox | 768 MiB | ripgrep under `prlimit`, 1 CPU, 256 PIDs, per-call timeouts and output caps |
| chat | 512 MiB | Telegram polling, questions (GLM), commands; reads `data/` read-only |
| OS + page cache | ~0.8 GiB | swap absorbs peaks |

- **Disk:** the 60 GB data disk (ext4, label `repo-digest`) is mounted at
  `/srv/repo-digest` (`/etc/fstab` by UUID, `nofail`) and holds the code,
  Postgres and the per-subscription data. Docker starts only once it is mounted:
  `/etc/systemd/system/docker.service.d/repo-digest-mount.conf` sets
  `RequiresMountsFor=/srv/repo-digest`, so the containers never start on an empty
  directory of the system disk.
  Git mirrors dominate: (blobless mirror size) × (number of subscriptions), plus
  temporary workspaces (P0 report §1). Docker images and build cache (about
  2–3 GB) stay on the system disk under `/var/lib/docker`.
- **CPU:** clones and fetches are serialized and low-priority; job concurrency
  defaults to 2 (`MAX_CONCURRENT_JOBS`).

## Layout on the VM

```text
/srv/repo-digest/   # data disk, /etc/fstab: UUID=… ext4 defaults,noatime,nofail
  .env        # bootstrap settings and database passwords, chmod 600, never synced
  app/        # code, synced by scripts/deploy.sh (rsync --delete)
  data/       # DATA_DIR, owned by uid 10001 (the containers' user)
    workspaces/  # snapshots for the sandbox; create it owned by uid 10001 before
                 # the first deploy (`sudo install -d -o 10001 -g 10001 …`), or Docker
                 # creates it as root for the sandbox's bind mount
  postgres/   # Postgres data directory
```

`/srv/repo-digest/.env` is created once on the VM; its passwords are generated
there and never leave it:

```bash
POSTGRES_USER=repo_digest
POSTGRES_PASSWORD=<openssl rand -hex 24>
POSTGRES_DB=repo_digest
API_DATABASE_PASSWORD=<openssl rand -hex 24>   # login role of the api service
CHAT_DATABASE_PASSWORD=<openssl rand -hex 24>  # login role of the chat service (RLS)
READONLY_DATABASE_PASSWORD=<openssl rand -hex 24>  # optional: read-only role for operators
API_BIND=127.0.0.1                             # 0.0.0.0 publishes the API
API_PORT=8000
```

## Compose services

| Service | Published ports | Mounts | Database role | Configuration it can read |
|---|---|---|---|---|
| `postgres` | `127.0.0.1:5432` | `postgres/` | owner | |
| `init` | none | `data/` (root, no network) | none | creates `data/workspaces` and gives `data/` and `data/workspaces` to uid 10001, then exits |
| `migrate` | none | none | owner | runs `alembic upgrade head`, `repo-digest-manage ensure-api-role`, `ensure-chat-role`, `ensure-readonly-role` and `apply-env-config` (the keys of `.env`, ADR 0023), then exits; api, worker and chat start only after it succeeded |
| `api` | `${API_BIND}:${API_PORT}` | none | `repo_digest_api` (member of `digest_api`) | `api_configuration` view: `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_URL`, `IMPORT_MODEL_DEFAULT`, `API_USERNAME`, `API_PASSWORD` |
| `worker` | none | `data/` read-write, sandbox socket | owner | all of `configuration` |
| `chat` | none | `data/` read-only, sandbox socket | `repo_digest_chat` (member of `digest_chat`): sees one chat's rows at a time (row-level security, ADR 0016), writes only chat tables | `chat_configuration` view: `CHAT_*`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_URL`, `TELEGRAM_ADMIN_CHAT_ID`, `GITHUB_TOKEN`, the GLM keys, `API_USERNAME`, `API_PASSWORD`; re-read every minute |
| `sandbox` | none (`network_mode: none`) | `data/workspaces/` read-only, sandbox socket | none | none: no credentials, read-only root filesystem, all capabilities dropped |

Ports published by Docker bypass host firewalls such as ufw. Restrict exposure
with `API_BIND` or with network-level rules outside the VM. The API itself needs
HTTP basic authentication on every endpoint but `/healthz`
([ADR 0019](adr/0019-http-basic-auth-for-the-api.md)); basic auth sends the
password in clear text, so use TLS in front of it (a reverse proxy) or an SSH tunnel
on untrusted networks.

## Continuous integration

`.github/workflows/ci.yml` runs on every pull request and every push: `make lint`,
`make typecheck`, `make test`, `uv lock --check` and the hygiene hooks of
`.pre-commit-config.yaml`; `make test-integration` on the runner's Docker; then the
app image is built for `linux/amd64` and smoke-tested as users run it
(`scripts/smoke-test.sh`: the files the image prints, configuration keys in `.env`,
`docker compose up`, then `migrate`, the api with its login, `check-config` and every
long-running service staying up). Once all of that passed, master commits and `v*` tags
publish the image for `linux/amd64` and `linux/arm64`, with an SBOM and provenance, to
the public package `ghcr.io/minhquang02/repo-digest-agent`:

| Push | Tags |
|---|---|
| master | `sha-<full commit>`, `latest`, `master` |
| tag `vX.Y.Z` | `X.Y.Z`, `X.Y`, and a GitHub release with generated notes |

A release is a tag matching the version in `pyproject.toml` (CI refuses any other):
`git tag v0.2.0 && git push origin v0.2.0`. Dependabot proposes weekly updates of the
actions, the Python dependencies and the base image (`.github/dependabot.yml`). Nothing
is deployed from CI. To smoke-test a local build: `docker build -t repo-digest:dev -f
docker/app.Dockerfile . && scripts/smoke-test.sh repo-digest:dev`.

## Running the published image

Anyone can run the agent from the image, without the source
([ADR 0023](adr/0023-configuration-from-the-environment.md)). They need Docker with
Compose v2.24 or later, about 4 GiB of memory for the containers' limits, and their own
credentials: a Telegram bot (one process may poll a bot token, so never share one with
another instance), a GitHub token and an LLM endpoint.

1. Take the two files from the image; `print-env` fills in fresh database and api
   passwords:

   ```bash
   mkdir repo-digest && cd repo-digest
   image=ghcr.io/minhquang02/repo-digest-agent:latest
   docker run --rm "$image" print-compose > compose.yaml
   docker run --rm "$image" print-env > .env && chmod 600 .env
   ```

2. Fill in the configuration keys at the end of `.env`: `GITHUB_TOKEN`,
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `GLM_BASE_URL`, `GLM_API_KEY` (and
   `GLM_MODEL_ID` if the endpoint's model is not `z-ai/glm-5.3`). Any other key of
   `src/repo_digest/config.py` can be added the same way. Pin `APP_IMAGE` to a
   `sha-<commit>` or release tag if wanted.
3. Start everything and check it:

   ```bash
   docker compose up -d
   docker compose ps
   docker compose logs migrate          # the keys written, and any required one missing
   curl -s http://127.0.0.1:8000/healthz
   ```

   `init` prepares the data directory (`./state` by default), `migrate` creates the
   schema and the database roles and writes the keys of `.env` to the database, then
   the api, the worker, the chat service and the sandbox start. A service whose key is
   missing or rejected (for example a wrong bot token) waits and says so in its log
   (`config.waiting`); fix `.env` and run `docker compose up -d` again.
4. Subscribe a Telegram group: add the bot to it, then `/subscribe <repo URL>` there (as
   a group admin), or use the API (see the README's API section, with
   `-u admin:<API_PASSWORD from .env>`). Read [The chat service](#the-chat-service) about
   the bot's privacy mode.

**Changing a key:** edit `.env` and run `docker compose up -d`: `migrate` writes the
keys whose value changed, the chat service picks them up within a minute, the worker at
its next loop (or after `docker compose restart worker` for the keys it reads only at
startup, listed under [Secrets and configuration](#secrets-and-configuration)), the api
after `docker compose restart api`. A key removed from `.env` stays in the database
until `docker compose run --rm migrate unset-config KEY`. Keys can also be kept out of
the file and set with `docker compose run --rm migrate set-config KEY` (a hidden prompt).

**Updating:** with `latest`, or after changing `APP_IMAGE`, run `docker compose pull`
then `docker compose up -d`. Do it while no job runs (the worker restart requeues a
running job as one of its attempts), and print `compose.yaml` again from the new image
when it changed.

## Deploying to the project's VM

`make deploy` runs `scripts/deploy.sh`, which:

- refuses while a job is running (`jobs.state = 'running'`, read through `psql` in
  the Postgres container): the worker restart would requeue it as one of its
  attempts. `DEPLOY_FORCE=1` deploys anyway;
- syncs the tree to `/srv/repo-digest/app` with `rsync --delete`, excluding secrets,
  keys, virtualenvs, caches and local data (`scripts/deploy.exclude`);
- builds the image on the VM and runs `docker compose --env-file
  /srv/repo-digest/.env up -d --build --remove-orphans`, for every service or for
  `DEPLOY_SERVICES`. `migrate` runs on every deploy.

1. Create an untracked `.deploy.env` at the repository root:

   ```bash
   DEPLOY_HOST=<vm address>
   DEPLOY_PORT=<ssh port>
   DEPLOY_USER=<ssh user>
   DEPLOY_KEY=./<key file>.pem
   # Optional: DEPLOY_ROOT=/srv/repo-digest, DEPLOY_COMPOSE="sudo docker compose",
   # DEPLOY_DOCKER="sudo docker"
   ```

2. Run `make deploy`.

**On the published image instead:** `DEPLOY_IMAGE=ghcr.io/minhquang02/repo-digest-agent:sha-<commit>
make deploy` (any published tag works) pulls that image instead of building, gives it
the tag `repo-digest:latest` (the one `compose.yaml` runs on the VM, so the commands
in this guide keep working) and starts it with `--no-build`; only the running image is
kept. The commit a published image was built from:

```bash
sudo docker inspect repo-digest:latest \
  --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'
```

**Order:** on a fresh VM, start with `DEPLOY_SERVICES="postgres migrate" make deploy`,
set the configuration (next section), then run `make deploy` for everything. The same
order applies when a deploy introduces a required key, such as `API_PASSWORD` for a
deployment from before basic authentication: the api does not start without it.

**Rollback:** deploy the previous commit, with `make deploy` from a checkout of it or
with `DEPLOY_IMAGE=…:sha-<previous commit>`. Migrations must stay backward compatible
for one release so that a rollback does not need a downgrade.

## Secrets and configuration

Application secrets and tunables are rows of the `configuration` table. Set them
from a workstation with:

```bash
make vm-config KEY=TELEGRAM_BOT_TOKEN      # prompts without echo
make vm-config KEY=GITHUB_TOKEN < token.txt
```

The value travels over SSH stdin into `repo-digest-manage set-config` on the VM;
it never appears in a command line, shell history or output. On the VM itself:

```bash
cd /srv/repo-digest/app
sudo docker compose --env-file ../.env run --rm -T migrate repo-digest-manage list-config
sudo docker compose --env-file ../.env run --rm -T migrate repo-digest-manage check-config
sudo docker compose --env-file ../.env restart api   # the api reads it at startup
```

The chat service re-reads its keys every minute, so `CHAT_*` values (for example
`CHAT_ANSWER_TIMEOUT_SECONDS` or `CHAT_ENABLED=false`) apply without a restart. The
worker reloads the table when it changes, except `GITHUB_TOKEN`, `GITHUB_CONCURRENCY`,
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_API_URL`, `TELEGRAM_ADMIN_CHAT_ID`,
`MAX_CONCURRENT_CLONES` and `MAX_CONCURRENT_FETCHES`, which need `restart worker`
(check first that no job runs). Anywhere else than the VM, the same keys usually come
from `.env` ([Running the published image](#running-the-published-image)).

**From the admin group** (ADR 0020): `/config` shows the configuration and `/set KEY
value` / `/unset KEY` change any key but the protected ones (credentials, endpoint URLs,
`TELEGRAM_ADMIN_CHAT_ID`, `API_USERNAME`), which only `make vm-config` sets. The same
group follows every group (`/groups`, `/subs`, `/sub`, `/digests`, `/jobs`, `/chatstats`,
`/health`), answers questions about them (@mention the bot there, for example "which
digests failed today and why?"), manages any subscription and sends announcements to the
groups (`/announce all <text>`, then `/announce confirm`, for a maintenance window for
example); `/help` there lists the commands. Keep only operators in it; its Telegram admins are the ones who can write.

Required: `GITHUB_TOKEN` (see "The GitHub token" below), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `API_PASSWORD` (the api's basic-auth
password, a long random value; `API_USERNAME` defaults to `admin`), and for guides
`GLM_BASE_URL` and `GLM_API_KEY` (or `ANTHROPIC_API_KEY` for subscriptions
importing with Opus); `check-config` names any of them that is missing. Optional:
`TELEGRAM_API_URL` for a local Bot API server instead of `https://api.telegram.org`.
The other keys are optional too; see
`WorkerConfig` in `src/repo_digest/config.py` (collection tunables:
`MAX_CONCURRENT_CLONES`, `MAX_CONCURRENT_FETCHES`, `MIN_FREE_DISK_MB`,
`GITHUB_CONCURRENCY`, `NOISE_MAX_FILE_KB`, `CI_GLOBS`, `TEST_GLOBS`; chat keys:
`ChatConfig`, for example `CHAT_GITHUB_TOKEN` for questions, `CHAT_CONCURRENCY`,
`CHAT_TOOL_BUDGET`, `CHAT_GITHUB_QUOTA_RESERVE`).

### The GitHub token

Every repository the token can read can be followed, public or private (ADR 0024):
its code, diffs and pull requests then reach the LLM endpoint and the subscribed
Telegram group. Give the token only the repositories you mean to follow. A
fine-grained token needs, for those repositories:

| Permission | Access | For |
|---|---|---|
| Metadata | read | everything (always granted) |
| Contents | read | mirrors (git over HTTPS), commits, tags, releases, comparisons |
| Pull requests, Issues | read | change groups, watch rules, the chat's GitHub tools |
| Commit statuses, Actions | read | the CI status of the default branch (ADR 0025) |
| Dependabot alerts, Code scanning alerts, Secret scanning alerts | read | security alerts (optional; usually only on repositories you administer) |

A classic token with the `repo` scope covers all of them (`public_repo` is enough for
public repositories only, without security alerts). Public repositories other people
own only need the token's default read access; their published security advisories
are readable by anyone. `/status` in the group lists the security sources the token
cannot read.

### Instant alerts

Groups choose what interrupts them between digests with `/alerts` (buttons: new
releases, deleted or moved tags, force-pushes, the default branch's CI turning red or
green, security alerts above a severity, pull requests matching `/watch` rules). All of
them are off until a Telegram admin of the group turns them on; they are checked after
every hourly sync (`SYNC_INTERVAL_MINUTES`) and sent as one message per sync (ADR 0025).
The same settings are `alerts` and `watch` in `PATCH /subscriptions/{id}`.

## The chat service

- **One poller per bot token.** Telegram delivers updates to one `getUpdates`
  client; a second one gets 409 Conflict. Before polling the bot from a workstation
  (`make run-chat`), stop the VM's service and start it again afterwards:

  ```bash
  cd /srv/repo-digest/app
  sudo docker compose --env-file ../.env stop chat     # before polling locally
  sudo docker compose --env-file ../.env start chat    # afterwards
  ```

  Local runs set `CHAT_ONLY_CHATS` (bootstrap, in `.env`) to the test group's chat id
  so they never answer anywhere else.
- **Switch off** with `make vm-config KEY=CHAT_ENABLED` (value `false`): within a
  minute addressed messages are dropped unanswered; digests are untouched.
- **Chat-only deploys** leave the worker running (migrations must stay compatible
  with it): `DEPLOY_SERVICES="migrate chat" make deploy`.
- **Privacy mode.** With BotFather privacy mode on, Telegram delivers commands and
  replies to the bot but not plain @mentions (checked 2026-10-16). Disable it
  (`/setprivacy` → Disable, then remove and re-add the bot in each group; `getMe`
  then reports `can_read_all_group_messages: true`) or make the bot an admin of the
  group. Re-add outside digest times: a sync that runs while the bot is out pauses
  the group's subscriptions until the next one.
- Questions and their statistics are in `chat_questions` (readable as
  `repo_digest_readonly`); messages are not readable by that role.

## Using the API

Swagger UI is at `http://<host>:8000/docs`: the browser asks for the login, and
**Authorize** sets it for the requests. From a shell:

```bash
curl -u "admin:$API_PASSWORD" http://<host>:8000/subscriptions
```

After changing `API_PASSWORD`, restart the api; the chat service picks the new value
up within a minute (until then its management commands answer "API unavailable").

## Running a digest on demand

A digest can be run now (it is sent and acknowledged like a cron digest). `--from`
starts the range at an earlier commit instead of the checkpoint, which is how the
collection was verified on sglang (300 commits); `--wait` prints the outcome, the
cross-checks and the messages:

```bash
cd /srv/repo-digest/app
sudo docker compose --env-file ../.env run --rm -T migrate \
  repo-digest-manage run-digest <id> [--from <sha>] --wait
```

The run is in `runs.details`; the collection report, analyses and messages are in
`digests`, `group_analyses` and `deliveries`. Problems also go to the admin
channel. Mirrors live in `data/subscriptions/<id>/mirror.git`; the worker deletes
the directory of a deleted subscription at its next hourly sweep but one.

## Database access from a workstation

Postgres is published only on the VM's loopback interface, so connect through
SSH. Browse the data as `repo_digest_readonly` (member of `digest_readonly`): it
can `SELECT` from `subscriptions`, `jobs`, `runs`, `checkpoints`, `guide_versions`,
`digests`, `group_analyses`, `deliveries`, `chats`, `chat_questions` and the
`configuration_keys` view (key names and update times), but cannot read
configuration values or chat messages, or change anything. Its password is
`READONLY_DATABASE_PASSWORD` in `/srv/repo-digest/.env`; the role is created or
updated by `migrate` on every deploy.

DataGrip (or any JDBC client with an SSH tunnel):

| Setting | Value |
|---|---|
| Driver | PostgreSQL |
| SSH/SSL → Use SSH tunnel | host `<vm>`, port `<ssh port>`, user `<ssh user>`, authentication *Key pair*, private key `<key file>.pem` |
| Host / Port | `localhost` / `5432` (as seen from the VM) |
| Database | `repo_digest` |
| User / Password | `repo_digest_readonly` / `READONLY_DATABASE_PASSWORD` |
| Options → Read-only | on (a second guard; the role cannot write anyway) |

With psql, open the tunnel yourself:

```bash
ssh -N -L 15432:127.0.0.1:5432 -p <port> -i <key> <ssh user>@<vm>
psql postgresql://repo_digest_readonly@localhost:15432/repo_digest
```

## Local development

```bash
make install                 # uv sync + pre-commit hooks
cp .env.example .env         # adjust if needed
make db-up                   # Postgres in Docker
make migrate
uv run repo-digest-manage set-config TELEGRAM_BOT_TOKEN   # and the other keys
uv run repo-digest-manage set-config API_PASSWORD         # the api's login
make run-sandbox             # the code tools' sandbox (socket data/sandbox.sock)
make run-api                 # http://127.0.0.1:8000/docs
make run-worker
make run-chat                # polls the bot: stop the VM's chat service first
make check-all               # lint, types, unit and integration tests
```
