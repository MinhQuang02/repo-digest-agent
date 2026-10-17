# ADR 0018: Digests first, guide updates last

- Status: Accepted
- Date: 2026-10-17

## Context

Several subscriptions often share a cron time (08:00 is the chat's default). The
worker runs `MAX_CONCURRENT_JOBS` jobs at once (2 on the 3.8 GiB VM). A digest job
used to update the guide after its messages were sent (ADR 0009), which held the
job's slot for another 13–15 minutes on a large repository. In live use, two large
digests due at 08:00 kept both slots busy until 08:19 and 08:30. Four digests due at
the same time had nothing new to analyse and took 3 seconds each, but they were
delivered only at 08:19, and the hourly syncs waited as well.

## Decision

- **The guide update is a job of its own** (`guide_update`). The transaction that
  acknowledges a digest queues it when acknowledged analyses are newer than the
  current guide version. The job updates the guide with every analysis acknowledged
  since that version, at the latest acknowledged digest's HEAD, in a workspace of
  its own. Queued jobs are unique per subscription and kind, so one update covers
  several digests. A failed update is retried like other jobs (1, 5 and 15 min) and
  then reported to the admin channel; as before it only leaves `guide_sha` behind
  (ADR 0009).
- **Order of the queue**: digests, imports, rebaselines, syncs, then guide updates.
  Among due digests, those whose subscription's last synced HEAD equals its latest
  checkpoint go first: they have nothing to analyse. A push since the last sync only
  makes the guess wrong, which changes the order and nothing else.
- **A slot stays free**: guide updates take at most `MAX_CONCURRENT_JOBS - 1` slots
  (at least one), so digests and syncs never wait behind them.
- The per-subscription lock is unchanged: a subscription's guide update never runs
  at the same time as its sync or its next digest.

## Consequences

- With the morning's numbers, the quiet digests go out at 08:00 instead of 08:19.
  The large digests are not affected, and the guide updates finish within the
  following half hour.
- The guide lags the checkpoint for a little longer after a digest: it now waits
  until the due digests are out instead of following straight after its own digest.
  The chat agent and the next digest already read `guide_sha` and say which commit
  the guide describes.
- A digest's run no longer carries the guide's details. They are in the
  `guide_update` run, and `GET /subscriptions/{id}` may show that run as `last_run`.
- A migration widens the `kind` check of `jobs` and `runs`.

## Alternatives considered

- **More concurrent jobs**: frees the quiet digests too. But it puts 12–16 GLM
  requests in flight at 08:00 (four analyses per digest, plus the chat agent), and
  the worker already peaks at about 730 MiB of its 1.5 GiB with two jobs.
- **Staggering the cron times**: an operator workaround that does not help groups
  that choose the same time, and the default schedule is shared.
- **Sharing analyses between subscriptions of the same repository**: would halve the
  cost of a repository that two groups follow, but every subscription owns its
  mirror, guide and analyses by design (§1 isolation). A candidate for P5.
