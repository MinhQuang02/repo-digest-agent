# P0 report: survey and spike

Status: closed on 2026-10-15. Outcomes: the measurements below, the default
parameters (§5), [ADR 0010](adr/0010-pydantic-ai-agent-harness.md) (harness) and
[ADR 0011](adr/0011-glm-imports-with-narrow-section-agents.md) (import model).
Scripts live in `scripts/p0/` and print JSON, so every number here can be
reproduced; working data is kept in `data/p0/` (git-ignored).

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

Measured with `scripts/p0/survey_github.py` (300 first-parent commits, pull
requests merged in the last 30 days, the full Activity API history). Cost: 205
REST calls and 32 GraphQL points.

| | sglang |
|---|---|
| Merge styles (300 most recent first-parent commits) | 217 squash of multi-commit PRs, 83 single-commit PRs (squash or rebase, indistinguishable), 0 direct pushes |
| **git vs GitHub per-commit numbers** (file count, net lines) | **0 mismatches in 300 commits** |
| Pull requests merged in 30 days | 1,901 (about 63 a day) |
| PR size: files changed (p50 / p90 / p99 / max) | 4 / 21 / 78 / 366 |
| PR size: lines changed (p50 / p90 / p99 / max) | 156 / 1,224 / 7,022 / 21,106 |
| Activity API history | 20,219 events, oldest 2024-01-08 (about 2.8 years); 20,031 `pr_merge`, 101 `push`, 86 `force_push`, 1 `branch_creation` |
| Activity API full read | 203 pages, 101 s |
| Ref-chain breaks | 5 (analysed below) |
| Releases / tags | 62 / 188 |

**Findings**

- **The git-based diffs match GitHub exactly** on file counts and net line
  changes, which validates ADR 0002 and the "diff statistics" cross-check.
- **History retention is not a practical risk:** the Activity API returned the
  repository's events back to January 2024. Hourly sync leaves a huge margin.
- **Every ref-chain break was benign:** one duplicate event (same `before` and
  `after`, different `id`), and four missing events, each a fast-forward of
  exactly one commit that the Activity API did not record (git still has those
  commits). Refinement for P2: deduplicate events by (`before`, `after`) as well
  as `id`; when the chain breaks, check with git whether the gap is a
  fast-forward. A fast-forward gap is only recorded (no data can be missing,
  since the graph covers it). A gap that is not a fast-forward means a hidden
  history rewrite and raises a warning.
- **Volume:** about 63 merged pull requests a day, so a daily sglang digest has
  roughly 50–70 groups. PR sizes have a long tail (p99 ~7k lines, max 21k), so
  `get_diff` needs paging and per-file filtering.
- GraphQL is cheap: the whole survey (12 batches of 25 commits plus about 20 pages
  of pull requests) cost 32 points out of 5,000 per hour.

## 3. GLM 5.3 endpoint

Probed with `scripts/p0/probe_glm.py` on 2026-10-15. The endpoint (GreenNode
token plan) lists `z-ai/glm-5.2`, `z-ai/glm-5.3` and
`z-ai/glm-5.3-flash-thirdparty`.

| `z-ai/glm-5.3` | OpenAI format (`/v1/chat/completions`) | Anthropic format (`/v1/messages`) |
|---|---|---|
| Plain request | 200, 5.3 s | 200, 4.4 s |
| Tool call | 200, 1 call | 200, 1 call |
| Tool-result round trip | 200, correct answer | 200, correct answer |
| Parallel tool calls (2 expected) | 2 | 1 |

- **Both formats work**, so either harness option stays open. The OpenAI format
  is the default (`GLM_API_FORMAT=openai`) because it returned the expected
  parallel calls; one sample is not conclusive, and the spike exercises tool
  calling at length.
- The model reasons before answering (reasoning tokens are reported in usage), so
  even trivial requests take 2–5 s.
- The OpenAI-format usage reports `cached_tokens`, and the spike confirmed it:
  95 % of the input tokens of a long agent run were served from the cache.

**Runaway reasoning.** By default GLM 5.3 reasons before every answer, without a
bound, and now and then it reasons for many minutes.

- Without streaming, such a request sends no bytes, the server side cuts it at
  ~300 s, and the OpenAI SDK retries (`Retrying request ... (retry 1 of 2)`); the
  retry usually reasons briefly and answers in seconds. This looked like "stalls":
  seven of them in ~55 minutes of one run. The client timeout is 600 s, so the
  ~300 s cut-off is server-side.
- With streaming, reasoning chunks keep flowing, nothing cuts the request, and one
  request reasoned for ~705 s until it hit `max_tokens` (32,000) without
  answering. Requests in the same run took 230–390 s each.

Reasoning controls, measured on one planning question, three samples each
(`scripts/p0/probe_glm.py --reasoning`):

| Request fields | Time | Reasoning | Answer |
|---|---|---|---|
| none (default) | 36–99 s | 3.9k–8.6k characters | normal |
| `reasoning_effort: "low"` | 7–11 s | none | normal |
| `reasoning_effort: "high"` | 9–10 s | ~190 characters | normal |
| `thinking: {"type": "disabled"}` | 8–13 s | none | normal |
| `chat_template_kwargs: {"enable_thinking": false}` | 58–77 s | none | **reasoning leaks into the answer** (5–11k characters) |

These controls do **not** hold inside the agent loop:

- `thinking: {"type": "disabled"}` was rejected by one of the backends behind the
  gateway (`ModelArts.81001: unsupported thinking type for the current model:
  disabled`), after the same field had worked in the probe: requests are routed to
  backends that behave differently.
- With `reasoning_effort: "low"`, the first request of an agent run (45k input
  tokens, all cached) ran for 605 s and returned 32,000 output tokens consisting of
  134,654 characters of reasoning, no text and no tool call.
- Prompt processing is not the bottleneck: streamed requests got response headers
  in under 0.2 s, and the first token after 1.6 s (100 tokens), 2.6 s (10k), 6.1 s
  (40k) and 15.4 s (120k, 80k of them uncached); with a warm cache, 120k tokens
  took 1.9 s (`scripts/p0/probe_glm.py --latency`).

Consequences:

- **Never rely on default reasoning.** Set reasoning explicitly per run: disabled
  (or low) for exploration and short analyses; enabled only where it measurably
  improves quality, with `max_tokens` bounding it.
- Stream every request with an idle timeout; abandoned requests are retried.
- Bound the whole run as well: a run that fails is retried and resumes from staged
  results.
- Log duration, retries and token usage (including reasoning) of every request.

## 4. Harness spike

`scripts/p0/spike_import.py` builds sections 1–10 of the sglang guide with
Pydantic AI 2.56 and read-only tools (`list_dir`, `read_file`, `search_code`,
`find_symbol`). The import model for the spike is GLM 5.3 (OpenAI format), as
decided on 2026-10-15; Opus 5.5 is not run for now.

**Preprocessing map.** The first version was ~71k tokens, 57k of them a Python
outline. Dropping vendored code, benchmarks, docs, examples and tests from the
outline and capping it brought the map to ~38k tokens, built in ~40 s.

**Run 1: the whole guide as one structured output** (`output_type=ProjectGuide`,
an output validator checking paths and size caps).

| | |
|---|---|
| Time | 596 s |
| Requests / tool calls | 71 / 80 (list_dir 44, read_file 30, search_code 6, find_symbol 1) |
| Input tokens | 7.0 M, of which 6.7 M (95 %) served from the provider's prompt cache |
| Input per request | 45k at the start, 178k at the end (tool results accumulate) |
| Output tokens | 14k |

- Tool calling over a long loop worked without errors.
- The first full guide was **good**: specific, structured, and mostly correct
  about sglang's architecture (request flow, scheduler, memory pools, kernels,
  diffusion runtime, routers), with dozens of real paths.
- The output validator rejected it, partly wrongly (HTTP routes such as
  `/generate` taken for paths) and partly rightly (paths relative to another
  directory, `{a,b}` brace lists, `<placeholder>` segments).
- **Asked to resend the whole guide, GLM returned "See below." for every
  section**, and the validator accepted it because it had no minimum size.

Lessons applied to run 2:

1. Write the guide **one section at a time** through a validated
   `write_section` tool, as the specification intended ("write each section →
   assemble → validate"). A rejected section is fixed alone; nothing large is
   regenerated, and every accepted section can be persisted to staging.
2. Validation must include a minimum size and a minimum number of cited paths.
3. Path checks must ignore routes, URLs, flags, package specs and dotted
   identifiers, and must reject abbreviated notations explicitly.
4. The prompt must ask for full paths from the repository root and for routes
   written with their method.

**Run 2: one section at a time.** Sections are saved through a `write_section`
tool that validates each one (minimum and maximum size, at least two cited paths,
full paths that exist, no abbreviated notations) and persists it to staging. The
prompt asks for parallel tool calls; tool outputs older than ten messages are
replaced by stubs; requests are streamed with a 90 s idle timeout; every response
is logged as it arrives; a run that fails is restarted and resumes from staging.

Results (data in `data/p0/guide-glm-run2/`, logs `data/p0/spike-glm-run2*.log`):

| Section | Tokens | Cited paths (all exist) | Rejected writes before acceptance |
|---|---|---|---|
| overview | 488 | 19 | 0 |
| architecture | 1,205 | 43 | 1 (non-existent directory) |
| module_map | 1,757 | 77 | 2 (paths relative to a subproject) |
| public_surface | 1,024 | 31 | 0 |
| core_concepts | 1,233 | 43 | 1 (two non-existent files) |
| conventions, dependencies, hot_spots, direction, recent_changes | — | — | not written |

- **Quality of the five sections is high**: specific, consistent with sglang's real
  structure, and every one of 213 cited paths exists.
- **The validation loop works**: each rejection named a real error, and the next
  write fixed it.
- **Parallel tool calls work** once asked for: 2–7 calls per turn, versus 1.15 in
  run 1.
- **Staging works**: the run was restarted seven times (reboot, configuration
  changes, failures) and never redid an accepted section.
- **The blocking problem is runaway reasoning** at the planning step, the first
  request of each run (~45k input tokens, all cached):

  | Configuration | What the planning request did |
  |---|---|
  | Non-streaming, default reasoning | No answer for ~300 s, cut server-side, SDK retry (7 times in ~55 min) |
  | Streaming, default reasoning | 705 s, 32,000 tokens of reasoning, no answer |
  | `thinking: disabled` | Two requests of ~550–670 s each, then HTTP 400 from a ModelArts backend that rejects the field |
  | `reasoning_effort: low`, `max_tokens` 32k | 605 s, 32,000 tokens (134,654 characters) of reasoning, no answer |
  | `reasoning_effort: low`, `max_tokens` 16k | 231 s, 278 s and 282 s runaways (16,000 tokens each), and one 7 s response with a little reasoning and nothing else |

  The remaining five sections were not written. The retry-on-runaway hook works
  (only the failed request is repeated), but most attempts at this step ran away.

**Conclusions**

- **Harness: Pydantic AI is adequate** (proposed in
  [ADR 0010](adr/0010-pydantic-ai-agent-harness.md)). It handled long tool loops
  with GLM, streaming, validation through tools and `ModelRetry`, history
  processing, and hooks for per-response logging and per-request retries. The
  Claude Agent SDK fallback is not needed.
- **GLM 5.3 through the GreenNode endpoint is not reliable enough for import
  today**: planning requests run away regardless of the reasoning controls, and
  the backends behind the gateway disagree on supported fields.
- **Design lessons for P3**: write the guide section by section with validation
  and staging; give each agent a narrow task (one or two sections), which also
  lets sections be written in parallel; always stream with an idle timeout, cap
  output per request, detect runaway responses and retry only that request; log
  every response.

Static check of Pydantic AI 2.56 against Opus 5.5 constraints: it already avoids
forced `tool_choice` on Opus 5.5, treats thinking as always on, knows that thinking
blocks are bound to the conversation, and exposes effort, prompt caching, context
management and extra request fields (used for the server-side refusal fallback).
Opus 5.5 was not run in P0.

## 5. Default parameters

Starting values for P1–P4, all configurable; the source of each is in the
sections above.

| Area | Parameter | Default |
|---|---|---|
| Git mirror | Clone | bare, `--filter=blob:none`, single branch, no tags, `pack.threads=1` |
| Git mirror | Concurrent clones / fetches per worker | 1 / 2 |
| Git mirror | Maintenance | `gc.auto=0`, `fetch.writeCommitGraph=true`, nightly `git maintenance`, one mirror at a time |
| Change detection | "Anything new?" check | ETag on the REST API (free on `304`) |
| GitHub | PR association | GraphQL, 25 commits per query |
| GitHub | Activity API | `per_page=100`, dedupe by `id` and by (`before`, `after`) |
| GLM | API format, model | `openai`, `z-ai/glm-5.3` |
| GLM | Requests | streamed; idle (read) timeout 90 s; SDK retries 4 |
| GLM | Output cap per request | 16,000 tokens |
| GLM | Runaway response (no text, no tool call, `finish_reason=length`) | retry that request only, with a nudge; counts against 10 output retries |
| Agent | Context | tool outputs older than 10 messages, and longer than 600 characters, replaced by a stub |
| Agent | Tool output caps | 40,000 characters per call; `read_file` at most 800 lines; `search_code` 20 matches per file, 200 lines |
| Agent | Run limits (loop guards only) | 250 requests, 500 tool calls |
| Guide | Preprocessing map | Python outline without vendored code, benchmarks, docs, examples or tests; at most 700 files and 8 names per file (~38k tokens on sglang) |
| Guide | Section bounds | at least 120 tokens and 2 existing cited paths; caps as in `scripts/p0/spike_import.py`, tuned in P3 |
| Guide | Import agents | one per one or two sections (ADR 0011) |

## 6. Proposals approved after P0

Approved on 2026-10-15 and applied to ADR 0002, `architecture.md` and
`deployment.md`:

1. **Monthly re-clone of each mirror** (ADR 0002): fetched blobs make mirrors grow
   (~3 MiB/day on sglang) and `git gc` never drops them.
2. **VM disk of at least 60 GB, preferably 100 GB**, for about 75 subscriptions.
3. **Ref-chain check (P2):** a gap in the Activity API chain that git shows to be a
   fast-forward is recorded but not alerted on; only non-fast-forward gaps warn.
