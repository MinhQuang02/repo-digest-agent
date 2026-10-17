# ADR 0009: The guide tracks its own SHA

- Status: Accepted (the update runs as its own job since [ADR 0018](0018-digests-first-guide-updates-last.md))
- Date: 2026-10-15

## Context

The brief states that the guide always describes the project at the checkpoint
SHA. The guide update runs after the ack, though, so a failed update would leave
the checkpoint advanced and the guide behind, breaking that rule without anyone
noticing.

## Decision

- Each guide version records the SHA it describes, and Postgres stores the
  current one as `subscriptions.guide_sha`, separate from the checkpoint.
- Each guide update covers (`guide_sha`, checkpoint], so a failed update is
  caught up by the next one.
- `/rebaseline` builds the new guide at the current **checkpoint** SHA, not at
  HEAD, so a fresh guide matches the checkpoint.
- Digests tell the agent which SHA the guide describes, so a lagging guide is
  explicit context rather than a hidden inconsistency.

## Consequences

- The invariant becomes "the guide describes exactly `guide_sha`", which always
  holds, and the lag between `guide_sha` and the checkpoint is measurable (metric
  plus admin alert if it persists).
- An update after a failure may cover more than one digest's worth of changes.
