# ADR 0021: CI publishes images to GHCR, deploys pull them by hand

- Status: Superseded by [ADR 0022](0022-public-image-without-deploys-from-ci.md)
- Date: 2026-12-12

## Context

Every check ran only on a developer's machine (`make check-all`), and `make deploy`
synced the working tree to the VM and built the image there. Nothing stopped a deploy
of untested or uncommitted code, the build used the CPU and memory of a 2 vCPU,
3.8 GiB VM that also runs the digests, and a rollback meant checking out an old commit
and building it again. A deploy also has to wait for running jobs: restarting the
worker requeues a running job, which counts as one of its attempts.

## Decision

- **CI** (GitHub Actions, `.github/workflows/ci.yml`) runs on every pull request and
  every push to master: lint, mypy, unit tests and the hygiene hooks; the integration
  tests (Postgres through testcontainers on the runner's Docker); then the app image
  is built. For master commits only, once both test jobs passed, the image is pushed
  to GHCR as `ghcr.io/<owner>/<repo>:sha-<commit>` (and `:master`). The image is the
  same `docker/app.Dockerfile` build for every service.
- **Deploys are started by hand** (`.github/workflows/deploy.yml`, `workflow_dispatch`
  with a commit, an optional `DEPLOY_SERVICES` and `force`) in the GitHub
  environment `production`, one at a time. The workflow deploys only a commit whose
  image exists, which means it passed CI on master.
- The workflow runs `scripts/deploy.sh` with `DEPLOY_IMAGE`. The VM logs in to GHCR
  with the run's own `GITHUB_TOKEN` (sent over SSH stdin, logged out after the pull),
  pulls the image, gets the synced tree as before, tags the image `repo-digest:latest`
  and runs `docker compose up -d --no-build`. Every other compose command on the VM
  (`run --rm migrate …`, `restart`) keeps working unchanged, on the deployed image.
- `scripts/deploy.sh` refuses to deploy while a job is running (from the `jobs` table,
  through `psql` in the Postgres container) unless `DEPLOY_FORCE=1`, for both paths.
- `make deploy` without `DEPLOY_IMAGE` still builds on the VM, as a fallback.

## Consequences

- Only tested commits reach the VM through the workflow; a rollback is a deploy of an
  older commit, which pulls its image again (only the deployed image stays on the VM).
- The VM no longer builds images in the normal path; it needs outbound HTTPS to
  `ghcr.io`.
- GitHub-hosted runners connect to the VM over SSH from Azure's address ranges, which
  are wide and change: the VM's SSH port must accept them (key-only login), or
  deploys need a runner with a fixed address or a tunnel.
- The SSH private key, the VM's address and its host key are GitHub secrets of the
  `production` environment. No application secret leaves the `configuration` table
  (ADR 0005); the registry token lives only for the run.
- A deploy that adds a required key still needs its order (`services: postgres
  migrate`, then `make vm-config`, then a full deploy).

## Alternatives considered

- **Run `scripts/deploy.sh` from Actions as it was** (build on the VM): no registry,
  but the VM keeps building, and an image cannot be checked or rolled back by commit.
- **A self-hosted runner on the VM**: no inbound SSH, but a runner with `sudo docker`
  on production and less memory for the digests.
- **Deploy automatically after every green master run**: deploys that need an order
  (new required keys, chat-only deploys) and the wait for running jobs make a person
  the better trigger for now.
