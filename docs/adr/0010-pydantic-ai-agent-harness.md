# ADR 0010: Pydantic AI as the agent harness

- Status: Accepted
- Date: 2026-10-15

## Context

Every agent run (guide creation, group analysis, digest composition, guide
update) needs: tool calling over long loops, schema-validated output with
corrective retries, usage limits, and support for both Claude Opus 5.5 (Anthropic
API) and GLM 5.3 (GreenNode endpoint, which speaks both the OpenAI and the
Anthropic formats). The brief proposed Pydantic AI, with the Claude Agent SDK as a
fallback for imports only, and asked P0 to decide with a spike on sglang
([P0 report §4](../p0-report.md#4-harness-spike)).

## Decision

Use **Pydantic AI** (2.56 at the time of the spike) for every agent run, with
these harness rules learned in P0:

1. **Stream every model request** and set an idle (read) timeout of about 90 s, so
   a stalled request is abandoned quickly; let the SDK retry it.
2. **Set reasoning explicitly** for each run type, cap output tokens per request,
   and treat a response that used its whole budget on reasoning (no text, no tool
   call, `finish_reason == "length"`) as a failed request: retry that request only,
   with a nudge, a bounded number of times (`after_model_request` hook).
3. **Produce large outputs piece by piece through validating tools**, such as
   `write_section` for the guide, instead of one large structured output. Each
   accepted piece is persisted to staging, so retries and restarts never redo it.
4. **Keep each agent's task narrow** (one or two guide sections, one change
   group), which keeps planning short and allows parallel runs.
5. **Bound the context**: replace old tool outputs with stubs (history processor),
   keeping the prompt prefix stable for provider caching.
6. **Log every response** as it arrives: duration, input, cached and output tokens,
   reasoning size, tool calls.
7. Talk to GLM through the OpenAI format (`OpenAIChatModel`); Opus through
   `AnthropicModel` with effort set explicitly and the server-side refusal fallback.
   *Amended by [ADR 0013](0013-glm-through-the-anthropic-format.md): GLM is reached
   through the Anthropic format (`AnthropicModel`) by default.*

## Consequences

- One harness and one tool layer for both models; switching the import model is
  configuration.
- The rules above become part of the agent module in P3/P4, with tests.
- The harness cannot fix model behaviour: GLM's runaway reasoning at planning steps
  remains an open problem for the import (see P0 report §3 and §4).

## Alternatives considered

- **Claude Agent SDK for imports:** not needed; Pydantic AI covered every
  requirement in the spike, and the SDK only fits GLM through its Anthropic-format
  endpoint.
- **Hand-written agent loop:** more code to own for no capability the harness lacks.
