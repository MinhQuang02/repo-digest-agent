.DEFAULT_GOAL := help
UV ?= uv

.PHONY: help install lint format typecheck test test-integration check run-api run-worker migrate deploy

help: ## List available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-18s %s\n", $$1, $$2}'

install: ## Install dependencies from uv.lock and the git pre-commit hooks
	$(UV) sync --frozen
	$(UV) run pre-commit install

lint: ## Lint and check formatting
	$(UV) run ruff check .
	$(UV) run ruff format --check .

format: ## Apply lint autofixes and format the code
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

typecheck: ## Type-check with mypy (strict)
	$(UV) run mypy

test: ## Run unit tests
	$(UV) run pytest -m "not integration"

test-integration: ## Run integration tests (need local Postgres/Docker)
	$(UV) run pytest -m integration

check: lint typecheck test ## Run every local check

run-api: ## Run the API locally (reads .env)
	$(UV) run python -m repo_digest.api

run-worker: ## Run the worker locally (reads .env)
	$(UV) run python -m repo_digest.worker

migrate: ## Apply database migrations to DATABASE_URL
	$(UV) run alembic upgrade head

deploy: ## Sync code to the VM and restart the stack (see docs/deployment.md)
	./scripts/deploy.sh
