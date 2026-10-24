# ADR 0020: The admin group follows and configures every group

- Status: Accepted (amended the same day: questions in the admin group, announcements)
- Date: 2026-10-24

## Context

The admin chat (`TELEGRAM_ADMIN_CHAT_ID`) received the worker's and the chat service's
notices, but otherwise behaved like any group: its commands saw only its own
subscriptions. Following every group, reading the configuration or changing a tunable
meant an SSH session to the VM (`psql`, `make vm-config`, a restart). The operator wants
to do all of it from the admin group.

The chat service's database role sees one chat's rows at a time and reads its own
configuration keys only (ADR 0016); the worker and the api read their configuration at
startup only (ADR 0014). Credentials live in the `configuration` table (ADR 0005), and a
Telegram chat is not a place to type or show them.

## Decision

- **The admin group has commands of its own** (`chat/admin.py`), parsed only in that chat
  (a bare `/groups` elsewhere stays another bot's command). Reads, for every member of
  the admin group: `/groups`, `/subs [chat id]`, `/sub <id>`, `/digests`, `/jobs`,
  `/chatstats [hours]`, `/health`, `/config [filter]`, `/memory <chat id>`. Writes, for
  its Telegram admins (as in the groups: `getChatMember`, anonymous admins count):
  `/set KEY value`, `/unset KEY`, and the group commands on any subscription
  (`/subscribe <chat id> <repo> …`, `/unsubscribe`, `/schedule`, `/run`, `/rebaseline`,
  `/retry` by subscription id, or `owner/name` when only one group follows it) and
  `/forget <chat id>`. Destructive ones ask to repeat with `confirm`.
- **Authorization comes from the update**: only a command sent in the admin chat reaches
  these handlers; no text names the admin chat, and `TELEGRAM_ADMIN_CHAT_ID` cannot be
  changed from Telegram. `CHAT_ENABLED=false` does not stop the admin group's commands,
  so the chat can be turned back on from there.
- **Other groups are read one chat per transaction** under the existing row-level
  security (`chat.db.scoped`). What spans chats goes through `SECURITY DEFINER` functions
  granted to `digest_chat` only: `chat_admin_chats()` (every known chat and every chat a
  subscription posts to), `chat_admin_config()`, `chat_admin_set_config(k, v)` and
  `chat_admin_unset_config(k)`.
- **Protected keys never reach Telegram**: credentials, the endpoints they are sent to and
  the operators' identity (`…TOKEN`, `…_KEY`, `…PASSWORD`, `…SECRET`, `…_URL`,
  `TELEGRAM_ADMIN_CHAT_ID`, `API_USERNAME`; `config.PROTECTED_KEY`). The database
  functions enforce the same rule: they return no value for these keys and refuse to
  write them, whatever the chat process asks, so a bug or a compromised chat process
  cannot read a secret or redirect the GLM key to another endpoint. They stay
  `make vm-config` over SSH.
- **Values are checked before they are written**: the key must be known
  (`config.KNOWN_KEYS`), the value must parse as every service that reads it would parse
  it (types and bounds of the config models, cron expressions and time zones). The reply
  says when it applies: the chat reloads at once; the worker within a minute.
- **The worker reloads its configuration** when the table changes (row count or latest
  `updated_at`, checked at each loop): jobs started afterwards use the new values, running
  jobs keep theirs; `WORKER_STARTUP_KEYS` (tokens, the admin chat, GitHub and git
  concurrency) wait for a restart, and the admin channel is told; an invalid table is
  reported once and ignored, never stopping the planning. The api still reads at startup.

## Consequences

- Day-to-day operation (following digests and questions, tuning, managing any group's
  subscriptions) needs no SSH; deploys, secrets and the VM itself still do.
- The admin group's members see every group's subscriptions, job errors, question
  statistics and memory summaries: it must hold operators only. Writes need its
  Telegram admins.
- A `/set` that is valid but harmful (a tiny timeout, say) applies at once; `/unset`
  restores the default, and the admin group keeps working with the chat switched off.
- Commands are answered inline by the intake: `/health` bounds its GLM probe to 20 s.

## Alternatives considered

- **Admin endpoints in the HTTP API:** the chat service would call them with its
  credentials as it does for subscriptions, but the api's role reads its own keys only;
  configuration writes would need a broader api role, with no gain over database
  functions that enforce the protected keys themselves.
- **A broader database role for the chat service:** breaks the one-chat-per-transaction
  rule of ADR 0016 for every code path, not only the admin commands.
- **Setting secrets from Telegram:** the value would stay in the chat history and on
  Telegram's servers.
- **An agent (questions in natural language) for the admin group:** built on the commands
  the same day, see the amendment below.
- **Restarting the worker from Telegram:** the chat service has no access to Docker, by
  design; the hot reload covers every tunable except the startup keys.

## Amendment (2026-10-24): questions in the admin group

An @mention in the admin group is answered by the chat agent with a scope of every
group's subscriptions:

- Its own system prompt (an operations assistant that only reads and explains the
  commands for any change) and an `<admin_context>` listing every chat and subscription
  by id, built by code and stable until one of them changes; the last digests are in the
  new turn, by id, as in the groups.
- Its tools: the group tools on any subscription (`repo` is the subscription id, since
  names repeat across groups) and `ADMIN_TOOLS` (`chat/tools/admin.py`): the reports of
  /groups, /subs, /sub, /digests, /jobs, /chatstats, /health, /config and /memory as
  plain text. Only the admin group's runs get them; elsewhere they are unknown tools.
- `ChatDeps.owners` maps each subscription to its group, and every tool opens its
  transaction in the group of the repository it reads (`ChatDeps.db(repo)`), so row-level
  security still holds one chat per transaction. Answers may link to any subscribed
  repository. No tool writes, and protected configuration values stay out of reach.
- On the VM data, 8 operator questions (today's digests, the busiest group and its
  latency, one subscription's next digest and pending commits, system health, the chat
  configuration and how to change it, pending pull requests of one group, a request to
  change a schedule, a request for an API key) were answered in 3–10 s with 1–4 requests
  and 75–99 % cached input; the agent explained `/schedule 2 0 9 * * *` instead of
  acting, and said it cannot see the key.

## Amendment (2026-10-24): announcements

`/announce <all|chat id,…> <text>` (Telegram admins of the admin group) sends the
operators' message to groups. Because a message to many groups cannot be taken back, it
is a draft first: the reply shows it exactly as the groups will see it and the groups it
goes to, and only `/announce confirm` from the same admin within 15 minutes sends it
(`/announce cancel` drops it; drafts live in the chat process and a restart forgets
them). `all` is every group the bot is still in, without the admin group; chat ids must
be known groups. The text is escaped (no markup, no injected HTML), keeps its lines and
is at most one message long; a forum group gets it in the topic of its digests. The reply
lists the groups that refused it. The agent has no such tool: it explains the command.
