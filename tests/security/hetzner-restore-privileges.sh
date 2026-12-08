#!/usr/bin/env bash
# docker/hetzner/restore-drill.sh and docker/hetzner/restore-logical.sh restore a Hetzner logical
# bundle with the privileges it was taken with (docker/restore-privileges.sh), not with
# init-db-roles.sql's, and restore-logical.sh reports completion only for a serving stack.
#
# The source: a database initialized as the Hetzner postgres service initializes one
# (init-db-roles.sql, set-app-role-password.sh, init-db-encryption.sh) gets application tables and
# grants and revokes made outside init-db-roles.sql, as the server's migrations make them: V1's
# audit grants (INSERT only for chronicle_app), a table chronicle_admin may only read, V17's revoke
# of pg_stat_statements_reset from PUBLIC and the runtime roles, and a revoke of the INSERT
# init-db-roles.sql's default privileges give chronicle_app on future public tables. Its bundle
# (chronicle.dump with backup-logical.sh's extension exclusions, pg_restore.list, oracle.json from
# backup-logical.sh's own query, extension-member-acls.csv from the query backup-logical.sh runs
# (docker/restore-privileges.sh's extension_member_acls_copy_sql), SHA256SUMS, complete) is
# restored by each case.
#
#   privileges               The drill passes, and the drilled database's privileges
#                            (tests/security/lib/privilege-snapshot.sql) are the source's: the
#                            default-privilege revoke included, which init-db-roles.sql run after
#                            the dump's privileges would grant again.
#   missing-role             The bundle after a GRANT to a role the drill's fresh cluster does not
#                            have: the drill refuses before pg_restore, naming the role.
#   logical-privileges       restore-logical.sh on a serving stack: it completes, and the restored
#                            database's privileges are the source's.
#   logical-missing-role     restore-logical.sh with the missing-role bundle on a serving stack:
#                            refused, naming the role, before any service is stopped; backend and
#                            traefik still run, nothing is restored.
#   logical-stop-fails       The stop of traefik and backend fails: refused before the dump is
#                            loaded, no completion.
#   logical-stop-leaves-writer
#                            The stop reports success but the backend still runs: refused before
#                            the dump is loaded, no completion.
#   logical-ingress-never-ready
#                            Traefik never becomes healthy after the restore starts it: no
#                            completion, a failed exit naming traefik.
#   logical-backend-never-ready
#                            The backend never becomes healthy: no completion, a failed exit.
#   extension-after          The source's pg_stat_statements created under init-db-roles.sql's
#                            default privileges (chronicle_app arwd on new tables) and the default
#                            INSERT revoked only afterwards, so its views grant chronicle_app arwd
#                            while the dump, which writes a member's privileges only relative to
#                            CREATE EXTENSION, is the same as when the revoke came first (the
#                            privileges case, views rwd). The drill and restore-logical.sh give the
#                            views the bundle's recorded arwd: every privilege is the source's.
#   extension-unrecorded     The same source in a bundle without extension-member-acls.csv (written
#                            before backups recorded it): the drill still passes, with a warning,
#                            the views getting what the target's default privileges give (rwd).
#   project-a                Every logical case restores its own project, B, selected with
#                            COMPOSE_PROJECT_NAME, while a healthy stack A runs under compose.yml's
#                            own project name, chronicle-next. A's containers are the same and
#                            unrestarted afterwards, and no podman call of any case names A's
#                            project or one of A's containers: every action, health check and
#                            writer check was on B.
#
# How: Docker stands in for podman. A `podman` first on PATH runs docker with the same arguments
# (the drill's podman commands, volume create/rm, run, inspect, exec, logs and rm, are Docker's);
# before the drill's cleanup removes its container it records that container's privileges. For
# restore-logical.sh, `podman compose [OPTION...] -f docker/hetzner/compose.yml ...` runs
# `docker compose` with the same options on a stand-in model of that file, one Compose project per
# case: compose.yml's name, the shipped services with their shipped dependencies (docker compose
# config of docker/hetzner/compose.yml), postgres initialized as the source is, and migrate,
# backend, crowdsec and traefik as idle containers whose healthchecks the case sets. Compose picks
# the project as it would on the host (-p, then COMPOSE_PROJECT_NAME, then the file's name); the
# shim never names one. `podman ps` label filters keep their values, with Docker Compose's label
# keys. No network: every database command is an exec.
# The images are the base of docker/hetzner/percona/Dockerfile (the hardened image adds a rebuilt
# curl). What this does not run: podman, podman-compose, the hardened images, the real backend,
# CrowdSec and Traefik (their healthchecks are stood in), and the production TLS and sops files.
#
# Usage: hetzner-restore-privileges.sh   Needs Docker with Compose, jq, sha256sum and python3.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
# shellcheck source=tests/security/lib/selfhost-python.sh
source "$ROOT_DIR/tests/security/lib/selfhost-python.sh"
RUN_PARENT="${HETZNER_RESTORE_PRIVILEGES_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/hetzner-restore-privileges}"
IMAGE="$(sed -n 's|^FROM docker\.io/\(percona/[^ ]*\).*|\1|p' "$ROOT_DIR/docker/hetzner/percona/Dockerfile" | sed -n 1p)"
for tool in docker jq sha256sum python3; do
  command -v "$tool" >/dev/null || { printf 'missing prerequisite: %s\n' "$tool" >&2; exit 2; }
done
docker compose version >/dev/null 2>&1 || { printf 'missing prerequisite: docker compose\n' >&2; exit 2; }
[[ -n "$IMAGE" ]] || { printf 'no base image in docker/hetzner/percona/Dockerfile\n' >&2; exit 2; }
[[ "$RUN_PARENT" == /* ]] || { printf 'test run parent must be absolute\n' >&2; exit 2; }

failures=0
pass() { printf 'PASS: %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*"; failures=$((failures + 1)); }

umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
RUN_ID="$(basename "$RUN_DIR" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9')"
SOURCE="hrp-source-${RUN_ID}"
REAL_DOCKER="$(command -v docker)"
: >"$RUN_DIR/projects"

# The source container, every Compose project and every drill container and volume of this run
# go, pass or fail; any left fails the run.
cleanup() {
  local status=$? left project
  "$REAL_DOCKER" rm -f -v "$SOURCE" >/dev/null 2>&1 || true
  while IFS= read -r project; do
    [[ -n "$project" ]] || continue
    remove_compose_project "$project" -f "$RUN_DIR/$project.json" >/dev/null 2>&1 || status=1
  done <"$RUN_DIR/projects"
  # The project-A lock, once chronicle-next is gone, and only when this run holds it.
  if [[ -e "$RUN_DIR/project-a.lock" ]] &&
     [[ "$("$REAL_DOCKER" inspect --format '{{index .Config.Labels "hrp.run"}}' hrp-chronicle-next-lock 2>/dev/null)" == "$RUN_ID" ]]; then
    "$REAL_DOCKER" rm -f hrp-chronicle-next-lock >/dev/null 2>&1 || status=1
  fi
  left="$({ "$REAL_DOCKER" ps -a --format '{{.Names}}'; "$REAL_DOCKER" volume ls --format '{{.Name}}'; } |
    awk -v source="$SOURCE" -v marker="$RUN_DIR/drill-containers" -v prefix="hrp-${RUN_ID}-" '
      BEGIN { while ((getline name < marker) > 0) mine[name] = 1 }
      $0 == source || index($0, prefix) == 1 { print; next }
      { for (name in mine) if ($0 == name || index($0, name "-") == 1) print }')"
  if [[ -n "$left" ]]; then
    printf 'FAIL: the run left Docker objects: %s\n' "$(tr '\n' ' ' <<<"$left")"
    status=1
  fi
  /bin/rm -rf -- "${RUN_DIR:?}"
  exit "$status"
}
trap cleanup EXIT

SECRETS="$RUN_DIR/secrets"
/bin/mkdir -p "$SECRETS" "$RUN_DIR/bin"
openssl rand -hex 24 >"$SECRETS/chronicle-postgres-password"
openssl rand -hex 24 >"$SECRETS/chronicle-postgres-app-password"
/bin/chmod 0644 "$SECRETS"/*

# podman: docker with the same arguments, every call appended to $HRP_CALLS. For the drill: before
# `podman rm -f <drill container>` (the drill's cleanup) the drilled database's privileges go to
# $HRP_SNAPSHOT. For restore-logical.sh: `podman compose [OPTION...] ARGS` is `docker compose` with
# the same options and arguments, its -f FILE (docker/hetzner/compose.yml) replaced by the case's
# stand-in model, whose name is compose.yml's: Compose picks the project itself (-p,
# COMPOSE_PROJECT_NAME, the file's name). HRP_STOP=fail makes `compose stop` fail without stopping,
# HRP_STOP=noop makes it succeed without stopping. `podman ps` label filters keep their values and
# take Docker Compose's label keys (io.podman.compose.X is com.docker.compose.X).
cat >"$RUN_DIR/bin/podman" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"${HRP_CALLS:-/dev/null}"
if [[ "${1:-}" == compose ]]; then
  shift
  arguments=()
  while (($#)); do
    if [[ "$1" == -f ]]; then
      arguments+=(-f "$HRP_MODEL")
      shift 2
      continue
    fi
    [[ "$1" == -* ]] || break
    arguments+=("$1")
    if [[ "$1" == -p ]]; then arguments+=("$2"); shift; fi
    shift
  done
  if [[ "${1:-}" == stop ]]; then
    case "${HRP_STOP:-}" in
      fail) printf 'podman shim: compose stop fails\n' >&2; exit 125 ;;
      noop) exit 0 ;;
    esac
  fi
  exec "$HRP_REAL_DOCKER" compose "${arguments[@]}" "$@"
fi
if [[ "${1:-}" == ps ]]; then
  arguments=()
  for argument in "$@"; do
    case "$argument" in
      label=io.podman.compose.*) argument="label=com.docker.compose.${argument#label=io.podman.compose.}" ;;
    esac
    arguments+=("$argument")
  done
  exec "$HRP_REAL_DOCKER" "${arguments[@]}"
fi
if [[ "${1:-}" == run ]]; then
  for argument in "$@"; do
    [[ "$argument" != chronicle-restore-drill-* ]] || { printf '%s\n' "$argument" >>"$HRP_RUN_DIR/drill-containers"; break; }
  done
fi
if [[ "${1:-}" == rm && "${2:-}" == -f && "${3:-}" == chronicle-restore-drill-* ]]; then
  "$HRP_REAL_DOCKER" exec -i "$3" sh -euc '
    export PGPASSWORD="$(cat /run/secrets/postgres_password)"
    exec psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U chronicle -d chronicle
  ' <"$HRP_SNAPSHOT_SQL" >"$HRP_SNAPSHOT" 2>&1 || true
fi
exec "$HRP_REAL_DOCKER" "$@"
EOF
/bin/chmod 0755 "$RUN_DIR/bin/podman"
export HRP_REAL_DOCKER="$REAL_DOCKER" HRP_RUN_DIR="$RUN_DIR" HRP_SNAPSHOT_SQL="$ROOT_DIR/tests/security/lib/privilege-snapshot.sql"

source_sql() { # <sql on stdin>: psql as chronicle on the source's chronicle
  "$REAL_DOCKER" exec -i -e PGPASSWORD="$(<"$SECRETS/chronicle-postgres-password")" "$SOURCE" \
    psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U chronicle -d chronicle
}

# The source: the Hetzner postgres service's initialization on the drill's image and settings.
"$REAL_DOCKER" run -d --name "$SOURCE" \
  -e POSTGRES_USER=chronicle -e POSTGRES_DB=chronicle \
  -e POSTGRES_PASSWORD="$(<"$SECRETS/chronicle-postgres-password")" \
  -e POSTGRES_APP_PASSWORD="$(<"$SECRETS/chronicle-postgres-app-password")" \
  -e PG_TDE_KEY_PROVIDER=file \
  -v "$ROOT_DIR/docker/init-db-roles.sql:/docker-entrypoint-initdb.d/10-init-db-roles.sql:ro" \
  -v "$ROOT_DIR/docker/hetzner/postgres/set-app-role-password.sh:/docker-entrypoint-initdb.d/15-set-app-role-password.sh:ro" \
  -v "$ROOT_DIR/selfhost/database-app-role.sql:/etc/chronicle/database-app-role.sql:ro" \
  -v "$ROOT_DIR/docker/init-db-encryption.sh:/docker-entrypoint-initdb.d/20-init-db-encryption.sh:ro" \
  "$IMAGE" postgres -c password_encryption=scram-sha-256 -c shared_preload_libraries=pg_tde,pgaudit \
  -c default_table_access_method=tde_heap >/dev/null
ready=false
for _ in $(seq 1 90); do
  if source_sql <<<'SELECT 1' >/dev/null 2>&1; then ready=true; break; fi
  sleep 2
done
if [[ "$ready" != true ]]; then
  "$REAL_DOCKER" logs "$SOURCE" 2>&1 | tail -n 30
  fail 'the source database did not start'
  exit 1
fi

if ! source_sql >/dev/null <<'SQL'
CREATE TABLE studies (id integer); CREATE TABLE study_participants (id integer);
CREATE TABLE candidates (id integer); CREATE TABLE devices (id integer);
CREATE TABLE sensor_data (id integer); CREATE TABLE android_sensor_data (id integer);
CREATE TABLE audit (id integer);
INSERT INTO study_participants VALUES (1), (2); INSERT INTO devices VALUES (1);
INSERT INTO sensor_data VALUES (1), (2), (3); INSERT INTO android_sensor_data VALUES (1);
ALTER TABLE studies ENABLE ROW LEVEL SECURITY;
-- Grants and revokes a migration makes, outside init-db-roles.sql.
REVOKE ALL ON TABLE public.audit FROM PUBLIC, chronicle_app, chronicle_admin, chronicle;
GRANT INSERT ON TABLE public.audit TO chronicle_app;
GRANT SELECT,INSERT,REFERENCES,TRIGGER,MAINTAIN ON TABLE public.audit TO chronicle_admin;
REVOKE ALL ON TABLE public.devices FROM chronicle_admin;
GRANT SELECT ON TABLE public.devices TO chronicle_admin;
-- The source owner takes back the INSERT init-db-roles.sql's default privileges give chronicle_app
-- on future public tables; every current table chronicle_app reads keeps its grants. (Before the
-- extension: docker/restore-privileges.sh creates the backup's extensions under the backup's
-- final default privileges, which pg_dump cannot tell from those in force at CREATE EXTENSION.)
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE INSERT ON TABLES FROM chronicle_app;
CREATE EXTENSION pg_stat_statements;
REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM PUBLIC, chronicle_app, chronicle_admin, chronicle;
SQL
then
  fail 'seeding the source failed'
  exit 1
fi

# A bundle as docker/hetzner/backup-logical.sh writes one, its oracle from that script's own query
# and its record of the extension members' privileges from the shared one; unrecorded: without
# the record, as a bundle written before backups recorded it.
make_bundle() { # <directory> [unrecorded]
  local sums=(chronicle.dump pg_restore.list oracle.json)
  /bin/mkdir -p "$1"
  "$REAL_DOCKER" exec -e PGPASSWORD="$(<"$SECRETS/chronicle-postgres-password")" "$SOURCE" \
    pg_dump -h 127.0.0.1 -U chronicle -d chronicle -Fc --exclude-extension=pg_tde --exclude-extension=pgaudit >"$1/chronicle.dump"
  "$REAL_DOCKER" exec -i "$SOURCE" pg_restore --list <"$1/chronicle.dump" >"$1/pg_restore.list"
  awk '/> "\$work\/oracle.json" <</ { take = 1; next } take && /^SQL$/ { exit } take' \
    "$ROOT_DIR/docker/hetzner/backup-logical.sh" | source_sql >"$1/oracle.json"
  if [[ "${2:-}" != unrecorded ]]; then
    # shellcheck source=docker/restore-privileges.sh
    ( source "$ROOT_DIR/docker/restore-privileges.sh" && extension_member_acls_copy_sql pg_tde pgaudit ) |
      source_sql >"$1/extension-member-acls.csv"
    sums+=(extension-member-acls.csv)
  fi
  (cd "$1" && sha256sum "${sums[@]}" >SHA256SUMS)
  printf '%s\n' "$RUN_ID" >"$1/complete"
}

run_drill() { # <bundle> <log> <snapshot>
  DRILL_STATUS=0
  HRP_SNAPSHOT="$3" PATH="$RUN_DIR/bin:$PATH" CHRONICLE_SECRETS_DIR="$SECRETS" CHRONICLE_PERCONA_IMAGE="$IMAGE" \
    bash "$ROOT_DIR/docker/hetzner/restore-drill.sh" "$1" >"$2" 2>&1 || DRILL_STATUS=$?
  sed "s|^|    [$(basename "$2")] |" "$2"
}

# The stand-in model of docker/hetzner/compose.yml for one project: the shipped services and their
# shipped dependencies; postgres initialized as the source is; the others idle, backend's and
# traefik's healthchecks passing or failing as the case says.
docker compose -f "$ROOT_DIR/docker/hetzner/compose.yml" config --no-interpolate --format json >"$RUN_DIR/shipped.json"
write_model() { # <project> <backend healthy: true|false> <traefik healthy: true|false> [idle]
  python3 -I - "$RUN_DIR/shipped.json" "$RUN_DIR/$1.json" "$IMAGE" "$ROOT_DIR" "$SECRETS" "$2" "$3" "${4:-}" <<'PY'
import json, sys
shipped, out, image, root, secrets, backend_healthy, traefik_healthy, idle = sys.argv[1:9]
shipped_model = json.load(open(shipped))
shipped_services = shipped_model["services"]
if sorted(shipped_services) != ["backend", "crowdsec", "migrate", "postgres", "traefik"]:
    sys.exit(f"docker/hetzner/compose.yml has services {sorted(shipped_services)}; the stand-in model needs updating")
def check(healthy):
    return {"test": ["CMD", "true" if healthy == "true" else "false"], "interval": "1s", "timeout": "5s",
            "retries": 2, "start_period": "0s"}
services = {}
for name, shipped_service in shipped_services.items():
    service = {"image": image, "network_mode": "none", "restart": shipped_service.get("restart", "no"), "init": True}
    if shipped_service.get("depends_on"):
        service["depends_on"] = {dependency: {"condition": value["condition"]}
                                 for dependency, value in shipped_service["depends_on"].items()}
    if name == "postgres" and not idle:
        service.update({
            "init": False,
            "environment": {"POSTGRES_USER": "chronicle", "POSTGRES_DB": "chronicle",
                            "POSTGRES_PASSWORD_FILE": "/run/secrets/postgres_password", "PG_TDE_KEY_PROVIDER": "file"},
            "volumes": [
                f"{root}/docker/init-db-roles.sql:/docker-entrypoint-initdb.d/10-init-db-roles.sql:ro",
                f"{root}/docker/hetzner/postgres/set-app-role-password.sh:/docker-entrypoint-initdb.d/15-set-app-role-password.sh:ro",
                f"{root}/selfhost/database-app-role.sql:/etc/chronicle/database-app-role.sql:ro",
                f"{root}/docker/init-db-encryption.sh:/docker-entrypoint-initdb.d/20-init-db-encryption.sh:ro",
                f"{secrets}/chronicle-postgres-password:/run/secrets/postgres_password:ro",
                f"{secrets}/chronicle-postgres-app-password:/run/secrets/postgres_app_password:ro",
            ],
            "command": ["postgres", "-c", "password_encryption=scram-sha-256",
                        "-c", "shared_preload_libraries=pg_tde,pgaudit", "-c", "default_table_access_method=tde_heap"],
            "healthcheck": dict(shipped_service["healthcheck"], interval="1s", timeout="5s", retries=60, start_period="0s"),
        })
    elif name == "migrate":
        service["entrypoint"] = ["true"]
    else:
        service["entrypoint"] = ["sleep", "infinity"]
        service["healthcheck"] = check({"backend": backend_healthy, "traefik": traefik_healthy}.get(name, "true"))
    services[name] = service
json.dump({"name": shipped_model["name"], "services": services}, open(out, "w"), indent=2)
PY
}

new_project() { # <case> <backend healthy> <traefik healthy>: prints the project's name
  local project="hrp-${RUN_ID}-$1"
  printf '%s\n' "$project" >>"$RUN_DIR/projects"
  write_model "$project" "$2" "$3" || return 1
  printf '%s\n' "$project"
}
case_compose() { # <project> <compose argument...>
  local project="$1"
  shift
  "$REAL_DOCKER" compose -p "$project" -f "$RUN_DIR/$project.json" "$@"
}
case_sql() { # <project> <sql on stdin>: psql as chronicle on the project's chronicle
  case_compose "$1" exec -T postgres sh -euc '
    export PGPASSWORD="$(cat /run/secrets/postgres_password)"
    exec psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U chronicle -d chronicle
  '
}
running() { # <project> <service>: one of its containers runs
  [[ -n "$("$REAL_DOCKER" ps -q --filter "label=com.docker.compose.project=$1" \
    --filter "label=com.docker.compose.service=$2" --filter status=running)" ]]
}
application_tables() { # <project>
  case_sql "$1" <<<"SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e');"
}
run_logical() { # <project> <bundle> <log> [VARIABLE=value...]
  local project="$1" bundle="$2" log="$3"
  shift 3
  LOGICAL_STATUS=0
  env COMPOSE_PROJECT_NAME="$project" HRP_MODEL="$RUN_DIR/$project.json" HRP_CALLS="$RUN_DIR/$project.calls" \
    PATH="$RUN_DIR/bin:$PATH" CHRONICLE_RESTORE_READY_TIMEOUT=30 "$@" \
    bash "$ROOT_DIR/docker/hetzner/restore-logical.sh" "$bundle" >"$log" 2>&1 || LOGICAL_STATUS=$?
  sed "s|^|    [$(basename "$log")] |" "$log"
}
finish_project() { # <project>: removed now rather than at exit
  remove_compose_project "$1" -f "$RUN_DIR/$1.json" >/dev/null 2>&1 || fail "the Compose project $1 could not be removed"
  sed -i.bak "/^$1\$/d" "$RUN_DIR/projects" && /bin/rm -f -- "$RUN_DIR/projects.bak"
}
completed() { grep -q 'Chronicle restore completed from' "$1"; }

printf '\n=== privileges: the drilled database has the source'"'"'s privileges ===\n'
before="$(source_sql <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql")"
if grep '^function pg_stat_statements_reset(.*) ' <<<"$before" | grep -v 'chronicle_app=' >/dev/null &&
   grep '^relation audit r .*chronicle_app=a/' <<<"$before" >/dev/null &&
   grep '^relation devices r .*chronicle_admin=r/' <<<"$before" >/dev/null &&
   grep '^default chronicle public r ' <<<"$before" | grep 'chronicle_app=rwd/' >/dev/null &&
   grep '^relation pg_stat_statements v ' <<<"$before" | grep 'chronicle_app=rwd/' >/dev/null; then
  pass 'privileges: the source has the migrations'"'"' grants and revokes (audit, devices, pg_stat_statements_reset) and no default INSERT for chronicle_app, revoked before CREATE EXTENSION (its views grant chronicle_app rwd)'
else
  fail "privileges: the source's privileges are not what the case tests: $(tr '\n' ' ' <<<"$before")"
fi
make_bundle "$RUN_DIR/bundle"
run_drill "$RUN_DIR/bundle" "$RUN_DIR/drill.log" "$RUN_DIR/drilled.snapshot"
if (( DRILL_STATUS == 0 )) && grep -q 'isolated Chronicle restore drill passed' "$RUN_DIR/drill.log" &&
   grep -q 'extension members of the restored chronicle have the privileges the backup recorded' "$RUN_DIR/drill.log"; then
  pass 'privileges: the drill passed, the extension members checked against the bundle'"'"'s record'
else
  fail "privileges: the drill failed (exit $DRILL_STATUS)"
fi
after="$(cat "$RUN_DIR/drilled.snapshot" 2>/dev/null || true)"
if [[ -n "$after" && "$after" == "$before" ]]; then
  pass "privileges: the drilled database's privileges are the source's ($(wc -l <<<"$before" | tr -d ' ') rows, the default-privilege revoke included)"
else
  fail "privileges: the drilled database's privileges differ from the source's: $(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed -n '/^[<>]/p' | tr '\n' ' ')"
fi

# A: a healthy stack under compose.yml's own project name, chronicle-next, present through every
# logical case. Each case restores its own project B, chosen as an operator chooses one
# (COMPOSE_PROJECT_NAME); every action and check of restore-logical.sh must be on B, and A is never
# stopped, credited or inspected (project-a, after the last case).
# The name is the daemon's: runs of this test on one daemon take it one at a time, holding the
# container PROJECT_A_LOCK (container names are unique, so creating it is the lock) until their exit.
PROJECT_A_LOCK=hrp-chronicle-next-lock
for _ in $(seq 1 180); do
  if "$REAL_DOCKER" create --name "$PROJECT_A_LOCK" --label "hrp.run=$RUN_ID" --network none "$IMAGE" true >/dev/null 2>&1; then
    printf '%s\n' "$PROJECT_A_LOCK" >"$RUN_DIR/project-a.lock"
    break
  fi
  sleep 10
done
if [[ ! -e "$RUN_DIR/project-a.lock" ]]; then
  fail "another run of this test held $PROJECT_A_LOCK for 30 minutes"
  exit 1
fi
if [[ -n "$("$REAL_DOCKER" ps -aq --filter label=com.docker.compose.project=chronicle-next)" ]]; then
  fail 'a Compose project chronicle-next already exists on this Docker daemon; the logical cases need that name for project A and do not touch a project they did not create'
  exit 1
fi
printf '%s\n' chronicle-next >>"$RUN_DIR/projects"
write_model chronicle-next true true idle
case_compose chronicle-next up -d --wait >/dev/null 2>&1 || fail 'project-a: the healthy chronicle-next stand-in did not start'
project_a_state() {
  "$REAL_DOCKER" ps -aq --no-trunc --filter label=com.docker.compose.project=chronicle-next | sort |
    while IFS= read -r id; do
      "$REAL_DOCKER" inspect --format '{{.Id}} {{.State.Status}} {{.State.StartedAt}} {{with index .State "Health"}}{{.Status}}{{else}}-{{end}}' "$id"
    done
}
project_a_before="$(project_a_state)"

printf '\n=== logical-privileges: restore-logical.sh on a serving stack keeps the source'"'"'s privileges ===\n'
project="$(new_project privileges true true)"
case_compose "$project" up -d --wait >/dev/null 2>&1 || fail 'logical-privileges: the stand-in stack did not start'
run_logical "$project" "$RUN_DIR/bundle" "$RUN_DIR/logical-privileges.log"
if (( LOGICAL_STATUS == 0 )) && completed "$RUN_DIR/logical-privileges.log" &&
   grep -q 'extension members of the restored chronicle have the privileges the backup recorded' "$RUN_DIR/logical-privileges.log"; then
  pass 'logical-privileges: the restore completed, the extension members checked against the bundle'"'"'s record'
else
  fail "logical-privileges: the restore failed (exit $LOGICAL_STATUS)"
fi
after="$(case_sql "$project" <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql" 2>&1 || true)"
if [[ -n "$after" && "$after" == "$before" ]]; then
  pass "logical-privileges: the restored database's privileges are the source's ($(wc -l <<<"$before" | tr -d ' ') rows, the default-privilege revoke included)"
else
  fail "logical-privileges: the restored database's privileges differ from the source's: $(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed -n '/^[<>]/p' | tr '\n' ' ')"
fi
if running "$project" backend && running "$project" traefik; then
  pass 'logical-privileges: backend and traefik run after the restore'
else
  fail 'logical-privileges: backend or traefik is not running after the restore'
fi
finish_project "$project"

printf '\n=== logical-stop-fails: a failed stop of the writer is refused before the load ===\n'
project="$(new_project stop-fails true true)"
case_compose "$project" up -d --wait >/dev/null 2>&1 || fail 'logical-stop-fails: the stand-in stack did not start'
run_logical "$project" "$RUN_DIR/bundle" "$RUN_DIR/logical-stop-fails.log" HRP_STOP=fail
if (( LOGICAL_STATUS != 0 )) && ! completed "$RUN_DIR/logical-stop-fails.log"; then
  pass 'logical-stop-fails: refused, no completion reported'
else
  fail "logical-stop-fails: the restore went on past a failed stop (exit $LOGICAL_STATUS)"
fi
if [[ "$(application_tables "$project" 2>&1)" == 0 ]]; then
  pass 'logical-stop-fails: the dump was not loaded'
else
  fail 'logical-stop-fails: the dump was loaded although the stop failed'
fi
finish_project "$project"

printf '\n=== logical-stop-leaves-writer: a stop that leaves the backend running is refused before the load ===\n'
project="$(new_project stop-leaves-writer true true)"
case_compose "$project" up -d --wait >/dev/null 2>&1 || fail 'logical-stop-leaves-writer: the stand-in stack did not start'
run_logical "$project" "$RUN_DIR/bundle" "$RUN_DIR/logical-stop-leaves-writer.log" HRP_STOP=noop
if (( LOGICAL_STATUS != 0 )) && ! completed "$RUN_DIR/logical-stop-leaves-writer.log" &&
   grep -q 'backend' "$RUN_DIR/logical-stop-leaves-writer.log"; then
  pass 'logical-stop-leaves-writer: refused naming the backend, no completion reported'
else
  fail "logical-stop-leaves-writer: the restore went on with the backend running (exit $LOGICAL_STATUS)"
fi
if [[ "$(application_tables "$project" 2>&1)" == 0 ]]; then
  pass 'logical-stop-leaves-writer: the dump was not loaded'
else
  fail 'logical-stop-leaves-writer: the dump was loaded while the backend ran'
fi
finish_project "$project"

printf '\n=== logical-ingress-never-ready: no completion while traefik is not healthy ===\n'
project="$(new_project ingress-never-ready true false)"
run_logical "$project" "$RUN_DIR/bundle" "$RUN_DIR/logical-ingress-never-ready.log"
if (( LOGICAL_STATUS != 0 )) && ! completed "$RUN_DIR/logical-ingress-never-ready.log" &&
   grep -q 'traefik' "$RUN_DIR/logical-ingress-never-ready.log"; then
  pass 'logical-ingress-never-ready: failed naming traefik, no completion reported'
else
  fail "logical-ingress-never-ready: completion reported or traefik not named (exit $LOGICAL_STATUS)"
fi
finish_project "$project"

printf '\n=== logical-backend-never-ready: no completion while the backend is not healthy ===\n'
project="$(new_project backend-never-ready false true)"
run_logical "$project" "$RUN_DIR/bundle" "$RUN_DIR/logical-backend-never-ready.log"
if (( LOGICAL_STATUS != 0 )) && ! completed "$RUN_DIR/logical-backend-never-ready.log"; then
  pass 'logical-backend-never-ready: failed, no completion reported'
else
  fail "logical-backend-never-ready: completion reported (exit $LOGICAL_STATUS)"
fi
finish_project "$project"

printf '\n=== missing-role: a bundle granting to a role the drill'"'"'s cluster lacks is refused ===\n'
source_sql >/dev/null <<<'CREATE ROLE hrp_gone NOLOGIN; GRANT SELECT ON studies TO hrp_gone;'
make_bundle "$RUN_DIR/bundle-missing-role"
run_drill "$RUN_DIR/bundle-missing-role" "$RUN_DIR/drill-missing-role.log" "$RUN_DIR/missing-role.snapshot"
if (( DRILL_STATUS != 0 )) && grep -q 'role(s) hrp_gone, which this PostgreSQL cluster does not have' "$RUN_DIR/drill-missing-role.log"; then
  pass 'missing-role: the drill refuses, naming the role'
else
  fail "missing-role: the drill did not refuse on the missing role (exit $DRILL_STATUS)"
fi
if ! grep '^relation studies ' "$RUN_DIR/missing-role.snapshot" >/dev/null 2>&1; then
  pass 'missing-role: nothing was restored'
else
  fail 'missing-role: the refused drill restored the dump'
fi

printf '\n=== logical-missing-role: restore-logical.sh refuses a missing grantee before stopping anything ===\n'
project="$(new_project missing-role true true)"
case_compose "$project" up -d --wait >/dev/null 2>&1 || fail 'logical-missing-role: the stand-in stack did not start'
run_logical "$project" "$RUN_DIR/bundle-missing-role" "$RUN_DIR/logical-missing-role.log"
if (( LOGICAL_STATUS != 0 )) && grep -q 'role(s) hrp_gone, which this PostgreSQL cluster does not have' "$RUN_DIR/logical-missing-role.log"; then
  pass 'logical-missing-role: refused, naming the role'
else
  fail "logical-missing-role: not refused on the missing role (exit $LOGICAL_STATUS)"
fi
if running "$project" backend && running "$project" traefik && ! grep -q '^compose .* stop' "$RUN_DIR/$project.calls"; then
  pass 'logical-missing-role: no service was stopped (backend and traefik still run)'
else
  fail "logical-missing-role: services were stopped before the refusal: $(grep '^compose .* stop' "$RUN_DIR/$project.calls" | tr '\n' ' ')"
fi
if [[ "$(application_tables "$project" 2>&1)" == 0 ]]; then
  pass 'logical-missing-role: nothing was restored'
else
  fail 'logical-missing-role: the refused restore loaded the dump'
fi
finish_project "$project"

# Review 2A-r4 (extension members' privileges): the revoke of the default INSERT after CREATE
# EXTENSION instead of before it. The dump is the same; only the bundle's record tells them apart.
printf '\n=== extension-after: the default INSERT revoked after CREATE EXTENSION ===\n'
if ! source_sql >/dev/null <<'SQL'
REVOKE SELECT ON studies FROM hrp_gone; DROP ROLE hrp_gone;
DROP EXTENSION pg_stat_statements;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT INSERT ON TABLES TO chronicle_app;
CREATE EXTENSION pg_stat_statements;
REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM PUBLIC, chronicle_app, chronicle_admin, chronicle;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE INSERT ON TABLES FROM chronicle_app;
SQL
then
  fail 'extension-after: reshaping the source failed'
fi
before="$(source_sql <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql")"
if grep '^relation pg_stat_statements v ' <<<"$before" | grep 'chronicle_app=arwd/' >/dev/null &&
   grep '^default chronicle public r ' <<<"$before" | grep 'chronicle_app=rwd/' >/dev/null; then
  pass 'extension-after: the source'"'"'s pg_stat_statements views grant chronicle_app arwd, its default for new tables rwd'
else
  fail "extension-after: the source is not the shape the case tests: $(grep -e '^relation pg_stat_statements' -e '^default ' <<<"$before" | tr '\n' ' ')"
fi
make_bundle "$RUN_DIR/bundle-after"
run_drill "$RUN_DIR/bundle-after" "$RUN_DIR/drill-after.log" "$RUN_DIR/drilled-after.snapshot"
after="$(cat "$RUN_DIR/drilled-after.snapshot" 2>/dev/null || true)"
if (( DRILL_STATUS == 0 )) && [[ -n "$after" && "$after" == "$before" ]]; then
  pass "extension-after: the drill passed and the drilled database's privileges are the source's, the views' arwd included ($(wc -l <<<"$before" | tr -d ' ') rows)"
else
  fail "extension-after: the drill failed (exit $DRILL_STATUS) or its privileges differ from the source's: $(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed -n '/^[<>]/p' | tr '\n' ' ')"
fi
project="$(new_project ext-after true true)"
case_compose "$project" up -d --wait >/dev/null 2>&1 || fail 'extension-after: the stand-in stack did not start'
run_logical "$project" "$RUN_DIR/bundle-after" "$RUN_DIR/logical-after.log"
after="$(case_sql "$project" <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql" 2>&1 || true)"
if (( LOGICAL_STATUS == 0 )) && completed "$RUN_DIR/logical-after.log" && [[ -n "$after" && "$after" == "$before" ]]; then
  pass 'extension-after: restore-logical.sh completed and the restored privileges are the source'"'"'s, the views'"'"' arwd included'
else
  fail "extension-after: restore-logical.sh failed (exit $LOGICAL_STATUS) or its privileges differ from the source's: $(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed -n '/^[<>]/p' | tr '\n' ' ')"
fi
finish_project "$project"

printf '\n=== extension-unrecorded: a bundle without the record is restored, with a warning ===\n'
make_bundle "$RUN_DIR/bundle-unrecorded" unrecorded
run_drill "$RUN_DIR/bundle-unrecorded" "$RUN_DIR/drill-unrecorded.log" "$RUN_DIR/drilled-unrecorded.snapshot"
if (( DRILL_STATUS == 0 )) && grep -q 'carries no record of its extension members' "$RUN_DIR/drill-unrecorded.log" &&
   grep '^relation pg_stat_statements v ' "$RUN_DIR/drilled-unrecorded.snapshot" | grep 'chronicle_app=rwd/' >/dev/null; then
  pass 'extension-unrecorded: the drill passed with the warning, the views getting the target'"'"'s default rwd'
else
  fail "extension-unrecorded: the drill of a bundle without the record did not pass with the warning (exit $DRILL_STATUS)"
fi

printf '\n=== project-a: the healthy chronicle-next stack beside the restored projects was never touched ===\n'
project_a_after="$(project_a_state)"
if [[ "$(wc -l <<<"$project_a_before" | tr -d ' ')" == 5 ]] && [[ "$(grep -c ' running .* healthy$' <<<"$project_a_before")" == 4 ]] &&
   [[ "$project_a_after" == "$project_a_before" ]]; then
  pass 'project-a: its 5 containers (4 running healthy, migrate exited) are the same, never stopped or restarted'
else
  fail "project-a: its containers changed: before [$(tr '\n' ' ' <<<"$project_a_before")] after [$(tr '\n' ' ' <<<"$project_a_after")]"
fi
cut -c1-12 <<<"$project_a_before" >"$RUN_DIR/project-a.ids"
printf 'chronicle-next\n' >>"$RUN_DIR/project-a.ids"
project_a_named="$(cat "$RUN_DIR"/hrp-*.calls | grep -F -f "$RUN_DIR/project-a.ids")" || true
if [[ -z "$project_a_named" ]]; then
  pass 'project-a: no podman call of any logical case named its project or one of its containers'
else
  fail "project-a: restore-logical.sh acted on or inspected project A: $(tr '\n' ' ' <<<"$project_a_named")"
fi
finish_project chronicle-next

printf '\n'
if (( failures > 0 )); then
  printf 'hetzner restore privileges test failed: %d check(s)\n' "$failures"
  exit 1
fi
printf 'hetzner restore privileges test passed\n'
