# ADR 0019: HTTP basic authentication for the api

- Status: Accepted
- Date: 2026-10-17

## Context

The HTTP API had no authentication by design: it was meant for a small internal
user group, with network exposure left to the operator. It has since been published
on the VM's public port, and the project is shared with more people. Anyone who can
reach the API can create, change and delete subscriptions and make the bot post to
any chat. The chat service also calls the API for its management commands.

## Decision

- Every endpoint needs **HTTP basic authentication**, the documentation included
  (`/docs`, `/redoc`, `/openapi.json`). The only exception is `/healthz`, the
  container's liveness probe, which returns only the version.
- The credentials are the configuration keys `API_USERNAME` (default `admin`) and
  `API_PASSWORD` (ADR 0005). The api reads them through `api_configuration` at
  startup and refuses to start without a password; `check-config` reports a missing
  one.
- Both values are compared in constant time, and both comparisons always run. A
  refusal is `401` with `WWW-Authenticate: Basic realm="repo-digest"` and never says
  which value was wrong. Swagger UI shows **Authorize**, and a browser that opens
  `/docs` asks for the login and then sends it with every request it makes.
- The chat service reads the same keys through `chat_configuration`, re-read every
  minute, and sends them with each management command. A refused login is logged,
  noted to the admin channel and answered as "API unavailable" in the group; the
  password never appears in a message.

## Consequences

- An operator script or bookmark needs the login (`curl -u admin:…`).
- Basic auth sends the password in clear text with every request. TLS (a reverse
  proxy) or an SSH tunnel is the operator's part, as is the rest of the network
  exposure.
- Changing the password: set the key, then restart the api; the chat service picks
  it up within a minute. In between, commands answer "API unavailable".
- There is no rate limit on failed logins; a long random password is expected.

## Alternatives considered

- **API keys in a header**: as strong as basic auth for one operator login, but
  browsers do not prompt for them, so Swagger UI would need an extra step.
- **OAuth or users in the database**: more than one shared operator login needs.
- **Network rules only** (the previous design): the API is already public on the
  VM, and the project is now used outside the original team.
