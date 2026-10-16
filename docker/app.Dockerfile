# Image for the api, the worker, the sandbox and the one-off migrate job.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.21 /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

# git: the worker's repository mirrors (P2); ripgrep: the sandbox's code search (P3).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates ripgrep \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, for layer caching; only the runtime group.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-default-groups --no-install-project

COPY alembic.ini ./
COPY src ./src
RUN uv sync --frozen --no-default-groups

# /run/sandbox seeds the ownership of the named volume that holds the sandbox socket.
RUN useradd --system --uid 10001 --home-dir /app app \
    && mkdir -p /run/sandbox && chown app /run/sandbox
USER app

EXPOSE 8000
