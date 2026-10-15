# ADR 0001: Record architecture decisions

- Status: Accepted
- Date: 2026-10-15

## Context

The system is built in phases, and several decisions deliberately depart from
the original brief. Future contributors need to know what was decided, why, and
which trade-offs were accepted, without digging through chat history.

## Decision

Record every significant design decision as an Architecture Decision Record in
`docs/adr/`, following [`template.md`](template.md). `docs/architecture.md`
describes the current design and links to the ADRs behind it.

## Consequences

- Decisions are reviewable in pull requests like code.
- Changing a decision means writing a new ADR that supersedes the old one.
