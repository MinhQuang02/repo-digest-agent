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

- **The HTTP API uses HTTP basic authentication** (`API_USERNAME`,
  `API_PASSWORD` in the configuration) on every endpoint but `/healthz`; it does
  not start without a password. Basic auth sends the password in clear text, so
  put TLS in front of the API (a reverse proxy) or reach it through an SSH tunnel
  whenever the network is not trusted. Anyone with the login can create, change and
  delete subscriptions.
- **Telegram groups** reach the system through the chat service: a group sees and
  manages only its own subscriptions, enforced below the model by row-level
  security, and only the group's admins can change anything.
- **Credentials** (GitHub, Telegram, LLM keys) are stored in the `configuration`
  table of Postgres, loaded at startup, and held only by the services that need
  them. Postgres must never be exposed outside the host, and database backups
  contain these secrets. With the published image they are usually written in the
  stack's `.env` too: keep it readable only by its owner (`chmod 600`) and out of
  version control and shared backups.
- **Untrusted repository content** is handled as data. Code tools run in a
  sandbox container without network access or credentials, over read-only
  snapshots. No repository code is executed.
- **LLM output** never triggers actions directly: digests are schema-validated,
  rendered by code, and may only link to the watched repository on GitHub; chat
  answers may only link to the group's repositories, and the chat agent has no
  write tool.
- **Prompt injection** from repository content is a known, accepted, low-priority
  risk; its impact is limited by the points above.
