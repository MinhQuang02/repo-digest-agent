# Deployment

The service runs on a single VM with Docker Compose. Development happens locally
against its own Compose stack. GitHub Actions checks every change and publishes
the image of each tested master commit to GHCR; code reaches the VM through
`scripts/deploy.sh` over SSH, started by hand from the Deploy workflow (which runs
the published image) or with `make deploy` (which builds on the VM)
([ADR 0021](adr/0021-ci-images-on-ghcr-and-manual-deploys.md)).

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
| `migrate` | none | none | owner | runs `alembic upgrade head`, `repo-digest-manage ensure-api-role`, `ensure-chat-role` and `ensure-readonly-role`, then exits; api, worker and chat start only after it succeeded |
| `api` | `${API_BIND}:${API_PORT}` | none | `repo_digest_api` (member of `digest_api`) | `api_configuration` view: `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`, `IMPORT_MODEL_DEFAULT`, `API_USERNAME`, `API_PASSWORD` |
| `worker` | none | `data/` read-write, sandbox socket | owner | all of `configuration` |
| `chat` | none | `data/` read-only, sandbox socket | `repo_digest_chat` (member of `digest_chat`): sees one chat's rows at a time (row-level security, ADR 0016), writes only chat tables | `chat_configuration` view: `CHAT_*`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `GITHUB_TOKEN`, the GLM keys, `API_USERNAME`, `API_PASSWORD`; re-read every minute |
| `sandbox` | none (`network_mode: none`) | `data/workspaces/` read-only, sandbox socket | none | none: no credentials, read-only root filesystem, all capabilities dropped |

Ports published by Docker bypass host firewalls such as ufw. Restrict exposure
with `API_BIND` or with network-level rules outside the VM. The API itself needs
HTTP basic authentication on every endpoint but `/healthz`
([ADR 0019](adr/0019-http-basic-auth-for-the-api.md)); basic auth sends the
password in clear text, so use TLS in front of it (a reverse proxy) or an SSH tunnel
on untrusted networks.

## Continuous integration

`.github/workflows/ci.yml` runs on every pull request and every push to master:
`make lint`, `make typecheck`, `make test`, `uv lock --check` and the hygiene hooks of
`.pre-commit-config.yaml`; `make test-integration` on the runner's Docker; then the
app image build. For a master commit whose tests passed, the image is pushed to
`ghcr.io/<owner>/<repo>:sha-<commit>` (and `:master`). Only those images can be
deployed by the Deploy workflow.

## Deploying

Both ways below run `scripts/deploy.sh`, which:

- refuses while a job is running (`jobs.state = 'running'`, read through `psql` in
  the Postgres container): the worker restart would requeue it as one of its
  attempts. `DEPLOY_FORCE=1` (the workflow's `force`) deploys anyway;
- syncs the tree to `/srv/repo-digest/app` with `rsync --delete`, excluding secrets,
  keys, virtualenvs, caches and local data (`scripts/deploy.exclude`);
- runs `docker compose --env-file /srv/repo-digest/.env up -d --remove-orphans` on the
  VM, for every service or for `DEPLOY_SERVICES`. `migrate` runs on every deploy.

### From GitHub Actions

**Actions → Deploy → Run workflow**, with `ref` (the commit, default `master`; its
image must exist, so it passed CI on master), `services` (`DEPLOY_SERVICES`, for
example `migrate chat`; empty starts everything) and `force`. Deploys run one at a
time. The VM logs in to GHCR with the run's own token for the pull only, gives the
image the tag `repo-digest:latest` (the one `compose.yaml` runs, so the commands in
this guide keep working on it) and starts it without building; only the deployed
image stays on the VM. The commit that runs:

```bash
sudo docker inspect repo-digest:latest \
  --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'
```

One-time setup, in the repository's settings:

1. **Environments → `production`** (the first run creates it otherwise): limit its
   deployment branches to `master`, and add required reviewers if wanted.
2. **Secrets of that environment:**

   | Secret | Value |
   |---|---|
   | `DEPLOY_HOST` | the VM's address |
   | `DEPLOY_PORT` | its SSH port (optional, default 22) |
   | `DEPLOY_USER` | the SSH user; it runs `sudo docker` without a password |
   | `DEPLOY_SSH_KEY` | that user's private key; best a key pair only for deploys |
   | `DEPLOY_KNOWN_HOSTS` | the VM's host keys, `ssh-keyscan -p <port> <host>` from a trusted network, checked against `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the VM |

3. **SSH from GitHub:** hosted runners connect from Azure's address ranges (`actions`
   in `https://api.github.com/meta`), which are wide and change. The VM's SSH port
   must accept them, with key-only login; otherwise use a runner with a fixed address
   or a tunnel.
4. The VM needs outbound HTTPS to `ghcr.io`. Whatever the package's visibility, the
   run's token can read it.

### From a workstation

1. Create an untracked `.deploy.env` at the repository root:

   ```bash
   DEPLOY_HOST=<vm address>
   DEPLOY_PORT=<ssh port>
   DEPLOY_USER=<ssh user>
   DEPLOY_KEY=./<key file>.pem
   # Optional: DEPLOY_ROOT=/srv/repo-digest, DEPLOY_COMPOSE="sudo docker compose",
   # DEPLOY_DOCKER="sudo docker"
   ```

2. Run `make deploy`: it builds the image on the VM from the synced tree
   (`up -d --build`). With `DEPLOY_IMAGE=ghcr.io/<owner>/<repo>:sha-<commit>` it runs
   that published image instead, like the workflow; the VM must then be logged in to
   GHCR, or set `DEPLOY_REGISTRY_USER` and `DEPLOY_REGISTRY_TOKEN` (a token with
   `read:packages`) for a login during the pull only.

### Order and rollback

On a fresh VM, start with `services` = `postgres migrate` (or
`DEPLOY_SERVICES="postgres migrate" make deploy`), set the configuration (next
section), then deploy everything. The same order applies when a deploy introduces a
required key, such as `API_PASSWORD` for a deployment from before basic
authentication: the api does not start without it.

Roll back by deploying the previous commit: the Deploy workflow with its SHA, or
`make deploy` from a checkout of it. Migrations must stay backward compatible for one
release so that a rollback does not need a downgrade.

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
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `MAX_CONCURRENT_CLONES` and
`MAX_CONCURRENT_FETCHES`, which need `restart worker` (check first that no job runs).

**From the admin group** (ADR 0020): `/config` shows the configuration and `/set KEY
value` / `/unset KEY` change any key but the protected ones (credentials, endpoint URLs,
`TELEGRAM_ADMIN_CHAT_ID`, `API_USERNAME`), which only `make vm-config` sets. The same
group follows every group (`/groups`, `/subs`, `/sub`, `/digests`, `/jobs`, `/chatstats`,
`/health`), answers questions about them (@mention the bot there, for example "which
digests failed today and why?"), manages any subscription and sends announcements to the
groups (`/announce all <text>`, then `/announce confirm`, for a maintenance window for
example); `/help` there lists the commands. Keep only operators in it; its Telegram admins are the ones who can write.

Required: `GITHUB_TOKEN` (fine-grained, public repositories read-only),
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `API_PASSWORD` (the api's basic-auth
password, a long random value; `API_USERNAME` defaults to `admin`), and for guides
`GLM_BASE_URL` and `GLM_API_KEY` (or `ANTHROPIC_API_KEY` for subscriptions
importing with Opus). The other keys are optional; see
`WorkerConfig` in `src/repo_digest/config.py` (collection tunables:
`MAX_CONCURRENT_CLONES`, `MAX_CONCURRENT_FETCHES`, `MIN_FREE_DISK_MB`,
`GITHUB_CONCURRENCY`, `NOISE_MAX_FILE_KB`, `CI_GLOBS`, `TEST_GLOBS`; chat keys:
`ChatConfig`, for example `CHAT_GITHUB_TOKEN` for questions, `CHAT_CONCURRENCY`,
`CHAT_TOOL_BUDGET`, `CHAT_GITHUB_QUOTA_RESERVE`).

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
