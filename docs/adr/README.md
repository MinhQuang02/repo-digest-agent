# Architecture Decision Records

Significant design decisions are recorded here, one file per decision, using
[`template.md`](template.md). Records are numbered in order and never renumbered.
A decision that is changed later gets a new record that supersedes the old one,
and the old record's status is updated to point at it.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-git-mirrors-for-history-and-diffs.md) | Git mirrors for history and diffs | Accepted |
| [0003](0003-postgres-as-single-state-store.md) | Postgres as the single state store | Accepted |
| [0004](0004-persistent-network-less-sandbox-service.md) | Persistent network-less sandbox service | Accepted |
| [0005](0005-secrets-in-configuration-table.md) | Secrets in the `configuration` table | Accepted (amended by [0023](0023-configuration-from-the-environment.md)) |
| [0006](0006-cron-at-most-once-per-local-day.md) | Cron: at most once per local day | Accepted |
| [0007](0007-digest-retries-and-resumable-delivery.md) | Digest retries and resumable delivery | Accepted (amended) |
| [0008](0008-precompute-diffs-and-prefilter-in-hourly-sync.md) | Precompute diffs and prefilter in the hourly sync | Accepted |
| [0009](0009-guide-tracks-its-own-sha.md) | The guide tracks its own SHA | Accepted (amended) |
| [0010](0010-pydantic-ai-agent-harness.md) | Pydantic AI as the agent harness | Accepted |
| [0011](0011-glm-imports-with-narrow-section-agents.md) | GLM 5.3 for imports, with narrow section agents | Accepted |
| [0012](0012-tag-snapshots-over-rest-with-etag.md) | Tag snapshots over REST with an ETag | Accepted |
| [0013](0013-glm-through-the-anthropic-format.md) | GLM 5.3 through the Anthropic format | Accepted (amended) |
| [0014](0014-chat-service-with-telegram-long-polling.md) | Chat service with Telegram long polling | Accepted (amended) |
| [0015](0015-chat-memory-and-prompt-caching.md) | Chat memory and prompt caching | Accepted (amended) |
| [0016](0016-per-chat-authorization.md) | Per-chat authorization in two layers | Accepted (amended) |
| [0017](0017-live-snapshots-for-the-chat-agent.md) | Live snapshots for the chat agent | Accepted |
| [0018](0018-digests-first-guide-updates-last.md) | Digests first, guide updates last | Accepted |
| [0019](0019-http-basic-auth-for-the-api.md) | HTTP basic authentication for the api | Accepted |
| [0020](0020-admin-group-commands.md) | The admin group follows and configures every group | Accepted |
| [0021](0021-ci-images-on-ghcr-and-manual-deploys.md) | CI publishes images to GHCR, deploys pull them by hand | Superseded by [0022](0022-public-image-without-deploys-from-ci.md) |
| [0022](0022-public-image-without-deploys-from-ci.md) | A public image on GHCR, no deploys from CI | Accepted (amended by [0023](0023-configuration-from-the-environment.md)) |
| [0023](0023-configuration-from-the-environment.md) | Configuration from the environment, through `migrate` | Accepted |
| [0024](0024-private-repositories.md) | Private repositories, with the server's GitHub token | Accepted |
| [0025](0025-instant-alerts-ci-security-and-watch-rules.md) | Instant alerts, CI status, security alerts and watch rules | Accepted |
