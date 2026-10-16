# ADR 0002: Git mirrors for history and diffs

- Status: Accepted
- Date: 2026-10-15

## Context

The original brief allowed only the GitHub REST and GraphQL APIs: commit history
through GraphQL with a hand-written frontier algorithm, per-commit diffs by
walking Merkle trees (`GET /git/trees` per directory, blobs in GraphQL batches),
`difflib` for unified diffs, hand-rolled rename detection, a `.gitattributes`
parser for generated and vendored files, and a tarball download for every
review. That is the largest and most error-prone part of the collection layer,
and every diff spends quota of the single GitHub token shared by all
subscriptions.

Git computes all of this natively. The cost moves to the VM: disk for one mirror
per subscription and CPU, memory and I/O while cloning and fetching. The VM is
small (see `docs/deployment.md`), so that load must be bounded explicitly.

## Decision

Each subscription owns a git mirror at `$DATA_DIR/subscriptions/<id>/mirror.git`,
cloned over HTTPS. Git answers history, ancestry, diffs, attributes and source
snapshots. The GitHub APIs remain in use for repository metadata, the Activity
API (force-pushes, including temporary commits), pull-request association,
releases and the independent cross-checks.

| Need | Git |
|---|---|
| New / removed commits | `git rev-list HEAD ^checkpoint`, `git rev-list checkpoint ^HEAD` |
| Diff statistics, renames, submodules | `git diff --raw --numstat -M` |
| Generated / vendored files | `git check-attr linguist-generated linguist-vendored` at the commit |
| Content diffs | `git diff -M <a> <b> -- <paths>` |
| File at a ref | `git show <ref>:<path>` |
| Snapshot for code tools | `git archive <sha>` into a temporary workspace |
| Tag snapshot | `git ls-remote --tags` (since [ADR 0012](0012-tag-snapshots-over-rest-with-etag.md): REST with an ETag; `ls-remote` is the fallback and peels many tags at once) |

Mirrors are never shared between subscriptions, even for the same repository:
independence is preferred over disk savings.

**Bounding the load of clones and fetches on the VM**

1. **Smallest useful clone:** `git clone --bare --filter=blob:none
   --single-branch --no-tags`. Only commits and trees are downloaded; blobs are
   fetched on demand, in batches, only for files whose content is needed.
2. **No work when nothing changed:** the hourly sync first checks HEAD with an
   ETag on the REST API (`304` costs no quota; `git ls-remote` proved slow and
   erratic in P0) and skips the fetch when it has not moved. Fetches request the exact observed SHA of the default
   branch only.
3. **Global concurrency limits in the worker:** by default one clone and two
   fetches at a time (configurable). Imports queue instead of cloning in
   parallel.
4. **Low priority, bounded resources:** git runs under `nice` and `ionice -c3`,
   with `pack.threads=1` and bounded `pack.windowMemory` and
   `core.packedGitLimit`; the worker container has CPU and memory limits.
5. **No surprise garbage collection:** `gc.auto=0` and
   `fetch.writeCommitGraph=true`. A nightly maintenance job runs `git
   maintenance` (commit-graph, loose-objects, incremental-repack) on one mirror
   at a time.
6. **Disk guard:** a clone is postponed (job retried later, admin alerted) when
   it would bring free disk space below a configurable threshold. Mirror sizes
   are exported as metrics.
7. **Short-lived workspaces:** snapshots are extracted per run and deleted when
   the run ends.
8. **Monthly re-clone:** fetched blobs make a mirror grow (about 3 MiB a day on
   sglang in P0) and `git gc` never drops them, so the maintenance job re-clones
   each mirror once a month into a new directory and swaps it in. Checkpoint
   commits are fetched again by SHA if needed; diffs of force-pushed commits were
   stored when they were first seen.

Phase P0 measured clone time, size and peak memory for sglang and for a
repository of about 50k commits, plus fetch time, lazy blob fetching and
snapshot extraction; the defaults above come from those numbers
([P0 report](../p0-report.md)).

## Consequences

- The frontier algorithm, Merkle-tree diffing, tree and blob caches, blob batch
  sizing, `difflib`, rename detection and `.gitattributes` parsing disappear.
- Diff statistics come from the same engine GitHub uses, and there is no
  file-count ceiling.
- History and diffs cost no REST/GraphQL quota, which lowers the risk of the
  shared token.
- Disk grows with the number of subscriptions, and duplicates appear when
  several subscriptions follow the same repository.
- The first clone of a large repository takes minutes.
- Git processes untrusted data. The mirror is bare: no checkout, no hooks, no
  submodules, which keeps the risk low.
- Tests for this layer use small throwaway git repositories instead of recorded
  HTTP responses.
- GitHub may refuse to serve some force-pushed-away commits by SHA; the Compare
  API is the fallback.

## Alternatives considered

- **API only, as in the brief:** rejected for complexity and quota usage.
- **One shared object store per repository (git alternates):** saves disk but
  couples subscriptions. Rejected for now; revisit if disk becomes the
  constraint.
- **Full clones:** simpler on-demand behaviour, but much larger downloads and
  disk usage. Rejected.
- **Treeless clones (`--filter=tree:0`):** smaller still, but every diff would
  fetch trees one by one. Rejected.
