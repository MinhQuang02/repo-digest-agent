#!/usr/bin/env bash
# Set one configuration value on the VM (ADR 0005). The value is read without
# echo (or from stdin when piped) and travels over SSH stdin: it never appears in
# a command line, the shell history or any output.
#   ./scripts/vm-set-config.sh TELEGRAM_BOT_TOKEN
#   ./scripts/vm-set-config.sh GITHUB_TOKEN < token.txt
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

key="${1:?usage: vm-set-config.sh KEY}"
if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo "invalid key '$key'" >&2
  exit 1
fi

if [[ -t 0 ]]; then
  read -rsp "$key: " value
  echo
else
  value="$(cat)"
fi

ssh_cmd=(ssh -p "$DEPLOY_PORT" -o BatchMode=yes)
if [[ -n "$DEPLOY_KEY" ]]; then
  ssh_cmd+=(-i "$DEPLOY_KEY")
fi
printf '%s' "$value" | "${ssh_cmd[@]}" "$DEPLOY_USER@$DEPLOY_HOST" \
  "cd '$DEPLOY_ROOT/app' && sudo docker compose --env-file ../.env run --rm -T migrate repo-digest-manage set-config $key"
