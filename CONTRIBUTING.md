# Contributing

Thanks for helping improve Repo Digest Agent. This guide covers the local setup,
the checks every change must pass, and how changes are proposed.

## Development setup

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), GNU make, Docker
(for the local Postgres and sandbox stack), git 2.40 or later.

```bash
make install          # uv sync --frozen + pre-commit install
cp .env.example .env  # local bootstrap settings (git-ignored)
```

## Checks

| Command | What it does |
|---|---|
| `make lint` | `ruff check` and `ruff format --check` |
| `make format` | Apply ruff autofixes and formatting |
| `make typecheck` | `mypy --strict` over `src/` and `tests/` |
| `make test` | Unit tests |
| `make test-integration` | Tests marked `integration` (need local services) |
| `make check` | lint + typecheck + unit tests |
| `make check-all` | `make check` + integration tests (needs Docker) |

A change is ready for review only when `make check` passes. The pre-commit hooks
run the same tools on staged files, plus basic hygiene checks (private keys,
large files, trailing whitespace) and a `uv.lock` consistency check. GitHub Actions
(`.github/workflows/ci.yml`) runs all of them, the integration tests, the image build
and its smoke test (`scripts/smoke-test.sh`, which starts the image as users run it) on
every pull request. A change to the image, `compose.yaml` or the startup of a service
should pass the smoke test locally too:

```bash
docker build -t repo-digest:dev -f docker/app.Dockerfile .
scripts/smoke-test.sh repo-digest:dev
```

## Tests

- Write tests together with the code. Bug fixes come with a test that fails
  without the fix.
- `tests/unit/` must not touch the network, Docker or a database. Mock HTTP with
  [respx](https://lundberg.github.io/respx/), and build throwaway git
  repositories in `tmp_path` for git-related code (`tests/gitrepo.py`: an origin
  served over `file://` that mirrors clone like GitHub).
- Integration tests of the collection use `tests/integration/fakegithub.py`, a
  GitHub API stand-in whose HEAD, comparisons, statistics and tags come from
  that origin repository. Agents run on scripted models (`tests/agents.py`), and the
  chat service talks to `tests/integration/faketelegram.py`; no test calls a real
  LLM, GitHub or Telegram.
- `tests/integration/` holds tests that need real services. They start a
  throwaway Postgres in Docker through testcontainers and are marked
  `integration` automatically; run them with `make test-integration`, or
  everything with `make check-all`.
- `tests/fixtures/` is for recorded GitHub responses (none yet). Strip tokens and
  any personal data before committing a fixture.

## Commits and pull requests

- Use [Conventional Commits](https://www.conventionalcommits.org/):
  `feat: …`, `fix: …`, `docs: …`, `refactor: …`, `test: …`, `chore: …`; add `!`
  or a `BREAKING CHANGE:` footer for breaking changes.
- Keep pull requests small and focused. Describe what changed, why, and how it
  was tested.
- Update `CHANGELOG.md` (section `Unreleased`) for user-visible changes.
- Update `docs/architecture.md` when behaviour changes, and add an ADR in
  `docs/adr/` for any significant design decision (see
  [ADR 0001](docs/adr/0001-record-architecture-decisions.md)).

## Code style

- Python 3.12, `src/` layout, full type hints (mypy strict).
- Ruff decides formatting and import order; don't fight it.
- Logs are structured: `log.info("event.name", key=value)`. Never log secrets;
  credential-like keys are redacted, but don't rely on that.
- Code, comments and documentation are in English. Texts sent to Telegram
  (digests, chat answers, command replies) are Vietnamese.

## Secrets

Never commit credentials, keys or `.env` files. Application secrets live in the
`configuration` table ([ADR 0005](docs/adr/0005-secrets-in-configuration-table.md)).
If you leak a secret by mistake, rotate it first, then clean up the history.
