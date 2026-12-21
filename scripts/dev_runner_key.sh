#!/bin/sh
# Create the dev sandbox-runner key (Phase 6.3) and store it in .runner.env (mode 0600).
# Called by `make runner-key` / `make up` when .runner.env is missing. The key is never
# printed. Usage: sh scripts/dev_runner_key.sh "<docker compose command>"
set -eu
COMPOSE="$1"
umask 077
$COMPOSE exec -T api python manage.py migrate --noinput >/dev/null
key=$($COMPOSE exec -T api python manage.py runner_key create dev-runner | tail -n 1 | tr -d '\r')
case "$key" in
  *.*) ;;
  *) echo "runner key not created" >&2; exit 1 ;;
esac
printf 'BUILDFIX_RUNNER_KEY=%s\n' "$key" > .runner.env
$COMPOSE up -d --force-recreate --no-deps sandbox-runner
echo "sandbox-runner key created in .runner.env (list or revoke: manage.py runner_key list|revoke)"
