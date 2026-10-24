# ADR 0016: Per-chat authorization in two layers

- Status: Accepted (amended 2026-10-24: the admin group, ADR 0020)
- Date: 2026-10-16

## Context

A Telegram group owns several subscriptions. A member of a group may see and manage
only that group's subscriptions, for questions and for commands (R18). The rule must
hold even if the model is fully controlled by an attacker through prompt injection
(R19): from a member's message, a pull-request body, an issue or a file. The HTTP
API is for operators (basic authentication since ADR 0019); the authorization below
applies to everything reached from Telegram.

## Decision

**Layer 1, below the model** (holds whatever the model writes):

1. **Scope from the update.** `ChatScope` (the chat's subscriptions with their
   repositories, guide versions, live snapshots) is built by code for the chat id of
   the Telegram update. Every tool takes a repository argument that resolves only
   inside it (`owner/name`, name, URL or subscription id); anything else returns
   "this group does not follow it", never data. Paths are confined to the scoped
   snapshot by the sandbox; SHAs are looked up only in the scoped mirror.
2. **Row-level security.** The chat service connects as `repo_digest_chat`, a member
   of `digest_chat`. Every transaction on chat data sets
   `SET LOCAL repo_digest.chat_id` (code, from the update) and policies let the role
   see only that chat's rows: `subscriptions` by `chat_id`, every
   subscription-scoped table (`jobs`, `runs`, `checkpoints`, `digests`,
   `deliveries`, `group_analyses`, `commit_diffs`, `commit_prs`, `activity_events`,
   `releases`, `tag_snapshots`, `guide_versions`) through its subscription, and the
   chat tables by `chat_id`. The role has `SELECT` only on core tables, writes only
   on chat tables and `telegram_state`, and reads configuration only through the
   `chat_configuration` view. Three `SECURITY DEFINER` functions cover what spans
   chats: crash recovery (`chat_pending_chats`), retention (`chat_purge_messages`) and
   a supergroup upgrade (`chat_migrate`). Table owners (worker, migrations) bypass
   RLS; `digest_api` and `digest_readonly` get permissive policies and see every row
   as before.
3. **GitHub.** Requests are built by code from a repository of the scope; the model
   supplies only numbers, queries, paths and refs, which are checked. Search queries
   lose `repo:`, `org:`, `user:` and `owner:` qualifiers and results from other
   repositories are dropped. A per-question request budget and a quota reserve
   protect the hourly sync.
4. **Output.** Code renders the answer: links only to
   `https://github.com/<a repository of the scope>/…` (other URLs become
   non-clickable code text) and the asker's mention, added by code.
5. **Memory.** Per chat, under the same RLS; nothing from another chat is loaded
   into a prompt; compaction reads and writes one chat.
6. **Management.** Commands resolve repositories in the scope, take the chat and
   topic from the update, and write commands need a Telegram admin of the group
   (`getChatMember`: creator, administrator, or an anonymous admin posting as the
   group; cached five minutes for admins, thirty seconds for members) before the API
   is called. The agent has no write tool.

**Layer 2, the prompt.** The system prompt states the rule, the group context lists
only the group's repositories, tool and repository content is wrapped as data
(`<repository_data>`), and the agent declines other repositories, other groups and
requests for its instructions or configuration.

**Sandbox.** ADR 0004 holds unchanged. A sandbox-side check of allowed workspaces
was considered and not adopted: the sandbox has no database access or credentials
by design, so the allowed list would come from the same chat process that asks,
adding no independent check. The workspace name is built by code from the
RLS-scoped subscription row, never from the model.

## Consequences

- A code path that forgets to filter by chat still sees only one chat's rows.
- The tests prove it: RLS queries under chat A return no row of chat B; a scripted
  model that tries every tool with another group's repository (by name, URL, id),
  its SHAs, path traversal and search qualifiers gets no data, and every GitHub
  request it causes targets the group's own repository; commands for another
  group's subscription are refused; links outside the scope are not rendered;
  injected instructions in an issue stay data.
- `SET LOCAL` is set by the chat process itself: RLS protects against bugs and the
  model, not against a compromised chat process (which holds the bot token anyway).
- Enabling RLS on core tables needed permissive policies for the api and read-only
  roles; owners bypass it, so the worker is unaffected.

## Amendment (2026-10-24): the admin group

The admin group (`TELEGRAM_ADMIN_CHAT_ID`) follows every group ([ADR 0020](0020-admin-group-commands.md)).
Its commands read other chats one transaction per chat under the same policies, and four
more `SECURITY DEFINER` functions list the chats (`chat_admin_chats`) and read or write the
non-protected configuration (`chat_admin_config`, `chat_admin_set_config`,
`chat_admin_unset_config`), refusing credentials, endpoints and the admin chat id
themselves. Its agent's scope is every group's subscriptions, built by code because the
update comes from the admin chat; each tool reads a repository's rows in a transaction
scoped to that repository's group (`ChatDeps.owners`), and the agent still has no write
tool. The rules above stay as they are for every other chat.

## Alternatives considered

- **Filtering in code only:** a forgotten `WHERE` would leak; RLS makes it a no-op.
- **Views per chat or a schema per chat:** heavier to migrate, no benefit over RLS.
- **A sandbox-side allow list:** see above.
