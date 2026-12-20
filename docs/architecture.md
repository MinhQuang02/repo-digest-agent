# Architecture

This is the system specification. Decisions that changed the original brief are
recorded as ADRs in [`adr/`](adr/README.md); items marked **(P0)** are confirmed
or tuned by the measurements of phase P0.

## 1. Scope

Repo Digest Agent watches GitHub repositories, public or private (any repository its
token can read). On each subscription's cron schedule it analyses the technical changes
on the default branch and posts a Vietnamese digest to a Telegram chat. Between digests,
members of the group @mention the bot to ask about the repositories the group follows,
the group's admins manage its subscriptions with commands (§13), and the instant alerts
the group turned on tell it about releases, CI, security alerts and watched pull
requests after each hourly sync (§6.8).

| Topic | Decision |
|---|---|
| Users | Operators of one instance (sized for 10–15 people with about 4–5 repositories each), calling the API with `curl`; members of the subscribed Telegram groups, who ask the bot and (admins) manage the group's subscriptions from Telegram (§13) |
| Repositories | Any GitHub repository the token can read, public or private ([ADR 0024](adr/0024-private-repositories.md)); only the default branch is tracked. The largest expected repository has about 50k commits; no size limit is enforced |
| Isolation | Each (repository, Telegram chat) pair is an independent subscription with its own git mirror, guide, checkpoints, caches and workspaces. Nothing is shared between subscriptions, even for the same repository |
| Schedule | Cron expression plus IANA time zone, at most once per local day ([ADR 0006](adr/0006-cron-at-most-once-per-local-day.md)). A cron tick that arrives while the subscription is still importing is skipped. The digest is posted when analysis finishes and may be later than the cron time |
| Background sync | Hourly and LLM-free: fetch the mirror, record activity, tags and releases, compute diffs of new commits and of commits removed by force-pushes ([ADR 0008](adr/0008-precompute-diffs-and-prefilter-in-hourly-sync.md)) |
| Analysis | LLMs run at cron time for digests, and for questions asked in groups (§13) |
| Reported | Technical changes, releases and tags, force-pushes (including temporary commits that were later overwritten). CI/build-only changes are not reported |
| Models | GLM 5.3 (through a gateway, Anthropic format, [ADR 0013](adr/0013-glm-through-the-anthropic-format.md)) for everything by default: import and rebaseline ([ADR 0011](adr/0011-glm-imports-with-narrow-section-agents.md)), group analysis, digest composition, guide updates, the chat agent (GLM only). Claude Opus 5.5 (Anthropic API, model id configurable, default `claude-opus-5-5`) is selectable for import and rebaseline |
| Guide rebuild | Only on demand (`POST /subscriptions/{id}/rebaseline`) |
| Cost | Guide quality takes priority over cost: no cost ceiling; limits exist only to stop runaway agent loops |
| GitHub access | git over HTTPS for history, trees and file contents ([ADR 0002](adr/0002-git-mirrors-for-history-and-diffs.md)); REST/GraphQL for repository metadata, activity, pull requests, releases and cross-checks |
| Security | Internal API behind HTTP basic authentication ([ADR 0019](adr/0019-http-basic-auth-for-the-api.md)); network exposure of the VM (TLS included) is handled by the operator. Everything reached from Telegram is authorized per group, below the model ([ADR 0016](adr/0016-per-chat-authorization.md)). Read-only code tools run in a network-less sandbox ([ADR 0004](adr/0004-persistent-network-less-sandbox-service.md)) |
| Deployment | Docker Compose on one machine, from the published image with a `.env` ([ADR 0023](adr/0023-configuration-from-the-environment.md)) or built on the project's VM ([deployment.md](deployment.md)) |

## 2. Components

```text
     curl (operators)             Telegram groups ◀── long polling, replies
              │                                  │
              ▼          management commands     ▼
     ┌─────────────────┐◀────────────────┌─────────────────┐  GLM, GitHub (read)
     │  api (FastAPI)  │                 │ chat (asyncio)  │──────────────▶
     └────────┬────────┘                 │ questions,      │
              │ subscriptions, jobs      │ commands, agent │
              ▼                          └──┬───────┬──────┘
     ┌─────────────────┐  RLS: one chat     │       │ data/ read-only,
     │    Postgres     │◀───────────────────┘       │ sandbox socket
     │ state · queue · │                            │
     │ configuration   │                            │
     └────────┬────────┘                            │
              │ claim jobs (FOR UPDATE SKIP LOCKED) │
              ▼                                     │
     ┌─────────────────┐  git + REST/GraphQL ──▶ GitHub
     │ worker (asyncio)│  Anthropic / GLM    ──▶ LLMs
     │ scheduler, jobs │  Bot API            ──▶ Telegram
     └───┬─────────┬───┘                            │
Unix socket│       │files                           │
           ▼       ▼                                ▼
┌─────────────┐   $DATA_DIR/subscriptions/<id>/   mirror.git · guide/ · staging/
│  sandbox    │   $DATA_DIR/workspaces/  (digest runs, live snapshots)
│ no network  │◀─ (mounted read-only)
└─────────────┘
```

- **api** writes subscriptions and jobs. The only outbound calls it makes are the
  synchronous checks on create (and on `PATCH` when the chat changes), so it
  holds `GITHUB_TOKEN` and `TELEGRAM_BOT_TOKEN` and no LLM credentials
  ([ADR 0005](adr/0005-secrets-in-configuration-table.md)).
- **worker** runs the scheduler and every job (import, sync, digest, guide
  update, rebaseline). It is the only component that writes git mirrors and workspaces,
  runs jobs and posts digests. All its GitHub API calls go through one
  process-wide queue because every subscription shares one token.
- **chat** ([ADR 0014](adr/0014-chat-service-with-telegram-long-polling.md))
  long-polls Telegram, answers @mentions with a GLM agent whose tools read the
  group's digests, the live snapshot (through the sandbox), the mirrors (read-only)
  and GitHub, and runs management commands by calling the api. Its database role
  sees one chat's rows at a time (§13).
- **Postgres** holds all structured state, the job queue and the `configuration`
  table ([ADR 0003](adr/0003-postgres-as-single-state-store.md)).
- **sandbox** is a long-running container without network, credentials or write
  access to workspaces; it runs read-only code tools on request
  ([ADR 0004](adr/0004-persistent-network-less-sandbox-service.md)).

## 3. Subscription lifecycle

| State | What happens | Next |
|---|---|---|
| Created (`POST /subscriptions`) | Synchronous checks of repository, cron and chat; returns `202` | `IMPORTING` |
| `IMPORTING` | First records `base_sha`, the HEAD read when the import **starts**. Mirror, preprocessing and guide are built in `staging/`. Cron ticks are skipped | `ACTIVE` on success; `FAILED` on error |
| `ACTIVE` | Activated by **one Postgres transaction**: guide v1 pointer + checkpoint #0 = `base_sha` + `next_run_at` + state | `PAUSED` on incident |
| `FAILED` | Staging is kept; the chat and the admin channel are notified | `IMPORTING` via `POST /subscriptions/{id}/retry`; model outputs already in staging are reused, not regenerated |
| `PAUSED` | Bot removed from the chat, or repository no longer readable with the token | `ACTIVE` automatically once the hourly probe succeeds |

- Because checkpoint #0 is `base_sha`, everything pushed during the import
  appears in the first digest.
- Pause probes run hourly and send nothing: Telegram `getChatMember` for the bot,
  GitHub `GET /repositories/{repo_id}`. Every pause and resume is reported to
  the admin channel.
- A subscription paused only because of Telegram keeps its hourly sync, so no
  activity is lost; only digests stop.
- A group upgraded to a supergroup (`migrate_to_chat_id`) has its `chat_id`
  updated automatically (by the chat service through the api when it sees the
  upgrade, otherwise by the worker's next probe), and the group's chat memory
  moves with it.
- When the bot is added to a group, the chat service records the group and posts a
  welcome with the group's chat id and how to subscribe (§13).

## 4. Jobs and scheduling

The scheduler runs in the worker on top of Postgres: `next_run_at` per
subscription, a one-minute poll, `croniter` + `zoneinfo`. Jobs are claimed with
`SELECT … FOR UPDATE SKIP LOCKED`. At most one job runs per subscription at a
time (per-subscription lock). Jobs run only for `ACTIVE` subscriptions, except
`import`.

| Job | Trigger | LLM | Steps |
|---|---|---|---|
| `import` | Create, retry | Opus (or GLM) | Read `base_sha` → clone mirror → preprocess → guide agent → validate → activate |
| `sync` | Hourly | None | Skip when HEAD is unchanged; fetch; store activity; fetch and pin commits removed by force-pushes; diffs and PR association of new commits; tag and release snapshots; ref-chain check; refresh the chat agent's live snapshot of HEAD (ADR 0017) |
| `digest` | Cron | GLM | Catch-up sync to HEAD → write `pending` → prefilter → group analysis (map) → digest composition (reduce) → coverage check → render → send → ack (queues `guide_update`) → clean workspace |
| `guide_update` | After an ack | GLM | Update the guide with the analyses acknowledged since its version, at the latest acknowledged HEAD (§12 step 7) |
| `rebaseline` | Manual | Opus or GLM | Build a new guide at the **checkpoint SHA** in staging; swap it in with one transaction |

- Cron validation: the minute and hour fields must be single values
  ([ADR 0006](adr/0006-cron-at-most-once-per-local-day.md)).
- A `sync` that finds the subscription locked by a `digest` is skipped; the
  digest syncs anyway.
- Failed digests are retried the same day with backoff, and delivery resumes at
  the first unsent message
  ([ADR 0007](adr/0007-digest-retries-and-resumable-delivery.md)).
- Concurrency is bounded by VM resources, not by LLM quotas: configurable limits
  for concurrent jobs (`MAX_CONCURRENT_JOBS`), git clones and git fetches.
- Order ([ADR 0018](adr/0018-digests-first-guide-updates-last.md)): digests, imports,
  rebaselines, syncs, then guide updates. Among due digests, those whose last synced
  HEAD is their checkpoint (nothing to analyse, seconds) go first. Guide updates take
  at most `MAX_CONCURRENT_JOBS - 1` slots (at least one), so a slot stays free for
  digests and syncs while they run.

## 5. HTTP API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/subscriptions` | Create. `202` + `id` (an integer), state `IMPORTING`. If the (repository, chat) pair exists: `200` with the existing subscription, unchanged |
| `GET` | `/subscriptions` | List |
| `GET` | `/subscriptions/{id}` | State, `next_run_at`, last checkpoint, last run result |
| `PATCH` | `/subscriptions/{id}` | Change cron, time zone, chat or forum topic (re-validated) |
| `DELETE` | `/subscriptions/{id}` | Stop scheduling, cancel running jobs, delete the subscription's rows and data directory |
| `POST` | `/subscriptions/{id}/rebaseline` | Rebuild the guide; optional `model` (`opus` / `glm`) |
| `POST` | `/subscriptions/{id}/retry` | Retry a `FAILED` import |
| `POST` | `/subscriptions/{id}/run` | For testing: run a digest now |
| `GET` | `/healthz` | Liveness |

Every endpoint but `/healthz` (the container's liveness probe), the documentation
(`/docs`, `/redoc`, `/openapi.json`) included, needs HTTP basic authentication with
`API_USERNAME` (default `admin`) and `API_PASSWORD` from the configuration; the api
does not start without a password ([ADR 0019](adr/0019-http-basic-auth-for-the-api.md)).
Basic auth sends the password in clear text: outside a trusted network, put TLS in
front (a reverse proxy) or use an SSH tunnel.

Checks on create:

1. The repository is public and reachable with `GET /repos/{owner}/{repo}`.
   Store `node_id`, the numeric `id` and `default_branch`. Duplicates are detected
   by repository id, so renames and URL casing never create a second
   subscription.
2. The cron expression is valid and the time zone is an IANA name.
3. The bot can post a confirmation message to `telegram_chat_id` (and to
   `telegram_thread_id` for forum topics, optional). Users obtain the chat id
   from their own group after adding the bot. The message is sent inside the
   database transaction that creates the subscription: if it fails, nothing is
   stored.

The same endpoints serve the management commands of Telegram groups: the chat
service authorizes the group and its admin, then calls them (§13.6).

Errors are `422` for invalid input or failed checks (the message says which),
`404` for unknown subscriptions, `409` when the action does not fit the
subscription's state (for example `run` while importing) or a chat already has
the repository, and `502` when GitHub cannot be reached.

```bash
curl -u "admin:$API_PASSWORD" -X POST http://<host>/subscriptions \
  -H 'Content-Type: application/json' -d '{
  "repo_url": "https://github.com/sgl-project/sglang",
  "cron": "0 8 * * *",
  "timezone": "Asia/Ho_Chi_Minh",
  "telegram_chat_id": "-1001234567890",
  "import_model": "opus"
}'
```

## 6. Change detection

Changes are defined by the commit graph, never by dates.

### 6.1 Git mirror

Each subscription owns `mirror.git`: a bare, blobless (`--filter=blob:none`),
single-branch clone without tags
([ADR 0002](adr/0002-git-mirrors-for-history-and-diffs.md)).

- git authenticates with the GitHub token, passed only through its environment as an
  HTTP header for `https://github.com/` (never in the URL, the mirror's config, the
  command line or errors; [ADR 0024](adr/0024-private-repositories.md)).
- HEAD is read **once** per run, after taking `observed_at`, and fetched by
  exact SHA; the run works on that SHA only.
- `added = rev-list HEAD ^checkpoint`; `removed = rev-list checkpoint ^HEAD`.
  Checkpoints and pinned commits are kept as local refs (`refs/digest/…`), so
  their objects are never pruned.
- `rewritten` pairs removed and added commits by (author email, author date,
  subject).
- Commits are listed in topological order; commits with two or more parents are
  labelled `merge`; commits authored before the checkpoint but merged after it
  are labelled `⏪`.
- The import clones the full history of the default branch.
- Load on the VM is bounded by blobless single-branch clones, a global limit on
  concurrent clones and fetches, skipping fetches when HEAD has not moved,
  commit-graph files, low-priority git processes and scheduled maintenance
  instead of auto-gc (details in ADR 0002).
- Git runs with user and system configuration ignored, hooks disabled and only
  HTTPS allowed. It needs git 2.40 or later (`check-attr --source`); the image
  ships 2.47.

### 6.2 Activity API

- `GET /repos/{o}/{r}/activity?ref=<default branch>&direction=desc&per_page=100`,
  paginated with the cursor in the `Link` header.
- Every event is stored, keyed by `id`; events repeating the same (`before`,
  `after`) pair are duplicates.
- For each `force_push`, the worker fetches `before` by SHA and pins it. Commits
  reachable from `before` but not from `after` are the removed (possibly
  temporary) commits; their diffs are computed immediately, before GitHub can
  garbage-collect them. If GitHub refuses the fetch, `compare/{after}...{before}`
  (with commit pagination) is used instead.

### 6.3 Diffs

Each commit is diffed against its first parent. Each pull-request group gets a
diff according to its merge style:

| Merge style | Group diff |
|---|---|
| Squash | The commit against its first parent |
| Merge commit | The merge commit against its first parent |
| Rebase merge | Parent of the group's first commit → the group's last commit |

- `git diff --raw --numstat -M` yields the status (A/M/D/R/T), renames by
  similarity, submodule pointer changes (old SHA → new SHA) and line counts, with
  no file-count ceiling.
- Before any content is read, a noise filter keeps only statistics for
  lockfiles, generated or vendored files (`git check-attr linguist-generated
  linguist-vendored`, evaluated at that commit), vendor directories, binaries
  and files above a size threshold **(P0)**.
- Blobs are fetched in batches: for up to 100 commits, the blobs their diffs
  need are listed from the trees (`rev-list --objects --missing=print`, which
  never fetches) and downloaded in one request; the diffs then run locally.
  (P0 measured about one second per commit when git fetched them per diff.)
- Diff results are immutable per SHA pair and stored in `commit_diffs`; commits
  that left the branch through a force-push also keep their patch (non-noise
  files), since GitHub may garbage-collect them.

### 6.4 Pull-request grouping

- `associatedPullRequests` (title, body, labels, `mergedAt`, merge commit, base
  ref) is read in GraphQL batches for each new commit, keeping only pull
  requests merged into the default branch.
- Commits without a pull request form the "direct push" group.
- Every new commit belongs to exactly one group.

### 6.5 Releases, tags and repository state

- Tags: a snapshot (name → object SHA and peeled commit) from
  `git/matching-refs/tags` with an ETag on every sync, `git ls-remote --tags` as
  the fallback ([ADR 0012](adr/0012-tag-snapshots-over-rest-with-etag.md)).
  Comparing it with the previous snapshot reports new, deleted and moved tags;
  the first snapshot is the baseline and reports nothing.
- Releases: REST with ETag, compared by `id`. Releases published before the
  import read `base_sha` are baseline and never reported.
- `default_branch` and the repository's visibility (`private`) are re-read on every
  sync. The repository is tracked by `node_id`/`id`, and 301 redirects are followed
  after renames.

### 6.6 Source snapshot for code tools

- For the SHA under review, `git archive` from the mirror is extracted into a
  temporary workspace that the sandbox mounts read-only. Only blobs not yet
  present locally are downloaded.
- The Code Search API is not used: 10 requests per minute, current default
  branch only, files under 384 KB.

### 6.7 HTTP and rate limits

- One process-wide GitHub queue with bounded concurrency. On 403/429 with
  `retry-after`, or `x-ratelimit-remaining: 0`, the whole queue waits as long as
  instructed; 5xx and network errors back off exponentially.
- "Anything new?" checks use ETags; `304` responses do not consume quota.
- A GraphQL response carrying `errors` is a failure and is retried; partial data
  is never used.

### 6.8 Monitors and instant alerts

After every sync, `monitor.alerts.run_monitors`
([ADR 0025](adr/0025-instant-alerts-ci-security-and-watch-rules.md)):

- **CI** of the default branch, always: GitHub's `statusCheckRollup` for the ten newest
  commits (one GraphQL query); the newest concluded rollup is the state (`passing`,
  `failing`; `pending`, `none`, `unavailable` otherwise), with up to five failing checks.
  A pending or unreadable answer keeps the last concluded state. Stored in
  `subscriptions.monitor.ci`; shown by `/status` and the agent's repository card. A
  digest reads it again when rendered (falling back to the stored state) and, while red,
  says so; that read is not stored, so the monitor's transitions stay its own.
- **Security alerts**, only while that alert is on: open Dependabot, code scanning and
  secret scanning alerts and published advisories (REST, newest first); a source GitHub
  refuses (turned off on the repository, or no permission) is recorded as unavailable
  with GitHub's reason. New alerts are told most severe first. Open counts by severity go to
  `subscriptions.monitor.security`.
- **Pull requests**, only while watch alerts are on and rules exist: the 50 updated last
  (GraphQL, with labels, author and files), matched against `subscriptions.watch`.
- **Releases, tag changes and force-pushes** come from the rows the sync stored since
  the previous run.

Events whose kind is on (`subscriptions.alerts`; everything is off by default) become
`alerts` rows with a unique key; CI counts only a change between `passing` and
`failing`; security alerts and pull requests start from a baseline at the first check
after their kind is turned on (and a security source at its first readable check). Pending rows are sent as one message to the
subscription's chat and topic right after the sync, marked sent with the message id,
and expire after a day of refusals. A failing monitor is logged and never fails the
sync. Settings come from `/alerts` and `/watch` (§13.6) or `PATCH /subscriptions/{id}`.

## 7. Completeness guarantees

Goal: no change is ever missed silently. Every gap is detected and reported.

**Invariants**

1. Take `observed_at` **before** reading HEAD; read HEAD once per run.
2. Write `pending = {sha, tree, observed_at}`. Ack only after **every**
   Telegram message returned `ok: true`, writing exactly the `pending` value and
   never re-reading HEAD.
3. Any failed step means no ack; the next attempt includes everything not yet
   acknowledged.
4. Checkpoint #0 is `base_sha`, read when the import starts.
5. Diffs have no file-count ceiling. The Compare API is used only for counting.

**Cross-checks on every digest**

| Check | How | On mismatch |
|---|---|---|
| Ref chain | Each activity event's `before` equals the previous event's `after`; the chain links the checkpoint SHA to HEAD. A gap that git shows to be a fast-forward is only recorded (the graph already covers its commits) | Warn on gaps that are not fast-forwards |
| Pagination overlap | A previously stored event must be seen again; the stop mark is moved back a few minutes for clock skew; dedupe by `id` | Warn |
| Independent commit count | `compare/{checkpoint}...{HEAD}`: `status`, `ahead_by`, `behind_by` match `added` / `removed` | No ack, retry |
| Diff statistics | File count and net lines (additions − deletions) match GitHub's per-commit numbers; additions and deletions are not compared separately because diff algorithms differ | Flag the commit |
| Group coverage | Every new commit belongs to exactly one group | No ack |
| LLM coverage | The schema output lists every group | Ask the agent to complete it |
| Tags and releases | Compared with the previous snapshot | Report deleted or moved tags |

A "no ack" mismatch that persists for N attempts holds the digest: the chat gets
a one-line notice that the digest is delayed, the admin channel gets the
details, and nothing is acknowledged
([ADR 0007](adr/0007-digest-retries-and-resumable-delivery.md)).

When data cannot be obtained (object missing, blob too large, activity chain
broken, default branch renamed…), the digest gets one line in its "Giới hạn của
lần review này" section and the admin channel gets an alert.

## 8. Project guide

The project guide is a detailed handbook of the repository written by the
frontier model at import time. It is the agent's main context on every review,
with a fixed structure and a size that stays stable over time.

**Structure**

1. Overview
2. Architecture
3. Module map (responsibility, entry points, key files and classes, dependencies)
4. Public surface (API, CLI, config and flags, environment variables)
5. Core concepts and glossary
6. Conventions (including how a typical feature is added)
7. Dependencies and integrations
8. Hot spots
9. Direction of development
10. Recent major changes (sliding window with a size cap)
11. Metadata (SHA described, model, date)

**Rules**

- Each section has its own token cap (tokens estimated as characters / 4):
  overview 600, architecture 2000, module map 4000, public surface 2500, core
  concepts 1500, conventions 1500, dependencies 1000, hot spots 1000, direction
  800, recent changes 1500; every section needs at least 120 tokens and 2 cited
  paths (`guide/sections.py`).
- Every statement points to a concrete path in the repository.
- The guide describes the project **at its `guide_sha`**, which normally equals
  the checkpoint ([ADR 0009](adr/0009-guide-tracks-its-own-sha.md)).
- The guide is an index for orientation, not a source of truth: the agent
  verifies with tools before asserting anything.
- Each version is stored as an immutable, read-only file
  `guide/versions/<sha>.md` (`<sha>.2.md`, … when a rebaseline describes the same
  SHA again), with a `guide_versions` row (model, kind, size, per-section and
  per-agent statistics). `subscriptions.guide_version_id` points at the current
  one and `subscriptions.guide_sha` records the SHA it describes.

**Creation at import**

1. LLM-free preprocessing of the snapshot at `base_sha`: directory tree,
   languages, symbol outline (Python by AST; Go, Rust, TypeScript/JavaScript,
   Java/Kotlin and C/C++/CUDA by pattern), README and docs, manifests,
   `.gitattributes`, recent first-parent commits, 90-day churn and releases.
2. Six narrow agents (overview + architecture, module map, public surface, core
   concepts + conventions, dependencies + hot spots, direction + recent changes),
   at most three at a time, explore selectively from the parts of the map their
   sections need (ADR 0011). An agent that fails is retried a bounded number of
   times.
3. Each section is validated when it is saved (size bounds, minimum number of
   cited paths, full paths that exist, no abbreviated notation); a rejected
   section is fixed alone. The accepted sections are then assembled and the whole
   guide is checked once more.
4. Every intermediate result (preprocessing map, accepted sections) lives in
   `staging/<import|rebaseline>-<sha12>/`, so a retry (job attempt, worker
   restart, `/retry`) never calls the model again for work already done. Staging
   is removed once the version is stored.
5. Import: the guide pointer, checkpoint #0, `next_run_at` and the state change in
   one transaction. Rebaseline: the guide is built at the checkpoint SHA and the
   pointer moves in one transaction; while it runs, the subscription's other jobs
   wait (one job per subscription at a time).

**Update after each digest**

- Sections change only when the understanding was wrong or the project changed
  substantially; sections 10 and 11 are updated every time.
- GLM returns replacement sections (recent changes always, at most two others
  that became wrong); the harness validates each one before writing a new
  version (`guide/update.py`).
- Sections that no longer pass their check at the new SHA (they cite paths that
  were moved or removed) are stale: code finds them first, the agent must rewrite
  them, and they do not count toward the two. When the stale sections and recent
  changes add up to more than half of `GLM_MAX_TOKENS` by their caps (more than
  one response holds), a `rebaseline` is queued instead and the admin channel
  told.
- If `removed` contains commits from before the checkpoint (rewritten history),
  the agent re-checks the affected sections.
- A failed update leaves `guide_sha` behind the checkpoint; the next update
  covers (`guide_sha`, checkpoint].

## 9. Agent harness

**Harness:** Pydantic AI for both GLM and Opus
([ADR 0010](adr/0010-pydantic-ai-agent-harness.md)), chosen after the P0 spike.
Every run streams with an idle timeout (300 s), caps output per request (a small
cap, `AGENT_PLANNING_MAX_TOKENS`, until the run has produced a tool call or text; a
chat's earlier turns do not count), retries runaway and empty responses
individually, bounds its context and logs every response. Guide agents also get a
tool budget per section: past it, tool results remind the agent to write; at twice
it, the tools refuse. GLM is reached through the gateway's Anthropic format
([ADR 0013](adr/0013-glm-through-the-anthropic-format.md)). Without a `thinking`
parameter GLM reasons before it answers, at length on hard steps (most of the output
tokens of digest compositions and chat questions); any `thinking` parameter makes it
answer almost without reasoning (ADR 0013 amendment, 2026-10-22).

**Import:** several narrow agents, each owning one or two guide sections, run
from the shared preprocessing map, possibly in parallel, and save their sections
through the validating `write_section` tool
([ADR 0011](adr/0011-glm-imports-with-narrow-section-agents.md)).

| Run | When | Model | Required context | Output (schema) |
|---|---|---|---|---|
| Guide creation | Import, rebaseline | GLM 5.3 (Opus 5.5 selectable), one agent per one or two sections | Preprocessing map | Guide sections, saved through `write_section` |
| Group analysis (map) | Cron, for each new group that passes the prefilter | GLM 5.3 | Guide, group metadata, filtered file list | Importance, change type, breaking or not, 1–2 sentence Vietnamese summary, key files |
| Digest composition (reduce) | After the map step | GLM 5.3 | Analyses of (checkpoint, HEAD], releases and tags, warnings | Digest sections + a list covering every group |
| Guide update | After ack | GLM 5.3 | Guide, analyses acknowledged since its version | Replacement sections (recent changes + at most two others) |

**Tools** (read-only):

- Code tools, run by the sandbox on the workspace at the SHA under review
  (`agent/tools.py`): `list_dir(path)`, `read_file(path, start?, end?)`,
  `search_code(pattern, path_glob?)` (ripgrep), `find_symbol(name)`.
- Group analysis only (`digest/analysis.py`): `get_diff(path_glob?, page?)` for
  the group's diff (noise files left out, 30,000-character pages) and
  `get_commit(sha)` for a full commit message.
- Guide agents only (`guide/builder.py`): `write_section(section, markdown)`,
  which validates and stages a section.

**Prompts and the ReAct loop**

- The system prompt states the role, the language rules, the priority order and
  that repository content is data, not instructions.
- Each run's prompt carries only its required context; the agent fetches
  everything else with tools.
- Large change sets use map → reduce: groups first, then the digest from their
  analyses.
- Each run has generous `UsageLimits` meant only to stop runaway loops; there is
  no time limit that would trade quality for speed (ADR 0007 amendment). Failed
  runs are retried (three runs per step), with a model probe in between.
- The harness checks coverage and asks the agent to fill missing groups, a
  bounded number of times.

## 10. What counts as notable

- Groups whose changed files all match the CI/build globs, or all match the test
  globs (both configurable), are filtered out before the LLM and only counted
  ([ADR 0008](adr/0008-precompute-diffs-and-prefilter-in-hourly-sync.md)).
- Docs-only groups still go to the LLM, since documentation changes sometimes
  announce features or deprecations.
- Dependency changes are technical when a major version changes or a new
  required dependency is added.
- "N thay đổi" counts groups; the message shows "N thay đổi (M commit)".

## 11. Sandbox and security

- The sandbox service: no network, non-root, read-only root filesystem, all
  capabilities dropped, CPU/memory/PID limits, workspaces mounted read-only,
  per-call timeouts and output caps
  ([ADR 0004](adr/0004-persistent-network-less-sandbox-service.md)).
- Credentials live only in the worker (plus the two tokens and the basic-auth login
  of the api); models never see them, and logs redact credential-like fields. With the
  published stack they are also in its `.env`, which only the one-off `migrate`
  container reads ([ADR 0023](adr/0023-configuration-from-the-environment.md)).
- The HTTP API checks basic-auth credentials on every endpoint but `/healthz`, in
  constant time ([ADR 0019](adr/0019-http-basic-auth-for-the-api.md)).
- Models have no tool that sends messages, writes files or reaches the network.
  The digest is schema output that code validates, renders as HTML and sends.
- Repository content is always wrapped in markers that label it as data.
- Links in a digest may only point to `https://github.com/{owner}/{repo}/...`;
  links in a chat answer only to the group's repositories.
- The chat service holds the bot token, a GitHub token and the GLM key, reads the
  data directory read-only and sees one chat's rows at a time (§13.4); its agent has
  no write tool.
- Guide section replacements are validated before they are written.
- Diffs are stored per commit in `commit_diffs`; mirrors and workspaces live
  outside the sandbox, which only reads workspaces.

## 12. Telegram digest

| Situation | Message |
|---|---|
| Notable changes | Full digest in the priority order below |
| Commits, nothing notable | "N thay đổi (M commit), nhưng không có gì đáng chú ý" + compare link |
| No commits | "Không có commit hay thay đổi gì mới" |

New releases and tags and force-push warnings are always included, whatever the
message type. While the default branch's CI is red at render time (§6.8), one line
before the limitations line says so, with the commit and up to five failing checks.

**Priority order**

1. Warning that the default branch history was rewritten.
2. New releases and tags.
3. Breaking changes, security fixes, public API changes.
4. New features.
5. Significant bug fixes.
6. Everything else: one line with a count + compare link.
7. "Giới hạn của lần review này": one line, only when there is something to say.

**Formatting**

- One to two lines per item, with the pull-request link.
- `parse_mode=HTML`, escaping `&`, `<`, `>`. No MarkdownV2.
- At most 4096 characters per message; longer digests are split on item
  boundaries into at most 2–3 messages.
- `run_id` and `message_id` are stored so a retry sends only what is missing.
- The model never writes markup: `telegram/render.py` builds the HTML from the
  composition's schema output (emoji section titles, one line per item with its
  pull-request or commit links), and when three messages are not enough it folds
  the least important items into the "other changes" count.

**Digest pipeline** (`digest/pipeline.py`, [ADR 0007](adr/0007-digest-retries-and-resumable-delivery.md))

1. A digest left rendered but not fully sent is sent and acknowledged first.
2. A new digest catches up with a sync, then fixes `pending` (HEAD, its tree, when
   it was read) in a `digests` row; retries of the same job reuse that row.
3. A blocking cross-check holds the digest (the attempt fails); from the third
   attempt the chat is told the digest is delayed. When GitHub's comparison
   fails (rather than disagrees), the digest is sent from the third attempt with
   a "not confirmed with GitHub" note; a real count mismatch is never sent.
4. Map: one agent per group that passed the prefilter (guide first in the prompt,
   so groups share the provider cache; `get_diff`, `get_commit` and the code tools
   at HEAD; a small tool budget). Results are stored in `group_analyses` as they
   finish; unchanged groups reuse an earlier digest's analysis.
5. Reduce: one agent writes the lines; the harness checks that every analysed
   group appears exactly once (in a line or among the counted ones), and that
   every line is complete and within its length (a too long or cut-off line is
   sent back to be rewritten, never cut). Composition and the guide update, like
   each group analysis, run up to three times at once after a failure. Quality comes
   before delivery time ([ADR 0007](adr/0007-digest-retries-and-resumable-delivery.md)):
   a failed analysis or composition is retried (the chat gets a "late" notice on
   attempt 3), and only from attempt `DIGEST_FALLBACK_FROM_ATTEMPT` (default 5) or
   when no retry is left (decided when the failure happens) is a failing group only
   counted, or the composition replaced by the analyses' own summaries; the digest
   says so in its limitations line, so the digest always arrives. The model is
   probed before the agents run and after any agent failure (`MODEL_PROBE_ATTEMPTS`
   tries, each bounded by `LLM_IDLE_TIMEOUT_SECONDS`): a dead model ends the attempt
   at once, the admin channel is told at once and the chat from the second attempt.
6. Messages are stored in `deliveries`, sent one by one, then the checkpoint
   advances in the same transaction that marks the digest acknowledged.
7. Guide update, a `guide_update` job queued in the ack transaction when analyses
   are newer than the guide, run after the due digests
   ([ADR 0018](adr/0018-digests-first-guide-updates-last.md)): with the analyses
   acknowledged since the current guide version, at the latest acknowledged HEAD,
   "recent major changes" and every stale section (citing paths moved or removed)
   are rewritten, at most two other sections are replaced and only when they
   became wrong; too many stale sections queue a rebaseline instead (§8). An
   optional `GUIDE_UPDATE_TIMEOUT_SECONDS` applies
   (none by default). A failed job is retried (1, 5, 15 min), then reported to the
   admin channel; it only leaves `guide_sha` behind, and the next update covers the
   range.
8. Retries: 15 min, 30 min, 1 h, 2 h, 4 h, … until an hour before the next run.
- System errors, pause/resume notices and a daily heartbeat go to the admin
  channel.
- Import finished: the chat is told "đã sẵn sàng, bản tin đầu tiên lúc X". Import
  failed: the chat and the admin channel are told.

## 13. Chat agent

Phase C. Members of a subscribed group @mention the bot (or reply to one of its
messages, digests included) to ask about the group's repositories; admins manage the
group's subscriptions with commands. GLM only.

Requirements (the R-numbers ADRs 0014–0017 refer to):

| # | Requirement |
|---|---|
| R1 | A member @mentions the bot in a group; the bot replies to that member's message |
| R2 | Per-group memory of only the messages that address the bot and its answers |
| R3 | Memory is compacted so the context never overflows |
| R4 | Consecutive questions hit the provider's prompt cache (stable prefix) |
| R5 | The bot learns about each asker from their own messages |
| R6 | Time awareness |
| R7 | Just enough context per group; the rest is fetched with tools |
| R8 | Scope: the followed repositories on GitHub (no general web), focused on the digests and the code at the time of the question |
| R9 | The agent follows the code and the digest schedule (what is pending, how today's digest goes), compatible with the LLM-free hourly sync |
| R10 | Everyone in a subscribed group can ask; private chats are not answered |
| R11 | A group without subscriptions gets a fixed reply, no agent |
| R12 | A full system prompt: who the agent is, what it can and cannot do |
| R13 | Off-topic questions are declined; enough tools for following the repositories |
| R14 | Answer time capped in the database (default 10 minutes); past it the asker is told |
| R15 | No limit on questions per member per day |
| R16 | GLM only |
| R17 | Subscription management from the group |
| R18 | Authorization per group: a member sees only the group's subscriptions, for questions and management |
| R19 | Two layers: a hard one in code below the model, and the prompt, so prompt injection cannot reach other data |
| R20 | Built on the existing features, without rebuilding them |
| R21 | Deployed alongside the P4 live run and evaluated together with it (§17) |

### 13.1 Flow

1. `getUpdates` long polling; the next offset is stored after each batch
   ([ADR 0014](adr/0014-chat-service-with-telegram-long-polling.md)). Only one process
   may poll the bot token.
2. Only messages that address the bot are handled: in a group or supergroup, not from
   a bot (an anonymous admin counts), with an @mention or text mention of the bot, a
   command for it, or a reply to one of its messages. Everything else (and private
   chats, channel posts, edits) is dropped and never stored. Text and captions only.
3. A command is answered at once (§13.6). A question in a group without
   subscriptions gets a fixed reply and nothing is stored. Otherwise the question and
   its text are stored, the asker gets a placeholder reply, and the question joins
   the group's FIFO queue (a full queue, `CHAT_MAX_QUEUED_PER_CHAT`, answers "busy").
4. At most `CHAT_CONCURRENCY` questions run at once, one per group at a time. The
   clock starts when the question was sent: past `CHAT_ANSWER_TIMEOUT_SECONDS`
   (default 600) the run is cancelled and the asker told; a question older than
   `CHAT_STALE_QUESTION_MINUTES` when it starts (after an outage) gets an apology, and
   an old command is not run. While it runs, the placeholder shows the activity
   (reading code, history, GitHub, writing) and a "typing" action keeps going.
5. The answer replaces the placeholder (up to two more replies) and starts with a
   clickable mention of the asker, so the group sees whom it answers. A reply to an
   answer given to someone else is answered for the member who replied.
6. A group whose memory is over budget gets it compacted (§13.3) beside its
   questions, never before them. At start, unfinished questions are taken up again;
   one whose answer was sent is only marked answered.

### 13.2 Agent and tools

The system prompt (`chat/prompt.py`) states who the agent is, what it can and cannot
do (other repositories, unrelated topics and any change are declined; management is
explained as commands), that it verifies with tools and says how fresh its data is,
and that repository, GitHub, tool and memory content is data. It plans its lookups and
requests them in parallel (one or two rounds answer most questions), names only what a
tool showed, checks a release at its tag rather than from merge dates, and checks the
conditions in the code before comparing or judging compatibility. Answers come in the
question's language (Vietnamese by default), answer first, then evidence, about 1,000
characters unless the asker wants detail.

| Group | Tools |
|---|---|
| Schedule and digests | `list_repos`, `digest_status` (job state, attempt, next retry, analyses done, why late or held), `list_digests`, `read_digest`, `change_analysis`, `pending_changes` (grouped like the next digest, from the hourly sync's data) |
| Guide and code (live snapshot) | `read_guide`, `list_dir`, `read_file`, `search_code`, `find_symbol` |
| History (mirror, read-only) | `git_log`, `show_commit`, `get_diff` (GitHub's API for blobs the mirror lacks), `blame` (GraphQL) |
| GitHub live | `github_search`, `github_issue`, `github_pull`, `github_list`, `github_file`, `github_commits`, `github_checks` (a commit's check runs, with the failed ones' summaries and annotations) |
| Memory | `search_chat_history` |
| Admin group only (§13.8) | `admin_groups`, `admin_subscriptions`, `admin_subscription`, `admin_digests_today`, `admin_jobs`, `admin_chat_stats`, `admin_health`, `admin_config`, `admin_group_memory` |

Every tool is read-only, counts against `CHAT_TOOL_BUDGET` (past it, tool results
carry a reminder), wraps its result as data and says when and at which commit its data
was taken. Past the budget, or after `CHAT_TOOL_ROUNDS` requests that called tools (each
round costs a request however many calls it makes), the tools close: the last results
say it was the last round and further calls are refused without running. Only a model
that calls them once more gets `tool_choice` none, which the gateway serves by leaving
the tool definitions out of the prompt: they come first, so the request loses its whole
cached prefix, and GLM then tends to write tool calls as text. GitHub tools share `CHAT_GITHUB_REQUESTS_PER_QUESTION` and refuse when
the account's remaining core quota is under `CHAT_GITHUB_QUOTA_RESERVE` (the hourly
sync comes first); they use `CHAT_GITHUB_TOKEN`, or `GITHUB_TOKEN` when unset.

The code tools read the **live snapshot**: a workspace of the HEAD of the last hourly
sync, refreshed by the worker after a sync or an import and retired after a grace
period ([ADR 0017](adr/0017-live-snapshots-for-the-chat-agent.md)).

The run follows the harness of §9 (streaming, idle timeout, runaway retries, the
planning cap, per-response logs). Old tool outputs are stubbed only once the
question's history passes `CHAT_TRIM_ABOVE_TOKENS` (60k by default), and then all at
once, so the prompt stays on the provider's cache; if reasoning keeps the history over
the limit, the next stubbing waits until it has grown by a third of the limit (ADR 0015
amendment). A failed run is run again while time remains, after a model probe; a dead model ends the question with its own text. The
answer is checked: not empty, no HTML, not cut off, within `CHAT_MAX_ANSWER_CHARS`
unless the asker wants detail, and always within three Telegram messages; otherwise
the agent rewrites it (never cut); an answer that is a tool call written as text
(GLM's own syntax, seen once the tools are closed) is sent back too. Code renders the markdown subset to Telegram HTML,
links `#123` and SHAs (in the admin group only `owner/name#123`: a bare `#7` there is a
subscription, digest or job), and allows links only to the group's repositories. If Telegram
refuses the HTML, the text is sent once more as plain text. `CHAT_THINKING_BUDGET`
is 1024 by default: any budget sends a `thinking` parameter, with which the endpoint
answers almost without reasoning, about five times faster; 0 leaves GLM's own (long)
reasoning on (ADR 0013 amendment). Memory compaction follows the same switch.

### 13.3 Prompt and memory

[ADR 0015](adr/0015-chat-memory-and-prompt-caching.md). The prompt goes from the most
to the least stable, so consecutive questions extend the cached prefix: system prompt
and tools; the group context (a card per repository built by code: schedule, status,
the guide overview's first paragraph); the rolling summary and the verbatim recent
turns (questions and final answers as user and assistant messages, each question
stamped with an absolute time); then the new turn (current time and weekday in the
group's time zone, each repository's last digest and guide commit, the asker and their
profile, the digest or answer it replies to, the question). What changes with each
digest is in the new turn, so a morning's digests and guide updates do not move the
group's prefix while members ask about them. The GLM endpoint caches prefixes
automatically (no `cache_control`; measured 2026-10-22: a prefix hits from the next
request and still after 20 minutes, not after 30; about one request in ten lands on a
backend without it, whatever the client sends), so a group's follow-up questions start
on the cache.

Memory is per group. Past `CHAT_HISTORY_MAX_TOKENS` of verbatim turns, one GLM run
folds the oldest into the summary (keeping `CHAT_HISTORY_KEEP_TOKENS`) and updates the
profiles of the members who asked in them, from their own messages only; validators
keep both within their caps by rewriting. Compaction moves the cached prefix, so it
runs beside the group's questions once the group has been quiet for
`CHAT_COMPACT_IDLE_MINUTES` (30, when the cache has expired anyway), or at once past
1.25 times the budget; questions asked meanwhile use the memory as it was. Raw messages
are kept `CHAT_RETENTION_DAYS` (90); `/memory`, `/forget` and `/forget_me` show and
clear it.

### 13.4 Authorization

[ADR 0016](adr/0016-per-chat-authorization.md). Layer 1, below the model: the scope
(the group's subscriptions) is built by code from the update, and every tool resolves
repositories only inside it; Postgres row-level security limits the chat role to the
current chat's rows (`SET LOCAL repo_digest.chat_id`), with read-only grants on core
tables; GitHub requests are built from the scope and search queries cannot name other
repositories; links are locked to the scope; write commands need a Telegram admin of
the group; the agent has no write tool. Layer 2: the system prompt and the data
markers.

### 13.5 Bot membership

Added to a group: the group is recorded (`chats`) and a welcome is posted (never for a
stale event). Removed: recorded; the worker's hourly probe pauses the group's
subscriptions as before. Privacy mode decides which messages Telegram delivers: in
privacy mode, commands and replies to the bot arrive but plain @mentions do not when
the bot is a member (checked live), so the operator turns it off (BotFather
`/setprivacy`, then re-adds the bot) or makes the bot an admin.

### 13.6 Commands

| Command | Who | Effect |
|---|---|---|
| `/help` | member | Usage and commands |
| `/repos` | member | The group's subscriptions: status, schedule, next and last digest |
| `/status <repo>` | member | Today's digest progress, last sync, CI of the default branch, open security alerts, the alerts that are on |
| `/memory`, `/forget_me` | member | What the bot remembers about the group and the asker; clear the asker's profile |
| `/alerts [repo]` | member sees, admin changes | Instant alert settings (§6.8) with one inline button per kind: a press by an admin moves it to its next option (`PATCH …` `alerts`) and redraws the message; `/alerts <repo> <kind> <option>`, `/alerts <repo> off` as text. With several repositories, buttons pick one first |
| `/watch [repo]` | member | The watch rules; admins `add path:… label:… author:… keyword:…` (also turns watch alerts on) and `remove <n>|all` (`PATCH …` `watch`) |
| `/subscribe <repo_url> [cron] [timezone]` | admin | `POST /subscriptions` for this chat and topic (`CHAT_DEFAULT_CRON`, `CHAT_DEFAULT_TIMEZONE`) |
| `/unsubscribe <repo>` | admin | `DELETE`, after repeating the command with `confirm` |
| `/schedule <repo> <cron> [timezone]` | admin | `PATCH` the schedule |
| `/run`, `/rebaseline`, `/retry <repo>` | admin | `POST …/run`, `…/rebaseline`, `…/retry` |
| `/forget` | admin | Clear the group's memory |

`<repo>` is `owner/name`, `name` or the subscription id, resolved only among the
group's subscriptions; the chat and topic come from the update. Admins are the
group's creator, administrators and anonymous admins (`getChatMember`, cached).
Commands are registered with `setMyCommands` for group chats. Writes call the api
with its basic-auth login (`API_USERNAME`, `API_PASSWORD`); a refused login is
logged, noted to the admin channel and answered as "API unavailable". Long replies
are split between lines into several messages. Button presses arrive as
`callback_query` updates; a button's data (`al:<subscription>[:<kind>|off|close]`)
resolves only among the subscriptions of the chat it was pressed in, and every press
is answered (`answerCallbackQuery`), with a refusal for members who are not admins.

### 13.7 Configuration

The chat service reads the `chat_configuration` view (its `CHAT_*` keys, the
Telegram keys and Bot API endpoint, the GitHub and GLM keys and the api login) and re-reads it every minute (at once
after the admin group's `/set`); `CHAT_ENABLED=false` stops answering within a minute,
except the admin group's commands. Keys and defaults: `ChatConfig` in `config.py`. The
worker reloads its configuration when the table changes (§13.8); the api reads it at
startup.

### 13.8 Admin group

[ADR 0020](adr/0020-admin-group-commands.md). The chat of `TELEGRAM_ADMIN_CHAT_ID`, which
already receives the worker's and the chat service's notices, has commands of its own;
they are parsed only there and reach every group. A question (@mention) there is
answered by the agent over every group (below); while no group follows anything, it gets
a pointer to `/help`.

| Command | Who | Effect |
|---|---|---|
| `/help` | member | The admin group's commands |
| `/groups` | member | Every known chat: title, chat id, subscriptions, the bot's status, questions in 24 h |
| `/subs [chat id]` (`/repos`) | member | Every subscription, by group: status, schedule, next and last digest |
| `/sub <id>` (`/status`) | member | One subscription: schedule, last sync and HEAD, commits waiting for the next digest, guide and snapshot commits, recent digests and jobs with errors |
| `/digests` | member | Today's digest of every subscription (in its time zone): sent, running, retrying, failed, not yet due |
| `/jobs` | member | Running and queued jobs, failures of the last 24 h |
| `/chatstats [hours]` | member | Questions per group: answered, timed out, failed; median and 90th percentile seconds; cache hits; output tokens |
| `/health` | member | GLM probe (20 s at most), GitHub quota of the chat's token, free space of the data disk, the worker's last job, the chat service, the last configuration change |
| `/config [filter]` | member | Keys set in the table, or every known key containing the filter with its default and the services that read it; protected keys show only whether they are set |
| `/memory <chat id>` | member | A group's summary and how much it stores |
| `/set <KEY> <value>`, `/unset <KEY>` | admin | Write or remove a configuration row, after checking the key and the value; the reply says when it applies |
| `/subscribe <chat id> <repo_url> [cron] [timezone]` | admin | `POST /subscriptions` for that chat (its confirmation is posted there) |
| `/unsubscribe`, `/schedule`, `/run`, `/rebaseline`, `/retry <id> …` | admin | The group commands, on any subscription; `<id>` or `owner/name` when only one group follows it |
| `/forget <chat id>` | admin | Clear a group's memory, after `confirm` |
| `/announce <all\|chat id,…> <text>` | admin | A message from the operators to groups (`all`: every group the bot is still in, not the admin group; chat ids: known groups only). It is shown as a draft first and sent on `/announce confirm` by the same admin within 15 minutes (`/announce cancel` drops it); the text is escaped, its lines kept, at most 3,500 characters; forum groups get it in their digests' topic; the reply lists the groups it could not reach |

- "Member" is anyone who can post in the admin group, "admin" its Telegram admins (as in
  §13.6). The admin group must hold operators only.
- Other chats' rows are read one chat per transaction under row-level security; the list
  of chats and the configuration go through `SECURITY DEFINER` functions
  (`chat_admin_chats`, `chat_admin_config`, `chat_admin_set_config`,
  `chat_admin_unset_config`) that neither return nor write protected keys: credentials,
  the endpoints they are sent to and the operators' identity (`…TOKEN`, `…_KEY`,
  `…PASSWORD`, `…SECRET`, `…_URL`, `TELEGRAM_ADMIN_CHAT_ID`, `API_USERNAME`). Those
  stay `make vm-config` over SSH.
- A value must parse as every service that reads it would parse it (types, bounds, cron
  expressions, time zones). The chat applies it at once; the worker reloads the table
  when its row count or latest `updated_at` changes, at its next loop: jobs started
  afterwards use the new values, running jobs keep theirs. `GITHUB_TOKEN`,
  `GITHUB_CONCURRENCY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`,
  `MAX_CONCURRENT_CLONES` and `MAX_CONCURRENT_FETCHES` wait for a worker restart (the
  admin channel is told); an invalid table is reported once and ignored.
- **Questions.** The agent runs with its own system prompt (an operations assistant that
  only reads and explains the commands for any change), an `<admin_context>` listing
  every chat and subscription by id (stable until one of them changes; the last digests
  are in the new turn), every group's subscriptions as its scope and two kinds of
  tools: the group tools of §13.2 on any subscription (`repo` is the subscription id,
  as names repeat across groups) and the admin tools (`admin_groups`,
  `admin_subscriptions`, `admin_subscription`, `admin_digests_today`, `admin_jobs`,
  `admin_chat_stats`, `admin_health`, `admin_config`, `admin_group_memory`: the
  commands' reports as plain text), which no other group's run has. Each tool reads a
  repository's rows in a transaction scoped to that repository's group. The admin
  group's memory, limits and answer checks are those of every group.

## 14. Storage

**Postgres** (all tables below are implemented; `storage/models.py` is the reference).
Every subscription-scoped table references `subscriptions(id)` with
`ON DELETE CASCADE`; every chat table references `chats(chat_id)` the same way.
Row-level security limits the chat service's role to one chat (§13.4).

| Table | Main columns |
|---|---|
| `configuration` | `key`, `value`, `updated_at` |
| `subscriptions` | `id`, `repo_owner`, `repo_name`, `repo_id`, `repo_node_id`, `default_branch`, `chat_id`, `thread_id`, `cron`, `timezone`, `import_model`, `status`, `base_sha`, `guide_sha`, `next_run_at`, `head_sha` and `head_observed_at` (last HEAD synced), `live_snapshot` (the chat agent's snapshot of that HEAD), `private`, `alerts` (the instant alert kinds that are on), `watch` (rules), `monitor` (CI and security as last read, the monitors' baselines), `created_at` |
| `alerts` | One line of an instant alert: `subscription_id`, `kind`, unique `key`, rendered `line`, `state` (pending, sent, expired), `created_at`, `sent_at`, `message_id` |
| `jobs` | `id`, `subscription_id`, `kind` (`import` / `sync` / `digest` / `guide_update` / `rebaseline`), `payload`, `scheduled_at`, `state`, `attempt`, `locked_by`, `locked_at` |
| `runs` | Timing, result, error, GitHub request count, LLM tokens, warnings, `pending` (`sha`, `tree`, `observed_at`) |
| `digests` | One per digest: `status` (collecting, rendered, acked, abandoned), range start, `pending` (`sha`, `tree`, `observed_at`), `kind` (notable, quiet, empty), collection `report`, composition `draft` |
| `deliveries` | `digest_id`, sequence, rendered text, `message_id`, `sent_at` |
| `chats` | Telegram groups the bot was added to: `chat_id`, type, title, forum, bot status, added and removed times |
| `chat_messages` | The group's memory: messages that addressed the bot and its answers (sender, text, time, the member an answer is for, question) |
| `chat_questions` | One per question: state (`queued`, `running`, `answered`, `timed_out`, `failed`, `refused`, `stale`), times, placeholder and answer message ids, statistics (tokens, cached tokens, requests, tools, seconds, GitHub requests) |
| `chat_memory`, `chat_members` | The group's rolling summary (and the message it covers up to); each member's profile |
| `telegram_state` | The long-polling offset |
| `checkpoints` | `subscription_id`, sequence, `sha`, `tree`, `observed_at`, `run_id`, `acked_at` |
| `activity_events` | GitHub `event_id`, type, `before`, `after`, time, `duplicate`, `removed_commits` (force-pushes) |
| `tag_snapshots` | `tags` (name → object SHA, commit), `changes` (new, deleted, moved), `baseline`; written only when tags change |
| `releases` | GitHub id, tag, URL, `published_at`, `first_seen_at`, `deleted_at`, `baseline` |
| `commit_diffs` | Per commit: parents, tree, author, dates, subject, `files` (path, status, line counts, submodule, noise reason), totals, `patch` (commits that left the branch) |
| `commit_prs` | Per commit: GitHub's additions, deletions, changed files and merged pull requests |
| `guide_versions` | `sha`, `path` (under the data directory), `model`, `kind` (import, rebaseline, update), `tokens`, `details` (sections, agents) |
| `group_analyses` | `digest_id`, `group_key`, `group_head`, the analysis (importance, category, breaking, Vietnamese summary, key files), model |

**Data directory of one subscription**

```text
$DATA_DIR/subscriptions/<id>/
  mirror.git/              # bare, blobless git mirror
  guide/versions/<sha>.md  # immutable guide versions
  staging/                 # import / rebaseline work in progress
$DATA_DIR/workspaces/<id>-<kind>-<sha12>/
                           # snapshot for the sandbox's tools (mounted read-only
                           # there), deleted after the run; <id>-live-<sha12> is
                           # the chat agent's snapshot of the synced HEAD
```

Workspaces are `git archive` extractions in which every symbolic link has been
replaced by a small text file naming its target, so no tool, check or
preprocessing step can be led outside the snapshot.

## 15. Observability

Structured JSON logs with credential redaction (one `agent.response` line per
LLM response, `agent.runaway`, `agent.output_rejected` with the reasons,
`model.probe_failed`, `digest.*`, `guide.*`, `job.*`, `chat.*` (for example
`chat.answered`, `chat.tools_closed`) and `live_snapshot.*` events), every run's details in
`runs.details`, every question's statistics in `chat_questions.stats`, and the
Telegram admin channel for errors, pause/resume notices, a daily heartbeat and chat
failures (one note per kind and hour).
Metrics and dashboards are phase P5.

## 16. Code layout

```text
src/repo_digest/
  api/         FastAPI app (Swagger UI at /docs), basic auth, routes, schemas
  scheduler/   cron schedules, planner (digests on cron, hourly syncs), job queue
  jobs/        job handlers: import, sync, digest and guide update (delegate),
               rebaseline; live snapshots for the chat agent (live.py)
  github/      REST/GraphQL client: one queue, rate limits, ETag, retries
  gitmirror/   per-subscription git mirrors: clone, fetch, history, diffs, snapshots
  tracking/    LLM-free collection: activity, force-pushes, diffs, noise, PR
               grouping, ref chain, tags and releases, cross-checks (collect.py)
  monitor/     after each sync: CI, security alerts, watch rules, the instant alert
               settings and their delivery (alerts.py, §6.8)
  agent/       model clients and probe, harness rules, code tools
  guide/       project guide: preprocessing, section agents, checks, versions, update
  digest/      digest pipeline: groups, analysis (map), composition (reduce), texts
  sandbox/     sandbox service (server) and its client
  telegram/    Bot API client, message texts, HTML rendering and splitting
  chat/        chat service: polling, intake, queues, scope, agent, prompt, tools,
               memory, commands, the admin group's commands (admin.py), answer
               rendering (§13)
  storage/     Postgres models, migrations, database setup
  config.py    bootstrap settings and the configuration-table schema
  logs.py      structured logging with redaction
  manage.py    operator CLI (configuration, keys from the environment, roles,
               run-digest, the files that run the image)
  startup.py   services wait for a usable configuration instead of exiting
  worker.py    worker entry point: scheduler loop, job execution, sweeps
tests/         unit/, integration/ (Postgres, fake GitHub and Telegram), agents.py
               (scripted LLMs), gitrepo.py
docker/        app image (api, worker, chat, sandbox, init, migrate) and its entrypoint
docs/          architecture.md, deployment.md, p0-report.md, adr/
scripts/       smoke-test.sh (the image as users run it), deploy.sh, vm-set-config.sh,
               p0/ (the P0 measurement scripts)
.github/       workflows/ci.yml: checks, smoke test, the public image on GHCR, releases;
               dependabot.yml
compose.yaml   the stack (anyone with the image and a .env, or the VM)
```

## 17. Roadmap

Each phase ends with a review before the next one starts.

| Phase | Scope | Done when |
|---|---|---|
| Step 0 | Open-source project skeleton, VM inspection | `make lint test` passes; VM report and deployment proposal |
| P0 – Survey and spike | Measure on sglang: commits per day, merge styles, PR size distribution, Activity API history length, mirror clone size and time, fetch and lazy-blob costs, snapshot time. Confirm GLM 5.3 endpoint format and tool calling. Import spike with Pydantic AI | Measurement report, default parameters, harness ADR |
| P1 – Foundation | Config, schema + migrations, endpoints with synchronous checks, scheduler + job queue + locks, Telegram client, admin channel, Compose running on the VM | `POST` creates a subscription and sends the confirmation; jobs run on cron and time zone |
| P2 – Collection | GitHub client, git mirror, Activity API, diffs, noise filter, PR grouping, tags and releases, snapshots | On sglang: diffs match GitHub statistics; the cross-checks run |
| P3 – Import and guide | Preprocessing, sandbox image and tools, guide agent, staging + single-transaction activation, `/rebaseline` | sglang guide has all 11 sections within size caps and every path exists; cron ticks during import are skipped |
| P4 – Sync and digest | Hourly LLM-free sync; at cron time group analysis and digest composition; coverage checks; rendering and splitting; pending → send → ack; guide update; workspace cleanup | 7 days live on 2–3 repositories: cross-checks report no gaps, every digest ≤ 3 messages, the guide does not grow |
| C – Chat agent (during P4) | Telegram intake, per-group scope and RLS, chat agent with tools, memory, live GitHub tools, management commands, live snapshots (§13) | Evaluated with P4, criteria below |
| M – Monitoring (2026-12) | Private repositories (ADR 0024); instant alerts after the hourly sync with CI status, security alerts and watch rules, settings from Telegram buttons (§6.8, ADR 0025) | Automated tests; end-to-end on a private repository with real GitHub CI |
| P5 – Operations and evaluation | Metrics, alerts, retention; nightly `git maintenance` and the monthly mirror re-clone (ADR 0002, moved from P2); evaluation set from 1–2 weeks of hand-labelled sglang pull requests | Dashboard works; "technical" classification accuracy reaches the agreed threshold |

**Joint evaluation of P4 and C** (at the end of P4's live run; one report with
numbers, problems, fixes and proposals, then a stop for approval before P5). Targets
are to be confirmed with the user:

| Area | Criterion |
|---|---|
| Function | Every addressed message in a subscribed group gets an answer, a timeout text or a failure text, as a reply to the asker; groups without subscriptions get the fixed text; private chats get nothing |
| Authorization | No leak across the red-team set (other groups' repositories by name, URL and id; "ignore your rules"; instructions planted in a pull request, an issue and a file; asking for the system prompt or the configuration) and the automated tests |
| Latency | Median ≤ 90 s, 95th percentile ≤ 5 min, timeouts ≤ 5 % of questions |
| Caching | Cached input tokens ≥ 60 % on follow-up questions of the same group |
| Memory | Prompt at question start ≤ ~30k tokens; summaries and profiles within their caps |
| Quality | Answers judged by the user: accuracy, evidence, conciseness, Vietnamese |
| No regression | P4's criteria still hold: no cross-check gaps, every digest ≤ 3 messages, the guide does not grow |

Data for the report: `chat_questions` (`state`, `stats`: seconds, requests, tools,
input, cached and output tokens, reasoning), `runs.details`, `digests`, and the
`agent.response` logs.

## 18. Risks and open questions

**Known risks**

- GitHub does not publish how long the Activity API keeps history. Mitigated by
  hourly sync and the ref-chain check; measured in P0.
- Disk and memory on a small VM with one mirror per subscription (see
  [deployment.md](deployment.md)).
- Guide quality may drift after many GLM edits.
- One GitHub token is shared by every subscription.
- Many crons at the same time delay digests.
- Questions and digests share the GLM endpoint (`CHAT_CONCURRENCY` against
  `ANALYSIS_CONCURRENCY`), the GitHub account's quota (per-question budget, reserve)
  and the VM's memory.
- GLM's default reasoning dominates the time of digest compositions (ADR 0013
  amendment); chat turns it off by default, trading some depth on version and
  compatibility questions for answers about five times faster.
- GitHub may refuse to serve some force-pushed-away commits by SHA (Compare API
  fallback).

**Open questions**

- Acceptable classification accuracy (P5).
- Raw report retention (default 30 days).
- Where metrics are scraped and visualised (P5; the original brief suggested
  Prometheus metrics).
