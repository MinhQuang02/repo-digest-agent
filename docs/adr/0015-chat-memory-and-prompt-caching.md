# ADR 0015: Chat memory and prompt caching

- Status: Accepted (amended 2026-10-21 and 2026-10-22: tool-output stubbing; 2026-10-22:
  per-digest fields in the new turn, compaction beside questions)
- Date: 2026-10-16

## Context

The chat agent needs per-group conversation memory that grows over time without
overflowing the context (R2, R3), learns about each asker (R5), is time-aware (R6),
gives GLM just enough context and fetches the rest with tools (R7), and keeps
consecutive questions on the provider's prompt cache (R4). The GreenNode gateway
caches prompt prefixes automatically (about 95 % hits measured in P0 and P3), so
what matters is a byte-stable prefix.

## Decision

**Prompt layout, from the most to the least stable** (`chat/prompt.py`):

1. The system prompt and the tool definitions: the same for every group and
   question.
2. The group context, built by code: one card per repository (name, default
   branch, schedule, last digest, guide SHA, the first paragraph of the guide's
   overview). It changes only when a subscription or a digest changes. Guides
   (10–12k tokens each) are fetched with `read_guide`.
3. The memory: the rolling summary, then the verbatim recent turns (each question
   and its final answer; tool calls of earlier turns are not kept), as real
   user/assistant messages, each question stamped with an absolute time
   (`[2026-10-16 14:03 +07] An (@an): …`). Relative times would break the cache.
4. The new turn: the current time and weekday in the group's time zone, the asker
   and their profile, what the question replies to (a digest is described in full),
   then the question.

A test proves the history of consecutive questions only grows (the prefix stays
identical); messages carry their own timestamps so the same turns always build the
same messages.

**Memory** (`chat/memory.py`, tables `chat_messages`, `chat_memory`, `chat_members`):

- One memory per group (chat id). Only addressed messages and the bot's answers are
  stored; commands are not part of it.
- When the verbatim turns exceed `CHAT_HISTORY_MAX_TOKENS` (16k), one GLM run folds
  the oldest turns into the summary, keeping `CHAT_HISTORY_KEEP_TOKENS` (6k) of
  recent turns, and updates the profile of each member who asked in the folded turns
  from their own messages only. It runs after an answer, before the group's next
  question. Large steps keep the prefix stable for many questions in between.
- Validators keep the summary (`CHAT_SUMMARY_MAX_TOKENS`) and profiles
  (`CHAT_PROFILE_MAX_TOKENS`) within their caps by asking for a rewrite, never by
  cutting (the GLM quirk of `CLAUDE.md`). Tokens are estimated as characters / 3,
  which is conservative for Vietnamese.
- If compaction keeps failing, the prompt leaves out the oldest verbatim turns past
  1.5 times the budget; they stay searchable with `search_chat_history`.
- `/memory` shows the summary and the asker's profile; `/forget` (admins) clears the
  group's messages, summary and profiles; `/forget_me` clears the asker's profile.
  Raw messages are deleted after `CHAT_RETENTION_DAYS` (90).
- Every tool result says when and at which commit its data was taken, and schedule
  tools give absolute and relative times.

## Consequences

- At start of a question the prompt stays around 10–30k tokens after months of use
  (16k of turns at most, plus the cards and the summary).
- The cache is broken once a day by the group context (last digest) and at each
  compaction; between them every question extends the cached prefix.
- The agent cannot see what members said without addressing it; askers restate it.

## Amendment (2026-10-21): stubbing tool outputs breaks the cache

Measured on the live service: within a question, the harness rule that replaces tool
outputs older than the last ten messages with a stub changed one message in the
middle of the prompt at every request once a question had made about five rounds of
tool calls. Everything after it missed the cache: in a sample of 18 requests this was
about 39 % of the uncached input, more than the new content itself. An experiment on
the endpoint also showed that it rejects explicit `cache_control` (HTTP 400), caches
a prefix automatically from about 30 s after it is first sent, and keeps it for at
least 12 minutes.

- The chat agent stubs old tool outputs only when the question's history passes
  `CHAT_TRIM_ABOVE_TOKENS` (estimated tokens, 60k by default), and then all of them
  at once; the run keeps the stubbed history, so the size falls back under the limit
  and the prefix holds again. `0` restores per-request stubbing.
- 2026-10-22: GLM's reasoning stays in the history and is never stubbed, so a long
  question can stay over the limit after the stubbing; it then stubbed again at every
  request (cache hits fell to 20 % on the last two requests of a 9-minute question).
  After a stubbing, the next one now waits until the history has grown by a third of
  the limit.
- The digest agents keep per-request stubbing: their runs are short and already hit
  the cache well.

## Amendment (2026-10-22): keep the prefix through digests and compactions

Chat answers must come fast (the user's decision of 2026-10-22, ADR 0013 amendment), so
the prefix should move as little as possible while a group is talking:

- **Per-digest fields leave the group context.** The last digest and the guide's commit
  changed the cards with every acknowledged digest and every guide update, which moved
  the whole group prefix several times each morning, when members ask about the
  digests. They are now a line of the new turn (`prompt.latest`); the cards change only
  with a subscription, its status or the guide overview's first paragraph.
- **Compaction runs beside the questions, once the group is quiet.** Before, it ran
  after an answer and before the group's next question, which waited for a GLM run (with
  reasoning, minutes). Now the service starts it as a task of its own, after
  `CHAT_COMPACT_IDLE_MINUTES` (30: by then the gateway has dropped the cached prefix
  anyway, see below) without a question, or at once past 1.25 times
  `CHAT_HISTORY_MAX_TOKENS`; questions asked meanwhile use the memory as it was, whose
  prefix is cached. A new answer restarts the wait. Compaction follows
  `CHAT_THINKING_BUDGET`, so it runs without reasoning by default.
- **Closing the tools keeps the prompt.** Past the tool budget, the next request used to
  send `tool_choice` none. The gateway serves it by leaving the tool definitions out of
  the prompt, and they come first: the request missed the whole cache (0 of 27k tokens
  in the benchmark) and GLM, no longer seeing tools, wrote tool calls as text (2 of 3
  times, each rejected and rewritten). Now the last results say it was the last round
  and further calls are refused without running; `tool_choice` none is left for a model
  that calls them once more. A cap on rounds of calls (`CHAT_TOOL_ROUNDS`, 6) joins the
  call budget (now 15), since each round costs a request.
- Measured on the endpoint the same day: a prefix hits from the very next request (the
  30 s delay of 10-21 is gone), still after 20 minutes and no longer after 30 or 45; about one
  request in ten misses entirely on a backend without it, with or without Anthropic
  `metadata.user_id` or session headers, so nothing on the client side improves routing.
  A cold group prefix (10–15k tokens) costs the first request 5–10 s.

## Alternatives considered

- **The transcript as one user message:** simpler, but the model treats earlier
  answers as text rather than its own turns, and alternation is easier to keep
  correct with real messages.
- **Memory per forum topic:** finer, but the requirement says per group; the topic
  of each message is recorded and answers go to the same topic.
- **Embeddings for retrieval:** not needed at this volume; a text search over the
  group's own messages covers lookups.
