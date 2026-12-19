# ADR 0022: A public image on GHCR, no deploys from CI

- Status: Accepted
- Date: 2026-12-12
- Supersedes: [ADR 0021](0021-ci-images-on-ghcr-and-manual-deploys.md)
- Amended by [ADR 0023](0023-configuration-from-the-environment.md) (2026-12-19): the
  configuration keys go into `.env` instead of `set-config`; CI smoke-tests the image first.

## Context

ADR 0021 had CI publish an image per master commit and a manual workflow deploy it to
the project's VM over SSH. Before that workflow was ever used, the direction changed:
the project should not be tied to one VM. Anyone who wants the agent pulls the
published image and runs it on their own machine with their own settings. A deploy
workflow would also need the VM's SSH port open to GitHub's runners and its key and
address in GitHub.

## Decision

- **CI** (`.github/workflows/ci.yml`) keeps its checks on every pull request and push
  (lint, mypy, unit tests, the lockfile and hygiene checks, the integration tests).
  For master commits and `v*` tags whose tests passed, it publishes the app image to
  **GHCR as a public package**, `ghcr.io/<owner>/<repo>`, for `linux/amd64` and
  `linux/arm64`:
  - master: `sha-<commit>`, `latest` and `master`;
  - a `vX.Y.Z` tag: `X.Y.Z` and `X.Y`.
- **No deploy from CI.** The deploy workflow is removed; nothing in GitHub holds a
  machine's address, SSH key or host key.
- **Running the image anywhere:** `compose.yaml` takes `APP_IMAGE`; with it set,
  Compose pulls the published image instead of building, so `compose.yaml`, a `.env`
  made from `compose.env.example` (database passwords, data root, image tag) and
  `repo-digest-manage set-config` for the secrets (ADR 0005, unchanged) are all a user
  needs.
- **The project's own VM** is one such user. `make deploy` keeps building on the VM;
  `DEPLOY_IMAGE=<image> make deploy` runs a published image instead (pulled without a
  login, tagged `repo-digest:latest`). `scripts/deploy.sh` still refuses while a job
  runs unless `DEPLOY_FORCE=1`.

## Consequences

- Each user picks their tag: `latest` follows master, `sha-<commit>` and release
  versions do not move. Release versions exist once `v*` tags are pushed.
- The image is public: it must never contain secrets. It holds only the code and the
  dependencies (`.dockerignore` lets through `pyproject.toml`, `uv.lock`, `src/`,
  `alembic.ini`, `README.md`, `LICENSE`); secrets stay in each user's database.
- arm64 is built under QEMU emulation, which makes the image job slower.
- Users still configure secrets through `set-config`, not environment variables: the
  `configuration` table remains the single place for them (ADR 0005).
- Deploys to the VM stay manual (`make deploy`), as before ADR 0021.

## Alternatives considered

- **Keep the deploy workflow of ADR 0021:** it ties the repository to one VM and needs
  its SSH port open to GitHub's address ranges.
- **Docker Hub:** better known, but it needs an account and a token in the
  repository's secrets, and anonymous pulls are rate limited; GHCR works with the
  run's own token and lists the image next to the repository.
- **amd64 only:** a faster image job, but Apple silicon machines would run it
  emulated and ARM servers not at all.
