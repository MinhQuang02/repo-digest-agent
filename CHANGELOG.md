# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Project skeleton: uv + `pyproject.toml` (Python 3.12, `src/` layout), ruff,
  mypy (strict), pytest with pytest-asyncio and respx, pre-commit, Makefile.
- Structured JSON logging with credential redaction.
- API application with a `/healthz` liveness endpoint; worker entry point with
  graceful shutdown.
- Alembic migration scaffold (async engine, URL from `DATABASE_URL`).
- `scripts/deploy.sh` for SSH + rsync deployment to the VM.
- Documentation: architecture specification, deployment proposal, ADRs
  0001–0009, contributor guide, code of conduct and security policy.
- Phase P1 (foundation):
  - Postgres schema and first Alembic migration: configuration, subscriptions,
    jobs, runs, checkpoints; `api_configuration` view and `digest_api` role so the
    api reads only its own keys.
  - Configuration loaded from the `configuration` table; `repo-digest-manage`
    CLI (`set-config`, `list-config`, `check-config`, `ensure-api-role`).
  - HTTP API: create (with synchronous repository, cron and chat checks), list,
    get, patch, delete, run, retry, rebaseline.
  - Cron schedules with time zones, at most once per local day (DST-safe).
  - Job queue with `SKIP LOCKED` claims, one running job per subscription,
    retries with backoff, leases; worker loop with planning, concurrency limit
    and a daily admin heartbeat.
  - GitHub and Telegram clients with retries and rate-limit handling; admin
    channel notifications.
  - Import activates subscriptions (checkpoint #0 in one transaction); hourly sync
    pauses and resumes subscriptions on repository or chat problems. Guide
    building and digests are placeholders.
  - Docker image, `compose.yaml` (VM) and `compose.dev.yaml`; `scripts/vm-set-config.sh`.
- Phase P2 (collection):
  - Per-subscription blobless git mirrors with bounded clones and fetches, low
    priority, a disk guard, batched blob downloads, diffs with renames and line
    counts, linguist attributes and snapshots.
  - GitHub client as the process-wide queue: shared rate-limit pause, ETags per
    subscription, GraphQL with error retries, Activity API, comparisons, commit
    statistics with merged pull requests, tags and releases.
  - Hourly sync: HEAD by ETag, activity events (dedupe, pagination overlap),
    force-pushes (removed commits fetched, pinned, diffs and patches stored, API
    fallback), diffs and pull-request facts of new commits, tag snapshots
    (ADR 0012) and releases.
  - Noise filter (lockfiles, vendored, generated, binary, large files) and the
    CI/test prefilter globs; pull-request grouping for squash, rebase and merge
    styles plus direct pushes.
  - Cross-checks: ref chain (fast-forward gaps only recorded), pagination
    overlap, commit counts against the Compare API, diff statistics against
    GitHub, group coverage; problems reported to the admin channel.
  - The cron digest is a dry run until P4; `repo-digest-manage run-digest`.
  - The worker removes data directories of deleted subscriptions.
- `digest_readonly` role, `configuration_keys` view and
  `repo-digest-manage ensure-readonly-role`: read-only database access for
  operators (DataGrip, psql) without configuration values.
- Phase P0: survey and spike scripts (`scripts/p0/`), P0 report with
  measurements and default parameters, ADR 0010 (Pydantic AI harness) and
  ADR 0011 (GLM 5.3 imports with narrow section agents).
