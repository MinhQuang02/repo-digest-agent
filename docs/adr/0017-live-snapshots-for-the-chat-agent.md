# ADR 0017: Live snapshots for the chat agent

- Status: Accepted
- Date: 2026-10-16

## Context

The chat agent answers about "the source code at the time of the question" and must
stay compatible with the hourly, LLM-free sync (R8, R9). Digest workspaces exist only
while a digest runs. The chat service must not write to the worker's mirrors, which
the worker locks per subscription, and the mirrors are blobless: a blob not fetched
yet would trigger a network fetch from inside the chat process.

## Decision

- After a sync, and after an import, the **worker** extracts a workspace of the
  synced HEAD, `workspaces/<id>-live-<sha12>` (the same `create_workspace` as digests:
  `git archive`, symbolic links neutralized), then points
  `subscriptions.live_snapshot` (`name`, `sha`, `created_at`) at it in one
  transaction. Nothing happens when the pointer already names an existing snapshot
  of that HEAD. A sync that cannot create it (disk under `MIN_FREE_DISK_MB`, a git
  error) logs it and goes on.
- The previous snapshot is **retired**: its mtime is set to now, and it is removed
  after a grace period of 30 minutes (longer than any question) at the next refresh
  or by the hourly sweep. The sweep keeps every current snapshot named in the
  database and applies the grace period to retired ones; other workspaces keep the
  12-hour rule.
- The chat service mounts the data directory **read-only**; its code tools read the
  snapshot through the sandbox (ADR 0004), its history tools run git on the mirror
  with lazy fetching disabled (`GIT_NO_LAZY_FETCH=1`), no transport protocol allowed
  and `GIT_OPTIONAL_LOCKS=0`. Measured on a read-only blobless mirror: `log` with
  path, author, date and message filters and `show --name-status --no-renames` work
  from trees alone; `diff` and file contents work for blobs the sync already
  fetched (the diffs of new commits) and otherwise fail at once, and the tools then
  read the GitHub commit or compare API within the question's budget.
- Answers say which commit and sync time they read; `github_file` and
  `github_commits` read anything newer live.

## Consequences

- The code the agent reads is at most about an hour old.
- The first snapshot of a large repository downloads every blob at HEAD (sglang about
  40 s, ~135 MiB); later ones only changed blobs. Disk holds about one tree per
  subscription, two during a switch.
- The worker restarts once when this is deployed.

## Alternatives considered

- **A sync per question:** fresher, but contends with the worker's per-subscription
  lock and mirror, and makes questions slow and quota-hungry.
- **`git archive` per question in the chat service:** needs write access and blob
  fetches from the chat process.
- **Code search through GitHub's API:** current default branch only, 10 requests a
  minute and files under 384 KB (architecture §6.6).
