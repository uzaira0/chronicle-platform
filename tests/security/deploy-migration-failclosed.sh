#!/usr/bin/env bash
# scripts/deploy.sh after the owner migration has changed the schema.
#
# The previous backend image cannot run on a schema a later migration changed (V13 removed the
# zone-fill function the old Android drainer calls; chronicle-server db/migration/README.md). So
# once a migration has committed, deploy.sh must not start the previous backend, must not roll the
# images back alone, and must not stop the backend without saying so: it leaves the backend
# stopped and prints the schema version, the images and the command that restores database and
# images together (docker/restore-chronicle.sh with the last verified images, the deployment's
# Compose project and database, and the verified backup deploy.sh took before migrating).
#
# Each case copies deploy.sh into its own project folder and runs it against a fake `docker`,
# `curl` and `sleep` on PATH, a fake docker/backup-chronicle.sh and a fake
# docker/restore-chronicle.sh. The fake Docker keeps the database's flyway_schema_history summary
# in a file, so a migration can "commit" V13 and then fail, and it fails every Compose command
# whose image references are missing, as Compose interpolation of docker-compose.production.yml
# does. No real Docker or database is used; the real restore is exercised separately on a
# disposable stack.
#
# DEPLOY_FAILCLOSED_CASES="<name> ..." runs only the named cases; DEPLOY_FAILCLOSED_SHOW=1 prints
# every case's output.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
RUN_PARENT="${DEPLOY_FAILCLOSED_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/deploy-migration-failclosed}"

[[ "$RUN_PARENT" == /* ]] || { printf 'test run parent must be absolute\n' >&2; exit 2; }
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    printf 'test run parent must not use a system temporary directory\n' >&2
    exit 2
    ;;
esac
umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
trap '/bin/rm -rf -- "$RUN_DIR"' EXIT

failures=0
fail() {
  printf 'deploy migration fail-closed test failed: %s\n' "$*" >&2
  failures=$((failures + 1))
}
pass() { printf 'PASS: %s\n' "$*"; }
want() { [[ -z "${DEPLOY_FAILCLOSED_CASES:-}" || " ${DEPLOY_FAILCLOSED_CASES} " == *" $1 "* ]]; }

SENTINEL='deploy-failclosed-sentinel-55120-not-for-production'
NEW_BACKEND_DIGEST="$(printf 'b%.0s' {1..64})"
NEW_FRONTEND_DIGEST="$(printf 'c%.0s' {1..64})"
OLD_BACKEND_DIGEST="$(printf 'a%.0s' {1..64})"
OLD_FRONTEND_DIGEST="$(printf 'd%.0s' {1..64})"
BACKEND_REPO=ghcr.io/deploy-test/chronicle-backend
FRONTEND_REPO=ghcr.io/deploy-test/chronicle-frontend
NEW_TAG=sha-1234567
OLD_TAG=sha-7654321

COMMAND_DIR="$RUN_DIR/commands"
/bin/mkdir "$COMMAND_DIR"

# docker: records each call in FAKE_STATE/docker.argv and each effect on the stack in
# FAKE_STATE/events. FAKE_STATE/schema is what the schema query prints (deploy.sh asks the postgres
# container for "max successful version|history rows|max installed_rank", or "none").
# FAKE_STATE/backend is the backend container: "running <digest> <id>" or "stopped <digest> <id>",
# where the digest is the image the container was created from and the id is the container's id.
# `up` of chronicle-backend on another image replaces the container (a new id; the old one is
# gone, as with Compose's container_name); FAKE_UP_BACKEND makes that replacement of the new image
# fail before it touches the old container (fail-before-replace), or fail or be interrupted by a
# SIGTERM to deploy.sh after the candidate replaced it (fail-after-replace, term-after-replace).
# Compose resolves the project and the postgres container's database and role as Compose does: the
# shell's COMPOSE_PROJECT_NAME / POSTGRES_DB / POSTGRES_USER, else the --env-file file's, else the
# Compose file's name "chronicle". Like docker-compose.production.yml's ${VAR:?} references, every
# Compose command except `config --no-interpolate` fails while an image reference is missing.
cat >"$COMMAND_DIR/docker" <<'DOCKER_FIXTURE'
#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_STATE:?}"
printf '%q ' "$@" >>"$state/docker.argv"
printf '\n' >>"$state/docker.argv"
# events: what changed on the stack; timeline: the same, with the TDE conversion and the schema
# verifier runs between them (prepare_case's fakes), in the order deploy.sh made them.
event() { printf '%s\n' "$*" >>"$state/events"; printf '%s\n' "$*" >>"$state/timeline"; }
backend_state() { cut -d' ' -f1 "$state/backend"; }
backend_digest() { cut -d' ' -f2 "$state/backend"; }
backend_id() { cut -d' ' -f3 "$state/backend"; }
set_backend() { printf '%s %s %s\n' "$1" "$2" "$3" >"$state/backend"; }
new_backend_id() {
  local next=1
  [[ ! -f "$state/next-id" ]] || next=$(( $(cat "$state/next-id") + 1 ))
  printf '%s\n' "$next" >"$state/next-id"
  printf 'id-backend-%s' "$next"
}
frontend_digest() { cat "$state/frontend" 2>/dev/null || true; }
# SIGTERM to deploy.sh itself: the outermost ancestor running it, not the command-substitution
# subshell that called docker.
signal_deploy() {
  local target="$PPID" parent
  while parent="$(ps -o ppid= -p "$target" | tr -d ' ')" &&
        [[ "$(ps -o args= -p "$parent")" == *deploy.sh* ]]; do
    target="$parent"
  done
  printf '%s\n' "$target" >"$state/signalled"
  kill -TERM "$target"
}

case "${1:-}" in
  pull) exit 0 ;;
  image)
    # docker image inspect --format '{{range .RepoDigests}}...' <repository>:<tag>
    reference="${*: -1}"
    repository="${reference%:*}"
    case "$repository" in
      *backend*) printf '%s@sha256:%s\n' "$repository" "${FAKE_NEW_BACKEND_DIGEST:?}" ;;
      *) printf '%s@sha256:%s\n' "$repository" "${FAKE_NEW_FRONTEND_DIGEST:?}" ;;
    esac
    exit 0
    ;;
  inspect)
    # A container by name or id: the image it was created from, its id, whether it runs, and
    # State.Health, what the service's Compose healthcheck reports. The frontend's id is
    # "id-chronicle-frontend"; the backend's is the one FAKE_STATE/backend holds.
    target="${*: -1}"
    # FAKE_FOREIGN_BACKEND_NAME=1: the daemon-global name chronicle-backend belongs to a container of
    # another Compose project on the same daemon, which runs and is healthy whatever this one does.
    if [[ "$target" == chronicle-backend && "${FAKE_FOREIGN_BACKEND_NAME:-}" == 1 ]]; then
      case "$*" in
        *State.Health*) echo healthy ;;
        *State.Running*) echo true ;;
        *.Id*Config.Image*) printf 'id-foreign-backend %s@sha256:%s\n' "${FAKE_BACKEND_REPO:?}" "$(printf 'f%.0s' {1..64})" ;;
        *.Id*) echo id-foreign-backend ;;
        *) printf '%s@sha256:%s\n' "${FAKE_BACKEND_REPO:?}" "$(printf 'f%.0s' {1..64})" ;;
      esac
      exit 0
    fi
    if [[ "$target" == id-chronicle-frontend || "$target" == chronicle-frontend ]]; then
      case "$*" in
        *State.Health*) [[ "${FAKE_FRONTEND_HEALTHY:?}" == 1 ]] && echo healthy || echo unhealthy ;;
        *Config.Image*) printf '%s@sha256:%s\n' "${FAKE_FRONTEND_REPO:?}" "$(frontend_digest)" ;;
        *) echo true ;;
      esac
      exit 0
    fi
    if [[ ! -s "$state/backend" ]] || [[ "$target" != chronicle-backend && "$target" != "$(backend_id)" ]]; then
      printf 'Error: No such object: %s\n' "$target" >&2
      exit 1
    fi
    case "$*" in
      *State.Health*)
        if [[ "$(backend_state)" != running ]]; then
          echo unhealthy
        elif [[ "${FAKE_BACKEND_HEALTH_SIGNAL:-}" == TERM && ! -e "$state/signalled" &&
                "$(backend_digest)" == "${FAKE_BACKEND_HEALTH_SIGNAL_DIGEST:-${FAKE_NEW_BACKEND_DIGEST:?}}" ]]; then
          signal_deploy
          echo starting
        elif [[ "${FAKE_PRIOR_UNHEALTHY:-}" == 1 ]] && grep -q '^start-id ' "$state/events"; then
          echo unhealthy
        elif [[ "$(backend_digest)" == "${FAKE_OLD_BACKEND_DIGEST:?}" ]]; then
          echo healthy
        elif [[ "$(backend_digest)" == "${FAKE_NEW_BACKEND_DIGEST:?}" && "${FAKE_BACKEND_HEALTHY:?}" == 1 ]]; then
          echo healthy
        else
          echo unhealthy
        fi
        ;;
      *State.Running*) [[ "$(backend_state)" == running ]] && echo true || echo false ;;
      *.Id*Config.Image*) printf '%s %s@sha256:%s\n' "$(backend_id)" "${FAKE_BACKEND_REPO:?}" "$(backend_digest)" ;;
      *.Id*) printf '%s\n' "$(backend_id)" ;;
      *) printf '%s@sha256:%s\n' "${FAKE_BACKEND_REPO:?}" "$(backend_digest)" ;;
    esac
    exit 0
    ;;
  start)
    # docker start <container id>: only a container that exists.
    event "start-id ${2:-}"
    if [[ ! -s "$state/backend" || "${2:-}" != "$(backend_id)" ]]; then
      printf 'Error response from daemon: No such container: %s\n' "${2:-}" >&2
      exit 1
    fi
    set_backend running "$(backend_digest)" "$(backend_id)"
    if [[ "${FAKE_START_FAILS:-}" == after-start ]]; then
      printf 'simulated docker start error after the container started\n' >&2
      exit 1
    fi
    exit 0
    ;;
  ps)
    # docker ps --filter label=...service=migrate: a one-shot migrate container that survived an
    # interrupted deploy (FAKE_MIGRATE_SURVIVES=1).
    if [[ "$*" == *com.docker.compose.service=migrate* && "${FAKE_MIGRATE_SURVIVES:-}" == 1 ]]; then
      printf 'id-migrate-run\n'
    fi
    exit 0
    ;;
  info) printf '%s\n' "${FAKE_DAEMON_ID:-daemon-test}"; exit 0 ;;
  volume)
    # docker volume inspect --format '{{index .Labels "<key>"}}' <name> / docker volume create --label k=v <name>
    name="${*: -1}"
    case "${2:-}" in
      inspect)
        [[ -f "$state/volume-$name" ]] || { printf 'Error response from daemon: get %s: no such volume\n' "$name" >&2; exit 1; }
        sed 's/^[^=]*=//' "$state/volume-$name"
        ;;
      create)
        label=""
        previous=""
        for argument in "$@"; do
          [[ "$previous" != --label ]] || label="$argument"
          previous="$argument"
        done
        [[ -f "$state/volume-$name" ]] || printf '%s\n' "$label" >"$state/volume-$name"
        printf '%s\n' "$name"
        ;;
      *) exit 0 ;;
    esac
    exit 0
    ;;
  compose) shift ;;
  *) exit 0 ;;
esac

env_file=""
project_option=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) env_file="$2"; shift 2 ;;
    -p|--project-name) project_option="$2"; shift 2 ;;
    -f|--profile) shift 2 ;;
    *) break ;;
  esac
done
from_env_file() { [[ -n "$env_file" && -f "$env_file" ]] && sed -n "s/^$1=//p" "$env_file" | tail -n 1; }
setting() { # <name> <default>: the shell's value, else the --env-file file's, else the default
  local value="${!1:-}"
  [[ -n "$value" ]] || value="$(from_env_file "$1")"
  printf '%s' "${value:-$2}"
}
project="${project_option:-$(setting COMPOSE_PROJECT_NAME chronicle)}"
command_name="${1:-}"
shift || true
services=()
for argument in "$@"; do
  case "$argument" in -*) ;; *) services+=("$argument") ;; esac
done

if [[ "$command_name" == config && " $* " == *' --format json '* && " $* " != *' --no-interpolate '* ]]; then
  # The selected configuration: the serving services restart unless stopped and have a healthcheck;
  # backend-secrets-init is a one-shot (restart: "no"). As in docker-compose.traefik.yml, the
  # postgres service's environment is interpolated with the env file's database password.
  printf '{"name":"%s","services":{' "$project"
  printf '"postgres":{"restart":"unless-stopped","healthcheck":{},"environment":{"POSTGRES_PASSWORD":"%s"}},' \
    "$(setting POSTGRES_PASSWORD '')"
  printf '"chronicle-backend":{"restart":"unless-stopped","healthcheck":{}},'
  printf '"chronicle-frontend":{"restart":"unless-stopped","healthcheck":{}},'
  printf '"traefik":{"restart":"unless-stopped","healthcheck":{}},'
  printf '"backend-secrets-init":{"restart":"no"}}}\n'
  exit 0
fi
if [[ "$command_name" == config ]]; then
  # chronicle_ops.common asks plain `config` for the project; it then reports no anonymous volumes.
  [[ " $* " == *' --no-interpolate '* ]] || exit 1
  printf 'name: %s\nservices: {}\n' "$project"
  exit 0
fi
for reference in BACKEND_IMAGE BACKEND_DIGEST FRONTEND_IMAGE FRONTEND_DIGEST; do
  if [[ -z "$(setting "$reference" '')" ]]; then
    printf 'error while interpolating services.chronicle-backend.image: required variable %s is missing a value\n' "$reference" >&2
    exit 15
  fi
done
printf '%s\n' "$project" >>"$state/projects"

case "$command_name" in
  stop)
    if [[ " ${services[*]} " == *' chronicle-backend '* && "${FAKE_STOP_FAILS:-}" == new &&
          "$(backend_state) $(backend_digest)" == "running ${FAKE_NEW_BACKEND_DIGEST:?}" ]]; then
      printf 'simulated Compose failure stopping chronicle-backend\n' >&2
      exit 1
    fi
    event "stop ${services[*]}"
    [[ " ${services[*]} " != *' chronicle-backend '* ]] || set_backend stopped "$(backend_digest)" "$(backend_id)"
    ;;
  start)
    event "start ${services[*]}"
    [[ " ${services[*]} " != *' chronicle-backend '* ]] || set_backend running "$(backend_digest)" "$(backend_id)"
    if [[ "${FAKE_START_FAILS:-}" == after-start ]]; then
      printf 'simulated Compose start error after the container started\n' >&2
      exit 1
    fi
    ;;
  up)
    event "up ${services[*]} backend=${BACKEND_DIGEST:-} frontend=${FRONTEND_DIGEST:-}"
    # FAKE_UP_RESTORE: an `up` that puts the previous backend image back over another one fails
    # before changing anything (fail), or reports success and changes nothing (noop).
    if [[ " ${services[*]} " == *' chronicle-backend '* && "${BACKEND_DIGEST:-}" == "${FAKE_OLD_BACKEND_DIGEST:?}" &&
          "$(backend_digest)" != "${FAKE_OLD_BACKEND_DIGEST:?}" ]]; then
      case "${FAKE_UP_RESTORE:-ok}" in
        fail) printf 'simulated Compose failure restoring the previous images\n' >&2; exit 1 ;;
        noop) exit 0 ;;
      esac
    fi
    # FAKE_UP_FRONTEND=noop: Compose reports success for the new frontend and leaves the previous one.
    if [[ " ${services[*]} " == *' chronicle-frontend '* ]] &&
       ! [[ "${FAKE_UP_FRONTEND:-}" == noop && "${FRONTEND_DIGEST:-}" == "${FAKE_NEW_FRONTEND_DIGEST:?}" ]]; then
      printf '%s\n' "${FRONTEND_DIGEST:-}" >"$state/frontend"
    fi
    if [[ " ${services[*]} " == *' chronicle-backend '* ]]; then
      if [[ -s "$state/backend" && "${BACKEND_DIGEST:-}" == "$(backend_digest)" ]]; then
        set_backend running "$(backend_digest)" "$(backend_id)"
      else
        replacement=ok
        [[ "${BACKEND_DIGEST:-}" != "${FAKE_NEW_BACKEND_DIGEST:?}" ]] || replacement="${FAKE_UP_BACKEND:-ok}"
        case "$replacement" in
          fail-before-replace)
            printf 'simulated Compose failure before replacing chronicle-backend\n' >&2
            exit 1
            ;;
          fail-after-replace)
            set_backend stopped "${BACKEND_DIGEST:-}" "$(new_backend_id)"
            printf 'simulated Compose failure after replacing chronicle-backend\n' >&2
            exit 1
            ;;
          term-after-replace)
            set_backend stopped "${BACKEND_DIGEST:-}" "$(new_backend_id)"
            signal_deploy
            exit 143
            ;;
          noop)
            # Compose reports success and starts the existing container on its own image.
            set_backend running "$(backend_digest)" "$(backend_id)"
            ;;
          *) set_backend running "${BACKEND_DIGEST:-}" "$(new_backend_id)" ;;
        esac
      fi
    fi
    ;;
  run)
    case "${services[*]}" in
      backend-secrets-init) exit 0 ;;
      migrate)
        event "migrate backend=${BACKEND_DIGEST:-}"
        case "${FAKE_MIGRATE:?}" in
          ok) printf '%s\n' "${FAKE_SCHEMA_AFTER:?}" >"$state/schema"; : >"$state/migrated" ;;
          commit-then-fail)
            # V13 commits, then a later migration or the restore-continuity reconciliation fails.
            # FAKE_DELETE_KEY=1: the backup key is gone by then.
            [[ "${FAKE_DELETE_KEY:-}" != 1 ]] || rm -f "${CHRONICLE_BACKUP_KEY:?}"
            [[ "${FAKE_ROTATE_KEY:-}" != 1 ]] || printf 'rotated-backup-key\n' >"${CHRONICLE_BACKUP_KEY:?}"
            if [[ -n "${FAKE_TRUNCATE:-}" ]]; then
              for bundle in "${CHRONICLE_BACKUP_ROOT:?}"/[0-9]*; do printf 'x\n' >"$bundle/$FAKE_TRUNCATE"; done
            fi
            printf '%s\n' "${FAKE_SCHEMA_AFTER:?}" >"$state/schema"
            printf 'simulated failure after V13 committed\n' >&2
            exit 1
            ;;
          fail-unchanged)
            printf 'simulated failure of the first pending migration\n' >&2
            exit 1
            ;;
          commit-then-term)
            # V13 commits, then the operator's deploy.sh receives SIGTERM while migrate runs.
            printf '%s\n' "${FAKE_SCHEMA_AFTER:?}" >"$state/schema"
            kill -TERM "$PPID"
            exit 143
            ;;
          *) printf 'unknown FAKE_MIGRATE\n' >&2; exit 99 ;;
        esac
        ;;
      *) event "run ${services[*]}" ;;
    esac
    ;;
  exec)
    input=""
    if [[ " $* " != *' pg_isready '* ]]; then input="$(cat)"; fi
    case "$input" in
      *flyway_schema_history*)
        # FAKE_SCHEMA_READ=fail-after-migrate: the schema cannot be read once the migration ran.
        if [[ "${FAKE_SCHEMA_READ:-}" == fail-after-migrate && -e "$state/migrated" ]]; then
          printf 'simulated failure reading flyway_schema_history\n' >&2
          exit 2
        fi
        cat "$state/schema"
        ;;
      *current_database*)
        # FAKE_IDENTITY=fail: the database and role cannot be read from the postgres service.
        [[ "${FAKE_IDENTITY:-}" != fail ]] || exit 2
        printf '%s|%s\n' "$(setting POSTGRES_DB chronicle)" "$(setting POSTGRES_USER chronicle)"
        ;;
      *) exit 0 ;;
    esac
    ;;
  ps)
    # `ps --format json`: one JSON object per container, as Compose prints them. FAKE_PS=fail makes
    # the command fail, empty prints nothing, badjson prints a line that is not JSON.
    if [[ " $* " == *' --format json '* || " $* " == *' --format=json '* ]]; then
      case "${FAKE_PS:-ok}" in
        fail) printf 'simulated docker compose ps failure\n' >&2; exit 1 ;;
        empty) exit 0 ;;
        badjson) printf '{"Service":"postgres","State":"running"\n'; exit 0 ;;
      esac
      backend_health=unhealthy
      [[ "$(backend_state)" != running ]] ||
        { [[ "$(backend_digest)" == "${FAKE_OLD_BACKEND_DIGEST:?}" ]] || [[ "${FAKE_BACKEND_HEALTHY:-0}" == 1 ]]; } &&
        backend_health=healthy
      frontend_health=unhealthy
      [[ "${FAKE_FRONTEND_HEALTHY:-0}" != 1 ]] || frontend_health=healthy
      all=0
      [[ " $* " != *' -a '* && " $* " != *' --all '* ]] || all=1
      row() { # <service> <state> <health>
        [[ "$2" == running || "$all" == 1 ]] || return 0
        printf '{"Service":"%s","State":"%s","Health":"%s"}\n' "$1" "$2" "$3"
      }
      row postgres running healthy
      backend_row_state=running
      [[ "$(backend_state)" == running ]] || backend_row_state=exited
      row chronicle-backend "$backend_row_state" "$backend_health"
      row chronicle-frontend running "$frontend_health"
      case "${FAKE_TRAEFIK:-running}" in
        running) row traefik running healthy ;;
        exited) row traefik exited "" ;;
      esac
      row backend-secrets-init exited ""
      exit 0
    fi
    # `ps -q <service>`: the service's container id, when the service has a container.
    if [[ " $* " == *' -q '* && ${#services[@]} -eq 1 ]]; then
      case "${services[0]}" in
        chronicle-backend) [[ -s "$state/backend" ]] && printf '%s\n' "$(backend_id)" ;;
        *) printf 'id-%s\n' "${services[0]}" ;;
      esac
    fi
    exit 0
    ;;
  logs) exit 0 ;;
  *) event "compose $command_name ${services[*]}" ;;
esac
DOCKER_FIXTURE

# curl: the production Compose files publish no host port for the backend (40320) or the
# frontend (8080); Traefik reaches them on the Compose network. So every request from the host to
# them is refused, as on a real host. Their health is what Docker reports from each service's
# Compose healthcheck (the docker fixture's `inspect ... State.Health`): the frontend is healthy
# when FAKE_FRONTEND_HEALTHY=1; the backend when it runs the previous image, or the new image and
# FAKE_BACKEND_HEALTHY=1. FAKE_BACKEND_HEALTH_SIGNAL=TERM sends deploy.sh one SIGTERM while it waits
# for the new backend.
cat >"$COMMAND_DIR/curl" <<'CURL_FIXTURE'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"${FAKE_STATE:?}/curl.argv"
case "${*: -1}" in
  *127.0.0.1:8080*|*127.0.0.1:40320*|*localhost:8080*|*localhost:40320*)
    printf 'curl: (7) Failed to connect: Connection refused\n' >&2
    exit 7
    ;;
esac
exit 22
CURL_FIXTURE
printf '#!/bin/sh\nexit 0\n' >"$COMMAND_DIR/sleep"
# cp and mv: FAKE_FAIL_ON=<suffix> makes every cp or mv whose destination (the last argument) ends
# with that suffix fail without writing (a full disk, a destination that cannot be replaced).
# FAKE_KILL_ON=<suffix> interrupts deploy.sh at the first cp or mv whose destination ends with that
# suffix: every deploy.sh process above the call gets SIGTERM and the file is not written, as when
# the operator's session ends at that write. Otherwise /bin/cp, /bin/mv.
for tool in cp mv; do
  cat >"$COMMAND_DIR/$tool" <<KILL_FIXTURE
#!/usr/bin/env bash
if [[ -n "\${FAKE_FAIL_ON:-}" && "\${*: -1}" == *"\${FAKE_FAIL_ON}" ]]; then
  printf '$tool: simulated failure writing %s\\n' "\${*: -1}" >&2
  exit 1
fi
if [[ -n "\${FAKE_KILL_ON:-}" && "\${*: -1}" == *"\${FAKE_KILL_ON}" && ! -e "\${FAKE_STATE:?}/signalled" ]]; then
  target="\$PPID"
  targets=("\$target")
  while parent="\$(ps -o ppid= -p "\$target" | tr -d ' ')" && [[ "\$(ps -o args= -p "\$parent")" == *deploy.sh* ]]; do
    target="\$parent"
    targets+=("\$target")
  done
  printf '%s\n' "\${targets[@]}" >"\${FAKE_STATE:?}/signalled"
  kill -TERM "\${targets[@]}"
  exit 143
fi
exec /bin/$tool "\$@"
KILL_FIXTURE
done
# python3: records the arguments of every call in FAKE_STATE/python3.argv, then runs the real one.
# Process arguments are visible to every user of the host (ps), so no secret may be among them.
REAL_PYTHON3="$(command -v python3)"
cat >"$COMMAND_DIR/python3" <<PYTHON_FIXTURE
#!/usr/bin/env bash
if [[ -n "\${FAKE_STATE:-}" ]]; then
  printf '%q ' "\$@" >>"\${FAKE_STATE}/python3.argv"
  printf '\n' >>"\${FAKE_STATE}/python3.argv"
fi
exec "$REAL_PYTHON3" "\$@"
PYTHON_FIXTURE
/bin/chmod 0700 "$COMMAND_DIR/docker" "$COMMAND_DIR/curl" "$COMMAND_DIR/sleep" "$COMMAND_DIR/cp" "$COMMAND_DIR/mv" \
  "$COMMAND_DIR/python3"

# docker/backup-chronicle.sh: --full writes a bundle of the fake database (named and laid out as
# the real script does, with the flyway and deployment sections of its manifest and its required
# artifacts), writes the path it published to CHRONICLE_BACKUP_PUBLISHED_FILE, and --verify checks
# one. FAKE_BACKUP=fail makes --full fail. FAKE_BACKUP_RACE=1: another backup job publishes a newer
# bundle of another database right after this one. FAKE_BACKUP_IDENTITY=other-database: the bundle
# --full writes is of another database. Each call and the database it was given is recorded.
BACKUP_FIXTURE="$RUN_DIR/backup-chronicle.sh"
cat >"$BACKUP_FIXTURE" <<'BACKUP_FIXTURE'
#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_STATE:?}"
root="${CHRONICLE_BACKUP_ROOT:?}"
printf '%s db=%s role=%s env=%s key=%s\n' "$*" "${POSTGRES_DB:-}" "${POSTGRES_USER:-}" \
  "${CHRONICLE_BACKUP_ENV_FILE:-}" "${CHRONICLE_BACKUP_KEY:-}" >>"$state/backup.calls"
case "${1:-}" in
  --full)
    [[ "${FAKE_BACKUP:-ok}" == ok ]] || { printf 'simulated backup failure\n' >&2; exit 1; }
    generation=0
    for bundle in "$root"/[0-9]*_[0-9]*.*; do
      [[ -d "$bundle" ]] || continue
      (( ${bundle##*.} > generation )) && generation=${bundle##*.}
    done
    IFS='|' read -r version rows _ <"$state/schema"
    write_bundle() { # <bundle> <database>
      mkdir -p "$1"
      printf '{"schema_version":3,"timestamp":"2026-12-07T01:02:03+00:00","flyway":{"max_version":%s,"successful_entry_count":%s,"failed_entry_count":0},"deployment":{"compose_project":"%s","database":"%s","role":"%s"},"required_artifacts":["database.dump.enc","tde-keyring.tar.gz.enc","config-secrets.tar.gz.enc","deployment-manifest.tar.gz.enc"]}\n' \
        "$version" "$rows" "${COMPOSE_PROJECT_NAME:-}" "$2" "${POSTGRES_USER:-}" >"$1/manifest.json"
      for artifact in database.dump.enc tde-keyring.tar.gz.enc config-secrets.tar.gz.enc deployment-manifest.tar.gz.enc; do
        # FAKE_BACKUP_DROP=<artifact>: the bundle lacks that encrypted payload.
        [[ "$artifact" == "${FAKE_BACKUP_DROP:-}" ]] || printf 'fixture %s\n' "$artifact" >"$1/$artifact"
      done
    }
    bundle="$root/$(date '+%Y%m%d_%H%M%S').$((generation + 1))"
    database="${POSTGRES_DB:-}"
    [[ "${FAKE_BACKUP_IDENTITY:-}" != other-database ]] || database=other_db
    write_bundle "$bundle" "$database"
    printf '%s\n' "$bundle" >"$state/own-bundle"
    [[ -z "${CHRONICLE_BACKUP_PUBLISHED_FILE:-}" ]] || printf '%s\n' "$bundle" >"$CHRONICLE_BACKUP_PUBLISHED_FILE"
    if [[ "${FAKE_BACKUP_RACE:-}" == 1 ]]; then
      write_bundle "$root/$(date '+%Y%m%d_%H%M%S').$((generation + 2))" other_db
    fi
    printf 'Backup complete: %s\n' "$bundle"
    ;;
  --verify)
    [[ -f "${2:?}/manifest.json" ]] || exit 1
    # FAKE_ROTATE_KEY_AT_VERIFY=1: the key file is rotated in place just as the verifier returns, so
    # the bytes that decrypted the bundle are not the ones on disk afterwards.
    [[ "${FAKE_ROTATE_KEY_AT_VERIFY:-}" != 1 ]] || printf 'rotated-as-verify-returned\n' >"${CHRONICLE_BACKUP_KEY:?}"
    ;;
  *) exit 2 ;;
esac
BACKUP_FIXTURE

# docker/restore-chronicle.sh: records the deployment settings and arguments it was run with.
RESTORE_FIXTURE="$RUN_DIR/restore-chronicle.sh"
cat >"$RESTORE_FIXTURE" <<'RESTORE_FIXTURE'
#!/usr/bin/env bash
printf 'project=%s db=%s role=%s backend=%s@sha256:%s frontend=%s@sha256:%s env=%s args=%s\n' \
  "${COMPOSE_PROJECT_NAME:-}" "${POSTGRES_DB:-}" "${POSTGRES_USER:-}" "${BACKEND_IMAGE:-}" "${BACKEND_DIGEST:-}" \
  "${FRONTEND_IMAGE:-}" "${FRONTEND_DIGEST:-}" "${CHRONICLE_RESTORE_ENV_FILE:-}" "$*" >>"${FAKE_STATE:?}/restore.calls"
printf '%s\n' "${CHRONICLE_DEPLOY_STATE_ROOT:-}" >"${FAKE_STATE:?}/restore.state-root"
RESTORE_FIXTURE
/bin/chmod 0700 "$BACKUP_FIXTURE" "$RESTORE_FIXTURE"

# The record folder deploy.sh keeps for a Compose project on the fake Docker daemon: under the
# case's state root (CHRONICLE_DEPLOY_STATE_ROOT), not in the checkout.
state_of() { printf '%s/deploy-state/daemon-test/%s' "$1" "$2"; }

# A verified deployment record in the layout deploy.sh keeps per Compose project.
write_verified_record() { # <case dir> <project> <schema>
  local deploy_state
  deploy_state="$(state_of "$1" "$2")"
  /bin/mkdir -p "$deploy_state"
  {
    printf 'TAG=%s\n' "$OLD_TAG"
    printf 'BACKEND_IMAGE=%s\nBACKEND_DIGEST=%s\n' "$BACKEND_REPO" "$OLD_BACKEND_DIGEST"
    printf 'FRONTEND_IMAGE=%s\nFRONTEND_DIGEST=%s\n' "$FRONTEND_REPO" "$OLD_FRONTEND_DIGEST"
    printf 'SCHEMA=%s\n' "$3"
  } >"$deploy_state/verified"
}

# prepare_case <name> <schema before> <with previous deployment: 0|1> [project [database]]
prepare_case() {
  local name="$1" schema="$2" with_previous="$3" project="${4:-}" database="${5:-chronicle}" case_dir
  case_dir="$RUN_DIR/$name"
  /bin/mkdir -p "$case_dir/project/scripts" "$case_dir/project/docker" "$case_dir/state" "$case_dir/backups"
  /bin/cp "$ROOT_DIR/scripts/deploy.sh" "$case_dir/project/scripts/deploy.sh"
  printf '#!/bin/sh\nprintf "expected=%%s container=%%s skip=%%s deploy=%%s behind=%%s\\n" "${CHRONICLE_EXPECTED_DATABASE:-}" "${CHRONICLE_PG_CONTAINER:-}" "${CHRONICLE_SKIP_TDE_CHECK:-}" "${CHRONICLE_POSTCONDITIONS_FOR_DEPLOY:-}" "${CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND:-}" >>"$FAKE_STATE/postconditions.calls"\nprintf "postconditions behind=%%s\\n" "${CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND:-}" >>"$FAKE_STATE/timeline"\nexit "${FAKE_POSTCONDITIONS:-0}"\n' \
    >"$case_dir/project/scripts/verify-schema-postconditions.sh"
  printf '#!/bin/sh\nprintf "tde container=%%s\\n" "${CHRONICLE_TDE_CONTAINER:-}" >>"$FAKE_STATE/tde.calls"\nprintf "tde container=%%s\\n" "${CHRONICLE_TDE_CONTAINER:-}" >>"$FAKE_STATE/timeline"\n[ "${FAKE_TDE:-ok}" != fail ] || { echo "simulated TDE conversion failure" >&2; exit 1; }\n' \
    >"$case_dir/project/docker/migrate-tde.sh"
  /bin/chmod 0700 "$case_dir/project/scripts/deploy.sh" "$case_dir/project/scripts/verify-schema-postconditions.sh" \
    "$case_dir/project/docker/migrate-tde.sh"
  /bin/ln -s "$ROOT_DIR/selfhost" "$case_dir/project/selfhost"
  /bin/ln -s "$ROOT_DIR/docker/backup-format.sh" "$case_dir/project/docker/backup-format.sh"
  /bin/ln -s "$ROOT_DIR/docker/deployment-state.sh" "$case_dir/project/docker/deployment-state.sh"
  /bin/ln -s "$BACKUP_FIXTURE" "$case_dir/project/docker/backup-chronicle.sh"
  /bin/ln -s "$RESTORE_FIXTURE" "$case_dir/project/docker/restore-chronicle.sh"
  {
    printf 'DOMAIN=chronicle.deploy-test.internal\n'
    [[ -z "$project" ]] || printf 'COMPOSE_PROJECT_NAME=%s\n' "$project"
    printf 'POSTGRES_USER=chronicle\nPOSTGRES_DB=%s\nPOSTGRES_PASSWORD=%s\n' "$database" "$SENTINEL"
    printf 'JWT_SECRET=%s-jwt\n' "$SENTINEL"
    printf 'HAZELCAST_SERVER_PASSWORD=%s-hz-server\nHAZELCAST_CLIENT_PASSWORD=%s-hz-client\n' "$SENTINEL" "$SENTINEL"
  } >"$case_dir/project/docker/.env.staging"
  /bin/chmod 0600 "$case_dir/project/docker/.env.staging"
  printf 'fixture-backup-key\n' >"$case_dir/backup-key"
  if [[ "$with_previous" == 1 ]]; then
    write_verified_record "$case_dir" "${project:-chronicle}" "$schema"
    # The flat layout deploy.sh kept in the checkout up to f6fcad0d (deploy.sh --adopt-legacy-records
    # reads it), so the same fixture runs against that version.
    local deploy_state="$case_dir/project/.deploy-state"
    /bin/mkdir -p "$deploy_state"
    printf '%s\n' "$OLD_TAG" >"$deploy_state/current-tag"
    printf '%s\n' "$BACKEND_REPO" >"$deploy_state/current-backend-image"
    printf '%s\n' "$FRONTEND_REPO" >"$deploy_state/current-frontend-image"
    printf '%s\n' "$OLD_BACKEND_DIGEST" >"$deploy_state/current-backend-digest"
    printf '%s\n' "$OLD_FRONTEND_DIGEST" >"$deploy_state/current-frontend-digest"
  fi
  printf '%s\n' "$schema" >"$case_dir/state/schema"
  printf 'running %s id-backend-0\n' "$OLD_BACKEND_DIGEST" >"$case_dir/state/backend"
  printf '%s\n' "$OLD_FRONTEND_DIGEST" >"$case_dir/state/frontend"
  : >"$case_dir/state/events"
  : >"$case_dir/state/docker.argv"
  : >"$case_dir/state/python3.argv"
  printf '%s\n' "$case_dir"
}

# run_deploy <case dir> <extra deploy.sh arguments...>; sets deploy_status. Scenario variables
# (FAKE_MIGRATE, FAKE_SCHEMA_AFTER, FAKE_FRONTEND_HEALTHY, FAKE_BACKEND_HEALTHY, ...) come from the
# caller. Each run starts from a fresh shell: no image reference is inherited.
run_deploy() {
  local case_dir="$1"
  shift
  deploy_status=0
  : >"$case_dir/state/events"
  : >"$case_dir/state/timeline"
  /bin/rm -f "$case_dir/state/signalled"
  (
    cd "$case_dir/project"
    # Local to this subshell on purpose: deploy.sh sees the fake commands, the test itself does not.
    # shellcheck disable=SC2030
    export PATH="$COMMAND_DIR:$PATH" FAKE_STATE="$case_dir/state" CHRONICLE_BACKUP_ROOT="${BACKUP_ROOT_OVERRIDE:-$case_dir/backups}"
    export CHRONICLE_BACKUP_KEY="${BACKUP_KEY_OVERRIDE:-$case_dir/backup-key}"
    export CHRONICLE_DEPLOY_STATE_ROOT="${DEPLOY_STATE_ROOT_OVERRIDE:-$case_dir/deploy-state}"
    export FAKE_NEW_BACKEND_DIGEST="$NEW_BACKEND_DIGEST" FAKE_NEW_FRONTEND_DIGEST="$NEW_FRONTEND_DIGEST"
    export FAKE_OLD_BACKEND_DIGEST="$OLD_BACKEND_DIGEST" FAKE_BACKEND_REPO="$BACKEND_REPO" FAKE_FRONTEND_REPO="$FRONTEND_REPO"
    unset BACKEND_DIGEST FRONTEND_DIGEST BACKEND_IMAGE FRONTEND_IMAGE IMAGE_TAG
    unset COMPOSE_PROJECT_NAME POSTGRES_DB POSTGRES_USER
    exec bash scripts/deploy.sh --environment staging \
      --backend-image "$BACKEND_REPO" --frontend-image "$FRONTEND_REPO" "$@"
  ) >"$case_dir/output" 2>&1 || deploy_status=$?
  if grep -F -q "$SENTINEL" "$case_dir/state/docker.argv" "$case_dir/output"; then
    fail "$(basename "$case_dir"): a database password reached Docker argv or the output"
  fi
  if grep -F -q "$SENTINEL" "$case_dir/state/python3.argv"; then
    fail "$(basename "$case_dir"): a database password reached the arguments of a python3 process"
  fi
}

events_of() { cat "$1/state/events"; }
backend_of() { cat "$1/state/backend"; }
record_of() { sed -n "s/^$3=//p" "$(state_of "$1" "$2")/verified" 2>/dev/null; }
stopped_record_of() { cat "$(state_of "$1" "$2")/stopped" 2>/dev/null; }

show_case() {
  local case_dir="$1"
  printf -- '--- %s output ---\n' "$(basename "$case_dir")" >&2
  cat "$case_dir/output" >&2
  printf -- '--- %s events ---\n' "$(basename "$case_dir")" >&2
  cat "$case_dir/state/events" >&2
}

# finish_case <message>: PASS when the case added no failure, else the case's output and events.
# DEPLOY_FAILCLOSED_SHOW=1 shows them for passing cases too.
finish_case() {
  if (( failures == before )); then
    pass "$1"
    [[ -z "${DEPLOY_FAILCLOSED_SHOW:-}" ]] || show_case "$case_dir" 2>&1
  else
    show_case "$case_dir"
  fi
}

# The newest bundle the fake backup wrote, or nothing.
newest_bundle() {
  local bundle newest="" generation=0
  for bundle in "$1/backups"/[0-9]*_[0-9]*.*; do
    [[ -d "$bundle" ]] || continue
    (( ${bundle##*.} > generation )) && { generation=${bundle##*.}; newest="$bundle"; }
  done
  printf '%s' "$newest"
}

# The restore command deploy.sh printed, without the log prefix.
printed_restore_command() {
  sed -n 's/^.*\[ERROR\] *\(.*restore-chronicle\.sh.*\)$/\1/p' "$1/output" | grep -v '^Do not\|^To restore' | tail -n 1
}

# Runs the printed restore command, from a shell with no deployment settings of its own, against
# the fake restore-chronicle.sh; prints what that received.
run_printed_restore() {
  local case_dir="$1" command
  command="$(printed_restore_command "$case_dir")"
  [[ -n "$command" ]] || return 1
  : >"$case_dir/state/restore.calls"
  (
    unset COMPOSE_PROJECT_NAME POSTGRES_DB POSTGRES_USER BACKEND_IMAGE BACKEND_DIGEST FRONTEND_IMAGE FRONTEND_DIGEST
    unset CHRONICLE_RESTORE_ENV_FILE CHRONICLE_DEPLOY_STATE_ROOT
    export FAKE_STATE="$case_dir/state"
    eval "$command"
  ) || return 1
  cat "$case_dir/state/restore.calls"
}

# The fail-closed report: backend stopped (confirmed), migrated version, deployed image, and a
# restore command bound to the deployment (project, database, last verified images, the verified
# backup taken before migrating).
assert_fail_closed_report() {
  local case_dir="$1" version="$2" label="$3" output="$1/output"
  grep -q 'backend is stopped' "$output" || fail "$label: the report does not say the backend is stopped"
  grep -q "V${version}" "$output" || fail "$label: the report does not name the migrated schema version V${version}"
  grep -q "${BACKEND_REPO}@sha256:${NEW_BACKEND_DIGEST}" "$output" ||
    fail "$label: the report does not name the deployed backend image and digest"
  grep -q 'restore-chronicle.sh' "$output" || fail "$label: the report does not name the restore command"
  ! grep -q '<[a-z]' "$output" || fail "$label: the report prints a placeholder: $(grep -m1 '<[a-z]' "$output")"
}

# The printed command, run as printed, restores the deployment's project and database with the
# last verified images and the given bundle.
assert_restore_command() { # <case dir> <label> <project> <database> <bundle>
  local case_dir="$1" label="$2" received
  if ! received="$(run_printed_restore "$case_dir")"; then
    fail "$label: no runnable restore command was printed"
    return $?
  fi
  local expected="project=$3 db=$4 role=chronicle backend=${BACKEND_REPO}@sha256:${OLD_BACKEND_DIGEST} frontend=${FRONTEND_REPO}@sha256:${OLD_FRONTEND_DIGEST} env=$case_dir/project/docker/.env.staging args=$5 $case_dir/backup-key"
  [[ "$received" == "$expected" ]] ||
    fail "$label: the printed restore command runs restore-chronicle.sh with
  $received
not
  $expected"
}

assert_previous_backend_not_started() {
  local case_dir="$1" label="$2"
  if grep -Eq "^start .*chronicle-backend|^up .*chronicle-backend.* backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events"; then
    fail "$label: the previous backend was started on the migrated schema"
  fi
  [[ "$(backend_of "$case_dir")" == stopped* ]] || fail "$label: the backend is '$(backend_of "$case_dir")', not stopped"
}

echo "=== deploy.sh fails closed after a committed migration ==="

# (1) V13 commits, then a later migration or the reconciliation fails.
if want commit-then-fail; then
case_dir="$(prepare_case commit-then-fail '12|40|40' 1)"
FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'commit-then-fail: deploy.sh exited 0'
assert_previous_backend_not_started "$case_dir" commit-then-fail
assert_fail_closed_report "$case_dir" 13 commit-then-fail
assert_restore_command "$case_dir" commit-then-fail chronicle chronicle "$(newest_bundle "$case_dir")"
finish_case 'a failure after V13 committed leaves the backend stopped and prints the restore command'
fi

# (1b) The first pending migration fails and nothing commits: the previous backend restarts, as before.
if want fail-unchanged; then
case_dir="$(prepare_case fail-unchanged '12|40|40' 1)"
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'fail-unchanged: deploy.sh exited 0'
[[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} id-backend-0" ]] ||
  fail "fail-unchanged: the previous backend container was not restarted although the schema did not change: $(backend_of "$case_dir")"
finish_case 'a migration that committed nothing restarts the previous backend'
fi

# (1f) Review 2A-r2 item 1: the schema does not change and Compose replaces the previous backend
# container with the candidate, then fails (or deploy.sh receives SIGTERM) before reporting the
# start. The previous container no longer exists; starting chronicle-backend by name would start
# the candidate. The verified images come back instead, and the candidate never serves.
for partial in fail-after-replace term-after-replace; do
  if want "partial-$partial"; then
  case_dir="$(prepare_case "partial-$partial" '12|40|40' 1)"
  FAKE_UP_BACKEND="$partial" FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
    run_deploy "$case_dir" --tag "$NEW_TAG"
  before=$failures
  [[ "$deploy_status" -ne 0 ]] || fail "partial-$partial: deploy.sh exited 0"
  [[ "$(backend_of "$case_dir")" != "running ${NEW_BACKEND_DIGEST} "* ]] ||
    fail "partial-$partial: the candidate backend was started after the deploy failed: $(backend_of "$case_dir")"
  [[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} "* ]] ||
    fail "partial-$partial: the verified backend is not serving: $(backend_of "$case_dir")"
  [[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
    fail "partial-$partial: the candidate was recorded as verified"
  finish_case "a partial backend replacement ($partial) on an unchanged schema never starts the candidate"
  fi
done

# (1g) Item 1 without a verified deployment: the candidate replaced the previous container, so
# nothing known to run on the database is left to start. The candidate stays stopped.
if want partial-unverified; then
case_dir="$(prepare_case partial-unverified '12|40|40' 0)"
FAKE_UP_BACKEND=fail-after-replace FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'partial-unverified: deploy.sh exited 0'
[[ "$(backend_of "$case_dir")" == "stopped ${NEW_BACKEND_DIGEST} "* ]] ||
  fail "partial-unverified: the backend is '$(backend_of "$case_dir")', not the stopped candidate"
finish_case 'a partial replacement with no verified deployment leaves the candidate stopped'
fi

# (1h) Item 1: Compose fails before it touches the previous container. That same container (same
# id, same image: the verified deployment's, on its schema) is still there and starts again.
if want partial-before-replace; then
case_dir="$(prepare_case partial-before-replace '12|40|40' 1)"
FAKE_UP_BACKEND=fail-before-replace FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'partial-before-replace: deploy.sh exited 0'
[[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} id-backend-0" ]] ||
  fail "partial-before-replace: the previous container is '$(backend_of "$case_dir")', not running again"
finish_case 'a replacement that failed before touching the previous container restarts that container'
fi

# (1i) Item 1: the container serving when the deploy began runs an image other than the last
# verified one. Its running alone is no evidence that it matches the database: after a migration
# that commits nothing it is not started again; the verified images come back.
if want unverified-running; then
case_dir="$(prepare_case unverified-running '12|40|40' 1)"
printf 'running %s id-backend-0\n' "$(printf 'e%.0s' {1..64})" >"$case_dir/state/backend"
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'unverified-running: deploy.sh exited 0'
[[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} "* ]] ||
  fail "unverified-running: the backend is '$(backend_of "$case_dir")', not the verified image"
finish_case 'a running backend on an unverified image is not restarted; the verified images come back'
fi

# (1c) Item 1: the deploy is retried after V13 committed and failed, and the retry's migration fails
# again without committing anything. The backend container that exists is the one the first attempt
# stopped: it runs the V12 image, the database is on V13, so it must not be started.
if want retry; then
case_dir="$(prepare_case retry '12|40|40' 1)"
FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
first_bundle="$(newest_bundle "$case_dir")"
[[ "$deploy_status" -ne 0 ]] || fail 'retry: the first attempt exited 0'
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'retry: the second attempt exited 0'
assert_previous_backend_not_started "$case_dir" retry
grep -q 'backend is stopped' "$case_dir/output" || fail 'retry: the second report does not say the backend is stopped'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'retry: the attempted image replaced the last verified deployment before it succeeded'
finish_case 'a retry after a committed migration never restarts the stopped V12 backend on V13'
# Item 2 on the same fixture: the database is on V13 now, so the only compatible pair is the V12
# images with the backup the first attempt took before it migrated.
if want retry-recovery; then
  before=$failures
  assert_restore_command "$case_dir" retry-recovery chronicle chronicle "$first_bundle"
  finish_case 'after the retry the restore command still pairs the V12 images with the V12 backup'
fi
fi

# (1d) Item 1: the retry's migration commits nothing and the new backend fails its health check:
# the V12 images are not restored alone over the V13 database either.
if want retry-health; then
case_dir="$(prepare_case retry-health '12|40|40' 1)"
FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=0 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'retry-health: the second attempt exited 0'
assert_previous_backend_not_started "$case_dir" retry-health
finish_case 'a retry whose new backend fails does not restore the V12 images over V13'
fi

# (1e) Item 1: deploy and rollback of one Compose project are serialized. While another invocation
# holds the project's lock, deploy.sh changes nothing.
if want lock; then
case_dir="$(prepare_case lock '12|40|40' 1)"
before=$failures
lock_file="$(state_of "$case_dir" chronicle).lock"
exec 8>>"$lock_file"
flock -n 8 || fail 'lock: the test could not take the project lock'
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
lock_events="$(events_of "$case_dir")"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --rollback
rollback_status=$deploy_status
rollback_events="$(events_of "$case_dir")"
exec 8>&-
[[ "$rollback_status" -ne 0 ]] || fail 'lock: deploy.sh --rollback ran while another invocation held the lock'
[[ -z "$lock_events$rollback_events" ]] ||
  fail "lock: deploy.sh changed the stack while another invocation held the lock: $lock_events $rollback_events"
grep -q 'holds the deploy lock' "$case_dir/output" || fail 'lock: the refusal does not name the lock'
finish_case 'a deploy or rollback of the same project waits for no one and changes nothing while the lock is held'
fi

# (1j) Review 2A-r2 item 4: an earlier deploy could not confirm that the backend stopped. The next
# run does not describe that backend as stopped.
if want note-unknown-stop; then
case_dir="$(prepare_case note-unknown-stop '12|40|40' 1)"
printf 'REASON=fixture\nSTOP=unknown\nSCHEMA=12|40|40\nAT=2026-12-07T00:00:00Z\n' \
  >"$(state_of "$case_dir" chronicle)/stopped"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
! grep -q 'left the backend stopped' "$case_dir/output" ||
  fail 'note-unknown-stop: a backend whose stop was never confirmed is described as stopped'
grep -q 'unknown' "$case_dir/output" || fail 'note-unknown-stop: the note does not say the state is unknown'
finish_case 'a previous run that could not confirm the stop is reported as an unknown state'
fi

# (1k) Item 4: Docker reports an error for the restart of the previous backend, but the container
# runs. The report follows what Docker reports after the start, not the error alone.
if want start-error-running; then
case_dir="$(prepare_case start-error-running '12|40|40' 1)"
FAKE_START_FAILS=after-start FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
! grep -q 'did not restart and is stopped\|did not start again' "$case_dir/output" ||
  fail 'start-error-running: the report says the previous backend is stopped although it runs'
[[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} id-backend-0" ]] ||
  fail "start-error-running: the previous backend is '$(backend_of "$case_dir")'"
[[ "$(sed -n 's/^STOP=//p' "$(state_of "$case_dir" chronicle)/stopped" 2>/dev/null)" != confirmed ]] ||
  fail 'start-error-running: a running backend was recorded as confirmed stopped'
finish_case 'a start error is reported from the state Docker shows afterwards'
fi

# (1l) Item 4: a deploy was killed outright after the candidate replaced the backend (only its
# attempt marker is left). The next run fails on the frontend before it touches the backend; it
# does not erase the evidence, and the run after it does not trust the still-running candidate.
if want interrupted-then-frontend; then
case_dir="$(prepare_case interrupted-then-frontend '12|40|40' 1)"
printf 'TAG=%s\nSTARTED=2026-12-07T00:00:00Z\nSCHEMA_BEFORE=12|40|40\n' "$NEW_TAG" \
  >"$(state_of "$case_dir" chronicle)/attempt"
printf 'running %s id-backend-7\n' "$NEW_BACKEND_DIGEST" >"$case_dir/state/backend"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=0 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'interrupted-then-frontend: the frontend-failing run exited 0'
! grep -q 'previous backend is still running' "$case_dir/output" ||
  fail 'interrupted-then-frontend: the candidate left by the killed deploy is described as the previous backend'
[[ -e "$(state_of "$case_dir" chronicle)/stopped" || -e "$(state_of "$case_dir" chronicle)/attempt" ]] ||
  fail 'interrupted-then-frontend: the frontend-failing run erased the evidence of the killed deploy'
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
if grep -q '^start-id id-backend-7\|^start chronicle-backend' "$case_dir/state/events"; then
  fail 'interrupted-then-frontend: the third run started the candidate the killed deploy left'
fi
finish_case 'a killed deploy stays unresolved through a later frontend failure'
fi

# (1m) Item 4: a one-shot migrate container of an interrupted deploy still runs. Neither a deploy
# nor a rollback starts while the schema may still be changing.
if want migrate-survivor; then
case_dir="$(prepare_case migrate-survivor '12|40|40' 1)"
FAKE_MIGRATE_SURVIVES=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'migrate-survivor: deploy.sh ran beside a running migrate container'
deploy_events="$(events_of "$case_dir")"
FAKE_MIGRATE_SURVIVES=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --rollback
[[ "$deploy_status" -ne 0 ]] || fail 'migrate-survivor: deploy.sh --rollback ran beside a running migrate container'
[[ -z "${deploy_events}$(events_of "$case_dir")" ]] ||
  fail "migrate-survivor: the stack was changed while a migrate container ran: ${deploy_events} $(events_of "$case_dir")"
grep -q 'migrate' "$case_dir/output" || fail 'migrate-survivor: the refusal does not name the migrate container'
finish_case 'a surviving migrate container blocks deploy and rollback'
fi

# (1n) Review 2A-r2 item 5: two source checkouts address the same Docker daemon and Compose
# project. They share one lock: while one holds it, the other changes nothing.
if want two-checkouts; then
first="$(prepare_case two-checkouts-a '12|40|40' 1)"
case_dir="$(prepare_case two-checkouts-b '12|40|40' 1)"
before=$failures
shared_lock="$(state_of "$first" chronicle).lock"
/bin/mkdir -p "$(dirname "$shared_lock")"
exec 8>>"$shared_lock"
flock -n 8 || fail 'two-checkouts: the test could not take the shared lock'
DEPLOY_STATE_ROOT_OVERRIDE="$first/deploy-state" FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' \
  FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
exec 8>&-
[[ "$deploy_status" -ne 0 ]] || fail 'two-checkouts: a second checkout deployed while the first held the project lock'
[[ -z "$(events_of "$case_dir")" ]] || fail "two-checkouts: the second checkout changed the stack: $(events_of "$case_dir")"
grep -q 'holds the deploy lock' "$case_dir/output" || fail 'two-checkouts: the refusal does not name the lock'
finish_case 'two checkouts of the same daemon and project share one deploy lock'
fi

# (1n') Item 5: docker/restore-chronicle.sh replaces the same database deploy.sh migrates, so it
# takes the same lock: while a deploy of the project holds it, the restore changes nothing.
if want restore-lock; then
case_dir="$(prepare_case restore-lock '12|40|40' 1)"
before=$failures
real_restore="$case_dir/real-restore"
/bin/mkdir -p "$real_restore/docker" "$case_dir/bundle"
/bin/cp "$ROOT_DIR/docker/restore-chronicle.sh" "$real_restore/docker/restore-chronicle.sh"
/bin/ln -s "$ROOT_DIR/docker/backup-format.sh" "$real_restore/docker/backup-format.sh"
/bin/ln -s "$ROOT_DIR/docker/deployment-state.sh" "$real_restore/docker/deployment-state.sh"
/bin/ln -s "$ROOT_DIR/docker/restore-privileges.sh" "$real_restore/docker/restore-privileges.sh"
printf '{}\n' >"$case_dir/bundle/manifest.json"
printf 'fixture-backup-key\n' >"$case_dir/backup-key"
restore_lock="$(state_of "$case_dir" chronicle).lock"
/bin/mkdir -p "$(dirname "$restore_lock")"
exec 8>>"$restore_lock"
flock -n 8 || fail 'restore-lock: the test could not take the project lock'
restore_status=0
# The top-level PATH, not run_deploy's: its subshell prepends the fake commands to its own copy only.
# shellcheck disable=SC2031
env PATH="$COMMAND_DIR:$PATH" FAKE_STATE="$case_dir/state" CHRONICLE_DEPLOY_STATE_ROOT="$case_dir/deploy-state" \
  CHRONICLE_RESTORE_ENV_FILE="$case_dir/project/docker/.env.staging" COMPOSE_PROJECT_NAME=chronicle \
  BACKEND_IMAGE="$BACKEND_REPO" BACKEND_DIGEST="$OLD_BACKEND_DIGEST" \
  FRONTEND_IMAGE="$FRONTEND_REPO" FRONTEND_DIGEST="$OLD_FRONTEND_DIGEST" \
  FAKE_NEW_BACKEND_DIGEST="$NEW_BACKEND_DIGEST" FAKE_NEW_FRONTEND_DIGEST="$NEW_FRONTEND_DIGEST" \
  FAKE_OLD_BACKEND_DIGEST="$OLD_BACKEND_DIGEST" FAKE_BACKEND_REPO="$BACKEND_REPO" FAKE_FRONTEND_REPO="$FRONTEND_REPO" \
  bash "$real_restore/docker/restore-chronicle.sh" "$case_dir/bundle" "$case_dir/backup-key" </dev/null \
  >"$case_dir/output" 2>&1 || restore_status=$?
exec 8>&-
[[ "$restore_status" -ne 0 ]] || fail 'restore-lock: restore-chronicle.sh ran while a deploy held the project lock'
grep -q 'holds the deploy lock' "$case_dir/output" || fail 'restore-lock: the restore does not refuse on the deploy lock'
[[ -z "$(events_of "$case_dir")" ]] || fail "restore-lock: the restore changed the stack: $(events_of "$case_dir")"
if grep -q '^exec ' "$case_dir/state/docker.argv"; then
  fail 'restore-lock: the restore reached the postgres container while the lock was held'
fi
finish_case 'restore-chronicle.sh refuses while deploy.sh holds the project lock'
fi

# (1n'') Review 2A-r2 item 12: a restore of the project's database was interrupted after the dump
# loaded (restore-chronicle.sh left its restore-in-progress record in the project's record folder;
# the lock is free again). The schema reads as the verified tuple, so only the record shows that
# the database may be partly restored: deploy, rollback and adoption of the flat records refuse,
# say what the record is and how to finish, and change nothing.
if want restore-in-progress; then
case_dir="$(prepare_case restore-in-progress '12|40|40' 1)"
before=$failures
deploy_state="$(state_of "$case_dir" chronicle)"
/bin/cp "$deploy_state/verified" "$deploy_state/rollback"
# RERUN: the exact command restore-chronicle.sh records for running it again (shell-quoted, with the
# env file and absolute paths); deploy.sh prints it as it is, on a line of its own.
printf -v rerun '%q ' "CHRONICLE_RESTORE_ENV_FILE=$case_dir/project/docker/.env.staging" \
  "$case_dir/project/docker/restore-chronicle.sh" "$case_dir/backups/20261207_030000.1" "$case_dir/backup key"
rerun="${rerun% }"
printf 'PROJECT=chronicle\nDATABASE=chronicle\nROLE=chronicle\nBACKUP=%s\nSTARTED=2026-12-07T03:04:05Z\nHOST=restore-host\nPID=4242\nRERUN=%s\n' \
  "$case_dir/backups/20261207_030000.1" "$rerun" >"$deploy_state/restore-in-progress"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'restore-in-progress: deploy.sh deployed over an unfinished restore'
deploy_events="$(events_of "$case_dir")"
grep -q "restore-in-progress" "$case_dir/output" ||
  fail 'restore-in-progress: the deploy refusal does not name the record'
grep -Fxq -- "$rerun" "$case_dir/output" ||
  fail "restore-in-progress: the deploy refusal does not print the recorded command on a line of its own: $(grep -i 'restore' "$case_dir/output" | tail -n 2 | tr '\n' ' ')"
! grep -q '<[a-z]' "$case_dir/output" ||
  fail "restore-in-progress: the deploy refusal leaves the operator a placeholder: $(grep -m1 '<[a-z]' "$case_dir/output")"
[[ ! -e "$case_dir/state/backup.calls" ]] || fail 'restore-in-progress: the deploy took a backup of the partly restored database'
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --rollback
[[ "$deploy_status" -ne 0 ]] || fail 'restore-in-progress: deploy.sh --rollback started the recorded images over an unfinished restore'
rollback_events="$(events_of "$case_dir")"
grep -q "restore-in-progress" "$case_dir/output" || fail 'restore-in-progress: the rollback refusal does not name the record'
grep -Fxq -- "$rerun" "$case_dir/output" || fail 'restore-in-progress: the rollback refusal does not print the recorded command'
/bin/mv "$deploy_state/verified" "$deploy_state/verified.aside"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --adopt-legacy-records
[[ "$deploy_status" -ne 0 ]] || fail 'restore-in-progress: --adopt-legacy-records adopted a deployment over an unfinished restore'
[[ ! -e "$deploy_state/verified" ]] || fail 'restore-in-progress: --adopt-legacy-records wrote a verified record'
/bin/mv "$deploy_state/verified.aside" "$deploy_state/verified"
[[ -z "${deploy_events}${rollback_events}$(events_of "$case_dir")" ]] ||
  fail "restore-in-progress: the stack changed: ${deploy_events} ${rollback_events} $(events_of "$case_dir")"
[[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} id-backend-0" ]] ||
  fail "restore-in-progress: the backend is '$(backend_of "$case_dir")'"
[[ -f "$deploy_state/restore-in-progress" ]] || fail 'restore-in-progress: the record was removed'
finish_case 'deploy, rollback and adoption refuse while a restore of the project has not completed'
fi

# (1n3) A restore-in-progress record written before restore-chronicle.sh recorded RERUN: deploy.sh
# has no exact command, so it says the record predates it and names the backup; it prints no command
# with a key or env file left for the operator to fill in.
if want restore-in-progress-no-rerun; then
case_dir="$(prepare_case restore-in-progress-no-rerun '12|40|40' 1)"
before=$failures
deploy_state="$(state_of "$case_dir" chronicle)"
printf 'PROJECT=chronicle\nDATABASE=chronicle\nROLE=chronicle\nBACKUP=%s\nSTARTED=2026-12-07T03:04:05Z\nHOST=restore-host\nPID=4242\n' \
  "$case_dir/backups/20261207_030000.1" >"$deploy_state/restore-in-progress"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'restore-in-progress-no-rerun: deploy.sh deployed over an unfinished restore'
grep -q 'predates' "$case_dir/output" || fail 'restore-in-progress-no-rerun: the refusal does not say the record predates the recorded command'
grep -q "$case_dir/backups/20261207_030000.1" "$case_dir/output" || fail 'restore-in-progress-no-rerun: the refusal does not name the backup'
! grep -q '<[a-z]' "$case_dir/output" ||
  fail "restore-in-progress-no-rerun: the refusal prints a command with a placeholder: $(grep -m1 '<[a-z]' "$case_dir/output")"
finish_case 'a restore record without RERUN is named as such, with its backup, and no command is invented'
fi

# (1o) Item 5: an installation upgraded from the flat records deploy.sh kept in the checkout
# (current-*, f6fcad0d and before). --adopt-legacy-records checks that the running containers are
# exactly those images and that the deployment passes verification and the postconditions, then
# records it as the verified deployment on the schema it reads now.
if want adopt-legacy; then
case_dir="$(prepare_case adopt-legacy '12|40|40' 1)"
/bin/rm -rf -- "${case_dir:?}/deploy-state"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --adopt-legacy-records
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "adopt-legacy: deploy.sh --adopt-legacy-records exited $deploy_status"
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" &&
   "$(record_of "$case_dir" chronicle FRONTEND_DIGEST)" == "$OLD_FRONTEND_DIGEST" &&
   "$(record_of "$case_dir" chronicle SCHEMA)" == '12|40|40' ]] ||
  fail "adopt-legacy: the adopted record is not the running deployment on its schema: $(cat "$(state_of "$case_dir" chronicle)/verified" 2>/dev/null)"
[[ -z "$(events_of "$case_dir")" ]] || fail "adopt-legacy: adoption changed the stack: $(events_of "$case_dir")"
finish_case 'the flat records of an upgraded installation are adopted after checking the running deployment'
fi

# (1p) Item 5: the running backend is not the image the flat records name. Nothing is adopted.
if want adopt-legacy-mismatch; then
case_dir="$(prepare_case adopt-legacy-mismatch '12|40|40' 1)"
/bin/rm -rf -- "${case_dir:?}/deploy-state"
printf 'running %s id-backend-0\n' "$(printf 'e%.0s' {1..64})" >"$case_dir/state/backend"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --adopt-legacy-records
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-legacy-mismatch: a record was adopted for a backend that runs another image'
[[ ! -e "$(state_of "$case_dir" chronicle)/verified" ]] || fail 'adopt-legacy-mismatch: a verified record was written'
finish_case 'flat records that do not match the running backend are not adopted'
fi

# (2) No rollback target (first deploy.sh run on a hand-started stack) and the frontend fails its
# health check: the backend must not be left stopped without a word.
if want no-target-frontend; then
case_dir="$(prepare_case no-target-frontend '12|40|40' 0)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=0 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'no-target-frontend: deploy.sh exited 0'
if grep -q '^migrate' "$case_dir/state/events"; then
  fail 'no-target-frontend: the migration ran although the frontend had already failed'
fi
[[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} id-backend-0" ]] ||
  fail "no-target-frontend: the previous backend is '$(backend_of "$case_dir")', not still running"
grep -q 'previous backend is still running' "$case_dir/output" ||
  fail 'no-target-frontend: the output does not say the previous backend is still running'
finish_case 'a frontend failure with no rollback target leaves the previous backend serving'
fi

# (2b) No rollback target; the migration moves the schema and the new backend fails its health
# check. With no verified deployment there are no images known to run on a backup's schema: the
# report says recovery by restore is unavailable and why, and prints no placeholder command.
if want no-target-backend; then
case_dir="$(prepare_case no-target-backend '12|40|40' 0)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=0 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'no-target-backend: deploy.sh exited 0'
assert_previous_backend_not_started "$case_dir" no-target-backend
grep -q 'backend is stopped' "$case_dir/output" || fail 'no-target-backend: the report does not say the backend is stopped'
grep -q 'recovery by restore is unavailable' "$case_dir/output" ||
  fail 'no-target-backend: the report does not say that recovery by restore is unavailable'
grep -q 'no verified deployment' "$case_dir/output" ||
  fail 'no-target-backend: the report does not say why (no verified deployment is recorded)'
! grep -q '<[a-z]' "$case_dir/output" || fail "no-target-backend: placeholder: $(grep -m1 '<[a-z]' "$case_dir/output")"
[[ -z "$(printed_restore_command "$case_dir")" ]] || fail 'no-target-backend: a restore command was printed without its inputs'
grep -q "${BACKEND_REPO}@sha256:${OLD_BACKEND_DIGEST}" "$case_dir/output" ||
  fail 'no-target-backend: the report does not name the image the stopped backend ran'
finish_case 'with no verified deployment a failed backend start says recovery is unavailable and why'
fi

# (2c) SIGTERM while the migration runs, after V13 committed.
if want signal; then
case_dir="$(prepare_case signal '12|40|40' 1)"
FAKE_MIGRATE=commit-then-term FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'signal: deploy.sh exited 0'
assert_previous_backend_not_started "$case_dir" signal
assert_fail_closed_report "$case_dir" 13 signal
finish_case 'a signal during the migration reports the stopped state and the command'
fi

# (2d) Item 2: the deployment is a Compose project and database other than the defaults. The
# backup, the report and the printed command all name that project and database.
if want study-a; then
case_dir="$(prepare_case study-a '12|40|40' 1 study-a study_a)"
FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'study-a: deploy.sh exited 0'
assert_previous_backend_not_started "$case_dir" study-a
grep -q '^--full db=study_a ' "$case_dir/state/backup.calls" 2>/dev/null ||
  fail "study-a: the pre-migration backup did not dump database study_a: $(cat "$case_dir/state/backup.calls" 2>/dev/null)"
grep -q '^--verify ' "$case_dir/state/backup.calls" 2>/dev/null || fail 'study-a: the pre-migration backup was not verified'
assert_restore_command "$case_dir" study-a study-a study_a "$(newest_bundle "$case_dir")"
finish_case 'the report and restore command name the deployment'"'"'s own project and database'
fi

# (2f) Review 2A-r2 item 3: the schema postconditions check the database the postgres service
# runs (study_a here), the one the migration ran against: deploy.sh names it to the verifier.
if want postconditions-database; then
case_dir="$(prepare_case postconditions-database '12|40|40' 1 study-a study_a)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "postconditions-database: deploy.sh exited $deploy_status"
[[ "$(sed 's/ .*//' "$case_dir/state/postconditions.calls" 2>/dev/null | sort -u)" == 'expected=study_a' ]] ||
  fail "postconditions-database: the verifier was not told to check study_a: $(cat "$case_dir/state/postconditions.calls" 2>/dev/null)"
finish_case 'the schema postconditions are run against the database the migration ran against'
fi

# (2g) Item 3: the container inventory cannot be read (Compose fails, prints nothing, or prints
# something that is not JSON). An inventory that cannot be read is a failed verification: the
# deployment is not recorded as verified.
for inventory in fail empty badjson; do
  if want "inventory-$inventory"; then
  case_dir="$(prepare_case "inventory-$inventory" '12|40|40' 1)"
  FAKE_PS="$inventory" FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
    run_deploy "$case_dir" --tag "$NEW_TAG"
  before=$failures
  [[ "$deploy_status" -ne 0 ]] || fail "inventory-$inventory: deploy.sh exited 0 without a container inventory"
  [[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
    fail "inventory-$inventory: the deployment was recorded as verified without a container inventory"
  finish_case "a container inventory that cannot be read ($inventory) fails the verification"
  fi
done

# (2h) Item 3: the schema cannot be read after the migration. The deploy does not start the new
# backend on an unknown schema or record it as verified; it fails closed.
if want schema-read-after-migrate; then
case_dir="$(prepare_case schema-read-after-migrate '12|40|40' 1)"
FAKE_SCHEMA_READ=fail-after-migrate FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'schema-read-after-migrate: deploy.sh exited 0 with an unreadable schema'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'schema-read-after-migrate: the deployment was recorded as verified on an unknown schema'
[[ -n "$(record_of "$case_dir" chronicle SCHEMA)" ]] || fail 'schema-read-after-migrate: the verified record lost its schema'
[[ "$(backend_of "$case_dir")" != "running ${NEW_BACKEND_DIGEST} "* ]] ||
  fail 'schema-read-after-migrate: the new backend serves on a schema that could not be read'
finish_case 'a schema that cannot be read after the migration blocks the start and the record'
fi

# (2i) Review 2A-r2 item 7: another backup job publishes a newer bundle of another database
# between this deploy's backup and its selection. The bundle deploy.sh verifies and records is the
# one its own backup published.
if want backup-race; then
case_dir="$(prepare_case backup-race '12|40|40' 1)"
FAKE_BACKUP_RACE=1 FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'backup-race: deploy.sh exited 0'
own_bundle="$(cat "$case_dir/state/own-bundle" 2>/dev/null || true)"
[[ -n "$own_bundle" && "$own_bundle" != "$(newest_bundle "$case_dir")" ]] || fail 'backup-race: the race did not happen'
[[ "$(record_of "$case_dir" chronicle BACKUP)" == "$own_bundle" ]] ||
  fail "backup-race: the recorded backup is $(record_of "$case_dir" chronicle BACKUP), not the one this deploy took ($own_bundle)"
assert_restore_command "$case_dir" backup-race chronicle chronicle "$own_bundle"
finish_case 'the verified backup is the bundle this deploy published, not a newer one of another job'
fi

# (2j) Item 7: the bundle the backup published is of another database. It is not recorded as this
# deployment's recovery point, and no restore command names it.
if want backup-identity; then
case_dir="$(prepare_case backup-identity '12|40|40' 1)"
FAKE_BACKUP_IDENTITY=other-database FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'backup-identity: deploy.sh exited 0'
[[ -z "$(record_of "$case_dir" chronicle BACKUP)" ]] ||
  fail "backup-identity: a bundle of another database was recorded: $(record_of "$case_dir" chronicle BACKUP)"
[[ -z "$(printed_restore_command "$case_dir")" ]] || fail 'backup-identity: a restore command names a bundle of another database'
grep -q 'other_db' "$case_dir/output" || fail 'backup-identity: the report does not name the database the bundle is of'
finish_case 'a bundle of another database is never this deployment'"'"'s recovery point'
fi

# A verified backup an earlier deploy recorded with the verified deployment: a bundle of the
# verified schema, taken 2026-12-01T00:00:00, of <project>/<database>/chronicle.
write_prior_backup() { # <case dir> <project> <database>
  local bundle="$1/backups/20261201_000000.1" artifact
  /bin/mkdir -p "$bundle"
  printf '{"schema_version":3,"timestamp":"2026-12-01T00:00:00+00:00","flyway":{"max_version":12,"successful_entry_count":40,"failed_entry_count":0},"deployment":{"compose_project":"%s","database":"%s","role":"chronicle"},"required_artifacts":["database.dump.enc","tde-keyring.tar.gz.enc","config-secrets.tar.gz.enc","deployment-manifest.tar.gz.enc"]}\n' \
    "$2" "$3" >"$bundle/manifest.json"
  for artifact in database.dump.enc tde-keyring.tar.gz.enc config-secrets.tar.gz.enc deployment-manifest.tar.gz.enc; do
    printf 'fixture %s\n' "$artifact" >"$bundle/$artifact"
  done
  printf 'BACKUP=%s\nBACKUP_KEY=%s\nBACKUP_PROJECT=%s\nBACKUP_DATABASE=%s\nBACKUP_ROLE=chronicle\n' \
    "$bundle" "$1/backup-key" "$2" "$3" >>"$(state_of "$1" "$2")/verified"
  python3 -I - "$bundle" "$1/backup-key" >>"$(state_of "$1" "$2")/verified" <<'FINGERPRINT'
import hashlib, json, os, sys
bundle, key = sys.argv[1:3]
digest = lambda path: hashlib.sha256(open(path, "rb").read()).hexdigest()
names = ["manifest.json"] + json.load(open(os.path.join(bundle, "manifest.json")))["required_artifacts"]
print("BACKUP_FILES_SHA256=" + ",".join("%s:%s" % (name, digest(os.path.join(bundle, name))) for name in names))
print("BACKUP_KEY_SHA256=" + digest(key))
FINGERPRINT
  printf '%s' "$bundle"
}

# (2k) Review 2A-r2 item 9: the deployment's database cannot be read, so this deploy takes no
# backup, and the verified record still holds an earlier one. Without the deployment's identity no
# backup can be matched to it: no restore command is printed.
if want recovery-identity; then
case_dir="$(prepare_case recovery-identity '12|40|40' 1)"
write_prior_backup "$case_dir" chronicle chronicle >/dev/null
FAKE_IDENTITY=fail FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ -z "$(printed_restore_command "$case_dir")" ]] || fail 'recovery-identity: a restore command was printed without the deployment identity'
grep -q 'recovery by restore is unavailable' "$case_dir/output" || fail 'recovery-identity: the report does not say recovery is unavailable'
finish_case 'without the deployment'"'"'s database identity no restore command is printed'
fi

# (2l) Item 9: the recorded backup key is gone, or the bundle lacks an encrypted payload. No
# restore command is printed, and the report names what is missing.
for missing_input in key payload; do
  if want "recovery-$missing_input"; then
  case_dir="$(prepare_case "recovery-$missing_input" '12|40|40' 1)"
  if [[ "$missing_input" == key ]]; then
    FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      FAKE_DELETE_KEY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
  else
    FAKE_BACKUP_DROP=database.dump.enc FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' \
      FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
  fi
  before=$failures
  [[ -z "$(printed_restore_command "$case_dir")" ]] || fail "recovery-$missing_input: a restore command was printed without its $missing_input"
  if [[ "$missing_input" == key ]]; then
    grep -q 'backup-key' "$case_dir/output" || fail 'recovery-key: the report does not name the missing key'
  else
    grep -q 'database.dump.enc' "$case_dir/output" || fail 'recovery-payload: the report does not name the missing payload'
  fi
  finish_case "a missing recovery $missing_input means no restore command"
  fi
done

# (2m) Item 9: this deploy's own backup fails and the verified record still holds the backup an
# earlier deploy took. The report says the command restores that earlier backup, and when it was
# taken.
if want recovery-earlier-backup; then
case_dir="$(prepare_case recovery-earlier-backup '12|40|40' 1)"
earlier="$(write_prior_backup "$case_dir" chronicle chronicle)"
FAKE_BACKUP=fail FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
assert_restore_command "$case_dir" recovery-earlier-backup chronicle chronicle "$earlier"
grep -q 'earlier backup' "$case_dir/output" || fail 'recovery-earlier-backup: the report does not say the command restores an earlier backup'
grep -q '2026-12-01T00:00:00' "$case_dir/output" || fail 'recovery-earlier-backup: the report does not say when that backup was taken'
finish_case 'a reused earlier backup is named with the time it was taken'
fi

# (2n) Item 9: deploy.sh is given a caller-relative --env-file. The printed restore command names it
# by its absolute path, so it runs from any directory.
if want relative-env-file; then
case_dir="$(prepare_case relative-env-file '12|40|40' 1)"
FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG" --env-file docker/.env.staging
before=$failures
assert_restore_command "$case_dir" relative-env-file chronicle chronicle "$(newest_bundle "$case_dir")"
finish_case 'a caller-relative --env-file is absolute in the printed restore command'
fi

# (2o) Review 2A-r3 item 1: a deploy of the verified digest again, with the schema unchanged.
# Compose starts the same stopped container (same id), it is healthy, and a schema postcondition
# fails. The writer is not started again on a database that breaks an invariant: the backend stays
# stopped and is recorded so.
if want same-container-retry; then
case_dir="$(prepare_case same-container-retry '12|40|40' 1)"
FAKE_POSTCONDITIONS=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  NEW_BACKEND_DIGEST="$OLD_BACKEND_DIGEST" run_deploy "$case_dir" --tag "$OLD_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'same-container-retry: deploy.sh exited 0'
[[ "$(backend_of "$case_dir")" == stopped* ]] ||
  fail "same-container-retry: the backend is '$(backend_of "$case_dir")' after its postconditions failed"
! grep -q '^start-id ' "$case_dir/state/events" || fail 'same-container-retry: the container was started again by id'
[[ -n "$(stopped_record_of "$case_dir" chronicle)" ]] || fail 'same-container-retry: no stopped record'
finish_case 'a retry of the verified digest that fails a postcondition leaves the same container stopped'
fi

# (2p) Item 1: the first pending migration fails with the schema unchanged, and the previous
# container, started again by id, never becomes healthy. The attempt is not cleared as if the
# backend were back: it is stopped and recorded so.
if want prior-restart-unhealthy; then
case_dir="$(prepare_case prior-restart-unhealthy '12|40|40' 1)"
FAKE_PRIOR_UNHEALTHY=1 FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'prior-restart-unhealthy: deploy.sh exited 0'
[[ -n "$(stopped_record_of "$case_dir" chronicle)" ]] ||
  fail 'prior-restart-unhealthy: a restarted backend that never became healthy left no stopped record'
[[ "$(backend_of "$case_dir")" == stopped* ]] ||
  fail "prior-restart-unhealthy: the unhealthy backend is '$(backend_of "$case_dir")'"
finish_case 'a restarted previous backend counts as back only once it is healthy'
fi

# (2q) Item 1: the running backend runs the verified image, but the database was already on
# another schema than the verified one before this deploy. It is not trusted to start again after a
# failed migration.
if want trust-needs-schema; then
case_dir="$(prepare_case trust-needs-schema '12|40|40' 1)"
printf '12|41|41\n' >"$case_dir/state/schema"
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'trust-needs-schema: deploy.sh exited 0'
! grep -q '^start-id ' "$case_dir/state/events" ||
  fail 'trust-needs-schema: a backend whose database had left the verified schema was started again'
[[ "$(backend_of "$case_dir")" == stopped* ]] || fail "trust-needs-schema: the backend is '$(backend_of "$case_dir")'"
finish_case 'a running backend is trusted only on the verified image and the verified schema'
fi

# (2r) Item 1: no verified deployment is recorded and a backend runs. It is not trusted to start
# again after a failed migration.
if want trust-needs-record; then
case_dir="$(prepare_case trust-needs-record '12|40|40' 0)"
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'trust-needs-record: deploy.sh exited 0'
! grep -q '^start-id ' "$case_dir/state/events" || fail 'trust-needs-record: an unrecorded backend was started again'
[[ "$(backend_of "$case_dir")" == stopped* ]] || fail "trust-needs-record: the backend is '$(backend_of "$case_dir")'"
finish_case 'an unrecorded running backend is not trusted to start again'
fi

# (2v) Review 2A-r3 item 5: the shell deploy.sh runs in carries a rehearsal's verifier overrides
# (another container, TDE check skipped). deploy.sh verifies the postgres container of its own
# Compose project, with every production check.
if want postconditions-container; then
case_dir="$(prepare_case postconditions-container '12|40|40' 1)"
CHRONICLE_PG_CONTAINER=rehearsal-postgres CHRONICLE_SKIP_TDE_CHECK=1 \
  FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$(sort -u "$case_dir/state/postconditions.calls" 2>/dev/null)" == 'expected=chronicle container=id-postgres skip= deploy=1 behind=' ]] ||
  fail "postconditions-container: the verifier ran with $(sort -u "$case_dir/state/postconditions.calls" 2>/dev/null | tr '\n' ';'), not the project's postgres container id-postgres with every check"
finish_case 'deploy.sh verifies its own Compose postgres container with the production checks'
fi

# (2w) Item 5: the TDE conversion of new tables fails after the migration. The deploy fails like
# any other failed check: nothing is recorded as verified and the backend does not keep serving.
if want tde-conversion-fails; then
case_dir="$(prepare_case tde-conversion-fails '12|40|40' 1)"
FAKE_TDE=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ -s "$case_dir/state/tde.calls" ]] || fail 'tde-conversion-fails: the TDE conversion did not run'
[[ "$deploy_status" -ne 0 ]] || fail 'tde-conversion-fails: deploy.sh exited 0 after the TDE conversion failed'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'tde-conversion-fails: a deployment whose TDE conversion failed was recorded as verified'
assert_previous_backend_not_started "$case_dir" tde-conversion-fails
finish_case 'a failed TDE conversion fails the deploy'
fi

# The line number of the first timeline entry matching <pattern>, or 0.
timeline_line() { grep -n -m1 "$2" "$1/state/timeline" | cut -d: -f1 || true; }

# (2w') Review 2A-r3 blocking 6: the database fails an invariant (forced RLS broken on an unchanged
# Flyway tuple), or the TDE conversion of a table a migration created fails. The candidate backend
# is a writer: it is never started on that database, not even for the health wait before the
# checks. The conversion and the schema postconditions run while the backend is stopped.
for invariant in postconditions tde; do
  if want "writer-stopped-$invariant"; then
  case_dir="$(prepare_case "writer-stopped-$invariant" '12|40|40' 1)"
  if [[ "$invariant" == postconditions ]]; then
    FAKE_POSTCONDITIONS=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --tag "$NEW_TAG"
  else
    FAKE_TDE=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --tag "$NEW_TAG"
  fi
  before=$failures
  [[ "$deploy_status" -ne 0 ]] || fail "writer-stopped-$invariant: deploy.sh exited 0"
  ! grep -q "^up chronicle-backend backend=${NEW_BACKEND_DIGEST}" "$case_dir/state/timeline" ||
    fail "writer-stopped-$invariant: the candidate backend was started on a database whose $invariant check failed: $(tr '\n' ';' <"$case_dir/state/timeline")"
  [[ "$(backend_of "$case_dir")" != "running ${NEW_BACKEND_DIGEST} "* ]] ||
    fail "writer-stopped-$invariant: the candidate serves: $(backend_of "$case_dir")"
  finish_case "a failed $invariant check never starts the candidate writer"
  fi
done

# (2w'') Blocking 6: on a successful deploy the TDE conversion and the post-migration schema
# postconditions both run before the candidate backend starts, the conversion on the postgres
# container of this deployment's Compose project (by id), never the daemon-global chronicle-postgres.
if want writer-stopped-order; then
case_dir="$(prepare_case writer-stopped-order '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "writer-stopped-order: deploy.sh exited $deploy_status"
tde_at="$(timeline_line "$case_dir" '^tde ')"
checks_at="$(timeline_line "$case_dir" '^postconditions behind=$')"
up_at="$(timeline_line "$case_dir" "^up chronicle-backend backend=${NEW_BACKEND_DIGEST}")"
[[ -n "$tde_at" && -n "$checks_at" && -n "$up_at" ]] && (( tde_at < up_at && checks_at < up_at && tde_at < checks_at )) ||
  fail "writer-stopped-order: the conversion and the checks did not both precede the candidate's start: $(tr '\n' ';' <"$case_dir/state/timeline")"
[[ "$(sort -u "$case_dir/state/tde.calls")" == 'tde container=id-postgres' ]] ||
  fail "writer-stopped-order: the TDE conversion was not given this project's postgres container: $(tr '\n' ';' <"$case_dir/state/tde.calls")"
finish_case 'the TDE conversion and the schema postconditions run before the candidate writer starts'
fi

# (2w''') Blocking 6: another Compose project on the same Docker daemon owns the container named
# chronicle-backend. This deploy captures, stops and confirms the stop of its own project's backend
# container (by the id Compose resolves), never the foreign one: the deploy succeeds, and after a
# migration that commits nothing it starts its own previous container again.
for foreign in success fail-unchanged; do
  if want "foreign-backend-$foreign"; then
  case_dir="$(prepare_case "foreign-backend-$foreign" '12|40|40' 1)"
  if [[ "$foreign" == success ]]; then
    FAKE_FOREIGN_BACKEND_NAME=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --tag "$NEW_TAG"
    before=$failures
    [[ "$deploy_status" -eq 0 ]] || fail "foreign-backend-success: deploy.sh exited $deploy_status with another project's chronicle-backend on the daemon"
    grep -q '^migrate ' "$case_dir/state/events" || fail 'foreign-backend-success: the migration never ran'
  else
    FAKE_FOREIGN_BACKEND_NAME=1 FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --tag "$NEW_TAG"
    before=$failures
    grep -q '^start-id id-backend-0$' "$case_dir/state/events" ||
      fail "foreign-backend-fail-unchanged: this project's previous backend container was not started again: $(tr '\n' ';' <"$case_dir/state/events")"
    ! grep -q 'id-foreign-backend' "$case_dir/state/events" "$case_dir/output" ||
      fail 'foreign-backend-fail-unchanged: the other project'"'"'s container was taken for this deployment'"'"'s backend'
    [[ "$(backend_of "$case_dir")" == "running ${OLD_BACKEND_DIGEST} id-backend-0" ]] ||
      fail "foreign-backend-fail-unchanged: the backend is '$(backend_of "$case_dir")'"
  fi
  finish_case "another project's chronicle-backend container does not stand in for this deployment's backend ($foreign)"
  fi
done

# (2w'''') Blocking 6: docker/migrate-tde.sh acts on the postgres container it is given
# (CHRONICLE_TDE_CONTAINER, the id deploy.sh resolved), with that container's database settings:
# every docker call names that container, none the daemon-global chronicle-postgres. Run against a
# fake docker that answers its queries as a pg_tde 2.2 database whose one table is already tde_heap.
if want migrate-tde-container; then
case_dir="$RUN_DIR/migrate-tde-container"
/bin/mkdir -p "$case_dir/bin" "$case_dir/state"
before=$failures
cat >"$case_dir/bin/docker" <<'TDE_DOCKER'
#!/usr/bin/env bash
printf '%q ' "$@" >>"${FAKE_STATE:?}/docker.argv"
printf '\n' >>"${FAKE_STATE:?}/docker.argv"
command_name="$1"
shift
case "$command_name" in
  inspect) printf '%s\n' "$1" >>"$FAKE_STATE/containers"; echo true; exit 0 ;;
  exec) ;;
  *) exit 0 ;;
esac
while [[ "$1" == -* ]]; do
  [[ "$1" != -u ]] || shift
  shift
done
printf '%s\n' "$1" >>"$FAKE_STATE/containers"
shift
case "$*" in
  *PG_TDE_KEY_PROVIDER*) echo file ;;
  *'SHOW shared_preload_libraries'*) echo pg_tde ;;
  *"FROM pg_extension WHERE extname = 'pg_tde');"*) echo t ;;
  *'SELECT extversion'*) echo 2.2 ;;
  *'SELECT COUNT(*) FROM pg_tde_list_all_database_key_providers'*) echo 1 ;;
  *"options->>'path'"*) echo /var/lib/postgresql/tde-keyring/chronicle-keyring.per ;;
  *'SELECT type FROM pg_tde_list_all_database_key_providers'*) echo file ;;
  *pg_tde_create_key_using_database_key_provider*) echo 'ERROR: key already exists'; exit 1 ;;
  *"key_name || '|' || provider_name"*) echo 'chronicle-principal-key|chronicle-file-vault' ;;
  *'SELECT EXISTS(SELECT 1 FROM pg_class'*) echo t ;;
  *'SELECT am.amname'*) echo tde_heap ;;
  *'SELECT c.relname'*"WHERE c.relkind = 'r'"*"AND n.nspname = 'public'"*) echo participants ;;
  *) : ;;
esac
TDE_DOCKER
/bin/chmod 0700 "$case_dir/bin/docker"
tde_status=0
env PATH="$case_dir/bin:/usr/bin:/bin" FAKE_STATE="$case_dir/state" CHRONICLE_TDE_CONTAINER=0123456789ab \
  "$BASH" "$ROOT_DIR/docker/migrate-tde.sh" >"$case_dir/output" 2>&1 || tde_status=$?
[[ "$tde_status" -eq 0 ]] || fail "migrate-tde-container: migrate-tde.sh exited $tde_status: $(tail -n 3 "$case_dir/output" | tr '\n' ' ')"
[[ "$(sort -u "$case_dir/state/containers" 2>/dev/null)" == 0123456789ab ]] ||
  fail "migrate-tde-container: migrate-tde.sh addressed $(sort -u "$case_dir/state/containers" 2>/dev/null | tr '\n' ' '), not only the container it was given"
grep -q 'TDE Migration Complete' "$case_dir/output" || fail 'migrate-tde-container: the conversion did not complete'
if (( failures == before )); then pass 'migrate-tde.sh acts only on the postgres container it is given'; else cat "$case_dir/output" >&2; fi
fi

# (2x) Review 2A-r3 item 6: the ingress (Traefik) is stopped, or has no container at all, while
# postgres, the backend and the frontend are healthy. The deployment cannot be reached, so its
# verification fails, and the deploy is not recorded as verified.
for traefik in exited absent; do
  if want "ingress-$traefik"; then
  case_dir="$(prepare_case "ingress-$traefik" '12|40|40' 1)"
  FAKE_TRAEFIK="$traefik" FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
    run_deploy "$case_dir" --tag "$NEW_TAG"
  before=$failures
  [[ "$deploy_status" -ne 0 ]] || fail "ingress-$traefik: deploy.sh exited 0 with the ingress $traefik"
  [[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
    fail "ingress-$traefik: the deployment was recorded as verified with the ingress $traefik"
  grep -q 'traefik' "$case_dir/output" || fail "ingress-$traefik: the report does not name the ingress"
  finish_case "a deployment whose ingress is $traefik fails verification"
  fi
done

# (2x') Review 2A-r3 blocking 5: the selected Compose configuration carries the interpolated
# PostgreSQL password. The deployment verification reads its services without that model, or any
# part of it, on a process command line: no python3 call deploy.sh makes has the password among its
# arguments, and the verification still reads every serving service (the deploy passes).
if want verify-config-argv; then
case_dir="$(prepare_case verify-config-argv '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "verify-config-argv: deploy.sh exited $deploy_status"
grep -q 'Deployment verification PASSED' "$case_dir/output" || fail 'verify-config-argv: the deployment verification did not pass'
[[ -s "$case_dir/state/python3.argv" ]] || fail 'verify-config-argv: no python3 call was recorded'
if grep -F -q "$SENTINEL" "$case_dir/state/python3.argv"; then
  fail 'verify-config-argv: the interpolated database password was on a python3 command line'
fi
finish_case 'the deployment verification keeps the interpolated Compose model off every command line'
fi

# (2x'') Review 2A-r3 should-fix: the new backend is healthy but the ingress (Traefik) has exited, so
# the deployment fails verification on an unchanged schema and the verified images come back. They
# come back healthy, but the ingress is still down: the recovery is not announced as a successful
# rollback, the output names the service still failing, and the unresolved state is kept for the
# next run (which does not trust the backend), with the backend still serving the verified images.
if want auto-recovery-ingress; then
case_dir="$(prepare_case auto-recovery-ingress '12|40|40' 1)"
FAKE_TRAEFIK=exited FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'auto-recovery-ingress: deploy.sh exited 0'
grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events" ||
  fail 'auto-recovery-ingress: the verified images did not come back'
! grep -q 'ROLLBACK_COMPLETE\|Rollback successful' "$case_dir/output" ||
  fail 'auto-recovery-ingress: the recovery was announced as successful while the ingress was down'
(( $(grep -c 'traefik: exited' "$case_dir/output") >= 2 )) ||
  fail 'auto-recovery-ingress: the ingress was not checked again after the verified images came back'
[[ -n "$(stopped_record_of "$case_dir" chronicle)" ]] ||
  fail 'auto-recovery-ingress: the unresolved state was cleared although the deployment does not pass verification'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'auto-recovery-ingress: the verified record changed'
finish_case 'an automatic recovery is announced only once the whole serving deployment passes verification'
fi

# (2x''') Should-fix: Compose reports success for the candidate but leaves the previous container
# (or frontend) running on its own image, which is healthy. The deploy does not record the
# candidate as verified: it compares the images the containers run with the ones it deployed.
for noop in backend frontend; do
  if want "candidate-noop-$noop"; then
  case_dir="$(prepare_case "candidate-noop-$noop" '12|40|40' 1)"
  if [[ "$noop" == backend ]]; then
    FAKE_UP_BACKEND=noop FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --tag "$NEW_TAG"
  else
    FAKE_UP_FRONTEND=noop FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --tag "$NEW_TAG"
  fi
  before=$failures
  [[ "$deploy_status" -ne 0 ]] || fail "candidate-noop-$noop: deploy.sh exited 0 although the $noop still runs the previous image"
  [[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
    fail "candidate-noop-$noop: images that never ran were recorded as the verified deployment"
  grep -q "chronicle-$noop runs" "$case_dir/output" || fail "candidate-noop-$noop: the report does not say what the $noop runs"
  finish_case "a candidate $noop Compose did not start is never recorded as verified"
  fi
done

# The line number of the first output line matching <pattern>, or 0.
line_of() { grep -n -m1 "$2" "$1/output" | cut -d: -f1 || true; }

# (2s) Review 2A-r3 item 7: deploy.sh --rollback onto a database that fails a schema postcondition.
# The previous images would be healthy, but no image repairs a database invariant: the rollback
# starts nothing and announces no success.
if want rollback-invariant; then
case_dir="$(prepare_case rollback-invariant '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "rollback-invariant: the deploy that sets up the case exited $deploy_status"
FAKE_POSTCONDITIONS=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --rollback
[[ "$deploy_status" -ne 0 ]] || fail 'rollback-invariant: deploy.sh --rollback exited 0'
! grep -q 'ROLLBACK_COMPLETE\|Rollback successful' "$case_dir/output" ||
  fail 'rollback-invariant: a rollback onto a database that fails a postcondition was announced as successful'
! grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events" ||
  fail 'rollback-invariant: the previous images were started on a database that fails a postcondition'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$NEW_BACKEND_DIGEST" ]] ||
  fail 'rollback-invariant: the verified record changed'
finish_case 'a rollback onto a database that fails a postcondition starts nothing and announces nothing'
fi

# (2t) Item 7: a successful deploy.sh --rollback is announced once (ROLLBACK_COMPLETE, "Rollback
# successful"), after its last check and the record update.
if want rollback-announced-once; then
case_dir="$(prepare_case rollback-announced-once '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --rollback
[[ "$deploy_status" -eq 0 ]] || fail "rollback-announced-once: deploy.sh --rollback exited $deploy_status"
[[ "$(grep -c 'Rollback successful' "$case_dir/output")" == 1 && "$(grep -c 'AUDIT.*ROLLBACK_COMPLETE' "$case_dir/output")" == 1 ]] ||
  fail "rollback-announced-once: the rollback was announced $(grep -c 'Rollback successful' "$case_dir/output") times, ROLLBACK_COMPLETE $(grep -c 'AUDIT.*ROLLBACK_COMPLETE' "$case_dir/output") times"
(( $(line_of "$case_dir" 'Rollback successful') > $(line_of "$case_dir" 'Schema postconditions PASSED') )) ||
  fail 'rollback-announced-once: success was announced before the schema postconditions passed'
(( $(line_of "$case_dir" 'Rollback successful') > $(line_of "$case_dir" 'Verifying deployment health') )) ||
  fail 'rollback-announced-once: success was announced before the deployment was verified'
finish_case 'a manual rollback is announced once, after its checks'
fi

# (2u) Item 7: the new backend fails its health check on an unchanged schema and the verified images
# come back. That restore is announced once, after its checks.
if want auto-rollback-announced-once; then
case_dir="$(prepare_case auto-rollback-announced-once '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=0 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events" ||
  fail 'auto-rollback-announced-once: the verified images did not come back'
[[ "$(grep -c 'Rollback successful' "$case_dir/output")" == 1 ]] ||
  fail "auto-rollback-announced-once: announced $(grep -c 'Rollback successful' "$case_dir/output") times"
(( $(line_of "$case_dir" 'Rollback successful') > $(line_of "$case_dir" 'Schema postconditions PASSED') )) ||
  fail 'auto-rollback-announced-once: success was announced before the schema postconditions passed'
finish_case 'an automatic restore of the verified images is announced once, after its checks'
fi

# (2y) Review 2A-r3 item 9: deploy.sh keeps its records under a state root other than the default
# (CHRONICLE_DEPLOY_STATE_ROOT). The printed restore command, run from a fresh shell, uses that root,
# so the restore takes the same lock as deploy.sh.
if want state-root-carried; then
case_dir="$(prepare_case state-root-carried '12|40|40' 1)"
FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
if ! run_printed_restore "$case_dir" >/dev/null; then
  fail 'state-root-carried: no runnable restore command was printed'
elif [[ "$(cat "$case_dir/state/restore.state-root" 2>/dev/null)" != "$case_dir/deploy-state" ]]; then
  fail "state-root-carried: the printed restore ran with state root '$(cat "$case_dir/state/restore.state-root" 2>/dev/null)', not $case_dir/deploy-state"
fi
finish_case 'the printed restore command carries the deployment'"'"'s state root'
fi

# (2z) Item 9: a second deploy of the same project on the same Docker daemon uses another state
# root (its own lock file). It is refused before it changes anything: one project, one state root.
if want state-root-two; then
case_dir="$(prepare_case state-root-two '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "state-root-two: the first deploy exited $deploy_status"
DEPLOY_STATE_ROOT_OVERRIDE="$case_dir/other-root" FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' \
  FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'state-root-two: a deploy with another state root ran'
[[ -z "$(events_of "$case_dir")" ]] || fail "state-root-two: the refused deploy changed the stack: $(events_of "$case_dir" | tr '\n' ';')"
grep -q "$case_dir/deploy-state" "$case_dir/output" || fail 'state-root-two: the refusal does not name the root in use'
finish_case 'a deploy of a project from another state root is refused'
fi

# (3a) Review 2A-r3 item 11: after the backup was verified, the key file is rotated in place (same
# path, other bytes), or a payload is truncated but not empty. The bundle no longer restores with
# that key: no restore command is printed, and the report says what changed.
for changed in key payload; do
  if want "recovery-changed-$changed"; then
  case_dir="$(prepare_case "recovery-changed-$changed" '12|40|40' 1)"
  if [[ "$changed" == key ]]; then
    FAKE_ROTATE_KEY=1 FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 \
      FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
  else
    FAKE_TRUNCATE=database.dump.enc FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 \
      FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
  fi
  before=$failures
  [[ -z "$(printed_restore_command "$case_dir")" ]] ||
    fail "recovery-changed-$changed: a restore command was printed for a $changed that changed since verification"
  if [[ "$changed" == key ]]; then
    grep -q 'backup-key.*changed' "$case_dir/output" || fail 'recovery-changed-key: the report does not say the key changed'
  else
    grep -q 'database.dump.enc' "$case_dir/output" || fail 'recovery-changed-payload: the report does not name the changed payload'
  fi
  finish_case "a $changed changed since the backup was verified means no restore command"
  fi
done

# (3a') Review 2A-r3 should-fix: the backup key is rotated in place between the verifier's return
# and the fingerprint. The fingerprints are those of the inputs the verifier used: a key that changed
# while the bundle was verified is never recorded with it, and no restore command pairs the bundle
# with a key that never decrypted it.
if want recovery-rotated-at-verify; then
case_dir="$(prepare_case recovery-rotated-at-verify '12|40|40' 1)"
FAKE_ROTATE_KEY_AT_VERIFY=1 FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 \
  FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'recovery-rotated-at-verify: deploy.sh exited 0'
[[ -z "$(record_of "$case_dir" chronicle BACKUP)" ]] ||
  fail 'recovery-rotated-at-verify: a backup whose key changed while it was verified was recorded as the recovery point'
[[ -z "$(printed_restore_command "$case_dir")" ]] ||
  fail 'recovery-rotated-at-verify: a restore command pairs the bundle with a key that changed while it was verified'
grep -q 'changed while' "$case_dir/output" || fail 'recovery-rotated-at-verify: the report does not say the key changed during verification'
finish_case 'a key rotated as the verifier returns is never recorded with the verified backup'
fi

# (3a'') Should-fix: an encrypted dump can be many gigabytes. Every fingerprint deploy.sh takes reads
# its file in bounded chunks: no hashlib call over a whole file's read().
if want fingerprints-stream; then
before=$failures
if grep -nE 'hashlib\.[a-z0-9_]+\(.*\.read\(\)' "$ROOT_DIR/scripts/deploy.sh"; then
  fail 'fingerprints-stream: scripts/deploy.sh hashes a whole file read into memory (lines above)'
fi
if (( failures == before )); then pass 'deploy.sh streams every file it fingerprints'; fi
fi

# (3b) Item 11: deploy.sh runs with a backup root and key named relative to the checkout. The
# printed restore command names both by absolute path and runs from a fresh shell anywhere.
if want relative-backup-paths; then
case_dir="$(prepare_case relative-backup-paths '12|40|40' 1)"
BACKUP_ROOT_OVERRIDE=../backups BACKUP_KEY_OVERRIDE=../backup-key FAKE_MIGRATE=commit-then-fail \
  FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
assert_restore_command "$case_dir" relative-backup-paths chronicle chronicle "$(newest_bundle "$case_dir")"
finish_case 'relative backup root and key paths are absolute in the printed restore command'
fi

# (2o') Review 2A-r3 item 1: the first pending migration fails and nothing commits. The database
# is on the verified schema, behind the corpus of the checkout deploy.sh runs from (the release it
# deploys). The invariant check before the previous backend starts again accepts a ledger behind
# that corpus; the check after a migration does not.
if want recovery-behind-corpus; then
case_dir="$(prepare_case recovery-behind-corpus '12|40|40' 1)"
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
grep -q 'behind=1$' "$case_dir/state/postconditions.calls" 2>/dev/null ||
  fail "recovery-behind-corpus: the recovery check required the database to be at the checkout's corpus: $(cat "$case_dir/state/postconditions.calls" 2>/dev/null | tr '\n' ';')"
case_dir="$(prepare_case recovery-behind-corpus-success '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
! grep -q 'behind=1' "$case_dir/state/postconditions.calls" 2>/dev/null ||
  fail 'recovery-behind-corpus: the check after a migration accepted a database behind the corpus'
finish_case 'the recovery check accepts a database behind the checkout'"'"'s corpus; the post-migration check does not'
fi

# Records the revision before the shared state root kept in the checkout, per Compose project:
# .deploy-state/<project>/{verified,rollback,...}.
write_project_layout() { # <case dir> <file> <KEY=value>...
  local folder="$1/project/.deploy-state/chronicle" file="$2"
  shift 2
  /bin/mkdir -p "$folder"
  printf '%s\n' "$@" >"$folder/$file"
}

# The flat records of the published release's deploy.sh (current-* written before the deploy
# succeeded, previous-* the current-* before that).
write_flat_records() { # <case dir>
  local folder="$1/project/.deploy-state"
  /bin/mkdir -p "$folder"
  printf '%s\n' "$OLD_TAG" >"$folder/current-tag"
  printf '%s\n' "$BACKEND_REPO" >"$folder/current-backend-image"
  printf '%s\n' "$FRONTEND_REPO" >"$folder/current-frontend-image"
  printf '%s\n' "$OLD_BACKEND_DIGEST" >"$folder/current-backend-digest"
  printf '%s\n' "$OLD_FRONTEND_DIGEST" >"$folder/current-frontend-digest"
}

# (3c) Review 2A-r3 item 10: the checkout holds the previous revision's per-project records
# (verified, rollback) and nothing is recorded under the state root yet. A plain deploy adopts them
# itself: the verified deployment and its rollback target carry over, and the deploy takes its
# verified backup before migrating.
if want adopt-project-layout; then
case_dir="$(prepare_case adopt-project-layout '12|40|40' 0)"
write_project_layout "$case_dir" verified "TAG=$OLD_TAG" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$OLD_BACKEND_DIGEST" \
  "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$OLD_FRONTEND_DIGEST" 'SCHEMA=12|40|40'
write_project_layout "$case_dir" rollback "TAG=sha-1111111" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$(printf 'e%.0s' {1..64})" \
  "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$(printf 'f%.0s' {1..64})" 'SCHEMA=11|39|39'
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'adopt-project-layout: the previous revision'"'"'s verified record was not carried over'
[[ "$(sed -n 's/^SCHEMA=//p' "$(state_of "$case_dir" chronicle)/rollback" 2>/dev/null)" == '11|39|39' ]] ||
  fail 'adopt-project-layout: the previous revision'"'"'s rollback record was not carried over'
grep -q -- '--full' "$case_dir/state/backup.calls" 2>/dev/null ||
  fail 'adopt-project-layout: no verified backup was taken before migrating'
finish_case 'a deploy adopts the previous revision'"'"'s per-project records itself'
fi

# (3d) Item 10: the previous revision left an unresolved marker (stopped). It carries over: the
# deploy does not trust the backend that run left.
if want adopt-project-markers; then
case_dir="$(prepare_case adopt-project-markers '12|40|40' 0)"
write_project_layout "$case_dir" verified "TAG=$OLD_TAG" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$OLD_BACKEND_DIGEST" \
  "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$OLD_FRONTEND_DIGEST" 'SCHEMA=12|40|40'
write_project_layout "$case_dir" stopped 'REASON=a deploy of tag sha-9999999 failed closed' 'STOP=confirmed' \
  'SCHEMA=13|41|41' 'BACKEND_CONTAINER_IMAGE=' 'ATTEMPTED_TAG=sha-9999999' 'AT=2026-12-06T00:00:00Z'
write_project_layout "$case_dir" attempt 'TAG=sha-8888888' 'STARTED=2026-12-06T01:00:00Z' 'SCHEMA_BEFORE=12|40|40'
FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
grep -q 'sha-9999999 failed closed' "$case_dir/output" ||
  fail 'adopt-project-markers: the unresolved run the previous revision recorded was not carried over'
grep -q 'deploy of tag sha-8888888 started at 2026-12-06T01:00:00Z never finished' "$case_dir/output" ||
  fail 'adopt-project-markers: the unfinished attempt the previous revision recorded was not carried over'
finish_case "the previous revision's unresolved markers (stopped, attempt) carry over"
fi

# (3d2) Items 10 and 12: the previous revision's records are not adopted while a restore of the
# project has not completed (docker/restore-chronicle.sh's restore-in-progress record).
if want adopt-during-restore; then
case_dir="$(prepare_case adopt-during-restore '12|40|40' 0)"
write_project_layout "$case_dir" verified "TAG=$OLD_TAG" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$OLD_BACKEND_DIGEST" \
  "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$OLD_FRONTEND_DIGEST" 'SCHEMA=12|40|40'
deploy_state="$(state_of "$case_dir" chronicle)"
/bin/mkdir -p "$deploy_state"
printf 'PROJECT=chronicle\nDATABASE=chronicle\nROLE=chronicle\nBACKUP=%s\nSTARTED=2026-12-07T03:04:05Z\nHOST=restore-host\nPID=4242\n' \
  "$case_dir/backups/20261207_030000.1" >"$deploy_state/restore-in-progress"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --adopt-legacy-records
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-during-restore: the previous revision'"'"'s records were adopted over an unfinished restore'
grep -q 'restore-in-progress' "$case_dir/output" || fail 'adopt-during-restore: the refusal does not name the restore record'
[[ ! -e "$deploy_state/verified" ]] || fail 'adopt-during-restore: a verified record was written'
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-during-restore: a plain deploy adopted and deployed over an unfinished restore'
[[ ! -e "$deploy_state/verified" ]] || fail 'adopt-during-restore: the plain deploy wrote a verified record'
[[ -z "$(events_of "$case_dir")" ]] || fail "adopt-during-restore: the stack changed: $(events_of "$case_dir")"
finish_case 'the records of an earlier deploy.sh are not adopted while a restore has not completed'
fi

# (3e) Item 10: the published release's flat records. The release wrote current-* before a deploy
# succeeded, so previous-* can name an attempted image: it never becomes the rollback target.
if want adopt-flat-no-rollback; then
case_dir="$(prepare_case adopt-flat-no-rollback '12|40|40' 0)"
write_flat_records "$case_dir"
folder="$case_dir/project/.deploy-state"
printf 'sha-2222222\n' >"$folder/previous-tag"
printf '%s\n' "$BACKEND_REPO" >"$folder/previous-backend-image"
printf '%s\n' "$FRONTEND_REPO" >"$folder/previous-frontend-image"
printf '%s\n' "$NEW_BACKEND_DIGEST" >"$folder/previous-backend-digest"
printf '%s\n' "$NEW_FRONTEND_DIGEST" >"$folder/previous-frontend-digest"
printf '12|40|40\n' >"$folder/previous-schema-state"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --adopt-legacy-records
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "adopt-flat-no-rollback: the adoption exited $deploy_status"
[[ ! -e "$(state_of "$case_dir" chronicle)/rollback" ]] ||
  fail 'adopt-flat-no-rollback: a flat previous-* record (possibly an attempted image) became the rollback target'
finish_case 'a flat previous-* record never becomes the rollback target'
fi

# (3f) Item 10: the published release's flat records and a plain deploy (no --adopt-legacy-records).
# The deploy adopts them after its checks and takes a verified backup before migrating.
if want adopt-flat-automatic; then
case_dir="$(prepare_case adopt-flat-automatic '12|40|40' 0)"
write_flat_records "$case_dir"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "adopt-flat-automatic: deploy.sh exited $deploy_status"
grep -q -- '--full' "$case_dir/state/backup.calls" 2>/dev/null ||
  fail 'adopt-flat-automatic: the update from the flat records migrated without a verified backup'
[[ "$(sed -n 's/^BACKEND_DIGEST=//p' "$(state_of "$case_dir" chronicle)/rollback" 2>/dev/null)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'adopt-flat-automatic: the adopted deployment is not the rollback target after the deploy'
finish_case 'a plain deploy adopts the flat records itself and backs up before migrating'
fi

# (3g) Item 10: the flat records are adopted but the backup before migrating fails. The update does
# not migrate without a recovery point: it stops before changing anything.
if want adopt-no-recovery-point; then
case_dir="$(prepare_case adopt-no-recovery-point '12|40|40' 0)"
write_flat_records "$case_dir"
FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-no-recovery-point: deploy.sh exited 0'
! grep -q '^migrate ' "$case_dir/state/events" || fail 'adopt-no-recovery-point: the database was migrated without a recovery point'
! grep -q '^up ' "$case_dir/state/events" || fail 'adopt-no-recovery-point: the stack changed'
finish_case 'an update from earlier records without a verified backup changes nothing'
fi

# (3g2) Review 2A-r3 blocking 3: the same update is simply run again while the backup destination
# is still unavailable. The first run adopted the records; the retry finds them under the state root
# and adopts nothing, but the recovery point is still required: it does not migrate. Once a verified
# backup of the adopted deployment is recorded the requirement is met, the deploy migrates, and
# later deploys are ordinary ones.
if want adopt-retry-recovery-point; then
case_dir="$(prepare_case adopt-retry-recovery-point '12|40|40' 0)"
write_flat_records "$case_dir"
FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-retry-recovery-point: the first run exited 0'
FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-retry-recovery-point: the retry exited 0'
! grep -q '^migrate ' "$case_dir/state/events" ||
  fail 'adopt-retry-recovery-point: the retry migrated the adopted deployment without a recovery point'
! grep -q '^up ' "$case_dir/state/events" || fail 'adopt-retry-recovery-point: the retry changed the stack'
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -eq 0 ]] || fail "adopt-retry-recovery-point: the deploy with a verified backup exited $deploy_status"
[[ "$(sed -n 's/^BACKUP=//p' "$(state_of "$case_dir" chronicle)/rollback" 2>/dev/null)" == "$(cat "$case_dir/state/own-bundle" 2>/dev/null)" ]] ||
  fail 'adopt-retry-recovery-point: the adopted deployment does not carry the verified backup taken before migrating'
FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='14|42|42' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -eq 0 ]] ||
  fail "adopt-retry-recovery-point: a deploy after the recovery point was recorded still required it (exit $deploy_status)"
finish_case 'a retried update from earlier records still migrates only after a verified backup'
fi

# (3g3) Blocking 3: deploy.sh --adopt-legacy-records on its own, then a deploy with the backup
# destination unavailable. The adoption ran in another invocation; the deploy still needs the
# recovery point before it migrates.
if want adopt-explicit-recovery-point; then
case_dir="$(prepare_case adopt-explicit-recovery-point '12|40|40' 0)"
write_flat_records "$case_dir"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --adopt-legacy-records
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "adopt-explicit-recovery-point: the adoption exited $deploy_status"
FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-explicit-recovery-point: the deploy after an explicit adoption exited 0 without a backup'
! grep -q '^migrate ' "$case_dir/state/events" ||
  fail 'adopt-explicit-recovery-point: the explicitly adopted deployment was migrated without a recovery point'
grep -q 'verified backup' "$case_dir/output" || fail 'adopt-explicit-recovery-point: the refusal does not say a verified backup is required'
finish_case 'an explicit adoption still requires the recovery point before the next deploy migrates'
fi

# (3g4) Blocking 3: the session running the update ends while the previous revision's records are
# being imported, at the write of the unresolved marker (stopped) into the state root. The next run
# completes the import: the marker is in force (the backend that run left is not trusted) and the
# recovery point is still required.
if want adopt-interrupted-import; then
case_dir="$(prepare_case adopt-interrupted-import '12|40|40' 0)"
write_project_layout "$case_dir" verified "TAG=$OLD_TAG" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$OLD_BACKEND_DIGEST" \
  "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$OLD_FRONTEND_DIGEST" 'SCHEMA=12|40|40'
write_project_layout "$case_dir" stopped 'REASON=a deploy of tag sha-9999999 failed closed' 'STOP=confirmed' \
  'SCHEMA=12|40|40' 'BACKEND_CONTAINER_IMAGE=' 'ATTEMPTED_TAG=sha-9999999' 'AT=2026-12-06T00:00:00Z'
FAKE_KILL_ON='daemon-test/chronicle/stopped' FAKE_BACKUP=fail FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' \
  FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ -s "$case_dir/state/signalled" ]] || fail 'adopt-interrupted-import: the import was not interrupted at the stopped marker'
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-interrupted-import: the interrupted run exited 0'
FAKE_BACKUP=fail FAKE_MIGRATE=fail-unchanged FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
! grep -q '^migrate ' "$case_dir/state/events" ||
  fail 'adopt-interrupted-import: the run after the interrupted import migrated without a recovery point'
grep -q 'sha-9999999 failed closed' "$case_dir/output" ||
  fail 'adopt-interrupted-import: the unresolved marker of the previous revision was lost by the interrupted import'
[[ "$(sed -n 's/^REASON=//p' "$(state_of "$case_dir" chronicle)/stopped" 2>/dev/null)" == *sha-9999999* ]] ||
  fail 'adopt-interrupted-import: the stopped marker of the previous revision is not under the state root'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'adopt-interrupted-import: the verified record of the previous revision is not under the state root'
finish_case 'an import interrupted at the unresolved marker is completed by the next run'
fi

# (3g5) Review 2A-r4 blocking 4: the write of recovery-point-required fails (its rename into the
# state root is refused) while the staging folder stays writable. The adoption runs inside the
# automatic-adoption subshell, where Bash does not stop on a failed command by itself: it must
# still fail, publish no verified record, and the next run, adopting again, must still require a
# verified backup before it migrates.
if want adopt-marker-write-fails; then
case_dir="$(prepare_case adopt-marker-write-fails '12|40|40' 0)"
write_project_layout "$case_dir" verified "TAG=$OLD_TAG" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$OLD_BACKEND_DIGEST" \
  "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$OLD_FRONTEND_DIGEST" 'SCHEMA=12|40|40'
FAKE_FAIL_ON='daemon-test/chronicle/recovery-point-required' FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' \
  FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
grep -q 'simulated failure writing .*recovery-point-required' "$case_dir/output" ||
  fail 'adopt-marker-write-fails: the marker write was not attempted (the injection did not happen)'
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-marker-write-fails: the run whose marker write failed exited 0'
[[ ! -e "$(state_of "$case_dir" chronicle)/verified" ]] ||
  fail 'adopt-marker-write-fails: a verified record was published although the recovery-point marker was never written'
! grep -q '^migrate ' "$case_dir/state/events" ||
  fail 'adopt-marker-write-fails: the run whose marker write failed migrated'
FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-marker-write-fails: the retry exited 0 without a backup'
! grep -q '^migrate ' "$case_dir/state/events" ||
  fail 'adopt-marker-write-fails: the retry migrated the adopted deployment without a recovery point'
[[ -f "$(state_of "$case_dir" chronicle)/recovery-point-required" ]] ||
  fail 'adopt-marker-write-fails: the retry left no recovery-point requirement'
finish_case 'a failed recovery-point marker write publishes nothing verified and the retry still requires a backup'
fi

# (3g6) Blocking 4: copying a record into the staging folder fails (the unresolved marker, stopped).
# The staged set is incomplete, so nothing is published; the next run imports the whole set.
if want adopt-staging-copy-fails; then
case_dir="$(prepare_case adopt-staging-copy-fails '12|40|40' 0)"
write_project_layout "$case_dir" verified "TAG=$OLD_TAG" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$OLD_BACKEND_DIGEST" \
  "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$OLD_FRONTEND_DIGEST" 'SCHEMA=12|40|40'
write_project_layout "$case_dir" stopped 'REASON=a deploy of tag sha-9999999 failed closed' 'STOP=confirmed' \
  'SCHEMA=12|40|40' 'BACKEND_CONTAINER_IMAGE=' 'ATTEMPTED_TAG=sha-9999999' 'AT=2026-12-06T00:00:00Z'
FAKE_FAIL_ON='adopting/stopped' FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' \
  FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
grep -q 'simulated failure writing .*adopting/stopped' "$case_dir/output" ||
  fail 'adopt-staging-copy-fails: the staging copy was not attempted (the injection did not happen)'
[[ "$deploy_status" -ne 0 ]] || fail 'adopt-staging-copy-fails: the run whose staging copy failed exited 0'
[[ ! -e "$(state_of "$case_dir" chronicle)/verified" ]] ||
  fail 'adopt-staging-copy-fails: a verified record was published from an incomplete staged set'
FAKE_BACKUP=fail FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
grep -q 'sha-9999999 failed closed' "$case_dir/output" ||
  fail 'adopt-staging-copy-fails: the unresolved marker was not imported by the next run'
! grep -q '^migrate ' "$case_dir/state/events" ||
  fail 'adopt-staging-copy-fails: the next run migrated without a recovery point'
finish_case 'a failed staging copy publishes nothing and the next run imports the complete set'
fi

# (3g7) Review 2A-r4 rereview of 40c4a549: the state root's stopped path is a directory (left by an
# earlier fault or by hand). A plain mv would put the adopted unresolved marker at stopped/stopped,
# where no run reads it, and publish verified. Explicit adoption and the finish of an interrupted
# import both refuse before any move, name the path and the command that resolves it, publish no
# verified record, keep adopting.ready (for the interrupted import), and the next run still refuses
# rather than trusting a backend whose unresolved marker it cannot read.
for dirdest in explicit finish; do
  if want "adopt-stopped-directory-$dirdest"; then
  case_dir="$(prepare_case "adopt-stopped-directory-$dirdest" '12|40|40' 0)"
  deploy_state="$(state_of "$case_dir" chronicle)"
  /bin/mkdir -p "$deploy_state/stopped"
  if [[ "$dirdest" == explicit ]]; then
    write_project_layout "$case_dir" verified "TAG=$OLD_TAG" "BACKEND_IMAGE=$BACKEND_REPO" "BACKEND_DIGEST=$OLD_BACKEND_DIGEST" \
      "FRONTEND_IMAGE=$FRONTEND_REPO" "FRONTEND_DIGEST=$OLD_FRONTEND_DIGEST" 'SCHEMA=12|40|40'
    write_project_layout "$case_dir" stopped 'REASON=a deploy of tag sha-9999999 failed closed' 'STOP=confirmed' \
      'SCHEMA=12|40|40' 'BACKEND_CONTAINER_IMAGE=' 'ATTEMPTED_TAG=sha-9999999' 'AT=2026-12-06T00:00:00Z'
    FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --adopt-legacy-records
  else
    # What an import interrupted after its set was marked complete leaves: the requirement, and the
    # complete set in adopting.ready, nothing of it moved yet.
    /bin/mkdir -p "$deploy_state/adopting.ready"
    printf 'LAYOUT=per-project\nSOURCE=%s\nAT=2026-12-07T00:00:00Z\n' "$case_dir/project/.deploy-state" >"$deploy_state/recovery-point-required"
    printf 'TAG=%s\nBACKEND_IMAGE=%s\nBACKEND_DIGEST=%s\nFRONTEND_IMAGE=%s\nFRONTEND_DIGEST=%s\nSCHEMA=12|40|40\n' \
      "$OLD_TAG" "$BACKEND_REPO" "$OLD_BACKEND_DIGEST" "$FRONTEND_REPO" "$OLD_FRONTEND_DIGEST" >"$deploy_state/adopting.ready/verified"
    printf 'REASON=a deploy of tag sha-9999999 failed closed\nSTOP=confirmed\nSCHEMA=12|40|40\nBACKEND_CONTAINER_IMAGE=\nATTEMPTED_TAG=sha-9999999\nAT=2026-12-06T00:00:00Z\n' \
      >"$deploy_state/adopting.ready/stopped"
    FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --tag "$NEW_TAG"
  fi
  before=$failures
  [[ "$deploy_status" -ne 0 ]] || fail "adopt-stopped-directory-$dirdest: the import succeeded with a directory at $deploy_state/stopped"
  [[ ! -e "$deploy_state/verified" ]] ||
    fail "adopt-stopped-directory-$dirdest: verified was published although the unresolved marker could not be put in place"
  [[ ! -e "$deploy_state/stopped/stopped" ]] || fail "adopt-stopped-directory-$dirdest: the unresolved marker was moved into the directory"
  if [[ "$dirdest" == finish ]]; then
    [[ -f "$deploy_state/adopting.ready/stopped" && -f "$deploy_state/adopting.ready/verified" ]] ||
      fail 'adopt-stopped-directory-finish: adopting.ready was not kept whole'
  fi
  ! grep -q '^migrate \|^up ' "$case_dir/state/events" || fail "adopt-stopped-directory-$dirdest: the stack changed"
  grep -q "$deploy_state/stopped is a directory" "$case_dir/output" ||
    fail "adopt-stopped-directory-$dirdest: the refusal does not name the path and what is wrong with it"
  grep -q "mv $deploy_state/stopped " "$case_dir/output" ||
    fail "adopt-stopped-directory-$dirdest: the refusal does not give the command that resolves it"
  FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
    run_deploy "$case_dir" --tag "$NEW_TAG"
  [[ "$deploy_status" -ne 0 ]] || fail "adopt-stopped-directory-$dirdest: the next run deployed past the unreadable unresolved marker"
  ! grep -q '^migrate \|^up ' "$case_dir/state/events" || fail "adopt-stopped-directory-$dirdest: the next run changed the stack"
  finish_case "a directory where the unresolved marker goes stops the import before any move ($dirdest)"
  fi
done

# (2e) Item 2: the pre-migration backup fails. Recovery by restore is unavailable, and the report
# says so instead of printing a command with a placeholder backup.
if want no-backup; then
case_dir="$(prepare_case no-backup '12|40|40' 1)"
FAKE_BACKUP=fail FAKE_MIGRATE=commit-then-fail FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'no-backup: deploy.sh exited 0'
assert_previous_backend_not_started "$case_dir" no-backup
grep -q 'recovery by restore is unavailable' "$case_dir/output" ||
  fail 'no-backup: the report does not say that recovery by restore is unavailable'
grep -q 'no verified backup' "$case_dir/output" || fail 'no-backup: the report does not say that no verified backup exists'
! grep -q '<[a-z]' "$case_dir/output" || fail "no-backup: placeholder: $(grep -m1 '<[a-z]' "$case_dir/output")"
[[ -z "$(printed_restore_command "$case_dir")" ]] || fail 'no-backup: a restore command was printed without a backup'
finish_case 'without a verified pre-migration backup the report says recovery is unavailable'
fi

# (3) The migration moves the schema, the new backend fails its health check, and a previous
# deployment is recorded: no image-only rollback over the migrated database.
if want health-after-migration; then
case_dir="$(prepare_case health-after-migration '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=0 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'health-after-migration: deploy.sh exited 0'
if grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events"; then
  fail 'health-after-migration: the previous images were restored alone over the migrated database'
fi
assert_previous_backend_not_started "$case_dir" health-after-migration
assert_fail_closed_report "$case_dir" 13 health-after-migration
assert_restore_command "$case_dir" health-after-migration chronicle chronicle "$(newest_bundle "$case_dir")"
finish_case 'a health-check failure after a migration does not roll the images back alone'
fi

# (3b) No pending migration and the backend fails its health check: the image-only rollback is safe.
if want health-no-migration; then
case_dir="$(prepare_case health-no-migration '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=0 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'health-no-migration: deploy.sh exited 0'
grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events" ||
  fail 'health-no-migration: the previous images were not restored although the schema did not change'
finish_case 'a health-check failure with an unchanged schema still rolls the images back'
fi

# (3c) Item 3: the migration commits V13, the new backend passes its health check and the deploy
# verification, and a schema postcondition fails. The new writer is stopped and the deploy fails
# closed (the old image cannot run on V13).
if want postconditions; then
case_dir="$(prepare_case postconditions '12|40|40' 1)"
FAKE_POSTCONDITIONS=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'postconditions: deploy.sh exited 0'
assert_previous_backend_not_started "$case_dir" postconditions
assert_fail_closed_report "$case_dir" 13 postconditions
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'postconditions: a deployment that failed its postconditions was recorded as verified'
finish_case 'a failed schema postcondition after a migration stops the new writer and fails closed'
fi

# (3d) Item 3, review 2A-r3 item 1: a postcondition fails and no migration committed. A schema
# postcondition is a database invariant: no image repairs it, so neither the new writer nor the
# verified images serve that database. The backend is stopped and recorded so.
if want postconditions-unchanged; then
case_dir="$(prepare_case postconditions-unchanged '12|40|40' 1)"
FAKE_POSTCONDITIONS=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'postconditions-unchanged: deploy.sh exited 0'
! grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events" ||
  fail 'postconditions-unchanged: the verified images were started on a database that fails a postcondition'
[[ "$(backend_of "$case_dir")" == stopped* ]] ||
  fail "postconditions-unchanged: the backend is '$(backend_of "$case_dir")' on a database that fails a postcondition"
[[ -n "$(stopped_record_of "$case_dir" chronicle)" ]] || fail 'postconditions-unchanged: no stopped record'
finish_case 'a failed schema postcondition with an unchanged schema starts no backend on that database'
fi

# (3d') Review 2A-r2 item 2: the new backend fails its health check on an unchanged schema and
# restoring the verified images fails (Compose exits 1 before replacing the candidate, or exits 0
# having changed nothing). The restore is not reported complete, the candidate does not keep
# serving, and the backend is recorded as stopped.
for restore in fail noop; do
  if want "restore-$restore"; then
  case_dir="$(prepare_case "restore-$restore" '12|40|40' 1)"
  FAKE_UP_RESTORE="$restore" FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' \
    FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=0 run_deploy "$case_dir" --tag "$NEW_TAG"
  before=$failures
  [[ "$deploy_status" -ne 0 ]] || fail "restore-$restore: deploy.sh exited 0"
  grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events" ||
    fail "restore-$restore: the restore of the verified images was never attempted"
  ! grep -q 'ROLLBACK_COMPLETE\|Rollback successful' "$case_dir/output" ||
    fail "restore-$restore: a failed restore of the verified images was reported complete"
  [[ "$(backend_of "$case_dir")" != "running ${NEW_BACKEND_DIGEST} "* ]] ||
    fail "restore-$restore: the rejected candidate is still serving: $(backend_of "$case_dir")"
  [[ -n "$(stopped_record_of "$case_dir" chronicle)" ]] ||
    fail "restore-$restore: the failed restore left no record that the backend is unresolved"
  finish_case "a restore of the verified images that Compose did not carry out ($restore) is a failure"
  fi
done

# (3d'') Item 2: the postcondition fails on an unchanged schema and the verified images come back,
# but restoring images cannot repair the database: the postcondition still fails, so the writer is
# stopped and recorded as such.
if want postconditions-persist; then
case_dir="$(prepare_case postconditions-persist '12|40|40' 1)"
FAKE_POSTCONDITIONS=1 FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'postconditions-persist: deploy.sh exited 0'
[[ "$(backend_of "$case_dir")" == stopped* ]] ||
  fail "postconditions-persist: the backend serves although the database postcondition still fails: $(backend_of "$case_dir")"
[[ -n "$(stopped_record_of "$case_dir" chronicle)" ]] || fail 'postconditions-persist: no stopped record'
finish_case 'a postcondition that still fails on the restored images keeps the writer stopped'
fi

# (3e) Item 3: SIGTERM while deploy.sh waits for the new backend, after V13 committed. The handler
# is still armed: the new writer is stopped and the fail-closed report is printed.
if want health-signal; then
case_dir="$(prepare_case health-signal '12|40|40' 1)"
# The new backend would pass its health check: only the signal can make this deploy fail.
FAKE_BACKEND_HEALTH_SIGNAL=TERM FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ -s "$case_dir/state/signalled" ]] || fail 'health-signal: no signal was sent during the backend health wait'
[[ "$deploy_status" -ne 0 ]] || fail 'health-signal: deploy.sh exited 0'
assert_previous_backend_not_started "$case_dir" health-signal
assert_fail_closed_report "$case_dir" 13 health-signal
finish_case 'a signal during the backend health wait stops the new writer and reports'
fi

# (3f) Item 3: the Compose stop of the failed new backend fails. The report must not claim the
# backend is stopped; it says its state is unknown.
if want stop-fails; then
case_dir="$(prepare_case stop-fails '12|40|40' 1)"
FAKE_STOP_FAILS=new FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=0 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -ne 0 ]] || fail 'stop-fails: deploy.sh exited 0'
! grep -q 'backend is stopped' "$case_dir/output" ||
  fail 'stop-fails: the report says the backend is stopped although the stop failed and it still runs'
grep -q "backend's state is unknown" "$case_dir/output" || fail 'stop-fails: the report does not say the state is unknown'
finish_case 'a failed stop is reported as an unknown backend state, not as stopped'
fi

# (3g) deploy.sh --rollback after a deploy that migrated: the live schema is newer than the one the
# previous deployment ran on, so the manual image-only rollback refuses and names the restore.
if want manual-rollback; then
case_dir="$(prepare_case manual-rollback '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "manual-rollback: the deploy that sets up the case exited $deploy_status"
setup_bundle="$(newest_bundle "$case_dir")"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --rollback
[[ "$deploy_status" -ne 0 ]] || fail 'manual-rollback: deploy.sh --rollback exited 0 over a migrated database'
if grep -q "^up .*backend=${OLD_BACKEND_DIGEST}" "$case_dir/state/events"; then
  fail 'manual-rollback: deploy.sh --rollback started the previous images on the migrated database'
fi
grep -q 'restore-chronicle.sh' "$case_dir/output" || fail 'manual-rollback: the refusal does not name the restore command'
assert_restore_command "$case_dir" manual-rollback chronicle chronicle "$setup_bundle"
finish_case 'deploy.sh --rollback refuses an image-only rollback over a migrated database'
fi

# (3h) Item 4: deploy.sh --rollback from a fresh shell after a deploy that migrated nothing, with
# tag-only image references (no digest in the env file). The rollback reads the schema through
# Compose, which needs the recorded references, and then restores the previous images.
if want manual-rollback-same-schema; then
case_dir="$(prepare_case manual-rollback-same-schema '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "manual-rollback-same-schema: the deploy that sets up the case exited $deploy_status"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --rollback
[[ "$deploy_status" -eq 0 ]] || fail "manual-rollback-same-schema: deploy.sh --rollback exited $deploy_status"
grep -q "^up chronicle-backend chronicle-frontend backend=${OLD_BACKEND_DIGEST} frontend=${OLD_FRONTEND_DIGEST}" "$case_dir/state/events" ||
  fail 'manual-rollback-same-schema: the previous images were not restored on the unchanged schema'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$OLD_BACKEND_DIGEST" ]] ||
  fail 'manual-rollback-same-schema: the rollback did not record the restored images as the verified deployment'
finish_case 'deploy.sh --rollback from a fresh shell restores the previous images on an unchanged schema'
fi

# (3i) Review 2A-r2 item 2: deploy.sh --rollback starts the previous images and their verification
# fails, or deploy.sh receives SIGTERM while verifying. The rolled-back writer does not keep
# serving unverified, and the backend is recorded as stopped; the verified record is unchanged.
for failure in verify signal; do
  if want "manual-rollback-$failure"; then
  case_dir="$(prepare_case "manual-rollback-$failure" '12|40|40' 1)"
  FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
    run_deploy "$case_dir" --tag "$NEW_TAG"
  before=$failures
  [[ "$deploy_status" -eq 0 ]] || fail "manual-rollback-$failure: the deploy that sets up the case exited $deploy_status"
  if [[ "$failure" == verify ]]; then
    FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=0 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --rollback
  else
    FAKE_BACKEND_HEALTH_SIGNAL=TERM FAKE_BACKEND_HEALTH_SIGNAL_DIGEST="$OLD_BACKEND_DIGEST" \
      FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='12|40|40' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
      run_deploy "$case_dir" --rollback
    [[ -s "$case_dir/state/signalled" ]] || fail 'manual-rollback-signal: no signal was sent during verification'
  fi
  [[ "$deploy_status" -ne 0 ]] || fail "manual-rollback-$failure: deploy.sh --rollback exited 0"
  [[ "$(backend_of "$case_dir")" == stopped* ]] ||
    fail "manual-rollback-$failure: the unverified rollback target keeps serving: $(backend_of "$case_dir")"
  [[ -n "$(stopped_record_of "$case_dir" chronicle)" ]] || fail "manual-rollback-$failure: no stopped record"
  [[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$NEW_BACKEND_DIGEST" ]] ||
    fail "manual-rollback-$failure: the unverified rollback target was recorded as verified"
  finish_case "a manual rollback whose verification fails or is interrupted ($failure) leaves the backend stopped"
  fi
done

# (4) A successful deploy records the deployment it verified, with its schema, and keeps the one
# before it as the rollback target.
if want success; then
case_dir="$(prepare_case success '12|40|40' 1)"
FAKE_MIGRATE=ok FAKE_SCHEMA_AFTER='13|41|41' FAKE_FRONTEND_HEALTHY=1 FAKE_BACKEND_HEALTHY=1 \
  run_deploy "$case_dir" --tag "$NEW_TAG"
before=$failures
[[ "$deploy_status" -eq 0 ]] || fail "success: deploy.sh exited $deploy_status"
! grep -q 'FAILED CLOSED' "$case_dir/output" || fail 'success: a successful deploy printed the fail-closed report'
[[ "$(backend_of "$case_dir")" == "running ${NEW_BACKEND_DIGEST} "* ]] || fail 'success: the new backend is not running'
[[ "$(record_of "$case_dir" chronicle SCHEMA)" == '13|41|41' ]] ||
  fail 'success: the schema the verified deployment runs on is not recorded'
[[ "$(record_of "$case_dir" chronicle BACKEND_DIGEST)" == "$NEW_BACKEND_DIGEST" ]] ||
  fail 'success: the verified deployment is not the new one'
[[ "$(sed -n 's/^SCHEMA=//p' "$(state_of "$case_dir" chronicle)/rollback" 2>/dev/null)" == '12|40|40' ]] ||
  fail 'success: the rollback target does not keep the schema the previous deployment ran on'
finish_case 'a successful deploy records the verified deployment and the rollback target'
fi

if (( failures > 0 )); then
  printf 'deploy migration fail-closed test: %d failure(s)\n' "$failures" >&2
  exit 1
fi
echo "deploy migration fail-closed test passed"
