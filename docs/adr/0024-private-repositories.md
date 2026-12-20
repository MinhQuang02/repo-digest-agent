# ADR 0024: Private repositories, with the server's GitHub token

- Status: Accepted
- Date: 2026-12-20

## Context

Until now only public repositories could be followed: the api refused a private one,
a sync paused a subscription whose repository turned private, and the mirror cloned
without credentials. Self-hosters want the same digests, questions and alerts for their
own private code. The GitHub token is already sent with every API call; only git and
the visibility checks stood in the way.

Following a private repository means its code, diffs and pull requests reach the LLM
provider (analyses, guides, answers) and the Telegram group (digests, alerts, answers).
Both are chosen by whoever runs the instance.

## Decision

- **Allowed whenever the token can read it.** The api accepts any repository the
  server's `GITHUB_TOKEN` can read; a 404 says "not found, or the GitHub token cannot
  read it". There is no switch: the operator decides by the token's scope and by who
  may subscribe (group admins, through the api).
- **Visibility is recorded, not enforced.** `subscriptions.private` is set at creation
  and refreshed by every sync; a change is told to the admin group. A sync pauses only
  when the repository can no longer be read (deleted, or the token lost access), as
  before.
- **Git gets the token from its environment only.** The mirror passes the token as an
  HTTP `Authorization` header for `https://github.com/` through `GIT_CONFIG_COUNT`/
  `GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0`. It is never in the remote URL, the mirror's
  `config`, the command line (visible to `ps`) or an error message. The header is sent
  for public repositories too: one code path, and an invalid token fails as the API
  calls already do.
- **The group is told.** The confirmation of a subscription to a private repository
  says that its digests, alerts and answers about its code are shown to every member of
  the group.
- **Chat questions** use `CHAT_GITHUB_TOKEN` or `GITHUB_TOKEN` as before; a token
  without access to the repository makes the GitHub tools report "not found", while
  digests, the code snapshot and git history still answer.

## Consequences

- One instance can follow public and private repositories side by side; links in
  digests and alerts work for readers with access on GitHub.
- The token's permissions now matter: read access to contents and metadata for every
  repository to follow, plus the optional reads of ADR 0025 (actions/checks, security
  alerts). `docs/deployment.md` lists them.
- Code of private repositories leaves the instance only towards the configured LLM
  endpoint and the subscribed Telegram group, exactly as for public ones.
