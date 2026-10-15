# Deployment

The service runs on a single VM with Docker Compose. Development happens locally
against its own Compose stack. Code reaches the VM through `scripts/deploy.sh`
over SSH: there is no registry and no CI pipeline yet.

> Status: proposal from Step 0. `compose.yaml`, `compose.dev.yaml` and the images
> arrive in phase P1; the commands below describe the target workflow.

## Environments

| | Local development | VM (production) |
|---|---|---|
| Postgres | `compose.dev.yaml`, published on `127.0.0.1:5432` | Compose service, published only on the VM's loopback (`127.0.0.1:5432`) |
| api, worker | `make run-api`, `make run-worker` on the host (uv) | Compose services built from `docker/app.Dockerfile` |
| sandbox | `compose.dev.yaml` | Compose service built from `docker/sandbox.Dockerfile`, `network_mode: none` |
| Bootstrap settings | `.env` at the repository root (from `.env.example`) | `/srv/repo-digest/.env` (`chmod 600`) |
| Secrets | `configuration` table in the dev database | `configuration` table on the VM ([ADR 0005](adr/0005-secrets-in-configuration-table.md)) |

## Reference VM

The first deployment target is small: **2 vCPU, 3.8 GiB RAM, no swap, 20 GB
disk (about 16 GB free)**, Ubuntu 22.04. Outbound HTTPS to GitHub, Telegram,
Anthropic, Docker Hub and PyPI works. Docker is not installed yet. Network
exposure (security groups, firewall) is managed by the operator.

### Resource budget

| Service | Memory limit | Notes |
|---|---|---|
| postgres | 512 MiB | Small dataset; tune `shared_buffers` accordingly |
| api | 256 MiB | |
| worker | 1.5 GiB | git, HTTP, LLM calls; one clone and two fetches at a time ([ADR 0002](adr/0002-git-mirrors-for-history-and-diffs.md)) |
| sandbox | 768 MiB | ripgrep and symbol indexing, per-call limits |
| OS + page cache | ~0.8 GiB | |

- **Memory:** without swap, a peak (large clone + agent run) can trigger the OOM
  killer. Agreed: a 4 GiB swap file is added when the VM is set up in P1.
- **Disk:** Docker images take about 2–3 GB and Postgres stays small. Git mirrors
  dominate: (blobless mirror size) × (number of subscriptions), plus temporary
  workspaces. With about 16 GB free, the target of roughly 75 subscriptions
  probably does not fit. Agreed: the operator enlarges the disk, sized from the
  mirror measurements of P0.
- **CPU:** clones and fetches are serialized and low-priority; digest
  concurrency defaults to 2.

## Layout on the VM

```text
/srv/repo-digest/
  .env        # bootstrap settings, chmod 600, never synced or committed
  app/        # code, synced by scripts/deploy.sh (rsync --delete)
  data/       # DATA_DIR: subscriptions/<id>/{mirror.git,guide,staging,cache,workspaces,reports}
  postgres/   # Postgres data directory
```

## Compose services (P1)

| Service | Network | Published ports | Mounts | Credentials |
|---|---|---|---|---|
| `postgres` | internal | `127.0.0.1:5432` | `postgres/` | bootstrap only |
| `migrate` | internal | none | none | bootstrap only; runs `alembic upgrade head` and exits before api/worker start |
| `api` | internal + egress | API port, bound as the operator decides | none | `GITHUB_TOKEN`, `TELEGRAM_BOT_TOKEN` |
| `worker` | internal + egress | none (metrics port on the internal network) | `data/` read-write, sandbox socket | all |
| `sandbox` | none | none | `data/…/workspaces` read-only, sandbox socket | none |

Note: ports published by Docker bypass host firewalls such as ufw. Restrict
exposure with the bind address in `compose.yaml` or with network-level rules
outside the VM.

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
     excluding secrets, keys, virtualenvs and caches (`scripts/deploy.exclude`);
   - runs `docker compose --env-file /srv/repo-digest/.env up -d --build
     --remove-orphans` on the VM. Images are built on the VM, and the `migrate`
     service applies migrations before api and worker start.
3. Roll back by checking out the previous commit locally and running
   `make deploy` again. Migrations must stay backward compatible for one release
   so that a rollback does not need a downgrade.

## Secrets and configuration

- `/srv/repo-digest/.env` holds only the bootstrap settings from `.env.example`.
- Application secrets go into the `configuration` table. For example, from a
  workstation (the value travels over SSH stdin, not in a command line):

  ```bash
  ssh -p <port> -i <key> stackops@<vm> \
    'cd /srv/repo-digest/app && sudo docker compose --env-file ../.env exec -T postgres \
       psql -U repo_digest -d repo_digest' <<'SQL'
  INSERT INTO configuration (key, value, updated_at)
  VALUES ('GITHUB_TOKEN', '<value>', now())
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
  SQL
  ```

- Restart `api` and `worker` after changing configuration
  (`docker compose restart api worker`).

## Database access from a workstation

Postgres is published only on the VM's loopback interface. Use an SSH tunnel:

```bash
ssh -N -L 15432:127.0.0.1:5432 -p <port> -i <key> stackops@<vm>
psql postgresql://repo_digest@localhost:15432/repo_digest
```

## Local development

```bash
make install                              # uv sync + pre-commit hooks
cp .env.example .env                      # adjust if needed
docker compose -f compose.dev.yaml up -d  # Postgres + sandbox (P1)
make migrate
make run-api                              # http://127.0.0.1:8000/healthz
make run-worker
```

## VM setup (P1)

- Install Docker Engine and the Compose plugin from Docker's apt repository.
- The deploy user runs Docker through `sudo` (`DEPLOY_COMPOSE="sudo docker
  compose"`, the default); it is not added to the `docker` group.
- Add a 4 GiB swap file.
- The operator enlarges the disk once P0 has measured mirror sizes.
