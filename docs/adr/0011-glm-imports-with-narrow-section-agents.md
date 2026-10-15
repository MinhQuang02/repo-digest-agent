# ADR 0011: GLM 5.3 for imports, with narrow section agents

- Status: Accepted
- Date: 2026-10-15

## Context

The brief made Claude Opus 5.5 the default import model, with GLM 5.3 as a
configurable alternative. The P0 spike ran the import with GLM 5.3 only
([P0 report §4](../p0-report.md#4-harness-spike)):

- the sections GLM wrote were of high quality, and the validation loop worked;
- a single agent asked to write the whole guide repeatedly ran away at its
  planning request (16k–32k tokens of reasoning, 4–12 minutes, no answer),
  whatever reasoning controls were set.

The project owner chose to keep GLM for imports and address the failure mode in
the harness design rather than switch to Opus.

## Decision

- **GLM 5.3 is the default import model** (`IMPORT_MODEL_DEFAULT=glm`). Opus 5.5
  stays selectable per subscription (`import_model: "opus"`) and per rebaseline.
- **The import is split into narrow agents.** Each agent owns one or two guide
  sections, starts from the shared preprocessing map, explores only what its
  sections need, and saves them through the validating `write_section` tool.
  Agents can run in parallel; accepted sections are staged.
- Every agent follows the harness rules of
  [ADR 0010](0010-pydantic-ai-agent-harness.md): streaming with an idle timeout,
  capped output, runaway responses retried individually, per-response logging.
- P3 validates this design on sglang: all eleven sections, within size caps,
  every path existing, with the import time and runaway rate measured.

## Consequences

- No Anthropic key is needed for the default setup.
- Narrow tasks keep planning short and allow parallelism, but the agents explore
  overlapping parts of the repository, which costs more tokens.
- If the runaway rate stays high even with narrow agents, P3 reports it with
  numbers and this decision is revisited (for example: Opus for imports, or a
  fallback from GLM to Opus after repeated failures).

## Alternatives considered

- **Opus 5.5 for imports, as in the brief:** not chosen for now; remains available.
- **Single GLM agent for the whole guide:** rejected by the P0 results.
