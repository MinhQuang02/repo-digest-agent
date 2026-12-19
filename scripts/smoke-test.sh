#!/usr/bin/env bash
# Smoke test of an app image, as a user runs it (docs/deployment.md): the compose.yaml
# and .env the image prints, configuration keys in .env, `docker compose up`. Checks that
# migrate applied the schema and the keys, that the api answers with its login, and that
# every long-running service stays up, waiting where its credentials cannot work (the
# keys are fakes and the Telegram and LLM endpoints point at a closed port).
#
#   scripts/smoke-test.sh IMAGE
#
# SMOKE_WORKDIR (an empty directory) replaces the temporary one; SMOKE_API_PORT and
# SMOKE_POSTGRES_PORT the host ports (18080, 25433).
set -euo pipefail

image="${1:?usage: scripts/smoke-test.sh IMAGE}"
api_port="${SMOKE_API_PORT:-18080}"
postgres_port="${SMOKE_POSTGRES_PORT:-25433}"
work="${SMOKE_WORKDIR:-$(mktemp -d "${TMPDIR:-/tmp}/repo-digest-smoke.XXXXXX")}"
project="repo-digest-smoke"
compose=(docker compose -p "$project" --project-directory "$work" -f "$work/compose.yaml")

step() { echo "==> $*"; }
fail() {
  echo "FAIL: $*" >&2
  exit 1
}

cleanup() {
  local status=$?
  if [[ $status -ne 0 && -f "$work/compose.yaml" ]]; then
    "${compose[@]}" ps -a || true
    "${compose[@]}" logs --no-color --tail 60 || true
  fi
  if [[ -f "$work/compose.yaml" ]]; then
    "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  fi
  # The data belongs to the containers' users (10001, Postgres); root removes it.
  docker run --rm --user 0 --entrypoint rm -v "$work:/smoke" "$image" -rf /smoke/state || true
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

set_env() {
  local key="$1" value="$2" file="$work/.env"
  if grep -q "^$key=" "$file"; then
    sed -i "s#^$key=.*#$key=$value#" "$file"
  else
    echo "$key=$value" >>"$file"
  fi
}

value_of() { sed -n "s/^$1=//p" "$work/.env"; }

container() { "${compose[@]}" ps -aq "$1"; }

step "The image lists its commands"
[[ "$(docker run --rm "$image")" == *print-env* ]] || fail "no help from the image's default command"

step "Files from the image"
docker run --rm "$image" print-compose >"$work/compose.yaml"
docker run --rm "$image" print-env >"$work/.env"
set_env APP_IMAGE "$image"
set_env API_PORT "$api_port"
set_env POSTGRES_HOST_PORT "$postgres_port"
set_env GITHUB_TOKEN github_pat_smoke
set_env TELEGRAM_BOT_TOKEN 123456:smoke-test-token
set_env TELEGRAM_API_URL http://127.0.0.1:9
set_env TELEGRAM_ADMIN_CHAT_ID -1001
set_env GLM_BASE_URL http://127.0.0.1:9
set_env GLM_API_KEY smoke-key
password="$(value_of API_PASSWORD)"
[[ -n "$password" ]] || fail "print-env did not generate API_PASSWORD"

step "docker compose up"
"${compose[@]}" up -d

step "migrate"
for _ in $(seq 1 60); do
  state="$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$(container migrate)")"
  [[ "$state" == exited* ]] && break
  sleep 3
done
[[ "$state" == "exited 0" ]] || fail "migrate ended as '$state'"
migrate_log="$("${compose[@]}" logs --no-color migrate)"
grep -q "configuration from the environment: .*TELEGRAM_BOT_TOKEN" <<<"$migrate_log" ||
  fail "migrate did not write the configuration keys"
if grep -q "missing required keys" <<<"$migrate_log"; then
  fail "migrate reports missing keys"
fi

step "api"
for _ in $(seq 1 40); do
  curl -fsS "http://127.0.0.1:$api_port/healthz" >/dev/null 2>&1 && break
  sleep 3
done
[[ "$(curl -fsS "http://127.0.0.1:$api_port/healthz")" == *'"status":"ok"'* ]] || fail "no /healthz"
code="$(curl -s -o "$work/body" -w '%{http_code}' "http://127.0.0.1:$api_port/subscriptions")"
[[ "$code" == 401 ]] || fail "/subscriptions without a login answered $code"
[[ "$(curl -fsS -u "admin:$password" "http://127.0.0.1:$api_port/subscriptions")" == "[]" ]] ||
  fail "/subscriptions with the login"

step "configuration"
[[ "$("${compose[@]}" run --rm -T migrate check-config)" == *"configuration OK"* ]] ||
  fail "check-config"

step "long-running services stay up"
sleep 15
for service in worker chat sandbox api; do
  read -r status restarts <<<"$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' \
    "$(container "$service")")"
  [[ "$status" == running && "$restarts" == 0 ]] ||
    fail "$service is $status after $restarts restarts"
done
[[ "$("${compose[@]}" logs --no-color chat)" == *config.waiting* ]] ||
  fail "chat does not say why it waits"

step "OK"
