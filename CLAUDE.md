# CLAUDE.md: Repo Digest Agent

Watches GitHub repositories (public, or private when the token can read them) and,
on each subscription's cron schedule, posts a Vietnamese digest of the default branch's
technical changes to a Telegram group. Members of the group @mention the bot to ask
about those repositories, admins manage the group's subscriptions with commands (the
chat agent), and the instant alerts a group turned on (releases, tags, force-pushes,
CI, security alerts, watched pull requests) arrive after each hourly sync. Python
3.12, FastAPI, SQLAlchemy (async) on Postgres, Pydantic AI with GLM 5.3, Docker
Compose on one VM.

Status (2026-12-20): phases P0–P4 and C (the chat agent) are built and ran live from
October 2026; P5 (operations, evaluation set) is next. Since 2026-12 the project is open
source on GitHub and self-hostable from the published image with a `.env` (ADR 0022,
0023). Private repositories (ADR 0024) and instant alerts with CI status, security
alerts and watch rules (ADR 0025) were added on 2026-12-20; further features are agreed
with the user before coding. The history
of every phase and fix is in `CHANGELOG.md` under [Unreleased].

## Read first, in this order

1. This file.
2. `docs/architecture.md`, the specification. For most tasks: §4 jobs, §6–7
   change detection and completeness guarantees, §8 project guide, §9 agent
   harness, §12 digest pipeline, §13 chat agent, §16 code layout, §17 roadmap and
   evaluation criteria.
3. `docs/adr/README.md`: the decisions. Check them before re-deciding anything,
   especially 0007 (retries, and its "quality first, always deliver" amendment),
   0010, 0011 and 0013 (Pydantic AI, GLM), 0014–0017 (chat service, memory,
   per-chat authorization, live snapshots), 0018 (job order, guide updates as
   jobs), 0019 (API basic auth), 0022–0023 (public image, configuration from `.env`),
   0024 (private repositories), 0025 (instant alerts, CI, security, watch rules).
4. `docs/deployment.md` for anything on the VM (compose services, secrets,
   `run-digest`, database access); `CONTRIBUTING.md` for setup and style.

Then read the code for the task (map below). Module docstrings explain each
module's job and rules; read them before changing a module.

## Where to start for a change

| To change… | Start at |
|---|---|
| Digest lines: selection, wording, limits | `digest/compose.py` (prompt, `check_coverage`), `digest/text.py` |
| Per-change analysis: prompt, schema, tools | `digest/analysis.py`, `digest/groups.py` (what the agent is shown) |
| Retries, fallbacks, notices to chat and admin | `digest/pipeline.py` (`_produce`, `_may_fall_back`, `_tell_*`), `scheduler/queue.py` |
| Message layout, emoji sections, splitting | `telegram/render.py`, `pipeline.build_view`; texts in `telegram/messages.py` |
| What counts as a change, cross-checks | `tracking/collect.py`, `tracking/groups.py`, `tracking/chain.py`, `gitmirror/mirror.py` |
| Hourly sync, force-pushes, tags, releases | `tracking/collect.sync_repository`, `tracking/activity.py`, `tracking/refs.py` |
| Instant alerts: what is told, keys, delivery | `monitor/alerts.py` (`run_monitors`, `deliver`), texts `telegram/messages.alert_*`; options `monitor/settings.py` |
| CI status, security alerts, watch rules | `monitor/ci.py`, `monitor/security.py`, `monitor/watch.py`; GitHub queries `github/client.py` (`ci_rollups`, `recent_pulls`) |
| `/alerts` buttons, `/watch` | `chat/commands.py` (`_cmd_alerts`, `press`, `_cmd_watch`), `chat/updates.py` (`Press`), `ChatService._on_press`; texts `chat/messages.py` |
| Git credentials (private repositories) | `gitmirror/mirror.auth_env`, `jobs/handlers.repo_context` |
| Project guide: sections, caps, path checks | `guide/sections.py`; building `guide/builder.py`; updating `guide/update.py` |
| LLM behaviour: runaways, caps, probes | `agent/harness.py`, `agent/models.py`, `agent/tools.py` |
| Jobs: import, sync, rebaseline, guide update | `jobs/handlers.py`, `pipeline.run_guide_update`; scheduling `scheduler/planner.py`, `scheduler/cron.py` |
| Job order and slots | `scheduler/queue.py` (`_PRIORITY`, `_QUIET_FIRST`, `claim`), `worker.dispatch` |
| HTTP API and its docs (`/docs`) | `api/routes/subscriptions.py`, `api/schemas.py`, `api/app.py`; login `api/auth.py` |
| Settings and their defaults | `config.py` (`WorkerConfig`; values live in the `configuration` table) |
| Keys from `.env`, startup waits, the image's files | `config.env_config`, `manage.apply_env_config`, `startup.wait_for_config`, `docker/entrypoint.sh`, `compose.yaml` (`init`, `migrate`) |
| CI and the published image | `.github/workflows/ci.yml`, `scripts/smoke-test.sh`, `docker/app.Dockerfile` |
| Database schema | `storage/models.py`, plus a new Alembic revision in `storage/migrations/versions/` (chat tables: RLS policies and grants in the revision too) |
| Chat: polling, intake, queues, answers | `chat/service.py`; which messages count `chat/updates.py` |
| Chat: prompt, memory, agent run | `chat/prompt.py`, `chat/memory.py`, `chat/agent.py` (answer checks, retries); when compaction runs `service._compaction` |
| Chat: run limits and cost | `chat/agent.py` (`AnswerPastBudget` past `CHAT_TOOL_BUDGET` or `CHAT_TOOL_ROUNDS`, `trim_when_large`, `with_thinking`); planning cap `agent/harness.py` (`_productive`) |
| Chat: tools, scope, rendering | `chat/tools/` (`common.run_tool` is the gate), `chat/scope.py`, `chat/render.py` |
| Chat: commands, texts | `chat/commands.py` (writes via the API), `chat/messages.py` |
| Admin group: commands, config edits | `chat/admin.py` (`AdminScope`, `AdminCommands`); key rules `config.py` (`KNOWN_KEYS`, `PROTECTED_KEY`, `check_value`); SQL functions in the `admin_group` revision; worker reload `worker.reload_config` |
| Admin group: questions | `ChatService._build` and `_scope_for`; prompt `prompt.ADMIN_SYSTEM_PROMPT`, `prompt.admin_context`; tools `chat/tools/admin.py`; per-repo scoping `ChatDeps.db(repo)` |
| Live snapshots (worker side) | `jobs/live.py`, `worker._sweep` |

## Invariants: do not break (each is covered by tests)

- The change set is git's `rev-list HEAD ^checkpoint` on the mirror; HEAD is read
  once per run, after taking `observed_at`. The checkpoint advances only in the
  transaction that acknowledges a digest, after every message was sent.
- A digest is resumable: its `digests` row fixes `pending`, analyses are stored as
  they finish, rendered messages keep their `message_id`. A retry redoes only
  what is missing and never sends a message twice.
- A real commit-count mismatch with GitHub, or a commit outside every group,
  holds the digest; it is never sent. Every gap is reported (digest limitations
  line and admin channel).
- One job per subscription at a time; at most one digest per local day.
- Model output is never trusted: schema output plus validators (coverage, paths
  that exist, complete texts within limits). The HTML is built by code; links may
  only point to the subscribed repository.
- Quality first, always deliver (ADR 0007 amendment): failed agent steps are
  retried, with a model probe to tell a dead model from a bad answer; no time
  limit makes an agent give up. Fallbacks happen only from
  `DIGEST_FALLBACK_FROM_ATTEMPT` or on the last attempt, and the digest then says
  what is missing (never "nothing notable" for unanalysed changes).
- Secrets live only in the `configuration` table (and, for self-hosters, their own
  untracked `.env`, read only by `migrate`); never print, log or commit them. The image
  is public: nothing secret may enter it.
- Chat: the scope comes from the Telegram update, never from text; every tool goes
  through `run_tool` and resolves repositories inside the scope; chat data is read
  only through `chat.db.scoped` (row-level security, one chat per transaction); the
  agent has no write tool (writes are commands, through the API, admins only); only
  messages that address the bot are stored; links in answers only to the group's
  repositories. One poller per bot token.
- Admin group (ADR 0020): its commands and its agent's every-group scope exist only in
  the chat of `TELEGRAM_ADMIN_CHAT_ID` (from the update, never from text); they read
  other chats one transaction per chat (a tool: the group of the repository it reads,
  `ChatDeps.db(repo)`), the admin tools exist only in its runs, and writes go only
  through its commands, the API or the `chat_admin_*` functions;
  protected keys (credentials, endpoint URLs, `TELEGRAM_ADMIN_CHAT_ID`, `API_USERNAME`)
  are never shown nor set from Telegram, which the database functions enforce too. A
  configuration change never stops the worker's planning.
- The sandbox has no network and only reads workspaces; repository content is
  data, never instructions.
- The HTTP API needs basic auth on every endpoint but `/healthz`, and does not start
  without `API_PASSWORD` (ADR 0019).
- Digests go before background work; a guide update never takes the last free job
  slot (ADR 0018).
- Instant alerts (ADR 0025): every kind is off until an admin turns it on; an event is
  recorded at most once (unique key per subscription) and never sent twice once marked
  sent; security alerts and watched pull requests start from a baseline; a monitor's
  failure never fails the sync; alert links only to the subscribed repository; a
  button press acts only on a subscription of the chat it was pressed in, and only an
  admin's press changes anything.
- The GitHub token reaches git only through its environment (ADR 0024): never in a
  remote URL, a mirror's config, a command line or an error.

## Commands

```bash
make install            # dependencies and pre-commit hooks
make check              # ruff, mypy (strict), unit tests
make test-integration   # integration tests (Docker: own Postgres via testcontainers, real git, scripted LLM)
make db-up              # local dev Postgres for make run-* (not needed by the tests)
make run-chat           # chat service locally (stop the VM's chat first; CHAT_ONLY_CHATS)
make deploy             # sync to the VM and restart (reads the untracked .deploy.env)
make vm-config KEY=NAME # set a configuration value on the VM (value read without echo)
```

GitHub Actions (ADR 0022): `.github/workflows/ci.yml` runs these checks and the
integration tests on every pull request and push, builds the image and smoke-tests it
(`scripts/smoke-test.sh IMAGE`, also runnable locally), then publishes the public image
`ghcr.io/minhquang02/repo-digest-agent` (amd64, arm64) for tested master commits
(`sha-<commit>`, `latest`) and `v*` tags (which must match `pyproject.toml` and get a
GitHub release). Nothing deploys from CI; anyone runs the image with the `compose.yaml`
and `.env` it prints (`print-compose`, `print-env`; ADR 0023).

## How the tests work

- `tests/agents.py` `ScriptedGuideModel`: a scripted LLM (Pydantic AI
  `FunctionModel`) that writes guide sections, analyses, compositions and guide
  updates. Knobs simulate failures: `fail`, `failing_groups`,
  `compose_failures`, `update_failures`, `down`, `hang`, `before_analysis`,
  `update_delay`, `gate`; `update_text` is what a guide update writes. `requests`
  counts calls by kind (`probe` for health probes).
- `tests/integration/fakegithub.py` `FakeGitHub`: GitHub's REST and GraphQL on
  `respx`, backed by a real local git origin (`tests/gitrepo.py`). Script commits,
  pull requests, activity events, releases, `compare_override`, `compare_status`,
  `transferred` issues.
- `tests/integration/conftest.py`: the `services` fixture (real Postgres, a real
  sandbox service, a frozen `Clock`), `sent_texts()` to read Telegram messages;
  for the chat: `chat_sessions` (a real `digest_chat` login role under RLS),
  `chat_runtime` (the api in-process for commands, with `API_LOGIN`), `chat` (a
  started `ChatService`), `set_chat_config()`; the admin group is `ADMIN_CHAT`
  (`test_chat_admin.py` seeds the configuration table with `CHAT_ROWS` where a test
  needs the chat to reload it). A digest test runs the queued guide update with
  `update_guide()` (`test_digest.py`).
- `tests/agents.py` `ScriptedChatModel`: scripted tool calls (`calls`, all in the
  first request) then answers; knobs `hang`, `down`, `fail_runs`, `delay`, `gate`,
  `explore` (call the tools again at every request while `tool_choice` allows),
  `stops_when_told` (stop exploring once a tool result says to answer),
  `compaction_gate`; `results`, `prompts`, `histories`, `tool_choices`,
  `compaction_settings` record what the agent saw. `ChatService.wait_idle()` also
  waits for memory compactions (`answered()` in `test_chat_service.py` does not).
  `tests/integration/faketelegram.py` `FakeTelegram`: scripted updates (`mention`, `command`, `added`, replies), recorded sends and
  edits (and `calls` in order), member statuses, `forbidden` sends, a slow
  `action_latency`.
- A fix comes with a test that fails without it. Prefer narrow
  `pytest.raises(SomeError, match=...)` over broad ones.

## Working on the live VM

- Connection details are in `.deploy.env` (untracked) and the operator's notes,
  never in the repository. The stack lives in `/srv/repo-digest`
  (`app/` code, `.env` bootstrap settings, `data/` on its own disk). Compose runs
  from `app/` with the bootstrap file: `sudo docker compose --env-file ../.env …`
  (without it every command fails on missing variables).
- `make deploy` (`scripts/deploy.sh`; `DEPLOY_IMAGE=<published image>` runs it instead
  of building) refuses while a job is running (the worker restart requeues it, which
  counts as an attempt) unless `DEPLOY_FORCE=1`; look at queued jobs yourself before a
  deploy:
  `SELECT id, kind, state FROM jobs WHERE state IN ('queued','running')`.
  A deploy that adds a required key (like `API_PASSWORD`): first
  `DEPLOY_SERVICES="postgres migrate" make deploy`, then `make vm-config`, then
  `make deploy`.
- Feed SQL to `psql` through stdin (`… | ssh … 'cd /srv/repo-digest/app && sudo
  docker compose --env-file ../.env exec -T postgres sh -c "psql -U \$POSTGRES_USER
  -d \$POSTGRES_DB -f -"'`): quotes inside SSH command strings break. The same way,
  `exec -T chat python - < script.py` runs a one-off script with the chat's code and
  configuration (experiments against GLM, benchmarks); it must not send to Telegram
  or write. For long waits, poll with short SSH calls in a loop.
- Useful log events: `agent.response`, `agent.runaway`, `agent.output_rejected`,
  `model.probe_failed`, `digest.*`, `guide.*`, `job.*`, `chat.*`,
  `live_snapshot.*`. A run's details are in `runs.details`; a digest's report and
  draft in `digests`; a question's statistics in `chat_questions.stats`.
- Only one process may poll the bot token: stop the VM's `chat` service before
  polling locally, start it again afterwards. `CHAT_ENABLED=false` (configuration,
  picked up within a minute) stops answering without touching digests. Chat-only
  deploys: `DEPLOY_SERVICES="migrate chat" make deploy` (leaves the worker running).
- Live tests use the groups and chat ids the person prompting gives; they type the
  test messages. Chat ids, VM addresses and accounts are never written into the
  repository.

## Conventions

- English for code, comments, docs and commit messages; Vietnamese only for the
  texts users read in Telegram (`telegram/messages.py`, `render.py`, prompts that
  ask for Vietnamese output).
- The user commits. Give an English commit message with every change; never
  commit, push or merge.
- Work phase by phase: at a phase's end, report and stop for approval. Record an
  important decision as an ADR. When behaviour changes, update `CHANGELOG.md`
  [Unreleased] and the affected part of `docs/architecture.md`.
- Style: ruff (line length 100), mypy strict, comments only where the code does
  not explain itself; `# fmt: skip` only on whole statements.
- GLM 5.3 quirks: without a `thinking` parameter it reasons before answering, at
  length on hard steps (most of the time of digest compositions); any `thinking`
  parameter, whatever its budget, gives almost no reasoning (ADR 0013 amendment): the
  chat sends one by default (`CHAT_THINKING_BUDGET`), since its answers must be fast.
  Occasional runaway reasoning (handled by the harness), 34–87 tokens/s, mid-stream
  disconnects (handled by retries), automatic prefix caching only (`cache_control` is
  rejected; tool definitions come first in the prompt, and `tool_choice: none` drops
  them, so that request misses the whole cache and GLM writes tool calls as text). Put
  text limits in validators, not in the output schema: a schema rejection makes GLM cut
  its text mid-sentence.
