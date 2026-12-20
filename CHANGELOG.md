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
- Chat agent: old tool outputs are stubbed only past `CHAT_TRIM_ABOVE_TOKENS` (60k
  estimated tokens) and then all at once, instead of one at every request, which
  broke the provider's prompt cache in the middle of long questions (ADR 0015
  amendment).
- Guide updates rewrite stale sections: sections citing paths that a refactor moved
  or removed are found by code, must be rewritten, and do not count toward the two
  optional replacements; when that is more than one response holds, a rebaseline
  is queued instead and the admin channel told (ADR 0009 amendment). Before, such
  an update failed every time and the guide stayed behind.
- The planning output cap (`AGENT_PLANNING_MAX_TOKENS`) now applies to chat
  questions in groups with memory: the answers of earlier turns no longer count as
  the run's first useful response. Before, a question's first request could reason
  for minutes (10.8k tokens, 6 minutes, then a timeout). With `CHAT_THINKING_BUDGET`
  set, the cap leaves room for the thinking budget.
- Chat agent, after a slow live question (9.5 minutes):
  - Past `CHAT_TOOL_BUDGET`, the next request may only answer (`tool_choice` none);
    the reminder alone let GLM explore two more rounds (about 3 minutes).
  - When reasoning keeps the history over `CHAT_TRIM_ABOVE_TOKENS` after a stubbing,
    the next stubbing waits until the history has grown by a third of the limit;
    before, it stubbed again at every request and lost the cache (ADR 0015).
- Chat answers that are a tool call written as text (GLM's own `<tool_call>` syntax,
  seen in a benchmark once the tools were closed past the budget) are rejected and
  rewritten instead of being sent.
- A/B of chat reasoning recorded (ADR 0013 amendment): GLM reasons by default through
  the Anthropic format; any `thinking` parameter turns it almost off. Off, questions
  took 35 s instead of 222 s (median) but 4 of 10 answers were less accurate; chat
  keeps the default until the user decides.
- Documentation brought in line with the code: the repository no longer depends on
  the untracked phase C plan (requirements R1–R21 in architecture §13, the joint
  P4 + C evaluation criteria in §17); GLM's default reasoning and the on/off
  behaviour of `thinking` (ADR 0013 amendment); `guide_update` jobs, log events, the
  read-only role's tables, the chat service in the README, VM command forms and
  test knobs in `CLAUDE.md`.
- Chat answers made fast (the user's decision: questions must be answered quickly, a
  little less depth is acceptable; ADR 0013 and 0015 amendments). On 16 real questions
  of every kind, 2 runs each, with the real tools and memory: median 21.5 s instead of
  123 s, 90th percentile 42 s instead of 234 s, no timeout instead of one in 16.
  - `CHAT_THINKING_BUDGET` defaults to 1024: GLM answers almost without reasoning;
    memory compaction follows the same switch.
  - The system prompt asks for planned, parallel lookups (one or two rounds), answers
    of about 1,000 characters, names only what a tool showed, releases checked at
    their tag rather than from merge dates, and conditions checked in the code
    before comparisons: the accuracy that reasoning used to bring on such questions.
  - `CHAT_TOOL_BUDGET` 25 → 15 and a new `CHAT_TOOL_ROUNDS` (6): each round of tool
    calls costs a request.
  - Closing the tools no longer sends `tool_choice` none, which the gateway serves by
    dropping the tool definitions from the prompt: that request lost the whole cache
    and GLM wrote tool calls as text. The last results say it was the last round and
    further calls are refused; `tool_choice` none is left for a model that insists.
  - The last digest and the guide's commit moved from the cached group context to the
    new turn: every acknowledged digest and guide update used to move the group's
    whole prefix, several times each morning.
  - Memory compaction runs beside the group's questions instead of before the next
    one, once the group has been quiet for `CHAT_COMPACT_IDLE_MINUTES` (30, when the
    gateway's cache has expired anyway) or at once past 1.25 times the budget.
- The admin group (`TELEGRAM_ADMIN_CHAT_ID`) follows and configures every group from
  Telegram (ADR 0020, architecture §13.8):
  - Commands parsed only there: `/groups`, `/subs`, `/sub`, `/digests`, `/jobs`,
    `/chatstats`, `/health`, `/config`, `/memory <chat id>` for its members; for its
    Telegram admins `/set` and `/unset` (any configuration key but credentials, endpoint
    URLs, `TELEGRAM_ADMIN_CHAT_ID` and `API_USERNAME`, checked against the config models,
    cron expressions and time zones) and the group commands on any subscription
    (`/subscribe <chat id> …`, `/unsubscribe`, `/schedule`, `/run`, `/rebaseline`,
    `/retry` by id) and `/forget <chat id>`. Its own command menu; long replies split.
  - Other chats are read one transaction per chat under row-level security; a migration
    adds `SECURITY DEFINER` functions for the list of chats and for the configuration,
    which refuse protected keys themselves.
  - `CHAT_ENABLED=false` no longer stops the admin group's commands; a question there
    points to `/help`.
  - The worker reloads its configuration when the table changes: jobs started afterwards
    use the new values; the keys it needs at startup wait for a restart and the admin
    channel is told; an invalid table is reported once and ignored.
- Questions in the admin group: an @mention there is answered by the agent over every
  group (ADR 0020 amendment). Its own system prompt and `<admin_context>` (every chat and
  subscription by id); the group tools on any subscription by id, each reading the
  repository's rows under that repository's group (`ChatDeps.db(repo)`); and admin tools
  giving the reports of the admin commands as plain text, which no other group's agent
  has. On the VM data, 8 operator questions took 3–10 s with 75–99 % cached input.
- `/announce <all|chat id,…> <text>` in the admin group (its Telegram admins): a draft
  shown as the groups will see it, sent on `/announce confirm` by the same admin within
  15 minutes (`/announce cancel` drops it); escaped text with its lines kept, at most
  3,500 characters, forum groups in their digests' topic, failures listed (ADR 0020
  amendment). Commands keep their arguments' line breaks in `Addressed.raw_args`.
- CI on GitHub Actions and a public image (ADR 0022, superseding ADR 0021's deploy
  workflow): `ci.yml` runs lint, mypy, unit tests, the lockfile and hygiene checks,
  the integration tests and the image build on every pull request and push. Tested
  master commits and `v*` tags publish `ghcr.io/minhquang02/repo-digest-agent` for
  amd64 and arm64 (`sha-<commit>`, `latest`, `master`; `X.Y.Z`, `X.Y` for tags).
  Nothing is deployed from CI. Anyone runs it with `compose.yaml`, `APP_IMAGE` and a
  `.env` from `compose.env.example`. `scripts/deploy.sh` gains `DEPLOY_IMAGE` (the
  VM runs a published image instead of building), refuses to deploy while a job runs
  unless `DEPLOY_FORCE=1`, and rejects settings that would break its remote commands.
  The Postgres healthcheck of both Compose files goes over TCP: on a first start with
  a slow disk, the socket check passed on initdb's temporary server and `migrate`
  failed when it restarted.
- Self-hosting from the published image with a `.env` (ADR 0023, amending ADR 0005 and
  0022): `migrate` writes the configuration keys set in `.env` to the database at every
  start (`repo-digest-manage apply-env-config`: only changed values, invalid ones fail
  by name, missing required keys are listed); the image prints `compose.yaml` and a
  starter `.env` with fresh passwords (`print-compose`, `print-env`) and lists its
  operator commands by default (an entrypoint runs them by name); a one-off `init`
  service gives the data directory to the containers' user, so no `chown` by hand;
  `CHAT_DATABASE_PASSWORD` is required by Compose instead of leaving the chat service
  unable to log in.
- The api, the worker and the chat service wait for a usable configuration instead of
  exiting in a restart loop: a missing or invalid key, a bot token Telegram rejects or
  an unreachable Telegram is logged once by name (`config.waiting`) and retried every
  30 seconds. `check-config` also requires `GLM_BASE_URL` and `GLM_API_KEY`.
- `TELEGRAM_API_URL` (protected; default `https://api.telegram.org`): a local Bot API
  server, or a stand-in for tests.
- CI: pull requests build the amd64 image only; every run smoke-tests it as users run
  it (`scripts/smoke-test.sh`) before master commits and tags publish amd64 and arm64
  with an SBOM and provenance; a `v*` tag must match `pyproject.toml` and gets a GitHub
  release; Dependabot proposes weekly updates (actions, Python, base image).
- Private repositories (ADR 0024): any repository the GitHub token can read can be
  followed; git gets the token only as an HTTP header through its environment (never in
  the URL, the mirror's config or the command line); `subscriptions.private` is
  recorded and refreshed by every sync, a visibility change is told to the admin group,
  and the group's confirmation says that its digests and answers about the code are
  shown to every member. A sync no longer pauses a subscription whose repository turned
  private.
- Instant alerts (ADR 0025), all off until a group admin turns them on: new releases,
  deleted or moved tags, force-pushes, the default branch's CI turning red (and green),
  security alerts above a severity (Dependabot, code scanning, secret scanning,
  advisories) and pull requests matching watch rules (path globs, labels, authors,
  keywords). They are checked after every hourly sync, each event is recorded once
  (`alerts` table, unique keys) and all lines of a sync go out as one message to the
  group and topic; refused sends wait for the next sync and expire after a day.
  `/alerts` shows one inline button per kind (a press by an admin moves it to its next
  option), `/watch` lists and edits the rules; the api's `PATCH` takes `alerts` and
  `watch`. The CI status is read at every sync: `/status` and the agent's repository
  card show it, and a digest reads it again when rendered and says so while the branch
  is red; the agent's new `github_checks` tool reads a commit's check runs and failure
  annotations. `/status` also lists open security alerts and the alerts that are on;
  a security source GitHub refuses is listed with GitHub's reason (turned off on the
  repository, or a token without the permission) and starts from a baseline once it
  becomes readable; new security alerts come most severe first.
- Answers in the admin group no longer link a bare `#7` to an issue of the repository
  they talk about: there it names a subscription, digest or job, so only
  `owner/name#7` links, and the admin prompt asks for that form. The agent's text
  stubs work with newer Pydantic AI releases (generic `ToolReturnPart`).
- After the first live day of phase C:
  - HTTP basic authentication on every API endpoint but `/healthz`, documentation
    included (`API_USERNAME`, default `admin`, and `API_PASSWORD` in the
    configuration); the api does not start without a password, `check-config`
    reports it, and the chat service sends the login with its commands (ADR 0019).
  - The guide update is its own `guide_update` job, queued when a digest is
    acknowledged and run after the due digests; digests with nothing new since
    their checkpoint go first; guide updates never take the last free job slot
    (ADR 0018). Quiet digests due at a busy cron time no longer wait for the large
    ones.
  - Chat fixes: a placeholder Telegram refuses no longer leaves the question
    unanswered; an answer that cannot be sent ends the question instead of leaving
    it running; the progress ticker stops between Telegram calls, so a late edit
    can no longer replace the answer; a `/forget` during memory compaction is not
    undone; HTML inside inline code no longer gets an answer rejected; a GitHub
    redirect out of the group's repository (a transferred issue) is refused.
  - The guide update is told about commits removed by force-pushes in every
    digest it covers, not only the last one.
- Phase C (chat agent, built during the P4 run; ADR 0014–0017):
  - `chat` Compose service (`python -m repo_digest.chat`): Telegram long polling
    with a stored offset, only messages that address the bot (mention, text
    mention, command, reply to the bot) handled and stored, welcome when added to a
    group, a fixed reply in groups without subscriptions, supergroup upgrades,
    `CHAT_ONLY_CHATS` for local runs.
  - Questions: per-group FIFO queues, global concurrency, a placeholder reply that
    shows the activity, the answer as a reply that mentions the asker, a time limit
    from arrival (`CHAT_ANSWER_TIMEOUT_SECONDS`, 600 s), stale questions after an
    outage, a busy cap, retries with a model probe, crash recovery without double
    answers, admin notes once per kind and hour.
  - GLM agent with 22 read-only tools: schedule and digest status, digests, change
    analyses, pending changes, project guide, code on the live snapshot, git history
    (read-only mirror, GitHub fallback), blame, live GitHub (search, issues, pull
    requests, lists, files, commits), the group's history; per-question tool and
    GitHub budgets and a quota reserve for the sync.
  - Cache-friendly prompt (system prompt, group cards, summary and verbatim turns,
    then the new turn); per-group memory with GLM compaction and member profiles;
    `/memory`, `/forget`, `/forget_me`; retention of raw messages (90 days).
  - Answers checked (empty, HTML, cut off, length, three messages) and rendered from
    a markdown subset, links only to the group's repositories.
  - Commands `/help`, `/repos`, `/status`, `/subscribe`, `/unsubscribe` (with
    confirmation), `/schedule`, `/run`, `/rebaseline`, `/retry`: admins only for
    writes, through the HTTP API.
  - Per-chat authorization: scope from the update, row-level security for the
    `digest_chat` role (`repo-digest-manage ensure-chat-role`,
    `CHAT_DATABASE_PASSWORD`), permissive policies for the api and read-only roles.
  - Live snapshots: the worker keeps a workspace of the synced HEAD
    (`subscriptions.live_snapshot`) after each sync and import; the sweep keeps it.
  - Telegram client: updates, replies, edits, chat actions, member status, commands
    menu, webhook removal. GitHub client: generic reads and remaining quota.
  - `LlmConfig` shared by the worker and `ChatConfig`; chat keys re-read every minute.
- Phase P4 (digests):
  - Digest pipeline: resumable digests with a fixed `pending`, held on blocking
    cross-checks (delay notice to the chat from the third attempt), group
    analyses (map) with diff, commit and code tools, composition (reduce) with a
    coverage check, rendering, delivery and an atomic ack (ADR 0007).
  - Telegram rendering: emoji sections in priority order, links limited to the
    repository, splitting on item boundaries, at most three messages.
  - Guide update after each acknowledged digest: validated replacement sections,
    recent changes rewritten every time plus at most two other sections, an
    optional time limit (none by default), a new guide version (ADR 0009).
  - Rejected agent outputs are logged with their problems (`agent.output_rejected`).
  - Quality first, always delivered (ADR 0007 amendment): failed analyses and
    composition are retried with a "late" notice on attempt 3; from attempt 5, or
    on the last attempt before the next run, failing groups are only counted and
    a failing composition falls back to the analyses' summaries, both stated in
    the digest and reported to the admin channel.
  - A commit count GitHub cannot confirm (comparison failed) is sent from the
    third attempt with a note; a real mismatch is still never sent.
  - Composition and the guide update are run again at once after a failure (a
    dropped connection, an output that never passed its checks), up to three runs
    with a model probe in between, like group analyses.
  - Text limits (summary 400, digest line 350, hint 100 characters) are checked by
    the validators with a "rewrite it shorter, never cut it" instruction, and
    cut-off texts (open bracket, dangling separator) are sent back: the schema
    limits made GLM cut lines mid-sentence.
  - Guide builds (import, rebaseline) probe the model first and after a failed
    agent, so a dead model fails the job in minutes instead of hours.
  - `CLAUDE.md`: reading order, where to start for a change, invariants, test
    tooling and VM practice for new sessions; architecture §9, §11, §13–15 now
    match the code (tools, guide replacement sections, tables, code layout).
  - API documentation for testing: an overview with the test flow, a summary,
    description and documented errors for every endpoint, field descriptions and
    ready-made request examples in Swagger UI (`/docs`, "Try it out" enabled).
  - Model health probe before the agents and after any agent failure: a dead model
    ends the attempt in seconds (refused) or minutes (silent); the admin channel is
    told at once, the chat from the second attempt, once per digest. Fallback is
    decided when a failure happens; a partly analysed digest is never called
    "nothing notable".
  - Tool-budget messages ask each agent to finish its own way (analysis agents
    were told to call `write_section`); analysis budget 20 calls.
  - Tags and releases are reported in the window that ends when HEAD was read, so
    one first seen during a digest's own sync is not reported twice.
  - One guide update when a new run first finishes an earlier digest.
  - At most eight links per digest line and a capped limitations line.
  - A failed lease renewal no longer stops the renewals of a running job.
  - Digest retries the same day (15 min to 4 h) until an hour before the next run;
    `digests`, `group_analyses` and `deliveries` tables.
- Phase P3 (import and guide):
  - Sandbox service (ADR 0004): network-less, read-only, no credentials; Unix
    socket protocol with `list_dir`, `read_file`, `search_code` (ripgrep) and
    `find_symbol`, confined to workspaces, with timeouts, `prlimit` and output caps.
  - Workspaces: snapshots with symbolic links neutralized; LLM-free preprocessing
    map (tree, languages, multi-language symbol outline, docs, manifests,
    history, churn, releases), sliced per agent.
  - Agent harness on Pydantic AI (ADR 0010): GLM and Opus clients, streaming with
    an idle timeout, per-response logging, runaway and empty responses retried
    alone, small output cap until a run is productive, context trimming.
  - Guide builder: six narrow section agents (ADR 0011) in parallel, validated
    `write_section` into staging, resumable retries, whole-guide check; immutable
    guide versions, `guide_versions` table and `subscriptions.guide_version_id`.
  - Import builds the guide before activation (one transaction); `/rebaseline`
    builds at the checkpoint SHA and swaps in one transaction.
  - Per-section tool budget for guide agents, 300 s streaming idle timeout;
    stricter path checks (bare file and directory names are abbreviations).
  - ADR 0013: GLM through the Anthropic format by default (`GLM_API_FORMAT`).
  - Log redaction no longer masks token counters such as `input_tokens`.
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
