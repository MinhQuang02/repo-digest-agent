# ADR 0013: GLM 5.3 through the Anthropic format

- Status: Accepted (amended 2026-10-22: reasoning is on by default; chat answers
  without it)
- Date: 2026-10-16

## Context

ADR 0010 (rule 7) reaches GLM 5.3 through the gateway's OpenAI format
(`/v1/chat/completions`), chosen in P0 from one probe in which that format
returned two parallel tool calls and the Anthropic format one. Through the OpenAI
format GLM reasons before every answer, without a bound, and in agent runs its
planning requests ran away (P0 report §3 and §4). ADR 0011 asked P3 to measure the
runaway rate with narrow agents and to revisit the decision if it stayed high.

P3 measured the sglang guide on the VM with both formats, same code and prompts:

| | OpenAI format | Anthropic format |
|---|---|---|
| Responses that ran away | 19 of the first 21 (3 agents, 11 minutes), 66–270 s each | none in about 2,000 responses across five guide builds |
| Typical response time | 66–270 s while running away, 3–5 s otherwise | 1–9 s |
| Reasoning per response | 12k–63k characters when running away | 0–4k characters, usually none |
| Parallel tool calls | yes | yes (2–3 per turn) |
| Prompt cache hits | ~95 % | ~95 % |
| Guide sections saved in 11 minutes | 0 | 4 |
| Complete guides | none | sglang, uv, flask, click: every section within its cap, every cited path exists (1,360 paths checked against `git ls-tree`) |

Through the Anthropic format the gateway treats reasoning as opt-in, as the
Anthropic Messages API does: without a `thinking` parameter GLM answers directly.
The sglang and click guides built this way pass every check (all sections, caps,
every cited path exists) and read as specific and accurate.

## Decision

- `GLM_API_FORMAT` defaults to `anthropic`; `openai` stays selectable.
- ADR 0010 rule 7 is amended accordingly; its other rules (streaming with an idle
  timeout, capped output, runaway and empty responses retried alone, small output
  cap until a run is productive, per-response logging) are kept as safeguards.
- If a later run type needs deliberate reasoning (for example the P4 group
  analysis), it enables it per run with a bounded `thinking` budget instead of
  relying on the format's default.

## Consequences

- Guide builds take about 10–20 minutes instead of not finishing (click: 11
  minutes for a fresh import).
- Without reasoning, quality rests on exploration with tools and on validation;
  the P3 guides show this is enough for the guide. P4 evaluates the analyses.
- Without reasoning, GLM also tends to keep exploring instead of writing. P3 added
  a per-section tool budget (reminders past it, refusals at twice it) and a 300 s
  idle timeout (under load the gateway sometimes waits ~200 s before the first
  chunk); both apply whatever the format.
- `GLM_API_FORMAT` defaults to `anthropic` in the code; the VM already used it
  for the P3 measurements.

## Amendment (2026-10-22): reasoning is on by default

Measured on the live service: through the Anthropic format GLM now reasons without a
`thinking` parameter. Over 30 hours of worker logs, digest compositions averaged 23.6k
reasoning characters per response (118 s), guide updates 2.2k, group analyses 1.1k
and guide agents 0.6k; in chat about 90 % of the output tokens were reasoning, and one
question took 9.5 minutes. Any explicit `thinking` parameter (`disabled`, or `enabled`
with a budget from 1024 to 8192 tokens) gives almost none (35–350 characters on the
same probe, 2–5 s instead of 13–15 s): the budget does not scale the reasoning, it
switches it off.

A/B of the chat agent on 5 real questions, 2 runs per mode each, with the real tools
and the group's memory as it was when the question was asked:

| | Reasoning on (default) | Off (`CHAT_THINKING_BUDGET=1024`) |
|---|---|---|
| Time per question: median / mean / max | 222 / 253 / 542 s | 35 / 41 / 75 s |
| GLM requests / tool calls per question | 7.3 / 16.7 | 4.5 / 6.7 |
| Output tokens over the 10 runs (reasoning characters) | 102k (290k) | 13.5k (10k) |
| Uncached input tokens / cache hits | 442k / 78 % | 125k / 84 % |
| Answers | Accurate in 9 of 10; deeper checks (files read at each release tag); one run answered with a tool call written as text once its tools were closed (since rejected by the answer checks) | As good on questions answered by reading the code; less accurate in 4 of 10 (a release inferred from merge dates instead of the tag, twice; an incompatibility check missed; two model architectures conflated) |

- `CHAT_THINKING_BUDGET` is therefore an on/off switch for chat reasoning: 0 (the
  default) leaves GLM's reasoning on, any budget turns it almost off. It applies
  within a minute.
- Chat keeps the default for now: the choice between speed (about six times faster)
  and accuracy on version and compatibility questions is the user's, at the joint
  P4 + C evaluation.
- The digest agents keep the default: quality comes first and their time is not
  interactive (ADR 0007 amendment).

## Amendment (2026-10-22, later): the chat answers without reasoning

The user decided: questions in the groups must be answered fast, a little less depth is
acceptable; digests keep quality first. `CHAT_THINKING_BUDGET` now defaults to 1024
(reasoning almost off), memory compaction follows it, and the prompt and limits take
over part of what reasoning brought (ADR 0015 amendment of the same day: planned
parallel lookups, answers of about 1,000 characters, names only from tool results,
releases checked at their tag, conditions checked in the code before a comparison;
`CHAT_TOOL_ROUNDS` 6, `CHAT_TOOL_BUDGET` 15; closing the tools without `tool_choice`
none).

Benchmark on the VM: 16 real questions of every kind (off-topic, schedule and status,
what is new, a pull request in detail, code reading, which release has a feature, a
comparison, "should we use X", history search, open issues of every repository, model
support, memory), asked again with the real tools and the group's memory as it was,
two runs each (one with reasoning, which is slow):

| | Reasoning on (before) | Off, previous prompt | Off, new prompt and limits |
|---|---|---|---|
| Seconds per question: median / mean / p90 / max | 123 / 155 / 234 / 600 (a timeout) | 31 / 30 / 53 / 66 | 21.5 / 25.5 / 42 / 61 |
| Same time window, side by side (gateway slower) | | 28 / 39 / 71 / 117 | 24 / 37 / 61 / 141 |
| Requests / tool calls per question | 3.8 / 7.3 | 2.8 / 3.2 | 3.1 / 3.5 |
| Output tokens / reasoning characters per question | 4,730 / 12.8k | 780 / 490 | 725 / 400 |
| Cached input tokens | 76 % | 80 % | 82–86 % |
| Answer length, median characters | 2,230 | 1,750 | 1,550 |

- The answer request is most of the time once reasoning is off (median 14–16 s of 22–24 s):
  its length is what remains to cut. Tool rounds take 2–4 s each. The worst cases of
  every configuration are gateway stalls (40–75 s for a few hundred tokens).
- Answers: code-checked questions are as good as before (both runs found the explicit
  incompatibility of KV sharding with HiCache; model-support answers agree between runs,
  where the previous prompt without reasoning contradicted itself). Releases stay the
  weakest kind: with the previous prompt every run inferred the release from merge
  dates; with the new rule (check at the tag, name the first release where the feature
  can be used) 4 of 4 runs checked the tags and 2 named the right release, one the right
  tag but an earlier release in its first line, one ran out of tool rounds and said it
  could not tell. Such questions take about a minute (7 requests). With reasoning,
  comparisons went deeper.
- Compaction of a real group (12 turns): 147–329 s with reasoning, 38–42 s without.
- The gateway also lists `z-ai/glm-5.2` and `z-ai/glm-5.3-flash-thirdparty`: both reason
  whatever the `thinking` parameter and are slower; the second is a third-party backend.

## Alternatives considered

- **Keep the OpenAI format with lower output caps:** cuts the cost of each
  runaway (4k tokens ≈ 70 s) but not the rate; agents still failed to start.
- **`thinking: {"type": "disabled"}` through the OpenAI format:** rejected by some
  backends behind the gateway (HTTP 400, P0 report §3).
- **Opus 5.5 for imports:** reliable but needs an Anthropic key; stays selectable
  per subscription.
