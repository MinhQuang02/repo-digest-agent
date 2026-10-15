# Security Policy

## Supported versions

Only the latest commit on the default branch is supported. There are no release
branches yet.

## Reporting a vulnerability

Please do **not** open a public issue for security problems. Report them
privately through GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
("Report a vulnerability" under the repository's **Security** tab). Include the
affected component, reproduction steps and impact. We aim to acknowledge reports
within 5 business days.

## Security model

Read this before deploying:

- **The HTTP API has no authentication.** It is meant for a small internal user
  group, and network exposure must be restricted by the operator (bind address,
  network rules). Anyone who can reach the API can create, change and delete
  subscriptions.
- **Credentials** (GitHub, Telegram, LLM keys) are stored in the `configuration`
  table of Postgres, loaded at startup, and held only by the services that need
  them. Postgres must never be exposed outside the host, and database backups
  contain these secrets.
- **Untrusted repository content** is handled as data. Code tools run in a
  sandbox container without network access or credentials, over read-only
  snapshots. No repository code is executed.
- **LLM output** never triggers actions directly: digests are schema-validated,
  rendered by code, and may only link to the watched repository on GitHub.
- **Prompt injection** from repository content is a known, accepted, low-priority
  risk; its impact is limited by the points above.
