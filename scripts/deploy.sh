#!/usr/bin/env bash
# Deploy to the VM: sync the working tree over SSH, then restart the Compose
# project there, either on an image built on the VM or, with DEPLOY_IMAGE, on one
# that CI published (the Deploy workflow). Settings come from the environment or
# from an untracked .deploy.env file at the repository root; see docs/deployment.md.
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
DEPLOY_DOCKER="${DEPLOY_DOCKER:-sudo docker}"
# Optional subset of services to start, e.g. "postgres migrate" before configuration exists.
DEPLOY_SERVICES="${DEPLOY_SERVICES:-}"
# Optional image to run instead of building one on the VM, e.g. ghcr.io/<owner>/<repo>:sha-<commit>.
# With DEPLOY_REGISTRY_TOKEN the VM logs in for the pull only.
DEPLOY_IMAGE="${DEPLOY_IMAGE:-}"
DEPLOY_REGISTRY_USER="${DEPLOY_REGISTRY_USER:-}"
DEPLOY_REGISTRY_TOKEN="${DEPLOY_REGISTRY_TOKEN:-}"
# 1 deploys even while a job runs: the worker restart requeues it, as one of its attempts.
DEPLOY_FORCE="${DEPLOY_FORCE:-}"
# compose.yaml's image: every compose command on the VM runs this tag.
local_image="repo-digest:latest"

die() {
  echo "$*" >&2
  exit 1
}

# rsync --delete below must never point at anything but the app directory.
if [[ "$DEPLOY_ROOT" != /* || "$DEPLOY_ROOT" != *repo-digest* ]]; then
  die "DEPLOY_ROOT must be an absolute path containing 'repo-digest' (got '$DEPLOY_ROOT')"
fi
app_dir="$DEPLOY_ROOT/app"

# These values are pasted into the remote shell commands below.
services_re='^[a-z0-9_ -]*$'
image_re='^[A-Za-z0-9./:_-]*$'
user_re='^[][A-Za-z0-9._-]*$'
[[ "$DEPLOY_SERVICES" =~ $services_re ]] || die "invalid DEPLOY_SERVICES '$DEPLOY_SERVICES'"
[[ "$DEPLOY_IMAGE" =~ $image_re ]] || die "invalid DEPLOY_IMAGE '$DEPLOY_IMAGE'"
[[ "$DEPLOY_REGISTRY_USER" =~ $user_re ]] || die "invalid DEPLOY_REGISTRY_USER '$DEPLOY_REGISTRY_USER'"
if [[ -n "$DEPLOY_REGISTRY_TOKEN" && (-z "$DEPLOY_IMAGE" || -z "$DEPLOY_REGISTRY_USER") ]]; then
  die "DEPLOY_REGISTRY_TOKEN needs DEPLOY_IMAGE and DEPLOY_REGISTRY_USER"
fi

if [[ ! -f "$repo_root/compose.yaml" ]]; then
  die "compose.yaml not found: the deployable stack arrives in phase P1"
fi

ssh_cmd=(ssh -p "$DEPLOY_PORT" -o BatchMode=yes)
if [[ -n "$DEPLOY_KEY" ]]; then
  ssh_cmd+=(-i "$DEPLOY_KEY")
fi
target="$DEPLOY_USER@$DEPLOY_HOST"
compose="$DEPLOY_COMPOSE --env-file '$DEPLOY_ROOT/.env'"

remote() {
  "${ssh_cmd[@]}" "$target" "$@"
}

if [[ "$DEPLOY_FORCE" != 1 ]]; then
  echo "==> Checking for running jobs"
  # Before the first deploy, or while Postgres is down, no job can be running.
  postgres="$(remote "cd '$app_dir' 2>/dev/null || exit 0; $compose ps -q --status running postgres")"
  if [[ -n "$postgres" ]]; then
    running="$(remote "cd '$app_dir' && $compose exec -T postgres \
      sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -tAq -v ON_ERROR_STOP=1'" \
      <<<"SELECT count(*) FROM jobs WHERE state = 'running';")"
    if [[ "$running" != 0 ]]; then
      die "Running jobs: $running. The worker restart would requeue them, each as one" \
        "of its attempts: deploy once they finish, or set DEPLOY_FORCE=1."
    fi
  fi
fi

# Pulled before anything changes on the VM, so a failed pull leaves it as it was.
if [[ -n "$DEPLOY_IMAGE" ]]; then
  echo "==> Pulling $DEPLOY_IMAGE"
  pull="$DEPLOY_DOCKER pull -q '$DEPLOY_IMAGE'"
  if [[ -n "$DEPLOY_REGISTRY_TOKEN" ]]; then
    registry="${DEPLOY_IMAGE%%/*}"
    # The token travels over stdin and the login ends with the pull.
    printf '%s' "$DEPLOY_REGISTRY_TOKEN" | remote \
      "$DEPLOY_DOCKER login '$registry' -u '$DEPLOY_REGISTRY_USER' --password-stdin >/dev/null \
       && { $pull; status=\$?; $DEPLOY_DOCKER logout '$registry' >/dev/null; exit \$status; }"
  else
    remote "$pull"
  fi
fi

echo "==> Syncing code to $target:$app_dir"
remote "mkdir -p '$app_dir'"
rsync -az --delete \
  --exclude-from="$repo_root/scripts/deploy.exclude" \
  -e "${ssh_cmd[*]}" \
  "$repo_root/" "$target:$app_dir/"

if [[ -n "$DEPLOY_IMAGE" ]]; then
  echo "==> Starting containers on $DEPLOY_IMAGE"
  # Only the local tag keeps the image, so the one it replaces becomes dangling and
  # is pruned once no container uses it; a rollback pulls its image again.
  start="$DEPLOY_DOCKER tag '$DEPLOY_IMAGE' $local_image \
    && $DEPLOY_DOCKER rmi '$DEPLOY_IMAGE' >/dev/null \
    && $compose up -d --no-build --remove-orphans $DEPLOY_SERVICES \
    && $DEPLOY_DOCKER image prune -f >/dev/null"
else
  echo "==> Building and starting containers"
  start="$compose up -d --build --remove-orphans $DEPLOY_SERVICES"
fi
remote "cd '$app_dir' && $start && $compose ps"
