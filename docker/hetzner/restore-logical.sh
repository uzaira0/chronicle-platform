#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=docker/restore-privileges.sh
source "$script_dir/../restore-privileges.sh"
# shellcheck source=docker/hetzner/restore-database.sh
source "$script_dir/restore-database.sh"
bundle=${1:?usage: restore-logical.sh BACKUP_BUNDLE}
bundle=$(realpath "$bundle")
test -f "$bundle/complete"
(cd "$bundle" && sha256sum -c SHA256SUMS)

compose_file=$script_dir/compose.yml
# The one project this restore acts on and checks, chosen once as Compose chooses it:
# COMPOSE_PROJECT_NAME when the operator sets it, else compose.yml's top-level name. Every Compose
# call names it with -p, and every podman probe (health, writer down) filters on it, so the
# containers checked are the ones the Compose commands stopped and started.
project=${COMPOSE_PROJECT_NAME:-$(sed -n "s/^name:[[:space:]]*[\"']\{0,1\}\([^\"'[:space:]]*\).*/\1/p" "$compose_file" | sed -n 1p)}
if [[ ! "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
  echo "No valid Compose project: COMPOSE_PROJECT_NAME is unset and $compose_file names none, or the name is not a Compose project name ('$project')" >&2
  exit 2
fi
compose=(podman compose -p "$project" -f "$compose_file")
echo "Restoring into Compose project $project"
# How long the restarted stack has to report every serving service healthy before the restore
# fails instead of reporting completion. The backend's healthcheck allows 90 s to start plus
# 8 failed probes 15 s apart.
ready_timeout=${CHRONICLE_RESTORE_READY_TIMEOUT:-600}
if [[ ! "$ready_timeout" =~ ^[1-9][0-9]*$ ]]; then
  echo "CHRONICLE_RESTORE_READY_TIMEOUT must be a whole number of seconds" >&2
  exit 2
fi

# docker/restore-privileges.sh runs in the postgres service as chronicle over TCP, and reads the
# bundle's dump from stdin.
log_ok() { printf 'OK %s\n' "$*"; }
log_err() { printf 'ERROR %s\n' "$*" >&2; }
privilege_exec() {
  [[ "${1:-}" != -i ]] || shift
  "${compose[@]}" exec -T postgres sh -euc '
    export PGPASSWORD="$(cat /run/secrets/postgres_password)" PGHOST=127.0.0.1 PGUSER=chronicle
    exec "$@"
  ' privilege-exec "$@"
}
backup_privilege_sql() {
  privilege_exec -i pg_restore --create --schema-only -f - <"$bundle/chronicle.dump"
}

# The IDs of the running containers of <service> in this project, one per line.
running_containers() { # <service>
  podman ps \
    --filter "label=io.podman.compose.project=$project" \
    --filter "label=io.podman.compose.service=$1" \
    --filter status=running \
    --format '{{.ID}}'
}

# Empty when <service> runs in exactly one container that its own healthcheck reports healthy;
# otherwise what it is instead.
service_not_healthy() { # <service>
  local ids count health
  ids=$(running_containers "$1")
  count=$(grep -c . <<<"$ids" || true)
  if [[ "$count" != 1 ]]; then
    printf '%s: %s running containers\n' "$1" "$count"
    return 0
  fi
  health=$(podman inspect --format '{{.State.Health.Status}}' "$ids" 2>/dev/null || true)
  [[ "$health" == healthy ]] || printf '%s: %s\n' "$1" "${health:-no health status}"
}

# Every <service> healthy within <seconds>, by its own compose.yml healthcheck: postgres's
# pg_isready, the backend's readiness endpoint, crowdsec's LAPI status, traefik's ping.
wait_until_healthy() { # <seconds> <service>...
  local seconds=$1 deadline=$((SECONDS + $1)) service problem waiting
  shift
  while :; do
    waiting=()
    for service in "$@"; do
      problem=$(service_not_healthy "$service")
      [[ -z "$problem" ]] || waiting+=("$problem")
    done
    if ((${#waiting[@]} == 0)); then
      return 0
    fi
    if ((SECONDS >= deadline)); then
      log_err "Not healthy after ${seconds}s: $(printf '%s; ' "${waiting[@]}")"
      return 1
    fi
    sleep 5
  done
}

# Preflight: everything that can refuse this restore, before any service is stopped. Only postgres
# is started, and only when it is not running: the archive is read and its roles looked up there.
postgres_started=false
postgres_ids=$(running_containers postgres)
if [[ -z "$postgres_ids" ]]; then
  echo "postgres is not running; starting only postgres for the preflight"
  postgres_started=true
fi
refuse_before_stop() {
  if [[ "$postgres_started" == true ]]; then
    log_err "Refused before any service was stopped: postgres, which was not running, was started for the preflight and still runs; no other service was started or stopped"
  else
    log_err "Refused before any service was stopped or started"
  fi
  exit 1
}
if [[ "$postgres_started" == true ]] && ! "${compose[@]}" up -d postgres; then
  log_err "Starting postgres for the preflight failed"
  refuse_before_stop
fi
if ! wait_until_healthy 120 postgres; then
  "${compose[@]}" logs postgres >&2 || true
  refuse_before_stop
fi

if ! table_count=$(privilege_sql chronicle <<'SQL'
SELECT count(*)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND NOT EXISTS (
    SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e'
  );
SQL
); then
  log_err "The restore target's tables could not be counted"
  refuse_before_stop
fi
if [[ "$table_count" != 0 ]]; then
  log_err "restore target is not fresh ($table_count application tables); refusing destructive merge"
  refuse_before_stop
fi
# The archive's privileges and the roles they name (docker/restore-privileges.sh): roles are
# cluster-wide and not in the dump, and a missing one would stop pg_restore after the writer is down.
load_backup_privilege_statements || refuse_before_stop
verify_backup_privilege_roles || refuse_before_stop

# The writer goes down, and is confirmed down, before the dump is loaded: traefik and backend are
# stopped, no traefik, backend or migrate container runs, and no runtime role holds a session.
if ! "${compose[@]}" stop traefik backend; then
  log_err "Stopping traefik and backend failed; the dump was not loaded"
  "${compose[@]}" ps >&2 || true
  exit 1
fi
still_running=()
for service in traefik backend migrate; do
  if ! ids=$(running_containers "$service"); then
    log_err "Unable to list the running ${service} containers after the stop; the dump was not loaded"
    exit 1
  fi
  [[ -z "$ids" ]] || still_running+=("$service")
done
if ((${#still_running[@]} > 0)); then
  log_err "${still_running[*]} still running after the stop reported success; the dump was not loaded"
  "${compose[@]}" ps >&2 || true
  exit 1
fi
if ! sessions=$(privilege_sql chronicle <<<"SELECT count(*) FROM pg_stat_activity WHERE usename IN ('chronicle_app', 'chronicle_admin');") ||
   [[ "$sessions" != 0 ]]; then
  log_err "chronicle_app or chronicle_admin still holds ${sessions:-an unknown number of} session(s) after the stop; the dump was not loaded"
  exit 1
fi
log_ok "traefik, backend and migrate are stopped and no runtime-role session remains"

# docker/hetzner/restore-database.sh: init-db-roles.sql first, then the backup's privileges and
# data, the move to tde_heap, and the comparison with the backup after all of them.
restore_bundle_database Pre-start chronicle "$bundle/chronicle.dump"

# Completion is reported for a stack that serves, not for one that was started: `up -d` returns
# once the containers are created, before the backend's readiness or traefik's ping pass.
if ! "${compose[@]}" up -d backend crowdsec traefik; then
  log_err "Starting backend, crowdsec and traefik failed after the database was restored"
  "${compose[@]}" ps >&2 || true
  exit 1
fi
if ! wait_until_healthy "$ready_timeout" postgres backend crowdsec traefik; then
  log_err "The database was restored, but the stack is not serving; the restore did not complete"
  "${compose[@]}" ps >&2 || true
  exit 1
fi
verify_runtime_role_privileges Post-start chronicle
echo "Chronicle restore completed from $bundle"
