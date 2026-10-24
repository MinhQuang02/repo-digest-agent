# ADR 0014: Chat service with Telegram long polling

- Status: Accepted (amended 2026-10-24: the worker reloads its configuration, ADR 0020)
- Date: 2026-10-16

## Context

Phase C turns the digest bot into an agent that members of a Telegram group can
@mention to ask about the repositories the group follows, and that admins can use
to manage the group's subscriptions (requirements R1–R21 in
[architecture §13](../architecture.md#13-chat-agent)). The digests are in their P4 live
evaluation and must keep working unchanged. The bot has never received updates:
no webhook is set and nothing polls it. The VM publishes no HTTPS endpoint that
Telegram could call.

## Decision

- **A separate Compose service `chat`** (same image, `python -m repo_digest.chat`)
  holds Telegram intake, the per-group question queues, the GLM agent and the
  management commands. A long question or a crash never touches the worker, which
  keeps running every job; `chat` has its own memory limit (512 MiB) and its own
  database role (ADR 0016).
- **Long polling** (`getUpdates`, 50 s): no public endpoint is needed. At start the
  service calls `deleteWebhook`. The next offset is stored in `telegram_state` after
  each batch is handled; questions are also unique per (chat, message), so a restart
  neither loses nor repeats work. **Only one process may poll a bot token**: the VM's
  `chat` service is stopped before polling locally. Local runs set the bootstrap
  variable `CHAT_ONLY_CHATS` so they never answer in another group.
- **Only addressed messages are handled**: an @mention of the bot, a text mention,
  a command for it, or a reply to one of its messages, in a group or supergroup.
  Everything else (other messages, private chats, channel posts, edits) is dropped
  on arrival and never stored. Privacy mode is on for the bot by default; Telegram
  delivers commands and replies to the bot in that mode, but the live check
  (2026-10-16) showed that plain @mentions do not reach a bot that is a plain
  member, so the operator disables it (BotFather `/setprivacy`, then re-adds the
  bot) or makes the bot an admin.
- **Questions** go to a FIFO queue per group (a cap answers "busy",
  `CHAT_MAX_QUEUED_PER_CHAT`), at most `CHAT_CONCURRENCY` at once across groups. The
  asker gets an immediate placeholder reply that shows the current activity; the
  answer replaces it and starts with a clickable mention of the asker. The clock
  starts when the question was sent: past `CHAT_ANSWER_TIMEOUT_SECONDS` (default
  600) the run is cancelled and the asker told; questions older than
  `CHAT_STALE_QUESTION_MINUTES` after an outage get an apology, old commands are
  not run. No daily limit.
- **Management through the API**: commands are parsed by code; writes call the
  internal HTTP API (`http://api:8000`, with its basic-auth login since ADR 0019)
  after the chat service's own authorization,
  so every existing check applies and nothing is duplicated. The agent has no write
  tool.
- **GLM only**, through the harness of ADR 0010 and the Anthropic format of
  ADR 0013.
- **Configuration** comes from the `chat_configuration` view (its `CHAT_*` keys and
  the Telegram, GitHub and GLM keys it needs, no Anthropic key) and is re-read
  every minute, so a value edited in the database applies without a restart;
  `CHAT_ENABLED=false` stops answering within a minute without touching digests.

## Consequences

- The digest path is unchanged; deploying chat-only changes can leave the worker
  running (`DEPLOY_SERVICES="migrate chat" make deploy`).
- One more process on a 3.8 GiB VM (memory measured at deployment).
- A second poller anywhere (another session, a test script) makes Telegram refuse
  one of them with 409 Conflict; the procedure is documented in `deployment.md`.
- The api keeps reading its configuration at startup. Since ADR 0020 the worker also
  reloads it when the table changes (except the keys it needs at startup).

## Alternatives considered

- **Inside the worker process:** fewer moving parts, but a crash or a stuck agent
  run would affect digests during their evaluation, and the worker would hold
  chat-only state.
- **Webhook:** needs a public HTTPS endpoint and certificate on the VM; no benefit
  at this volume.
- **A shared service module instead of the API for writes:** avoids an HTTP hop,
  but the chat role would need write access to core tables and the checks would
  run in two processes.
