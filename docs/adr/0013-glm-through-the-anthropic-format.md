# ADR 0013: GLM 5.3 through the Anthropic format

- Status: Proposed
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

## Decision (proposed)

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
- The VM configuration already uses `GLM_API_FORMAT=anthropic` for the P3
  measurements; only the code default and the documentation change.

## Alternatives considered

- **Keep the OpenAI format with lower output caps:** cuts the cost of each
  runaway (4k tokens ≈ 70 s) but not the rate; agents still failed to start.
- **`thinking: {"type": "disabled"}` through the OpenAI format:** rejected by some
  backends behind the gateway (HTTP 400, P0 report §3).
- **Opus 5.5 for imports:** reliable but needs an Anthropic key; stays selectable
  per subscription.
