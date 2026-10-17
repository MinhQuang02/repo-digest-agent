#!/usr/bin/env bash
# Deploy to the VM: sync the working tree over SSH, then rebuild and restart the
# Compose project there. Settings come from the environment or from an
# untracked .deploy.env file at the repository root; see docs/deployment.md.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "$repo_root/.deploy.env" ]]; then
  # shellcheck disable=SC1091
  source "$repo_root/.deploy.env"
fi

: "${DEPLOY_HOST:?set DEPLOY_HOST (for example in .deploy.env)}"
: "${DEPLOY_USER:?set DEPLOY_USER (for example in .deploy.env)}"
DEPLOY_PORT="${DEPLOY_PORT:-22}"
DEPLOY_KEY="${DEPLOY_KEY:-}"
DEPLOY_ROOT="${DEPLOY_ROOT:-/srv/repo-digest}"
DEPLOY_COMPOSE="${DEPLOY_COMPOSE:-sudo docker compose}"
# Optional subset of services to start, e.g. "postgres migrate" before configuration exists.
DEPLOY_SERVICES="${DEPLOY_SERVICES:-}"

# rsync --delete below must never point at anything but the app directory.
if [[ "$DEPLOY_ROOT" != /* || "$DEPLOY_ROOT" != *repo-digest* ]]; then
  echo "DEPLOY_ROOT must be an absolute path containing 'repo-digest' (got '$DEPLOY_ROOT')" >&2
  exit 1
fi
app_dir="$DEPLOY_ROOT/app"

if [[ ! -f "$repo_root/compose.yaml" ]]; then
  echo "compose.yaml not found: the deployable stack arrives in phase P1" >&2
  exit 1
fi

ssh_cmd=(ssh -p "$DEPLOY_PORT" -o BatchMode=yes)
if [[ -n "$DEPLOY_KEY" ]]; then
  ssh_cmd+=(-i "$DEPLOY_KEY")
fi
target="$DEPLOY_USER@$DEPLOY_HOST"

echo "==> Syncing code to $target:$app_dir"
"${ssh_cmd[@]}" "$target" "mkdir -p '$app_dir'"
rsync -az --delete \
  --exclude-from="$repo_root/scripts/deploy.exclude" \
  -e "${ssh_cmd[*]}" \
  "$repo_root/" "$target:$app_dir/"

echo "==> Building and starting containers"
"${ssh_cmd[@]}" "$target" \
  "cd '$app_dir' && $DEPLOY_COMPOSE --env-file '$DEPLOY_ROOT/.env' up -d --build --remove-orphans $DEPLOY_SERVICES \
   && $DEPLOY_COMPOSE --env-file '$DEPLOY_ROOT/.env' ps"
