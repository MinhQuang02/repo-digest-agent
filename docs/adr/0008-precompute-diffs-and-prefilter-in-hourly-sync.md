# ADR 0008: Precompute diffs and prefilter in the hourly sync

- Status: Accepted
- Date: 2026-10-15

## Context

In the brief, the hourly sync only records the commit graph, activity, tags and
releases (plus diffs of force-pushed-away commits). All other diffs are computed
when the cron fires. Many subscriptions sharing the same cron time (for example
08:00) then hit GitHub and the VM at the same moment, which delays digests. Every
group was also sent to the LLM, including groups the digest never reports
(CI/build-only changes).

## Decision

- **The hourly sync stays LLM-free but does more:** for every new commit it
  computes the diff and the filtered file list, and reads its pull-request
  association. At cron time the digest only catches up on the last hour and
  then runs the LLM steps.
- **Deterministic prefilter before the map step:** a group whose changed files
  all match the CI/build globs, or all match the test globs, is not sent to the
  LLM; it is counted in the digest's "everything else" line. Both glob lists are
  configurable. Defaults:
  - CI/build: `.github/**`, `.gitlab-ci.yml`, `.circleci/**`, `.buildkite/**`,
    `azure-pipelines.yml`, `Jenkinsfile`, `.pre-commit-config.yaml`,
    `**/Dockerfile*`, `**/*.dockerfile`, `.dockerignore`;
  - tests: `test/**`, `tests/**`, `**/test/**`, `**/tests/**`, `**/test_*.py`,
    `**/*_test.py`, `**/*_test.go`, `**/*.test.*`, `**/*.spec.*`,
    `**/conftest.py`.
- Docs-only groups are **not** prefiltered: they still go to the LLM, because a
  documentation change sometimes announces a feature or a deprecation.

## Consequences

- GitHub and VM load is spread across the day; digests start closer to cron time.
- Fewer LLM calls and less noise in the analyses.
- Some work is done for commits that are later force-pushed away; those diffs
  are needed anyway for the force-push report.
- The glob list needs care: a too-broad pattern would hide real changes.
