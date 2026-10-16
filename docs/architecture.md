# Architecture

This is the system specification. Decisions that changed the original brief are
recorded as ADRs in [`adr/`](adr/README.md); items marked **(P0)** are confirmed
or tuned by the measurements of phase P0.

## 1. Scope

Repo Digest Agent watches public GitHub repositories. On each subscription's
cron schedule it analyses the technical changes on the default branch and posts
a Vietnamese digest to a Telegram chat.

| Topic | Decision |
|---|---|
| Users | 10–15 internal users, about 4–5 repositories each, calling the API with `curl` |
| Repositories | Public GitHub repositories only; only the default branch is tracked. The largest expected repository has about 50k commits; no size limit is enforced |
| Isolation | Each (repository, Telegram chat) pair is an independent subscription with its own git mirror, guide, checkpoints, caches and workspaces. Nothing is shared between subscriptions, even for the same repository |
| Schedule | Cron expression plus IANA time zone, at most once per local day ([ADR 0006](adr/0006-cron-at-most-once-per-local-day.md)). A cron tick that arrives while the subscription is still importing is skipped. The digest is posted when analysis finishes and may be later than the cron time |
| Background sync | Hourly and LLM-free: fetch the mirror, record activity, tags and releases, compute diffs of new commits and of commits removed by force-pushes ([ADR 0008](adr/0008-precompute-diffs-and-prefilter-in-hourly-sync.md)) |
| Analysis | LLMs run only at cron time |
| Reported | Technical changes, releases and tags, force-pushes (including temporary commits that were later overwritten). CI/build-only changes are not reported |
| Models | GLM 5.3 (GreenNode endpoint, Anthropic format, [ADR 0013](adr/0013-glm-through-the-anthropic-format.md)) for everything by default: import and rebaseline ([ADR 0011](adr/0011-glm-imports-with-narrow-section-agents.md)), group analysis, digest composition, guide updates. Claude Opus 5.5 (Anthropic API, model id configurable, default `claude-opus-5-5`) is selectable for import and rebaseline |
| Guide rebuild | Only on demand (`POST /subscriptions/{id}/rebaseline`) |
| Cost | Guide quality takes priority over cost: no cost ceiling; limits exist only to stop runaway agent loops |
| GitHub access | git over HTTPS for history, trees and file contents ([ADR 0002](adr/0002-git-mirrors-for-history-and-diffs.md)); REST/GraphQL for repository metadata, activity, pull requests, releases and cross-checks |
| Security | Internal API without authentication; network exposure of the VM is handled by the operator. Read-only code tools run in a network-less sandbox ([ADR 0004](adr/0004-persistent-network-less-sandbox-service.md)). Prompt injection is a low priority |
| Deployment | One VM, Docker Compose ([deployment.md](deployment.md)) |

## 2. Components

```text
            curl (internal users)
                     │
                     ▼
            ┌─────────────────┐  repository and chat checks
            │  api (FastAPI)  │─────────────▶ GitHub, Telegram (create / patch only)
            └────────┬────────┘
                     │ subscriptions, jobs
                     ▼
            ┌─────────────────┐
            │    Postgres     │  state · job queue · configuration
            └────────┬────────┘
                     │ claim jobs (FOR UPDATE SKIP LOCKED)
                     ▼
            ┌─────────────────┐  git + REST/GraphQL ──▶ GitHub
            │ worker (asyncio)│  Anthropic / GLM    ──▶ LLMs
            │ scheduler, jobs │  Bot API            ──▶ Telegram
            └───┬─────────┬───┘
     Unix socket│         │files
                ▼         ▼
     ┌─────────────┐   $DATA_DIR/subscriptions/<id>/
     │  sandbox    │   mirror.git · guide/ · staging/
     │ no network  │◀─ workspaces/ (mounted read-only)
     └─────────────┘
```

- **api** writes subscriptions and jobs. The only outbound calls it makes are the
  synchronous checks on create (and on `PATCH` when the chat changes), so it
  holds `GITHUB_TOKEN` and `TELEGRAM_BOT_TOKEN` and no LLM credentials
  ([ADR 0005](adr/0005-secrets-in-configuration-table.md)).
- **worker** runs the scheduler and every job (import, sync, digest,
  rebaseline). It is the only component that runs git, calls LLMs, talks to the
  sandbox and posts digests. All GitHub API calls go through one process-wide
  queue because every subscription shares one token.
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
| `PAUSED` | Bot removed from the chat, or repository no longer accessible | `ACTIVE` automatically once the hourly probe succeeds |

- Because checkpoint #0 is `base_sha`, everything pushed during the import
  appears in the first digest.
- Pause probes run hourly and send nothing: Telegram `getChatMember` for the bot,
  GitHub `GET /repositories/{repo_id}`. Every pause and resume is reported to
  the admin channel.
- A subscription paused only because of Telegram keeps its hourly sync, so no
  activity is lost; only digests stop.
- A group upgraded to a supergroup (`migrate_to_chat_id`) has its `chat_id`
  updated automatically.

## 4. Jobs and scheduling

The scheduler runs in the worker on top of Postgres: `next_run_at` per
subscription, a one-minute poll, `croniter` + `zoneinfo`. Jobs are claimed with
`SELECT … FOR UPDATE SKIP LOCKED`. At most one job runs per subscription at a
time (per-subscription lock). Jobs run only for `ACTIVE` subscriptions, except
`import`.

| Job | Trigger | LLM | Steps |
|---|---|---|---|
| `import` | Create, retry | Opus (or GLM) | Read `base_sha` → clone mirror → preprocess → guide agent → validate → activate |
| `sync` | Hourly | None | Skip when HEAD is unchanged; fetch; store activity; fetch and pin commits removed by force-pushes; diffs and PR association of new commits; tag and release snapshots; ref-chain check |
| `digest` | Cron | GLM | Catch-up sync to HEAD → write `pending` → prefilter → group analysis (map) → digest composition (reduce) → coverage check → render → send → ack → guide update → clean workspace |
| `rebaseline` | Manual | Opus or GLM | Build a new guide at the **checkpoint SHA** in staging; swap it in with one transaction |

- Cron validation: the minute and hour fields must be single values
  ([ADR 0006](adr/0006-cron-at-most-once-per-local-day.md)).
- A `sync` that finds the subscription locked by a `digest` is skipped; the
  digest syncs anyway.
- Failed digests are retried the same day with backoff, and delivery resumes at
  the first unsent message
  ([ADR 0007](adr/0007-digest-retries-and-resumable-delivery.md)).
- Concurrency is bounded by VM resources, not by LLM quotas: configurable limits
  for concurrent jobs, git clones and git fetches.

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

Errors are `422` for invalid input or failed checks (the message says which),
`404` for unknown subscriptions, `409` when the action does not fit the
subscription's state (for example `run` while importing) or a chat already has
the repository, and `502` when GitHub cannot be reached.

```bash
curl -X POST http://<host>/subscriptions -H 'Content-Type: application/json' -d '{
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
- `default_branch` is re-read on every sync. The repository is tracked by
  `node_id`/`id`, and 301 redirects are followed after renames.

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
- If `removed` contains commits from before the checkpoint (rewritten history),
  the agent re-checks the affected sections.
- A failed update leaves `guide_sha` behind the checkpoint; the next update
  covers (`guide_sha`, checkpoint].

## 9. Agent harness

**Harness:** Pydantic AI for both GLM and Opus
([ADR 0010](adr/0010-pydantic-ai-agent-harness.md)), chosen after the P0 spike.
Every run streams with an idle timeout (300 s), caps output per request (a small
cap until the run has produced a tool call or text), retries runaway and empty
responses individually, bounds its context and logs every response. Guide agents
also get a tool budget per section: past it, tool results remind the agent to
write; at twice it, the tools refuse. GLM is reached through the gateway's
Anthropic format, where reasoning is opt-in
([ADR 0013](adr/0013-glm-through-the-anthropic-format.md)).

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
- Credentials live only in the worker (plus the two tokens of the api); models
  never see them, and logs redact credential-like fields.
- Models have no tool that sends messages, writes files or reaches the network.
  The digest is schema output that code validates, renders as HTML and sends.
- Repository content is always wrapped in markers that label it as data.
- Links in a digest may only point to `https://github.com/{owner}/{repo}/...`.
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
message type.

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
7. Guide update with the analyses acknowledged since the current guide version:
   "recent major changes" is rewritten, at most two other sections are replaced
   and only when they became wrong (an optional `GUIDE_UPDATE_TIMEOUT_SECONDS`,
   none by default). A failure leaves `guide_sha` behind and is reported to the
   admin channel; the next update covers the range.
8. Retries: 15 min, 30 min, 1 h, 2 h, 4 h, … until an hour before the next run.
- System errors, pause/resume notices and a daily heartbeat go to the admin
  channel.
- Import finished: the chat is told "đã sẵn sàng, bản tin đầu tiên lúc X". Import
  failed: the chat and the admin channel are told.

## 13. Storage

**Postgres** (all tables below are implemented; `storage/models.py` is the reference).
Every subscription-scoped table references `subscriptions(id)` with
`ON DELETE CASCADE`.

| Table | Main columns |
|---|---|
| `configuration` | `key`, `value`, `updated_at` |
| `subscriptions` | `id`, `repo_owner`, `repo_name`, `repo_id`, `repo_node_id`, `default_branch`, `chat_id`, `thread_id`, `cron`, `timezone`, `import_model`, `status`, `base_sha`, `guide_sha`, `next_run_at`, `head_sha` and `head_observed_at` (last HEAD synced), `created_at` |
| `jobs` | `id`, `subscription_id`, `kind` (`import` / `sync` / `digest` / `rebaseline`), `scheduled_at`, `state`, `attempt`, `locked_by`, `locked_at` |
| `runs` | Timing, result, error, GitHub request count, LLM tokens, warnings, `pending` (`sha`, `tree`, `observed_at`) |
| `digests` | One per digest: `status` (collecting, rendered, acked, abandoned), range start, `pending` (`sha`, `tree`, `observed_at`), `kind` (notable, quiet, empty), collection `report`, composition `draft` |
| `deliveries` | `digest_id`, sequence, rendered text, `message_id`, `sent_at` |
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
                           # there), deleted after the run
```

Workspaces are `git archive` extractions in which every symbolic link has been
replaced by a small text file naming its target, so no tool, check or
preprocessing step can be led outside the snapshot.

## 14. Observability

Structured JSON logs with credential redaction (one `agent.response` line per
LLM response, `agent.output_rejected` with the reasons, `model.probe_failed`,
`digest.*` and `job.*` events), every run's details in `runs.details`, and the
Telegram admin channel for errors, pause/resume notices and a daily heartbeat.
Metrics and dashboards are phase P5.

## 15. Code layout

```text
src/repo_digest/
  api/         FastAPI app (Swagger UI at /docs), routes, schemas
  scheduler/   cron schedules, planner (digests on cron, hourly syncs), job queue
  jobs/        job handlers: import, sync, digest (delegates), rebaseline
  github/      REST/GraphQL client: one queue, rate limits, ETag, retries
  gitmirror/   per-subscription git mirrors: clone, fetch, history, diffs, snapshots
  tracking/    LLM-free collection: activity, force-pushes, diffs, noise, PR
               grouping, ref chain, tags and releases, cross-checks (collect.py)
  agent/       model clients and probe, harness rules, code tools
  guide/       project guide: preprocessing, section agents, checks, versions, update
  digest/      digest pipeline: groups, analysis (map), composition (reduce), texts
  sandbox/     sandbox service (server) and its client
  telegram/    Bot API client, message texts, HTML rendering and splitting
  storage/     Postgres models, migrations, database setup
  config.py    bootstrap settings and the configuration-table schema
  logs.py      structured logging with redaction
  manage.py    operator CLI (configuration, roles, run-digest)
  worker.py    worker entry point: scheduler loop, job execution, sweeps
tests/         unit/, integration/ (Postgres), agents.py (scripted LLM), gitrepo.py
docker/        app image (api, worker, sandbox)
docs/          architecture.md, deployment.md, adr/
scripts/       deploy.sh, vm-set-config.sh
```

## 16. Roadmap

Each phase ends with a review before the next one starts.

| Phase | Scope | Done when |
|---|---|---|
| Step 0 | Open-source project skeleton, VM inspection | `make lint test` passes; VM report and deployment proposal |
| P0 – Survey and spike | Measure on sglang: commits per day, merge styles, PR size distribution, Activity API history length, mirror clone size and time, fetch and lazy-blob costs, snapshot time. Confirm GLM 5.3 endpoint format and tool calling. Import spike with Pydantic AI | Measurement report, default parameters, harness ADR |
| P1 – Foundation | Config, schema + migrations, endpoints with synchronous checks, scheduler + job queue + locks, Telegram client, admin channel, Compose running on the VM | `POST` creates a subscription and sends the confirmation; jobs run on cron and time zone |
| P2 – Collection | GitHub client, git mirror, Activity API, diffs, noise filter, PR grouping, tags and releases, snapshots | On sglang: diffs match GitHub statistics; the cross-checks run |
| P3 – Import and guide | Preprocessing, sandbox image and tools, guide agent, staging + single-transaction activation, `/rebaseline` | sglang guide has all 11 sections within size caps and every path exists; cron ticks during import are skipped |
| P4 – Sync and digest | Hourly LLM-free sync; at cron time group analysis and digest composition; coverage checks; rendering and splitting; pending → send → ack; guide update; workspace cleanup | 7 days live on 2–3 repositories: cross-checks report no gaps, every digest ≤ 3 messages, the guide does not grow |
| P5 – Operations and evaluation | Metrics, alerts, retention; nightly `git maintenance` and the monthly mirror re-clone (ADR 0002, moved from P2); evaluation set from 1–2 weeks of hand-labelled sglang pull requests | Dashboard works; "technical" classification accuracy reaches the agreed threshold |

## 17. Risks and open questions

**Known risks**

- GitHub does not publish how long the Activity API keeps history. Mitigated by
  hourly sync and the ref-chain check; measured in P0.
- Disk and memory on a small VM with one mirror per subscription (see
  [deployment.md](deployment.md)).
- Guide quality may drift after many GLM edits.
- One GitHub token is shared by every subscription.
- Many crons at the same time delay digests.
- GitHub may refuse to serve some force-pushed-away commits by SHA (Compare API
  fallback).

**Open questions**

- Acceptable classification accuracy (P5).
- Token caps per guide section (P3).
- Raw report retention (default 30 days).
- Where metrics are scraped and visualised (P5).
