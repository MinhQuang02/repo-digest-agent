# ADR 0012: Tag snapshots over REST with an ETag

- Status: Accepted
- Date: 2026-10-16

## Context

Every hourly sync compares the repository's tags with the previous snapshot to
report new, deleted and moved tags (architecture §6.5). ADR 0002 planned a
`git ls-remote --tags` snapshot. Phase P0 measured `ls-remote` at 1.6 s on
bitcoin and 11.4 s on sglang, with erratic timings, while a no-op fetch took
under a second. A snapshot runs for every subscription every hour.

`GET /repos/{owner}/{repo}/git/matching-refs/tags` returns every tag ref with its
object SHA and type in one response (165 refs on sglang, the same set as
`ls-remote` without the peeled `^{}` lines), and supports conditional requests: a
`304` costs no rate-limit quota.

## Decision

- The tag snapshot uses `git/matching-refs/tags` with an ETag. When nothing
  changed (`304`), no snapshot is written.
- Annotated tags are peeled to their commit. A tag whose object SHA is unchanged
  keeps its peeled commit from the previous snapshot; up to ten new annotated
  tags are peeled with `GET git/tags/{sha}`; more than ten (typically the first
  snapshot of a repository with signed tags) are peeled at once with one
  `git ls-remote --tags`.
- If the REST call fails, the snapshot falls back to `git ls-remote --tags`.
- ETags are kept per subscription, so several subscriptions of the same
  repository each see every change.

## Consequences

- An unchanged repository costs one free conditional request per hour for tags.
- The first snapshot of a repository with thousands of signed tags costs one
  `ls-remote` instead of thousands of REST calls.
- The ETag cache lives in the worker's memory; after a restart the first request
  per subscription is a full (quota-consuming) read.

## Alternatives considered

- **`git ls-remote --tags` every hour (ADR 0002):** no quota, but 1–11 s per
  subscription per hour and erratic; kept as the fallback.
- **GraphQL `refs(refPrefix: "refs/tags/")`:** peels in the same query, but costs
  points on every read and has no conditional requests.
