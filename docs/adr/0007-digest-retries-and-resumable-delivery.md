# ADR 0007: Digest retries and resumable delivery

- Status: Accepted (amended 2026-10-16: quality first, but always delivered)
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

### Amendment (2026-10-16, during P4): quality first, but always delivered

The user's rule: a correct, well-analysed digest matters more than its delivery
time (the cron time can be set earlier), and a digest must always arrive unless
the failure is severe.

- A group analysis or the composition that fails makes the attempt fail, and the
  retry redoes only what is missing. From attempt `DIGEST_FALLBACK_FROM_ATTEMPT`
  (default 5, about four hours after the cron time), or on the last attempt
  before the next run, the digest goes out anyway: failed groups are only
  counted, a failed composition is replaced by the analyses' own summaries, and
  the limitations line says so. The chat gets a "late" notice on attempt 3.
- When GitHub's comparison fails (it cannot confirm the commit count, as opposed
  to disagreeing with git), the digest is held for two attempts, then sent from
  the third one with a "not confirmed with GitHub" note. A real count mismatch is
  still never sent.
- Time limits that would trade quality for speed are off by default (the guide
  update has an optional one, `GUIDE_UPDATE_TIMEOUT_SECONDS`).
- A dead model is told apart from a bad answer: the model is probed (one tiny
  request, each try bounded by the idle timeout) before the agents run and after
  any agent failure. A failed probe ends the attempt at once, so a refusing model
  is found in seconds and a silent one within minutes, instead of after every
  agent run has timed out. The admin channel is told at once, the chat from the
  second attempt (a short outage alarms nobody), each once per digest.
- Whether it is time to fall back is decided when the failure happens, not when
  the attempt starts, since a slow attempt may outlive its retries.
- A digest that went out without some analyses never calls the rest "nothing
  notable": it says the content was not fully analysed.

## Consequences

- Digests usually arrive the same day despite transient failures.
- Rendered messages are stored in `deliveries` so they can be resent exactly.
- Users may occasionally get two digests in a row, when an earlier run is
  finished just before a new one.
- A failure is never silent: users see a delay notice, and admins see the
  cause.
