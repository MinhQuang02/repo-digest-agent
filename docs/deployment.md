# Deployment

The service runs on a single VM with Docker Compose. Development happens locally
against its own Compose stack. Code reaches the VM through `scripts/deploy.sh`
over SSH: there is no registry and no CI pipeline yet.

## Environments

| | Local development | VM (production) |
|---|---|---|
| Postgres | `compose.dev.yaml` (`make db-up`), published on `127.0.0.1:5432` | `compose.yaml` service, published only on the VM's loopback (`127.0.0.1:5432`) |
| api, worker | `make run-api`, `make run-worker` on the host (uv) | `compose.yaml` services built from `docker/app.Dockerfile` |
| sandbox | (phase P3) | (phase P3) `docker/sandbox.Dockerfile`, `network_mode: none` |
| Bootstrap settings | `.env` at the repository root (from `.env.example`) | `/srv/repo-digest/.env` (`chmod 600`) |
| Secrets | `configuration` table in the dev database | `configuration` table on the VM ([ADR 0005](adr/0005-secrets-in-configuration-table.md)) |

## Reference VM

**2 vCPU, 3.8 GiB RAM, 4 GiB swap, 20 GB disk (about 16 GB free)**, Ubuntu
22.04, Docker Engine and the Compose plugin from Docker's apt repository. The
deploy user runs Docker through `sudo`; it is not in the `docker` group.
Outbound HTTPS to GitHub, Telegram, Anthropic, Docker Hub and PyPI works.
Network exposure (security groups, firewall) is managed by the operator.

### Resource budget

| Service | Memory limit | Notes |
|---|---|---|
| postgres | 512 MiB | Small dataset |
| api | 256 MiB | |
| worker | 1.5 GiB | git, HTTP, LLM calls; one clone and two fetches at a time ([ADR 0002](adr/0002-git-mirrors-for-history-and-diffs.md)) |
| sandbox | 768 MiB | (phase P3) ripgrep and symbol indexing, per-call limits |
| OS + page cache | ~0.8 GiB | swap absorbs peaks |

- **Disk:** Docker images take about 2–3 GB (the app image is ~620 MB) and
  Postgres stays small. Git mirrors dominate: (blobless mirror size) × (number of
  subscriptions), plus temporary workspaces. Agreed: the operator enlarges the
  disk to at least 60 GB, preferably 100 GB (P0 report §1), before the number of
  subscriptions grows.
- **CPU:** clones and fetches are serialized and low-priority; job concurrency
  defaults to 2 (`MAX_CONCURRENT_JOBS`).

## Layout on the VM

```text
/srv/repo-digest/
  .env        # bootstrap settings and database passwords, chmod 600, never synced
  app/        # code, synced by scripts/deploy.sh (rsync --delete)
  data/       # DATA_DIR, owned by uid 10001 (the containers' user)
  postgres/   # Postgres data directory
```

`/srv/repo-digest/.env` is created once on the VM; its passwords are generated
there and never leave it:

```bash
POSTGRES_USER=repo_digest
POSTGRES_PASSWORD=<openssl rand -hex 24>
POSTGRES_DB=repo_digest
API_DATABASE_PASSWORD=<openssl rand -hex 24>   # login role of the api service
API_BIND=127.0.0.1                             # 0.0.0.0 publishes the API
API_PORT=8000
```

## Compose services

| Service | Published ports | Mounts | Database role | Configuration it can read |
|---|---|---|---|---|
| `postgres` | `127.0.0.1:5432` | `postgres/` | owner | |
| `migrate` | none | none | owner | runs `alembic upgrade head` and `repo-digest-manage ensure-api-role`, then exits; api and worker start only after it succeeded |
| `api` | `${API_BIND}:${API_PORT}` | none | `repo_digest_api` (member of `digest_api`) | `api_configuration` view: `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN`, `IMPORT_MODEL_DEFAULT` |
| `worker` | none | `data/` read-write | owner | all of `configuration` |

Ports published by Docker bypass host firewalls such as ufw. Restrict exposure
with `API_BIND` or with network-level rules outside the VM.

## Deploying

1. Create an untracked `.deploy.env` at the repository root:

   ```bash
   DEPLOY_HOST=<vm address>
   DEPLOY_PORT=<ssh port>
   DEPLOY_USER=stackops
   DEPLOY_KEY=./<key file>.pem
   # Optional: DEPLOY_ROOT=/srv/repo-digest, DEPLOY_COMPOSE="sudo docker compose"
   ```

2. Run `make deploy`. The script:
   - syncs the working tree to `/srv/repo-digest/app` with `rsync --delete`,
     excluding secrets, keys, virtualenvs, caches and local data
     (`scripts/deploy.exclude`);
   - runs `docker compose --env-file /srv/repo-digest/.env up -d --build
     --remove-orphans` on the VM. Images are built on the VM, and `migrate` runs on
     every deploy.

   On a fresh VM, start with `DEPLOY_SERVICES="postgres migrate" make deploy`,
   set the configuration (next section), then run `make deploy` for everything.
3. Roll back by checking out the previous commit locally and running
   `make deploy` again. Migrations must stay backward compatible for one release
   so that a rollback does not need a downgrade.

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
sudo docker compose --env-file ../.env restart api worker   # configuration is read at startup
```

Required: `GITHUB_TOKEN` (fine-grained, public repositories read-only),
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`. The other keys are optional; see
`WorkerConfig` in `src/repo_digest/config.py`.

## Database access from a workstation

Postgres is published only on the VM's loopback interface. Use an SSH tunnel:

```bash
ssh -N -L 15432:127.0.0.1:5432 -p <port> -i <key> stackops@<vm>
psql postgresql://repo_digest@localhost:15432/repo_digest
```

## Local development

```bash
make install                 # uv sync + pre-commit hooks
cp .env.example .env         # adjust if needed
make db-up                   # Postgres in Docker
make migrate
uv run repo-digest-manage set-config TELEGRAM_BOT_TOKEN   # and the other keys
make run-api                 # http://127.0.0.1:8000/healthz
make run-worker
make check-all               # lint, types, unit and integration tests
```
