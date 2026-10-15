# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Project skeleton: uv + `pyproject.toml` (Python 3.12, `src/` layout), ruff,
  mypy (strict), pytest with pytest-asyncio and respx, pre-commit, Makefile.
- Structured JSON logging with credential redaction.
- API application with a `/healthz` liveness endpoint; worker entry point with
  graceful shutdown.
- Alembic migration scaffold (async engine, URL from `DATABASE_URL`).
- `scripts/deploy.sh` for SSH + rsync deployment to the VM.
- Documentation: architecture specification, deployment proposal, ADRs
  0001–0009, contributor guide, code of conduct and security policy.
- Phase P0: survey and spike scripts (`scripts/p0/`), P0 report with
  measurements and default parameters, ADR 0010 (Pydantic AI harness) and
  ADR 0011 (GLM 5.3 imports with narrow section agents).
