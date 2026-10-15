# ADR 0006: Cron: at most once per local day

- Status: Accepted
- Date: 2026-10-15

## Context

The brief validated schedules with "at least 24 hours between consecutive runs".
In time zones with daylight saving time, a daily cron such as `0 8 * * *` has a
23-hour gap on the day clocks spring forward, so the rule would reject valid
daily schedules. It is also awkward to verify for every future pair of runs.

## Decision

- Standard five-field cron expressions only, plus the macros `@daily`,
  `@weekly`, `@monthly` and `@yearly`; `@hourly`, `@reboot` and second/year
  fields are rejected.
- The **minute and hour fields must each be a single number** (no lists, ranges
  or steps). Day-of-month, month and day-of-week are unrestricted.
- The time zone must be a valid IANA name (`zoneinfo`).
- Next run times are computed with `croniter` in the subscription's time zone.
  The scheduler runs a subscription at most once per local calendar date, which
  also covers the hour repeated when clocks fall back.

## Consequences

- At most one run per local day, in every time zone, with a rule that is easy to
  explain in an API error message.
- Expressions such as `0 8,20 * * *` are rejected, which is intended.
- DST transitions need unit tests in P1 (skipped and repeated local times).
