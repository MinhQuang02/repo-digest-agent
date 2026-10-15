# P0 report: survey and spike

Status: in progress. Sections marked _pending_ need API keys (GitHub, Anthropic,
GLM). Scripts live in `scripts/p0/` and print JSON, so every number here can be
reproduced.

## 1. Git mirror costs

Measured on 2026-10-15 from a workstation (git 2.43) with
`scripts/p0/measure_mirror.py`, using the clone settings of
[ADR 0002](adr/0002-git-mirrors-for-history-and-diffs.md): bare, blobless,
single branch, no tags, `pack.threads=1`.

| | sglang | bitcoin |
|---|---|---|
| Commits on the default branch | 20,110 | 51,037 |
| History shape | Linear (1 merge commit in 20k): squash / rebase merges | Merge commits: 16,915 of 17,737 first-parent commits are merges |
| First-parent commits per day, last 90 days (mean / p90 / max) | 52.4 / 72 / 107 | 4.4 / 10 / 15 |
| Full repository size reported by GitHub | 415 MiB | 322 MiB |
| Blobless clone: time / size / peak RSS | 93 s / 43 MiB / 18 MiB | 65 s / 75 MiB / 20 MiB |
| `commit-graph write` / `rev-list --count` | 0.18 s / 0.01 s | 0.47 s / 0.03 s |
| No-op fetch / `ls-remote` | 1.0 s / 11.4 s | 0.6 s / 1.6 s |
| Diff, trees only (`--raw`), per commit | 4 ms | 4 ms |
| Diff with lazy blob fetch (`--numstat -M`), per commit | 0.97 s | 0.82 s |
| Files changed per first-parent commit (p50 / p90 / p99 / max) | 4 / 15 / 41 / 54 | 2 / 12 / 29 / 30 |
| Lines changed per first-parent commit (p50 / p90 / p99 / max) | 126 / 986 / 5,820 / 12,959 | 33 / 369 / 1,324 / 6,951 |
| Mirror growth from diffing N commits | +13 MiB for 200 commits | +6.6 MiB for 100 commits |
| Snapshot of HEAD: first checkout (fetches all HEAD blobs) / size on disk | 40 s / 135 MiB | 21 s / 48 MiB |
| Snapshot with blobs already local (`git archive \| tar -x`) | 0.5 s | 0.2 s |
| Mirror size after the first snapshot | 90 MiB | 95 MiB |
| Peak RSS of any git process | 76 MiB | 61 MiB |

**Findings**

- Clones are cheap for the VM, even at ~50k commits: one to one and a half
  minutes, under 100 MiB of disk and under 100 MiB of memory. Serializing clones
  (ADR 0002) is enough; no further throttling is needed.
- Both history shapes occur: sglang is linear (squash/rebase merges), bitcoin
  merges every pull request with a merge commit (its "first-parent commits"
  are mostly merges, each one PR). Git handles both identically; grouping and
  per-group diffs must follow the merge style (architecture §6.3).
- The lazy blob fetch costs about one second per commit (one round trip each).
  At sglang's ~50 commits a day that is under a minute per day. Fetching the
  blobs of a whole range in one request would be faster; this is a P2
  optimization, not a blocker.
- `ls-remote` timing varied (11 s on sglang, 1.6 s on bitcoin) while no-op
  fetches took under a second. Change detection should use the ETag check on the
  REST API (free on `304`) rather than `ls-remote`.
- The first snapshot of a subscription downloads every blob at HEAD (sglang:
  40 s). Later snapshots only fetch changed blobs, and extraction takes under a
  second.
- **Mirrors grow** as blobs are fetched: sglang grew 13 MiB over 200 commits
  (about four days of activity), roughly 3 MiB/day for a very active repository.
  Promisor blobs are never pruned by `git gc`, so mirrors need a periodic
  re-clone (for example monthly, during maintenance). That is safe because diffs
  of force-pushed commits are stored as soon as they are seen.
- **sglang lands ~50 commits a day**, each normally one pull request (squash
  merges). A daily digest therefore has around 50 groups to analyse, which makes
  the prefilter (ADR 0008) and cheap map-step calls important.

**Disk sizing** (75 subscriptions, sglang-like as an upper bound): mirrors about
90 MiB each at start plus up to a month of growth with a monthly re-clone gives
about 75 × 0.2 GiB ≈ 15 GiB. Add Docker images (~3 GiB), Postgres (diff text and
analyses; depends on retention), workspaces (~0.15 GiB per concurrent run) and
headroom. Recommendation: **at least 60 GB, preferably 100 GB**.

## 2. GitHub API facts (sglang)

_Pending `GITHUB_TOKEN`._ `scripts/p0/survey_github.py` will report merge-style
shares, pull-request size distribution, Activity API history length and ref-chain
breaks, and how git's per-commit numbers compare with GitHub's.

## 3. GLM 5.3 endpoint

_Pending `GLM_*` keys._ `scripts/p0/probe_glm.py` will check the OpenAI and
Anthropic formats, single tool calls, tool-result round trips and parallel tool
calls.

## 4. Harness spike

_Pending keys._ `scripts/p0/spike_import.py` builds sections 1–10 of the sglang
guide with Pydantic AI 2.56 (read-only tools: `list_dir`, `read_file`,
`search_code`, `find_symbol`), validates paths and per-section size caps, and
sends failures back to the model for correction. Compared: Opus 5.5 vs GLM 5.3,
on cost, time, tool-call behaviour, validation retries and guide quality.

Static check of Pydantic AI 2.56 against Opus 5.5 constraints: it already avoids
forced `tool_choice` on Opus 5.5, treats thinking as always on, knows that thinking
blocks are bound to the conversation, and exposes effort, prompt caching, context
management and extra request fields (used for the server-side refusal fallback).
