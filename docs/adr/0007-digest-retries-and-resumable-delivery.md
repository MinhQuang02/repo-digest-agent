# ADR 0007: Digest retries and resumable delivery

- Status: Accepted
- Date: 2026-10-15

## Context

A digest has many steps that can fail (GitHub, GLM, Telegram), and a Telegram
digest can span 2–3 messages. The brief requires no ack unless every message was
delivered, and says the next run picks up what was not sent. Two things were
left open: whether to retry before the next cron run, and how to avoid sending
content twice after a partial delivery.

## Decision

- **Retry the same day.** A failed digest is retried with backoff (15 min,
  30 min, 1 h, 2 h, 4 h, …) until one hour before the next cron run. After the
  last attempt the admin channel is alerted, and the next cron run includes
  everything still unacknowledged.
- **Resumable runs.** A run persists its `pending` checkpoint, its group
  analyses and its rendered messages. A retry reuses finished analyses and sends
  only the messages that have no `message_id` yet.
- **Finish before starting over.** If a cron run starts while an earlier run
  still has unsent rendered messages, the earlier run is completed (sent and
  acknowledged) first. The new run then covers only what came after it, so no
  content is sent twice.
- **Atomic ack.** Recording the last delivery and advancing the checkpoint happen
  in one transaction.
- **Persistent blocking mismatches.** When a cross-check that blocks the ack
  (commit count, group coverage) still fails after N attempts (default 3), the
  chat gets a one-line notice that the digest is delayed, the admin channel gets
  the details, and nothing is acknowledged. Digests resume once the check passes.

## Consequences

- Digests usually arrive the same day despite transient failures.
- Rendered messages are stored in `deliveries` so they can be resent exactly.
- Users may occasionally get two digests in a row, when an earlier run is
  finished just before a new one.
- A failure is never silent: users see a delay notice, and admins see the
  cause.
