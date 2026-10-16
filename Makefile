.DEFAULT_GOAL := help
UV ?= uv

.PHONY: help install lint format typecheck test test-integration check check-all db-up db-down run-api run-worker run-sandbox run-chat migrate deploy vm-config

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

check: lint typecheck test ## Run lint, type-check and unit tests

check-all: check test-integration ## Also run the integration tests (needs Docker)

db-up: ## Start the local development Postgres (compose.dev.yaml)
	docker compose -f compose.dev.yaml up -d --wait

db-down: ## Stop the local development Postgres (data is kept)
	docker compose -f compose.dev.yaml down

run-api: ## Run the API locally (reads .env)
	$(UV) run python -m repo_digest.api

run-worker: ## Run the worker locally (reads .env)
	$(UV) run python -m repo_digest.worker

run-sandbox: ## Run the sandbox service locally (socket data/sandbox.sock, workspaces data/workspaces)
	$(UV) run python -m repo_digest.sandbox

run-chat: ## Run the chat service locally (polls the bot: stop the VM's chat service first)
	$(UV) run python -m repo_digest.chat

migrate: ## Apply database migrations to DATABASE_URL
	$(UV) run alembic upgrade head

deploy: ## Sync code to the VM and restart the stack (see docs/deployment.md)
	./scripts/deploy.sh

vm-config: ## Set a configuration value on the VM, read without echo: make vm-config KEY=NAME
	./scripts/vm-set-config.sh $(KEY)
