# ADR 0003: Postgres as the single state store

- Status: Accepted
- Date: 2026-10-15

## Context

The brief kept control data in Postgres (subscriptions, jobs, runs, deliveries)
and per-subscription data in a SQLite file plus markdown files (commit graph,
checkpoints, pending, activity, analyses, guide). It also required:

- activation in **one transaction**: guide v1 + commit graph + checkpoint #0 +
  `next_run_at`;
- ack only after every message was delivered, with deliveries in Postgres and
  the checkpoint in SQLite.

A transaction cannot span Postgres, SQLite and the filesystem, so both
requirements would need multi-step recovery logic. Schema changes would also
have to be applied to one SQLite file per subscription.

## Decision

All structured state lives in Postgres. Every subscription-scoped table
references `subscriptions(id)` with `ON DELETE CASCADE`.

The filesystem holds only immutable or disposable data: the git mirror, guide
version files, staging, workspaces, raw reports and caches. Files that a
transaction points to are written first, under immutable names (for example
`guide/versions/<sha>.md`). The Postgres transaction that references them is the
commit point. Files left behind by a failed transaction are harmless and are
swept later.

## Consequences

- Activation, ack and the rebaseline swap are each one real transaction.
- One Alembic migration history, one backup, and metrics that can query across
  subscriptions.
- Isolation between subscriptions is logical (foreign keys and scoped queries)
  rather than one file per subscription.
- `DELETE /subscriptions/{id}` removes the rows in one transaction and then
  deletes the directory; a janitor removes directories whose subscription no
  longer exists.

## Alternatives considered

- **SQLite per subscription, as in the brief:** rejected because of the
  cross-store transactions and the per-file migrations.
- **Postgres schema per subscription:** stronger separation, but migrations and
  connection handling get harder for no practical benefit at this scale.
