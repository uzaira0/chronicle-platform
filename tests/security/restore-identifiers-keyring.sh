#!/usr/bin/env bash
# docker/restore-chronicle.sh replaces only the database it names (identifiers), and keeps the TDE
# key material other databases of the same cluster use (keyring).
#
#   identifiers  The deployment's database is Study_A, owned by role Chronicle_Owner. The cluster
#                also holds an idle database study_a and a role chronicle_owner: the spellings an
#                unquoted identifier folds to. After the restore study_a still holds its own row,
#                Study_A holds the backup's rows and Study_A is owned by Chronicle_Owner. Its backup
#                holds a database ACL in the quoted name, a database-wide default privilege and a
#                default scoped to a schema the dump creates; the restored Study_A has them all.
#   keyring      Database chronicle_kr is restored while two encrypted (tde_heap) sibling databases
#                created after the backup use file-provider keys in the same keyring directory: one
#                key added to the shared chronicle-keyring.per, one in its own file. After the
#                restore and a PostgreSQL restart both siblings are readable. Then three variants of
#                the backup's principal key against the live keyring:
#                  conflict-refused   the live key of that name differs from the backup's and another
#                                     database uses it: the restore refuses and changes nothing
#                  conflict-replaced  the same, with no other database using it (the target's own
#                                     key, as on a freshly initialized volume): the restore installs
#                                     the backup's key in place of that one record
#                  concurrent-append  the live keyring lacks the key, and a second writer of it holds
#                                     the keyring lock as the restore installs it and appends its
#                                     own: the install waits, sees the name taken and refuses
#                                     before the DROP; one record of that name remains
#                  missing-appended   the live keyring lacks the key: the restore adds it
#   keyswap      Review 2A-r2 item 8. The backup of chronicle_ks is restored onto a fresh volume of the
#                same deployment, whose own chronicle-principal-key differs from the backup's and is
#                used only by the live chronicle_ks; two encrypted siblings use other keys. Each
#                variant starts from such a fresh volume of its own:
#                  term-at-drop       a SIGTERM reaches the restore as it issues the DROP
#                  drop-refused       a prepared transaction in chronicle_ks makes the DROP fail
#                each leaves the old chronicle_ks readable (after a PostgreSQL restart) with the
#                keyring unchanged;
#                  conflict-running   a sibling uses the live key too, postgres runs: the restore
#                                     refuses before any service stops (postgres not restarted) and
#                                     says everything is as it was
#                  conflict-stopped   the same with postgres stopped beforehand: the restore starts
#                                     postgres alone for its checks, refuses before any service
#                                     stops, and stops postgres again, saying so
#                  complete           without the conflict the restore replaces the key and runs
#                                     every database step
#                and the siblings stay readable throughout.
#   fence        Review 2A-r2 item 12. A restore of chronicle_fe is interrupted (SIGTERM) as step 3
#                stops the services, its config already installed: its record is there (written
#                before the first change). A rerun is interrupted after the dump loaded, as its
#                one-shot Flyway run starts: the record keeps the first run's STARTED and names the
#                phase; a run for another database is refused on it. Its restore-in-progress record is in
#                the project's record folder, and scripts/deploy.sh --rollback from a second checkout
#                (the same daemon, project and record root, a recorded rollback target) refuses on it
#                without touching the stack. A rerun of the restore proceeds, runs every database
#                step and, stopping at the shimmed application startup, keeps the record. A rerun in
#                the shim's serving mode (RIK_SERVING=1, below) passes step 10 and removes it.
#   hba          A backup taken while the host's postgres-ssl/pg_hba-ssl.conf and postgresql-ssl.conf
#                were the output of the pre-2026-12 init-postgres-ssl.sh (no local rule, no
#                replication rule) is restored with its config (step 2 confirmed). The host then has
#                the checkout's two files, not the archived ones. Last, a restore onto a fresh host
#                (no postgres container, no volumes, no TLS material, so no ca.key) serves over TLS
#                with the restored ca.crt (the replica streaming over TLS, a verify-full login to
#                host postgres as the backend makes it), and the first init-postgres-ssl.sh --renew
#                after it needs no manual step.
#   legacy       Review 2A-r2 item 10: v2 bundles, as the published release (origin/main 07b90c19)
#                writes them: made from this run's v3 bundles by dropping the manifest's deployment
#                block, setting schema_version 2 there and in the deployment-evidence manifest, and
#                adding postgres-ssl/ca/ca.key to the config archive (that writer archived
#                postgres-ssl/ whole but server.key), with the checksums recomputed. Two deployments
#                with the same names (chronicle/chronicle) and the same backup key, each with its own
#                TDE key and Flyway history:
#                  verify       backup-chronicle.sh --verify refuses a v2 bundle, naming the restore
#                  other        the other deployment's v2 bundle is refused before anything changes
#                  no-live      with the target's postgres stopped, its own v2 bundle is refused, and
#                               nothing is started
#                  unconfirmed  its own v2 bundle, which a clone's would equal in every respect, is
#                               refused until CHRONICLE_RESTORE_V2_CONFIRM names its sha256
#                  term-create  its own v2 bundle, interrupted after the DROP and before CREATE
#                  term-created DATABASE, or right after it: the record binds the v2 proof to the
#                               bundle's digest with the phase, and the same bundle run again
#                               resumes on that proof and restores (review 2A-r3 item 4)
#                  live         its own v2 bundle is restored (LEGACY_V2_RESTORE), ca.key not installed
#   legacy-vault The legacy case's other and live, for two deployments whose principal keys are in
#                HashiCorp Vault (PG_TDE_KEY_PROVIDER=vault, provider chronicle-vault). With Vault
#                custody there is no keyring record to compare, so a v2 bundle is told from another
#                deployment's by its dump and Flyway history: the other deployment's bundle (same
#                database, role, key and provider names) is refused before anything changes, and the
#                target's own is restored, its key set again from Vault and its tables readable. Each
#                deployment's Vault is the pinned image (docker-compose.traefik.yml) in dev mode in a
#                Compose project of its own, as an external Vault is: the restore stops and starts the
#                deployment, never its Vault. A clone of the target (its bundle taken of a copy of the
#                target's database, with a row the target never had: the same names, the same key in
#                the same Vault, the same Flyway history) matches the live database exactly as the
#                target's own bundle does; it is refused before anything changes until
#                CHRONICLE_RESTORE_V2_CONFIRM names its sha256, and the target's own bundle's digest
#                does not admit it.
#   privileges   chronicle_pv's tables are granted to the runtime roles by the default privileges of
#                init-db-roles.sql, which is then run again to revoke what it revokes (audit, the
#                participant token key); pg_stat_statements is installed and its reset revoked as
#                V17 does; the database has privileges of its own (no CONNECT for PUBLIC). Every public relation's ACL, the default ACLs, the schema ACL and the
#                database ACL are taken before the backup; after a restore that reports Recovery
#                Complete they are the same, chronicle_app reads studies and is denied audit. A backup
#                granting to a role the cluster has since dropped is refused, naming the role, before
#                anything changes: no config file replaced (step 2 confirmed), no service stopped, no
#                record; with postgres stopped beforehand, it is started alone for the check and
#                stopped again. A backup granting a monitoring role EXECUTE on
#                pg_stat_statements_reset, restored where chronicle_app has since become a member of
#                that role, is refused before anything changes (an effective privilege the
#                statements alone do not show).
#   target       Review 2A-r4 finding 1: the restore's shell carries CHRONICLE_TDE_CONTAINER naming
#                another project's postgres container (and CHRONICLE_TDE_KEY_ONLY=true); the TDE key
#                setup and the full migration still act on the container step 3 started for this
#                project, and the other container is never exec'd into or started. Review 2A-r4
#                finding 2: with the project's postgres stopped, the restore starts that one (found
#                by its Compose labels) and not the other project's; with the project's postgres
#                container gone (its volume kept) and its name chronicle-postgres held by a stopped
#                container of another project, the restore refuses before anything changes, naming
#                that container, which is never started. Review 2A-r4 finding 3: another party
#                creates a database of exactly the name of the restore's privilege-rehearsal scratch
#                database just before the restore does; the restore takes another name and that
#                database survives the restore with its contents.
#   extacl       chronicle_xe's pg_stat_statements views keep the privileges the source gave them,
#                in both orders of the source's steps (hetzner-restore-privileges.sh's fixture):
#                created under init-db-roles.sql's default privileges (chronicle_app arwd on new
#                tables) and the default INSERT revoked afterwards, so the views grant arwd; and
#                the default revoked first, so they grant rwd. pg_dump writes the same for both
#                (a member's privileges only relative to its creation-time ones), so the bundle
#                records them and the restore sets them. A bundle without that record (written
#                before backups recorded it) is still restored, with a warning, its views getting
#                what the target's default privileges give.
#
# "Verified completed" is restore-chronicle.sh's own definition: step 10 passes (every service
# healthy, the replica streaming, and the encryption, TDE key and restored-data checks on the
# restored database). This test has no application services, so in serving mode the shim answers
# for them: `docker inspect` reports every application container healthy. The replica is real: the
# full `up -d` of step 9 starts the shipped postgres-replica service of this run (its environment,
# mounts and bootstrap as shipped), and step 10 checks it as it would on a host: its health, the
# primary's pg_stat_replication and a query run in the replica container with that container's own
# environment. The database checks of step 10 run on the real restored database.
# How: the shipped postgres service (docker-compose.traefik.yml + docker-compose.production.yml,
# the pinned Percona image with pg_tde and the file key provider, the shipped first-start scripts)
# runs on real Docker in this run's own Compose project, network and volumes, with synthetic TLS
# material and passwords; each case's project is removed before the next starts and every one again
# on exit, pass or fail, by remove_compose_project (tests/security/lib/selfhost-python.sh), and
# anything left fails the run. backup-chronicle.sh --full and restore-chronicle.sh run unmodified
# from a copy of docker/, with a docker shim first on PATH that
#   - points the scripts' fixed container names at this run: chronicle-postgres is this run's
#     postgres container, and each other Chronicle container name gets this run's project as a
#     prefix (no such container exists, so no other deployment's containers are ever inspected);
#   - answers `docker compose`: config prints this run's project name, down stops and
#     `up -d postgres` starts this run's postgres container (creating it when the project has none), run and stop succeed without doing
#     anything (the Flyway runner and the application services are not part of this test), and a
#     full `up -d` fails;
#   - with RIK_TERM_AT=drop, sends the restore a SIGTERM instead of running the psql that would
#     DROP its database (the statement never reaches PostgreSQL), as an operator's interrupt would
#     arrive at that moment; RIK_TERM_AT=create, the same instead of the CREATE DATABASE that
#     follows the DROP; RIK_TERM_AT=created, right after that CREATE DATABASE has run;
#     RIK_TERM_AT=down, instead of the `docker compose down` of step 3; with RIK_TERM_AT=migrate, the same instead of the one-shot Flyway run;
#   - with RIK_SERVING=1, stands in for the application services and starts this run's shipped
#     postgres-replica service on the full `up -d` (see "fence").
# A restore that gets through every database step therefore ends at step 9 with "Full application
# startup failed"; the test requires that line and then checks the databases itself.
#
# Changes from the shipped postgres service, naming only this run: the container, network and volume
# names carry the run's project; every bind mount, pg_hba-ssl.conf included, is the shipped one
# pointed at this run's copy of docker/, so the restore runs under the shipped pg_hba rules and
# after every shipped first-start script.
#
# Usage: restore-identifiers-keyring.sh [identifiers|keyring|keyswap|fence|hba|legacy|legacy-vault|privileges|target|extacl|all]   (default all)
# Needs Docker, jq, openssl and python3. Exits 2 when a prerequisite is missing.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
RUN_PARENT="${RESTORE_IDENTIFIERS_KEYRING_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/restore-identifiers-keyring}"
HEALTH_TIMEOUT="${RESTORE_IDENTIFIERS_KEYRING_TIMEOUT:-300}"
CASES="${1:-all}"
case "$CASES" in
  identifiers|keyring|keyswap|fence|hba|legacy|legacy-vault|privileges|target|extacl|all) ;;
  *) printf 'usage: %s [identifiers|keyring|keyswap|fence|hba|legacy|legacy-vault|privileges|target|extacl|all]\n' "$0" >&2; exit 2 ;;
esac

[[ "$RUN_PARENT" == /* ]] || { printf 'test run parent must be absolute\n' >&2; exit 2; }
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    printf 'test run parent must not use a system temporary directory\n' >&2
    exit 2
    ;;
esac
for tool in docker jq openssl python3; do
  command -v "$tool" >/dev/null || { printf 'missing tool: %s\n' "$tool" >&2; exit 2; }
done
REAL_DOCKER="$(command -v docker)"

umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
RUN_ID="$(basename "$RUN_DIR" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9')"
PROJECTS=()
# shellcheck source=tests/security/lib/selfhost-python.sh
source "$ROOT_DIR/tests/security/lib/selfhost-python.sh"
# shellcheck source=tests/security/lib/fixture-pki.sh
source "$ROOT_DIR/tests/security/lib/fixture-pki.sh"
# A Compose project of this run, removed from the Docker daemon for good by remove_compose_project:
# its containers, networks, named and anonymous volumes, a container attached to its network from
# outside Compose, and the deploy-state-root marker volume. With the real docker first on PATH,
# whatever PATH the caller has. Fails when anything of it is left.
remove_run_project() { # <project>
  PATH="$(dirname "$REAL_DOCKER"):$PATH" remove_compose_project "$1" \
    --env-file "$RUN_DIR/$1/docker/.env.restoretest" -f "$RUN_DIR/$1/compose.json" >/dev/null
}

# Pass or fail, every Compose project this run started is removed; anything left fails the run.
cleanup() {
  local status=$? project
  for project in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
    if ! remove_run_project "$project"; then
      printf 'FAIL: the run left Docker objects of Compose project %s\n' "$project"
      status=1
    fi
  done
  /bin/rm -rf -- "${RUN_DIR:?}"
  exit "$status"
}
trap cleanup EXIT

failures=0
fail() { printf 'FAIL: %s\n' "$*"; failures=$((failures + 1)); }
pass() { printf 'PASS: %s\n' "$*"; }

# GNU coreutils first where Homebrew provides them (backup-chronicle.sh uses `mv -T`).
GNUBIN=/opt/homebrew/opt/coreutils/libexec/gnubin
BASE_PATH="$PATH"
[[ ! -d "$GNUBIN" ]] || BASE_PATH="$GNUBIN:$PATH"

# The docker shim (see the header).
/bin/mkdir -p "$RUN_DIR/bin" "$RUN_DIR/tmp"
cat >"$RUN_DIR/bin/docker" <<'SHIM'
#!/usr/bin/env bash
set -euo pipefail
# Every docker command the restore runs, as it ran it, one per line (RIK_DOCKER_LOG).
[[ -z "${RIK_DOCKER_LOG:-}" ]] || printf '%s\n' "$*" >>"$RIK_DOCKER_LOG"
real="${RIK_REAL_DOCKER:?}"
project="${RIK_PROJECT:?}"
postgres="${project}-postgres"
map() {
  case "$1" in
    chronicle-postgres) printf '%s\n' "$postgres" ;;
    chronicle-postgres-replica|chronicle-backend|chronicle-frontend|chronicle-preprocessing-frontend|edge-traefik|\
    chronicle-docker-proxy|chronicle-crowdsec|chronicle-apk-download|chronicle-victoria-metrics|\
    chronicle-victoria-metrics-credential-reloader|chronicle-victoria-logs|chronicle-fluent-bit|chronicle-grafana|\
    chronicle-keycloak-postgres|chronicle-keycloak|chronicle-vault)
      printf '%s-%s\n' "$project" "$1" ;;
    name=^/*\$)
      local inner="${1#name=^/}"
      printf 'name=^/%s$\n' "$(map "${inner%\$}")" ;;
    *) printf '%s\n' "$1" ;;
  esac
}
# The arguments with each container name mapped. For `exec` only the container is: the command it
# runs is passed as given, as Docker does (an argument that happens to equal a production container
# name, such as the Vault provider name chronicle-vault, is not a container).
map_args() {
  local arg container_seen=false
  mapped=()
  if [[ "${1:-}" != exec ]]; then
    for arg in "$@"; do mapped+=("$(map "$arg")"); done
    return
  fi
  mapped=(exec)
  shift
  while (($#)); do
    if [[ "$container_seen" == true ]]; then
      mapped+=("$1")
    else
      case "$1" in
        -u|--user|-e|--env|-w|--workdir|--env-file) mapped+=("$1" "$2"); shift ;;
        -*) mapped+=("$1") ;;
        *) mapped+=("$(map "$1")"); container_seen=true ;;
      esac
    fi
    shift
  done
}
# SIGTERM to the restore itself: the outermost ancestor running restore-chronicle.sh.
signal_restore() {
  local target="$PPID" parent
  while parent="$(ps -o ppid= -p "$target" | tr -d ' ')" &&
        ps -o args= -p "$parent" | grep 'restore-chronicle\.sh' >/dev/null; do
    target="$parent"
  done
  printf '%s\n' "$target" >"${RIK_STATE:?}/signalled"
  kill -TERM "$target"
}
# RIK_KEYRING_SQL_RACE=1: once the restore has checked who uses the live key it is about to replace
# (as it creates its control database for the replacement or, with no such step, as it starts the
# replacement), another session gives that key to a new database sib_race through pg_tde's SQL
# functions, as migrate-tde.sh or an operator would, and writes a row encrypted under it; the
# outcome (assigned | failed) goes to $RIK_STATE/sql-raced.
if [[ "${RIK_KEYRING_SQL_RACE:-}" == 1 && "${1:-}" == exec && ! -e "${RIK_STATE:?}/sql-raced" ]]; then
  trigger=false
  input=""
  if [[ " $* " == *' chronicle-keyring-install '* && " $* " == *' replace '* ]]; then
    trigger=true
  elif [[ " $* " == *' -i '* && " $* " == *' psql '* && " $* " == *' control='* ]]; then
    input="$(mktemp "${RIK_STATE:?}/stdin.XXXXXX")"
    cat >"$input"
    ! grep -q 'CREATE DATABASE :"control"' "$input" || trigger=true
  fi
  if [[ "$trigger" == true ]]; then
    # shellcheck disable=SC2016 # expanded by the container's shell
    if { printf 'CREATE DATABASE sib_race;\n\\c sib_race\n'; cat <<'SQL'; } |
CREATE EXTENSION pg_tde;
SELECT pg_tde_add_database_key_provider_file('race-file', '/var/lib/postgresql/tde-keyring/chronicle-keyring.per');
SELECT pg_tde_set_key_using_database_key_provider('chronicle-principal-key', 'race-file');
CREATE TABLE sibling_rows (note text) USING tde_heap;
INSERT INTO sibling_rows VALUES ('sib_race row');
SQL
        "$real" exec -i "$postgres" sh -euc 'export PGPASSWORD="$POSTGRES_PASSWORD"
          exec psql -X -v ON_ERROR_STOP=1 -q -h 127.0.0.1 -U "$1" -d postgres' race "${RIK_ROLE:?}" >/dev/null 2>&1; then
      printf 'assigned\n' >"$RIK_STATE/sql-raced"
    else
      printf 'failed\n' >"$RIK_STATE/sql-raced"
    fi
  fi
  if [[ -n "$input" ]]; then
    map_args "$@"
    status=0
    "$real" "${mapped[@]}" <"$input" || status=$?
    rm -f -- "$input"
    exit "$status"
  fi
fi
# RIK_REHEARSAL_COLLIDE=1: as the restore creates its first privilege-rehearsal scratch database,
# another party creates a database of exactly that name first, holding a table rehearsal_sentinel
# (the name goes to $RIK_STATE/rehearsal-collided); the restore's CREATE then runs as it was sent.
if [[ "${RIK_REHEARSAL_COLLIDE:-}" == 1 && "${1:-}" == exec && " $* " == *' -i '* && " $* " == *' psql '* &&
      " $* " == *' rehearsal='* && ! -e "${RIK_STATE:?}/rehearsal-collided" ]]; then
  input="$(mktemp "${RIK_STATE:?}/stdin.XXXXXX")"
  cat >"$input"
  if grep -q 'CREATE DATABASE :"rehearsal"' "$input"; then
    name="" user=""
    previous=""
    for argument in "$@"; do
      [[ "$argument" != rehearsal=* ]] || name="${argument#rehearsal=}"
      [[ "$previous" != -U ]] || user="$argument"
      previous="$argument"
    done
    # shellcheck disable=SC2016 # expanded by the container's shell
    "$real" exec "$postgres" sh -euc 'export PGPASSWORD="$POSTGRES_PASSWORD"
      psql -X -v ON_ERROR_STOP=1 -q -h 127.0.0.1 -U "$1" -d postgres -c "CREATE DATABASE \"$2\""
      psql -X -v ON_ERROR_STOP=1 -q -h 127.0.0.1 -U "$1" -d "$2" \
        -c "CREATE TABLE rehearsal_sentinel (note text) USING heap; INSERT INTO rehearsal_sentinel VALUES ('"'"'not the restore'"'"''"'"'s'"'"')"' \
      collide "$user" "$name" >/dev/null
    printf '%s\n' "$name" >"$RIK_STATE/rehearsal-collided"
  fi
  map_args "$@"
  status=0
  "$real" "${mapped[@]}" <"$input" || status=$?
  rm -f -- "$input"
  exit "$status"
fi
if [[ "${RIK_TERM_AT:-}" =~ ^(drop|create|created)$ && "${1:-}" == exec && " $* " == *' -i '* && " $* " == *' psql '* ]]; then
  input="$(mktemp "${RIK_STATE:?}/stdin.XXXXXX")"
  cat >"$input"
  # The target's own DROP and CREATE (restore-chronicle.sh names it :"target"; the privilege
  # rehearsal's scratch database is :"rehearsal").
  if { [[ "$RIK_TERM_AT" == drop ]] && grep -q 'DROP DATABASE IF EXISTS :"target"' "$input"; } ||
     { [[ "$RIK_TERM_AT" == create ]] && grep -q 'CREATE DATABASE :"target"' "$input"; }; then
    rm -f -- "$input"
    signal_restore
    exit 143
  fi
  map_args "$@"
  status=0
  "$real" "${mapped[@]}" <"$input" || status=$?
  if [[ "$RIK_TERM_AT" == created ]] && (( status == 0 )) && grep -q 'CREATE DATABASE :"target"' "$input"; then
    rm -f -- "$input"
    signal_restore
    exit 143
  fi
  rm -f -- "$input"
  exit "$status"
fi
# RIK_KEYRING_RACE=1: as the restore runs its keyring install in the postgres container, a second
# writer of the same key takes the keyring lock there first (restore-chronicle.sh
# TDE_KEYRING_LOCK, a flock in the tde-keyring volume) and, six seconds later, appends its own
# record named chronicle-principal-key, then releases it; the install runs once the second writer
# holds the lock.
if [[ "${RIK_KEYRING_RACE:-}" == 1 && "${1:-}" == exec && " $* " == *' chronicle-keyring-install '* ]]; then
  dir=/var/lib/postgresql/tde-keyring
  # shellcheck disable=SC2016 # expanded by the container's shell
  "$real" exec -d -u postgres "$postgres" flock -x "$dir/.chronicle-keyring.lock" sh -euc '
    touch "$1/.race-held"
    sleep 6
    { printf %s chronicle-principal-key; head -c 233 /dev/zero; head -c 32 /dev/urandom; printf "\040\000\000\000"; } \
      >>"$1/chronicle-keyring.per"
    rm -f "$1/.race-held"' race-writer "$dir"
  for _ in $(seq 1 50); do
    "$real" exec -u postgres "$postgres" test -e "$dir/.race-held" && break
    sleep 0.2
  done
  printf 'race\n' >"${RIK_STATE:?}/raced"
fi
if [[ "${RIK_SERVING:-}" == 1 ]]; then
  case "${1:-} ${2:-}" in
    "inspect chronicle-backend"|"inspect chronicle-frontend"|\
    "inspect chronicle-preprocessing-frontend"|"inspect edge-traefik"|"inspect chronicle-docker-proxy"|\
    "inspect chronicle-crowdsec"|"inspect chronicle-apk-download"|"inspect chronicle-victoria-metrics"|\
    "inspect chronicle-victoria-metrics-credential-reloader"|"inspect chronicle-victoria-logs"|\
    "inspect chronicle-fluent-bit"|"inspect chronicle-grafana")
      printf 'healthy\n'
      exit 0
      ;;
  esac
fi
if [[ "${1:-}" == compose ]]; then
  shift
  while (($#)); do
    case "$1" in
      -p|--project-name|-f|--file|--env-file) shift 2 ;;
      *) break ;;
    esac
  done
  sub="${1:-}"
  shift || true
  case "$sub" in
    config) printf 'name: %s\n' "$project" ;;
    down)
      if [[ "${RIK_TERM_AT:-}" == down ]]; then
        signal_restore
        exit 143
      fi
      # compose down of a project with no containers (a fresh host) succeeds
      if "$real" container inspect "$postgres" >/dev/null 2>&1; then "$real" stop "$postgres" >/dev/null; fi ;;
    up)
      if [[ " $* " == *" postgres "* ]]; then
        "$real" start "$postgres" >/dev/null 2>&1 ||
          "$real" compose -p "$project" -f "${RIK_COMPOSE_FILE:?}" --env-file "${RIK_ENV_FILE:?}" up -d postgres >/dev/null 2>&1
      elif [[ "${RIK_SERVING:-}" == 1 ]]; then
        "$real" compose -p "$project" -f "${RIK_COMPOSE_FILE:?}" --env-file "${RIK_ENV_FILE:?}" \
          up -d postgres-replica >/dev/null 2>&1
      else
        printf 'test docker shim: the application services are not part of this test\n' >&2
        exit 1
      fi
      ;;
    run)
      if [[ "${RIK_TERM_AT:-}" == migrate && " $* " == *' --name '* && " $* " != *' --entrypoint '* &&
            " $* " == *' migrate ' ]]; then
        signal_restore
        exit 143
      fi
      ;;
    stop) ;;
    *) printf 'test docker shim: unexpected compose command: %s\n' "$sub" >&2; exit 1 ;;
  esac
  exit 0
fi
map_args "$@"
exec "$real" "${mapped[@]}"
SHIM
/bin/chmod 0755 "$RUN_DIR/bin/docker"

# ---------------------------------------------------------------------------------------------
# One deployment: its own copy of docker/ and deploy/cue/profiles.cue, synthetic secrets, and the
# shipped postgres service in its own Compose project.
# ---------------------------------------------------------------------------------------------
PROJECT=""
DEPLOY=""
PG=""
DB=""
ROLE=""
PG_PASSWORD=""
RIK_TDE_PROVIDER="file"   # file, or vault: start_deployment then gives the deployment a Vault (start_vault)
VAULT_PROJECT=""
VAULT_TOKEN=""
VAULT_IMAGE="$(sed -n 's|^ *image: \(hashicorp/vault:[^ ]*\)$|\1|p' "$ROOT_DIR/docker/docker-compose.traefik.yml" | sed -n 1p)"

# Removes the deployment started last, once its case is done: its network does not hold one of the
# Docker daemon's address pools while the next case runs. The exit cleanup still covers every
# project.
finish_deployment() {
  [[ -n "$PROJECT" ]] || return 0
  remove_run_project "$PROJECT" || fail "the run left Docker objects of Compose project $PROJECT"
  if [[ -n "$VAULT_PROJECT" ]]; then
    remove_run_project "$VAULT_PROJECT" || fail "the run left Docker objects of Compose project $VAULT_PROJECT"
    VAULT_PROJECT=""
  fi
}

# The deployment's Vault, in dev mode (KV v2 at secret/, a root token this run chooses), in a Compose
# project of its own beside the deployment's (remove_run_project reads its compose.json): a dev
# server keeps its keys in memory, and the restore stops and starts the deployment's services.
start_vault() {
  VAULT_PROJECT="${PROJECT}-vault"
  VAULT_TOKEN="$(openssl rand -hex 16)"
  PROJECTS+=("$VAULT_PROJECT")
  [[ -n "$VAULT_IMAGE" ]] || { printf 'no hashicorp/vault image in docker-compose.traefik.yml\n'; return 1; }
  /bin/mkdir -p "$RUN_DIR/$VAULT_PROJECT/docker"
  : >"$RUN_DIR/$VAULT_PROJECT/docker/.env.restoretest"
  python3 -I - "$VAULT_PROJECT" "$VAULT_IMAGE" "$VAULT_TOKEN" "$RUN_DIR/$VAULT_PROJECT/compose.json" <<'PY'
import json, sys
project, image, token, out = sys.argv[1:5]
json.dump({
    "name": project,
    "services": {"vault": {
        "image": image,
        "container_name": f"{project}-server",
        "command": ["server", "-dev", "-dev-listen-address=0.0.0.0:8200"],
        "environment": {"VAULT_DEV_ROOT_TOKEN_ID": token, "SKIP_SETCAP": "true"},
        "networks": {"vault": {"aliases": ["vault"]}},
        "healthcheck": {"test": ["CMD", "vault", "status", "-address=http://127.0.0.1:8200"],
                        "interval": "2s", "timeout": "5s", "retries": 30},
    }},
    "networks": {"vault": {"name": f"{project}-net", "internal": True}},
}, open(out, "w"), indent=1)
PY
  "$REAL_DOCKER" compose -p "$VAULT_PROJECT" -f "$RUN_DIR/$VAULT_PROJECT/compose.json" up -d --wait \
    >"$RUN_DIR/$VAULT_PROJECT/up.log" 2>&1 || { cat "$RUN_DIR/$VAULT_PROJECT/up.log"; return 1; }
}

start_deployment() { # <case> <database> <role>
  finish_deployment
  PROJECT="rik-$1-${RUN_ID}"
  DEPLOY="$RUN_DIR/$PROJECT"
  PG="${PROJECT}-postgres"
  DB="$2"
  ROLE="$3"
  PROJECTS+=("$PROJECT")
  /bin/mkdir -p "$DEPLOY/deploy/cue" "$DEPLOY/backups" "$DEPLOY/restore-state"
  # -p keeps the tracked modes (0644/0755, as the release bundle ships them): under umask 077 a plain
  # copy is 0600, which the container's postgres user cannot read on Linux (Docker Desktop hides it).
  /bin/cp -pR "$ROOT_DIR/docker" "$DEPLOY/docker"
  /bin/cp "$ROOT_DIR/deploy/cue/profiles.cue" "$DEPLOY/deploy/cue/profiles.cue"
  local ssl="$DEPLOY/docker/postgres-ssl"
  /bin/mkdir -p "$ssl/ca" "$ssl/server"
  # A CA with subjectKeyIdentifier (tests/security/lib/fixture-pki.sh), and a server certificate for
  # the names the postgres service is reached by, with both key identifiers (strict X.509 clients
  # refuse a CA-signed leaf without authorityKeyIdentifier).
  fixture_ca "$ssl/ca" "${PROJECT}-ca"
  openssl req -newkey rsa:2048 -nodes -subj "/CN=postgres" \
    -keyout "$ssl/server/server.key" -out "$DEPLOY/server.csr" 2>/dev/null
  printf '%s\n' 'subjectAltName=DNS:postgres,DNS:localhost,IP:127.0.0.1' 'basicConstraints=critical,CA:FALSE' \
    'keyUsage=critical,digitalSignature,keyEncipherment' 'extendedKeyUsage=serverAuth' \
    'subjectKeyIdentifier=hash' 'authorityKeyIdentifier=keyid,issuer' >"$DEPLOY/server.ext"
  openssl x509 -req -in "$DEPLOY/server.csr" -CA "$ssl/ca/ca.crt" -CAkey "$ssl/ca/ca.key" \
    -CAcreateserial -days 2 -extfile "$DEPLOY/server.ext" -out "$ssl/server/server.crt" 2>/dev/null
  /bin/chmod 0644 "$ssl/server/server.key" "$ssl/server/server.crt" "$ssl/ca/ca.crt"
  printf 'synthetic: true\n' >"$DEPLOY/docker/rhizome-docker.yaml"
  printf 'synthetic: true\n' >"$DEPLOY/docker/chronicle-auth.yaml"
  openssl rand -base64 48 >"$DEPLOY/backup-key"

  PG_PASSWORD="$(openssl rand -hex 24)"
  {
    printf 'POSTGRES_USER=%s\nPOSTGRES_DB=%s\nPOSTGRES_PASSWORD=%s\n' "$ROLE" "$DB" "$PG_PASSWORD"
    printf 'POSTGRES_APP_PASSWORD=%s\nPG_TDE_KEY_PROVIDER=%s\n' "$(openssl rand -hex 24)" "$RIK_TDE_PROVIDER"
  } >"$DEPLOY/docker/.env.restoretest"
  if [[ "$RIK_TDE_PROVIDER" == vault ]]; then
    start_vault || return 1
    printf 'PG_TDE_VAULT_URL=http://vault:8200\nPG_TDE_VAULT_TOKEN=%s\nPG_TDE_VAULT_MOUNT_PATH=secret\nPG_TDE_ALLOW_INSECURE_VAULT=true\n' \
      "$VAULT_TOKEN" >>"$DEPLOY/docker/.env.restoretest"
  fi

  docker compose -f "$ROOT_DIR/docker/docker-compose.traefik.yml" -f "$ROOT_DIR/docker/docker-compose.production.yml" \
    config --no-interpolate --format json >"$DEPLOY/merged.json"
  # The project's network takes a subnet from selfhost/network-subnet.py: the Docker daemon's own
  # address pools can be exhausted by other projects on the host. Another project starting at the
  # same time can take the subnet selected here before this one's network exists (Docker refuses
  # with "Pool overlaps"); then the subnet is selected again, clear of that project's network.
  local subnet attempt
  for attempt in 1 2 3 4 5; do
    subnet="$(python3 -I "$ROOT_DIR/selfhost/network-subnet.py" select 10.251.60.0/24 "$PROJECT")" ||
      { printf 'no free subnet for %s\n' "$PROJECT"; return 1; }
    python3 -I - "$DEPLOY/merged.json" "$ROOT_DIR/docker" "$DEPLOY/docker" "$PROJECT" "$DEPLOY/compose.json" "$subnet" "$VAULT_PROJECT" <<'PY'
import json, sys
merged, source, copy, project, out, subnet, vault = sys.argv[1:8]
config = json.load(open(merged))
services = {"postgres": config["services"]["postgres"], "postgres-replica": config["services"]["postgres-replica"]}
services["postgres"]["container_name"] = f"{project}-postgres"
services["postgres-replica"]["container_name"] = f"{project}-chronicle-postgres-replica"
volumes = set()
for service in services.values():
    service.pop("depends_on", None)
    for volume in service["volumes"]:
        if volume.get("type") == "bind" and volume["source"].startswith(source + "/"):
            volume["source"] = copy + volume["source"][len(source):]
        elif volume.get("type") == "volume":
            volumes.add(volume["source"])
    service["networks"] = {"internal": None, **({"vault": None} if vault else {})}
networks = {"internal": {"name": f"{project}-internal", "ipam": {"config": [{"subnet": subnet}]}}}
if vault:
    networks["vault"] = {"name": f"{vault}-net", "external": True}
json.dump({
    "name": project,
    "services": services,
    "networks": networks,
    "volumes": {name: {} for name in sorted(volumes)},
}, open(out, "w"), indent=1)
PY
    if up_postgres; then return 0; fi
    grep -q 'Pool overlaps' "$DEPLOY/up.log" || return 1
    printf 'subnet %s of %s was taken by another project meanwhile (attempt %s); selecting again\n' "$subnet" "$PROJECT" "$attempt"
    sleep "$((RANDOM % 4 + 1))"
  done
  return 1
}

# Starts this deployment's postgres service and waits until it answers SQL.
up_postgres() {
  if ! "$REAL_DOCKER" compose -p "$PROJECT" --env-file "$DEPLOY/docker/.env.restoretest" -f "$DEPLOY/compose.json" \
      up -d postgres >"$DEPLOY/up.log" 2>&1; then
    /bin/cat "$DEPLOY/up.log"
    return 1
  fi
  local status=""
  for _ in $(seq 1 "$((HEALTH_TIMEOUT / 3))"); do
    status="$("$REAL_DOCKER" inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$PG" 2>/dev/null || echo missing)"
    case "$status" in
      "running healthy"|exited*|dead*|missing) break ;;
    esac
    sleep 3
  done
  if [[ "$status" != "running healthy" ]]; then
    "$REAL_DOCKER" logs "$PG" 2>&1 | grep -iE 'error|fatal' | tail -n 8 || true
    printf 'the %s postgres service did not initialize (container: %s)\n' "$PROJECT" "$status"
    return 1
  fi
  wait_for_sql
}

# The deployment's postgres on fresh volumes: same project, settings and passwords, and a newly
# initialized cluster with its own TDE keys.
recreate_postgres() {
  remove_run_project "$PROJECT" && up_postgres
}

# Ready for SQL over TCP twice in a row two seconds apart: the healthcheck can report healthy
# while the first-start server is still handing over to the final one.
wait_for_sql() {
  local ready=0
  for _ in $(seq 1 60); do
    if sql postgres 'SELECT 1' >/dev/null 2>&1; then
      ready=$((ready + 1))
      (( ready < 2 )) || return 0
    else
      ready=0
    fi
    sleep 2
  done
  printf 'the %s postgres service does not accept SQL connections\n' "$PROJECT"
  return 1
}

sql() { # <database> <sql>: one psql -c as the deployment's role
  "$REAL_DOCKER" exec -e PGPASSWORD="$PG_PASSWORD" "$PG" \
    psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U "$ROLE" -d "$1" -c "$2"
}

pg_shell() { # <user> <script> [args...]: a shell command in the postgres container
  local user="$1" script="$2"
  shift 2
  "$REAL_DOCKER" exec -u "$user" "$PG" sh -euc "$script" pg-shell "$@"
}

restart_postgres() {
  "$REAL_DOCKER" restart "$PG" >/dev/null && wait_for_sql
}

KEYRING=/var/lib/postgresql/tde-keyring/chronicle-keyring.per
# shellcheck disable=SC2016 # expanded in the container
keyring_sha() { pg_shell postgres 'sha256sum "$1" | cut -d" " -f1' "$KEYRING"; }
keyring_record_index() { # <key name>: the index of its record in the live chronicle-keyring.per
  # shellcheck disable=SC2016 # expanded in the container
  pg_shell postgres '
    size=$(stat -c %s "$1"); i=0
    while [ $((i * 292)) -lt "$size" ]; do
      name=$(dd if="$1" bs=256 count=1 iflag=skip_bytes skip=$((i * 292)) 2>/dev/null | tr -d "\000")
      [ "$name" != "$2" ] || { echo "$i"; exit 0; }
      i=$((i + 1))
    done
    exit 1' "$KEYRING" "$1"
}

keyring_record_count() { # <key name>: how many records of the live chronicle-keyring.per carry it
  # shellcheck disable=SC2016 # expanded in the container
  pg_shell postgres '
    size=$(stat -c %s "$1"); i=0; n=0
    while [ $((i * 292)) -lt "$size" ]; do
      name=$(dd if="$1" bs=256 count=1 iflag=skip_bytes skip=$((i * 292)) 2>/dev/null | tr -d "\000")
      [ "$name" != "$2" ] || n=$((n + 1))
      i=$((i + 1))
    done
    echo "$n"' "$KEYRING" "$1"
}

# The deployment's schema as backup and restore read it: Flyway history, the five tables restore
# requires, and a marker row; every public table is tde_heap (the server's default access method).
seed_target() {
  sql "$DB" "
    CREATE TABLE flyway_schema_history (
      installed_rank integer PRIMARY KEY, version varchar(50), description varchar(200) NOT NULL,
      type varchar(20) NOT NULL, script varchar(1000) NOT NULL, checksum integer,
      installed_by varchar(100) NOT NULL, installed_on timestamp NOT NULL DEFAULT now(),
      execution_time integer NOT NULL, success boolean NOT NULL);
    INSERT INTO flyway_schema_history VALUES
      (1, '1', 'fresh schema', 'SQL', 'V1__fresh_schema.sql', 11, 'test', now(), 1, true),
      (2, '2', 'second', 'SQL', 'V2__second.sql', 22, 'test', now(), 1, true);
    CREATE TABLE studies (id integer); CREATE TABLE study_participants (id integer);
    CREATE TABLE candidates (id integer); CREATE TABLE devices (id integer);
    CREATE TABLE android_sensor_data (id integer);
    CREATE TABLE restore_marker (note text);
    INSERT INTO restore_marker VALUES ('before-backup');"
}

run_backup() {
  ( cd "$DEPLOY" && env -u POSTGRES_DB -u POSTGRES_USER \
      PATH="$RUN_DIR/bin:$BASE_PATH" TMPDIR="$RUN_DIR/tmp" COPYFILE_DISABLE=1 \
      RIK_REAL_DOCKER="$REAL_DOCKER" RIK_PROJECT="$PROJECT" COMPOSE_PROJECT_NAME="$PROJECT" \
      CHRONICLE_BACKUP_ROOT="$DEPLOY/backups" CHRONICLE_BACKUP_KEY="$DEPLOY/backup-key" \
      CHRONICLE_BACKUP_ENV_FILE="$DEPLOY/docker/.env.restoretest" CHRONICLE_REQUIRE_AUDIT_BACKUP=false \
      bash "$DEPLOY/docker/backup-chronicle.sh" --full ) >"$DEPLOY/backup.log" 2>&1 || {
    tail -n 20 "$DEPLOY/backup.log"
    return 1
  }
  BUNDLE="$(find "$DEPLOY/backups" -mindepth 1 -maxdepth 1 -type d -name '[0-9]*_[0-9]*' | sort | tail -n 1)"
  [[ -n "$BUNDLE" && -f "$BUNDLE/manifest.json" ]]
}

# backup-chronicle.sh --verify of the bundle, for the deployment's database or the one given.
VERIFY_STATUS=0
run_verify() { # <log name> [database]
  VERIFY_STATUS=0
  ( cd "$DEPLOY" && env -u POSTGRES_DB -u POSTGRES_USER ${2:+POSTGRES_DB="$2"} \
      PATH="$RUN_DIR/bin:$BASE_PATH" TMPDIR="$RUN_DIR/tmp" COPYFILE_DISABLE=1 \
      RIK_REAL_DOCKER="$REAL_DOCKER" RIK_PROJECT="$PROJECT" COMPOSE_PROJECT_NAME="$PROJECT" \
      CHRONICLE_BACKUP_ROOT="$DEPLOY/backups" CHRONICLE_BACKUP_KEY="$DEPLOY/backup-key" \
      CHRONICLE_BACKUP_ENV_FILE="$DEPLOY/docker/.env.restoretest" CHRONICLE_REQUIRE_AUDIT_BACKUP=false \
      bash "$DEPLOY/docker/backup-chronicle.sh" --verify "$BUNDLE" ) >"$DEPLOY/$1" 2>&1 || VERIFY_STATUS=$?
}

RESTORE_STATUS=0
RIK_TERM_AT=""   # drop | migrate: the shim interrupts the restore there (see the header)
RIK_SERVING=""   # 1: the shim stands in for the application services and starts the replica (see "fence")
RIK_KEYRING_RACE=""   # 1: a second writer of the same key holds the keyring lock as the install starts (see the shim)
RIK_CONFIG_ANSWER=n   # y: confirm step 2, installing the bundle's config files
RIK_KEYRING_SQL_RACE=""   # 1: a SQL session assigns the key being replaced to a new database (see the shim)
RIK_REHEARSAL_COLLIDE=""   # 1: another party takes the rehearsal's scratch database name first (see the shim)
RIK_INHERITED_TDE_CONTAINER=""   # the restore inherits CHRONICLE_TDE_CONTAINER=this, CHRONICLE_TDE_KEY_ONLY=true
RIK_V2_CONFIRM=""     # CHRONICLE_RESTORE_V2_CONFIRM for the restore: the v2 bundle's sha256
# Runs <command> as an operator pastes it (eval), from /, with only the test's docker shim set up
# around it: the restore's own settings are the command's. Answers as run_restore does.
run_printed_command() { # <log name> <command>
  RESTORE_LOG="$DEPLOY/$1"
  RESTORE_STATUS=0
  printf '%s\ny\n' "$RIK_CONFIG_ANSWER" | ( cd / && unset POSTGRES_DB POSTGRES_USER COMPOSE_PROJECT_NAME \
      CHRONICLE_RESTORE_ENV_FILE CHRONICLE_RESTORE_STATE_DIR CHRONICLE_DEPLOY_STATE_ROOT CHRONICLE_RESTORE_V2_CONFIRM &&
      export PATH="$RUN_DIR/bin:$BASE_PATH" TMPDIR="$RUN_DIR/tmp" RIK_REAL_DOCKER="$REAL_DOCKER" RIK_PROJECT="$PROJECT" \
        RIK_STATE="$DEPLOY" RIK_TERM_AT="" RIK_SERVING="" RIK_KEYRING_RACE="" RIK_COMPOSE_FILE="$DEPLOY/compose.json" \
        RIK_ENV_FILE="$DEPLOY/docker/.env.restoretest" RIK_DOCKER_LOG="$DEPLOY/docker-commands" &&
      eval "$2" ) >"$RESTORE_LOG" 2>&1 || RESTORE_STATUS=$?
  sed "s/^/    [$1] /" "$RESTORE_LOG"
}

run_restore() { # <log name> [database]: config restore declined, database replacement confirmed
  RESTORE_LOG="$DEPLOY/$1"
  RESTORE_STATUS=0
  /bin/rm -f -- "$DEPLOY/signalled"
  printf '%s\ny\n' "$RIK_CONFIG_ANSWER" | ( cd / && env -u POSTGRES_DB -u POSTGRES_USER -u COMPOSE_PROJECT_NAME ${2:+POSTGRES_DB="$2"} \
      PATH="$RUN_DIR/bin:$BASE_PATH" TMPDIR="$RUN_DIR/tmp" \
      RIK_REAL_DOCKER="$REAL_DOCKER" RIK_PROJECT="$PROJECT" RIK_STATE="$DEPLOY" RIK_TERM_AT="$RIK_TERM_AT" RIK_SERVING="$RIK_SERVING" \
      RIK_KEYRING_RACE="$RIK_KEYRING_RACE" RIK_COMPOSE_FILE="$DEPLOY/compose.json" RIK_ENV_FILE="$DEPLOY/docker/.env.restoretest" \
      CHRONICLE_RESTORE_ENV_FILE="$DEPLOY/docker/.env.restoretest" CHRONICLE_RESTORE_V2_CONFIRM="$RIK_V2_CONFIRM" \
      RIK_DOCKER_LOG="$DEPLOY/docker-commands" RIK_REHEARSAL_COLLIDE="$RIK_REHEARSAL_COLLIDE" \
      RIK_KEYRING_SQL_RACE="$RIK_KEYRING_SQL_RACE" RIK_ROLE="$ROLE" \
      ${RIK_INHERITED_TDE_CONTAINER:+CHRONICLE_TDE_CONTAINER="$RIK_INHERITED_TDE_CONTAINER"} \
      ${RIK_INHERITED_TDE_CONTAINER:+CHRONICLE_TDE_KEY_ONLY=true} \
      CHRONICLE_RESTORE_STATE_DIR="$DEPLOY/restore-state" CHRONICLE_DEPLOY_STATE_ROOT="$DEPLOY/deploy-state" \
      bash "$DEPLOY/docker/restore-chronicle.sh" "$BUNDLE" "$DEPLOY/backup-key" ) >"$RESTORE_LOG" 2>&1 || RESTORE_STATUS=$?
  sed "s/^/    [$1] /" "$RESTORE_LOG"
}

# The state and last log lines of this run's postgres-replica, for a serving-mode restore that did
# not complete (its step 10 waits for the replica's health and streaming).
replica_diagnostics() {
  local replica="${PROJECT}-chronicle-postgres-replica"
  printf '    replica %s: %s\n' "$replica" \
    "$("$REAL_DOCKER" inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}} restarts={{.RestartCount}}' "$replica" 2>&1)"
  "$REAL_DOCKER" logs --tail 15 "$replica" 2>&1 | sed 's/^/    replica log: /'
}

restore_reached_startup() { # the restore ran every database step and stopped at the shimmed startup
  grep -q 'Full application startup failed' "$RESTORE_LOG" && grep -q 'Database restored' "$RESTORE_LOG"
}

expect_rows() { # <label> <database> <query> <expected>
  local actual
  if ! actual="$(sql "$2" "$3" 2>&1)"; then
    fail "$1: the query failed: $(printf '%s' "$actual" | tr '\n' ' ')"
  elif [[ "$actual" != "$4" ]]; then
    fail "$1: expected '$4', found '$actual'"
  else
    pass "$1"
  fi
}

# ---------------------------------------------------------------------------------------------
case_identifiers() {
  printf '\n=== identifiers: target Study_A (role Chronicle_Owner) beside study_a and chronicle_owner ===\n'
  if ! start_deployment ident Study_A Chronicle_Owner; then fail 'identifiers: deployment did not start'; return $?; fi
  # Review 2A-r3 item 2: three legitimate privilege shapes of a mixed-case deployment, each of which
  # made the reviewed restore fail after the DROP: a database ACL in the quoted name
  # (GRANT CONNECT ON DATABASE "Study_A"), a database-wide default privilege (no IN SCHEMA) to an
  # existing role, and a default privilege scoped to a schema the dump creates.
  local privileges_before privileges_after
  if ! seed_target || ! sql postgres 'CREATE ROLE rik_analyst NOLOGIN' >/dev/null || ! sql "$DB" '
      GRANT CONNECT ON DATABASE "Study_A" TO rik_analyst;
      ALTER DEFAULT PRIVILEGES FOR ROLE "Chronicle_Owner" GRANT SELECT ON TABLES TO rik_analyst;
      CREATE SCHEMA rik_extra;
      ALTER DEFAULT PRIVILEGES FOR ROLE "Chronicle_Owner" IN SCHEMA rik_extra GRANT SELECT ON TABLES TO rik_analyst;
      CREATE TABLE rik_extra.extra_rows (id integer)' >/dev/null ||
     ! privileges_before="$(privilege_snapshot "$DB")" || ! run_backup; then
    fail 'identifiers: seeding or backup failed'
    return $?
  fi
  sql "$DB" "INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null
  sql postgres 'CREATE DATABASE study_a' >/dev/null
  sql study_a "CREATE TABLE decoy_sentinel (note text) USING heap; INSERT INTO decoy_sentinel VALUES ('decoy study_a row')" >/dev/null
  sql postgres 'CREATE ROLE chronicle_owner NOLOGIN' >/dev/null

  # The bundle names the deployment it was taken of (manifest deployment: project, Study_A,
  # Chronicle_Owner): --verify accepts it for Study_A and refuses it for study_a, and a restore of
  # it into study_a is refused before anything changes.
  run_verify verify-identifiers.log
  if (( VERIFY_STATUS == 0 )); then
    pass 'identifiers: backup-chronicle.sh --verify accepts the bundle for Study_A'
  else
    fail "identifiers: --verify refused the bundle for its own database (exit $VERIFY_STATUS): $(grep -i error "$DEPLOY/verify-identifiers.log" | sed -n 1,2p | tr '\n' ' ')"
  fi
  run_verify verify-identifiers-other.log study_a
  if (( VERIFY_STATUS != 0 )) && grep -q 'The bundle was taken of' "$DEPLOY/verify-identifiers-other.log"; then
    pass 'identifiers: --verify refuses the Study_A bundle for study_a'
  else
    fail "identifiers: --verify did not refuse the Study_A bundle for study_a (exit $VERIFY_STATUS)"
  fi
  run_restore restore-identifiers-other.log study_a
  if (( RESTORE_STATUS != 0 )) && grep -q 'The backup was taken of' "$RESTORE_LOG" && ! grep -q 'Dropping and recreating' "$RESTORE_LOG"; then
    pass 'identifiers: a restore of the Study_A bundle into study_a is refused before anything changes'
  else
    fail "identifiers: a restore of the Study_A bundle into study_a was not refused on the bundle's deployment (exit $RESTORE_STATUS)"
  fi

  run_restore restore-identifiers.log
  if restore_reached_startup; then
    pass 'identifiers: the restore ran every database step (exit '"$RESTORE_STATUS"' at the shimmed application startup)'
  else
    fail "identifiers: the restore stopped before its database steps finished (exit $RESTORE_STATUS)"
  fi
  expect_rows 'identifiers: decoy database study_a keeps its own row' study_a \
    "SELECT string_agg(note, ',') FROM decoy_sentinel" 'decoy study_a row'
  expect_rows "identifiers: Study_A holds the backup's rows" Study_A \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
  expect_rows 'identifiers: Study_A is owned by Chronicle_Owner' postgres \
    "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'Study_A'" 'Chronicle_Owner'
  expect_rows 'identifiers: the cluster holds exactly Study_A and study_a' postgres \
    "SELECT string_agg(datname, ',' ORDER BY datname COLLATE \"C\") FROM pg_database WHERE lower(datname) = 'study_a'" 'Study_A,study_a'
  if ! privileges_after="$(privilege_snapshot "$DB")"; then
    fail 'identifiers: the restored privileges could not be read'
  elif [[ "$privileges_after" == "$privileges_before" ]]; then
    pass "identifiers: Study_A has the backup's relation, default, schema and database ACLs, the quoted database grant and the database-wide default included"
  else
    fail "identifiers: the restored privileges differ from the backup's: $(diff <(printf '%s\n' "$privileges_before") <(printf '%s\n' "$privileges_after") | sed -n '/^[<>]/p' | tr '\n' ' ')"
  fi
  expect_rows 'identifiers: rik_analyst may connect to Study_A, reads rik_extra.extra_rows and holds the schema-scoped default' "$DB" \
    "SELECT has_database_privilege('rik_analyst', 'Study_A', 'CONNECT') AND has_table_privilege('rik_analyst', 'rik_extra.extra_rows', 'SELECT')
            AND EXISTS (SELECT 1 FROM pg_default_acl WHERE defaclnamespace = 'rik_extra'::regnamespace)" t
  expect_rows 'identifiers: the rehearsal left no scratch database' postgres \
    "SELECT count(*) FROM pg_database WHERE datname LIKE 'chronicle\\_restore\\_rehearsal\\_%'" 0
}

# ---------------------------------------------------------------------------------------------
sibling() { # <database> <provider> <keyring file> <key>: an encrypted database with one row
  sql postgres "CREATE DATABASE $1" >/dev/null
  sql "$1" "CREATE EXTENSION pg_tde;
    SELECT pg_tde_add_database_key_provider_file('$2', '$3');
    SELECT pg_tde_create_key_using_database_key_provider('$4', '$2');
    SELECT pg_tde_set_key_using_database_key_provider('$4', '$2');
    CREATE TABLE sibling_rows (note text) USING tde_heap;
    INSERT INTO sibling_rows VALUES ('$1 row');" >/dev/null
}

expect_siblings_readable() { # <label>
  local database
  for database in "$@"; do
    [[ "$database" != "$1" ]] || continue
    expect_rows "$1: encrypted sibling $database is readable" "$database" \
      "SELECT string_agg(note, ',') FROM sibling_rows" "$database row"
  done
}

case_keyring() {
  printf '\n=== keyring: restore chronicle_kr beside encrypted siblings whose keys postdate the backup ===\n'
  if ! start_deployment keyring chronicle_kr chronicle; then fail 'keyring: deployment did not start'; return $?; fi
  if ! seed_target || ! run_backup; then fail 'keyring: seeding or backup failed'; return $?; fi
  sibling sib_shared sibling-shared "$KEYRING" sibling-shared-key
  sibling sib_own sibling-own /var/lib/postgresql/tde-keyring/sibling-own.per sibling-own-key
  sql "$DB" "INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null

  run_restore restore-keyring.log
  if restore_reached_startup; then
    pass "keyring: the restore ran every database step (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "keyring: the restore stopped before its database steps finished (exit $RESTORE_STATUS)"
  fi
  restart_postgres || fail 'keyring: postgres did not come back after a restart'
  expect_siblings_readable keyring sib_shared sib_own
  expect_rows "keyring: chronicle_kr holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'

  # conflict-refused: the live chronicle-principal-key record no longer matches the backup's, and
  # sib_conflict (created afterwards) uses it.
  printf '\n--- keyring conflict-refused ---\n'
  local index before after
  if ! index="$(keyring_record_index chronicle-principal-key)"; then
    fail 'keyring: the live keyring has no chronicle-principal-key record'
    return $?
  fi
  # shellcheck disable=SC2016 # expanded in the container
  pg_shell postgres 'head -c 32 /dev/urandom | dd of="$1" bs=1 seek="$2" conv=notrunc 2>/dev/null' \
    "$KEYRING" "$((index * 292 + 256))"
  restart_postgres || fail 'keyring: postgres did not come back after a restart'
  sql postgres 'CREATE DATABASE sib_conflict' >/dev/null
  sql sib_conflict "CREATE EXTENSION pg_tde;
    SELECT pg_tde_add_database_key_provider_file('conflict-file', '$KEYRING');
    SELECT pg_tde_set_key_using_database_key_provider('chronicle-principal-key', 'conflict-file');
    CREATE TABLE sibling_rows (note text) USING tde_heap;
    INSERT INTO sibling_rows VALUES ('sib_conflict row');" >/dev/null
  before="$(keyring_sha)"
  run_restore restore-conflict-refused.log
  after="$(keyring_sha)"
  if (( RESTORE_STATUS != 0 )) && grep -q 'sib_conflict' "$RESTORE_LOG" && ! grep -q 'Dropping and recreating' "$RESTORE_LOG"; then
    pass 'keyring conflict-refused: the restore refused before replacing the database, naming sib_conflict'
  else
    fail "keyring conflict-refused: the restore did not refuse the conflicting key (exit $RESTORE_STATUS)"
  fi
  if [[ "$before" == "$after" ]]; then
    pass 'keyring conflict-refused: the live keyring file is unchanged'
  else
    fail 'keyring conflict-refused: the live keyring file changed'
  fi
  restart_postgres || fail 'keyring: postgres did not come back after a restart'
  expect_siblings_readable keyring-conflict-refused sib_shared sib_own sib_conflict
  expect_rows 'keyring conflict-refused: chronicle_kr still exists' postgres \
    "SELECT count(*) FROM pg_database WHERE datname = 'chronicle_kr'" 1

  # conflict-replaced: no other database uses the mismatching key any more.
  printf '\n--- keyring conflict-replaced ---\n'
  sql postgres 'DROP DATABASE sib_conflict' >/dev/null
  run_restore restore-conflict-replaced.log
  if restore_reached_startup; then
    pass "keyring conflict-replaced: the restore ran every database step (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "keyring conflict-replaced: the restore stopped before its database steps finished (exit $RESTORE_STATUS)"
  fi
  restart_postgres || fail 'keyring: postgres did not come back after a restart'
  expect_siblings_readable keyring-conflict-replaced sib_shared sib_own
  expect_rows "keyring conflict-replaced: chronicle_kr holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'

  # concurrent-append (review 2A-r3, concurrent TDE key changes): the live keyring loses the record,
  # and as the restore adds the backup's, a second writer of the same key, holding the keyring lock
  # first, appends its own. The restore's check, write and read wait for the lock, then see the
  # name taken and refuse before the database is replaced: the file holds one record of that name.
  printf '\n--- keyring concurrent-append ---\n'
  if ! index="$(keyring_record_index chronicle-principal-key)"; then
    fail 'keyring: the live keyring has no chronicle-principal-key record'
    return $?
  fi
  # shellcheck disable=SC2016 # expanded in the container
  pg_shell postgres '{ dd if="$1" bs=292 count="$2" 2>/dev/null; dd if="$1" bs=292 skip="$(($2 + 1))" 2>/dev/null; } >"$1.cut"
    mv -f "$1.cut" "$1"' "$KEYRING" "$index"
  restart_postgres || fail 'keyring: postgres did not come back after a restart'
  /bin/rm -f -- "$DEPLOY/raced"
  RIK_KEYRING_RACE=1
  run_restore restore-concurrent-append.log
  RIK_KEYRING_RACE=""
  if [[ -s "$DEPLOY/raced" ]] && (( RESTORE_STATUS != 0 )) && grep -q 'The live keyring changed after it was checked' "$RESTORE_LOG" &&
     ! grep -q 'Dropping and recreating' "$RESTORE_LOG"; then
    pass 'keyring concurrent-append: the install waited for the other writer, saw its record and refused before the database was replaced'
  else
    fail "keyring concurrent-append: the restore did not refuse the key the other writer added under the lock (exit $RESTORE_STATUS)"
  fi
  local named
  named="$(keyring_record_count chronicle-principal-key)" || named=unreadable
  if [[ "$named" == 1 ]]; then
    pass 'keyring concurrent-append: the keyring holds one chronicle-principal-key record, the other writer'"'"'s'
  else
    fail "keyring concurrent-append: the keyring holds $named chronicle-principal-key records"
  fi
  expect_siblings_readable keyring-concurrent-append sib_shared sib_own

  # missing-appended: the live keyring loses the record; the restore adds the backup's.
  printf '\n--- keyring missing-appended ---\n'
  if ! index="$(keyring_record_index chronicle-principal-key)"; then
    fail 'keyring: the live keyring has no chronicle-principal-key record'
    return $?
  fi
  # shellcheck disable=SC2016 # expanded in the container
  pg_shell postgres '{ dd if="$1" bs=292 count="$2" 2>/dev/null; dd if="$1" bs=292 skip="$(($2 + 1))" 2>/dev/null; } >"$1.cut"
    mv -f "$1.cut" "$1"' "$KEYRING" "$index"
  if keyring_record_index chronicle-principal-key >/dev/null; then
    fail 'keyring missing-appended: the record could not be removed for the test'
  fi
  restart_postgres || fail 'keyring: postgres did not come back after a restart'
  run_restore restore-missing-appended.log
  if restore_reached_startup; then
    pass "keyring missing-appended: the restore ran every database step (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "keyring missing-appended: the restore stopped before its database steps finished (exit $RESTORE_STATUS)"
  fi
  restart_postgres || fail 'keyring: postgres did not come back after a restart'
  expect_siblings_readable keyring-missing-appended sib_shared sib_own
  expect_rows "keyring missing-appended: chronicle_kr holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
}

# ---------------------------------------------------------------------------------------------
keyring_record_sha() { # <key name>: the SHA-256 of its first record in the live keyring
  local index
  index="$(keyring_record_index "$1")" || return 1
  # shellcheck disable=SC2016 # expanded in the container
  pg_shell postgres 'dd if="$1" bs=292 skip="$2" count=1 2>/dev/null | sha256sum | cut -d" " -f1' "$KEYRING" "$index"
}

started_at() { "$REAL_DOCKER" inspect --format '{{.State.StartedAt}}' "$PG"; }

# The deployment's config files as step 2 would replace them: the inode and digest of each (a
# replaced file or the moved-in postgres-ssl/ folder has another inode), and whether the
# .env.production.local step 2 installs exists.
config_state() {
  python3 -I - "$DEPLOY/docker" <<'PY'
import hashlib, os, sys
root = sys.argv[1]
for name in (".env.production.local", "rhizome-docker.yaml", "chronicle-auth.yaml", "postgres-ssl", "postgres-ssl/ca/ca.crt"):
    path = os.path.join(root, name)
    if not os.path.exists(path):
        print(name, "absent")
    elif os.path.isdir(path):
        print(name, os.stat(path).st_ino)
    else:
        print(name, os.stat(path).st_ino, hashlib.sha256(open(path, "rb").read()).hexdigest())
PY
}

expect_old_target_readable() { # <label>: the live chronicle_ks from before the restore, after a restart
  restart_postgres || fail "$1: postgres did not come back after a restart"
  expect_rows "$1: the old $DB is readable under its own key" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup,live-only'
  expect_siblings_readable "$1" sib_shared sib_own
}

# A fresh volume of the keyswap deployment (its own chronicle-principal-key, which only the live
# chronicle_ks uses): chronicle_ks with a live-only row, prepared transactions allowed, and the two
# encrypted siblings. Each keyswap variant starts from one, so each stands on its own.
keyswap_live() {
  recreate_postgres &&
    seed_target &&
    sql "$DB" "INSERT INTO restore_marker VALUES ('live-only')" >/dev/null &&
    sql postgres 'ALTER SYSTEM SET max_prepared_transactions = 4' >/dev/null &&
    restart_postgres &&
    sibling sib_shared sibling-shared "$KEYRING" sibling-shared-key &&
    sibling sib_own sibling-own /var/lib/postgresql/tde-keyring/sibling-own.per sibling-own-key
}

case_keyswap() {
  printf '\n=== keyswap: the live key of the backup key name is the target'"'"'s own and differs from the backup'"'"'s ===\n'
  if ! start_deployment keyswap chronicle_ks chronicle; then fail 'keyswap: deployment did not start'; return $?; fi
  if ! seed_target || ! run_backup; then fail 'keyswap: seeding or backup failed'; return $?; fi
  local live_key keyring_before keyring_after started_before started_after

  printf '\n--- keyswap term-at-drop ---\n'
  if ! keyswap_live || ! live_key="$(keyring_record_sha chronicle-principal-key)" || ! keyring_before="$(keyring_sha)"; then
    fail 'keyswap term-at-drop: the live deployment could not be set up'
    return $?
  fi
  RIK_TERM_AT=drop
  run_restore restore-keyswap-term.log
  RIK_TERM_AT=""
  if grep -q 'that record will be replaced' "$RESTORE_LOG"; then
    pass 'keyswap term-at-drop: the restore plans to replace the target'"'"'s own key'
  else
    fail 'keyswap term-at-drop: the restore did not plan a key replacement (the case does not test item 8)'
  fi
  if (( RESTORE_STATUS != 0 )) && [[ -s "$DEPLOY/signalled" ]]; then
    pass "keyswap term-at-drop: the restore was interrupted as it issued the DROP (exit $RESTORE_STATUS)"
  else
    fail "keyswap term-at-drop: the restore was not interrupted at the DROP (exit $RESTORE_STATUS)"
  fi
  if [[ "$(keyring_record_sha chronicle-principal-key)" == "$live_key" && "$(keyring_sha)" == "$keyring_before" ]]; then
    pass 'keyswap term-at-drop: the live keyring is unchanged'
  else
    fail 'keyswap term-at-drop: the live keyring changed before the DROP'
  fi
  expect_old_target_readable 'keyswap term-at-drop'

  printf '\n--- keyswap drop-refused ---\n'
  if ! keyswap_live || ! live_key="$(keyring_record_sha chronicle-principal-key)" || ! keyring_before="$(keyring_sha)" ||
     ! sql "$DB" "BEGIN; INSERT INTO restore_marker VALUES ('prepared'); PREPARE TRANSACTION 'keyswap_hold';" >/dev/null; then
    fail 'keyswap drop-refused: the live deployment with a prepared transaction could not be set up'
    return $?
  fi
  run_restore restore-keyswap-prepared.log
  if (( RESTORE_STATUS != 0 )) && grep -q "Unable to drop database $DB" "$RESTORE_LOG"; then
    pass 'keyswap drop-refused: PostgreSQL refused the DROP and the restore stopped'
  else
    fail "keyswap drop-refused: the restore did not stop at a refused DROP (exit $RESTORE_STATUS)"
  fi
  if [[ "$(keyring_record_sha chronicle-principal-key)" == "$live_key" && "$(keyring_sha)" == "$keyring_before" ]]; then
    pass 'keyswap drop-refused: the live keyring is unchanged'
  else
    fail 'keyswap drop-refused: the live keyring changed although the DROP failed'
  fi
  expect_old_target_readable 'keyswap drop-refused'
  sql "$DB" "ROLLBACK PREPARED 'keyswap_hold'" >/dev/null || fail 'keyswap drop-refused: the prepared transaction could not be rolled back'

  printf '\n--- keyswap conflict-running ---\n'
  if ! keyswap_live || ! sql postgres 'CREATE DATABASE sib_conflict' >/dev/null ||
     ! sql sib_conflict "CREATE EXTENSION pg_tde;
       SELECT pg_tde_add_database_key_provider_file('conflict-file', '$KEYRING');
       SELECT pg_tde_set_key_using_database_key_provider('chronicle-principal-key', 'conflict-file');
       CREATE TABLE sibling_rows (note text) USING tde_heap;
       INSERT INTO sibling_rows VALUES ('sib_conflict row');" >/dev/null ||
     ! keyring_before="$(keyring_sha)" || ! started_before="$(started_at)"; then
    fail 'keyswap conflict-running: the live deployment with a conflicting sibling could not be set up'
    return $?
  fi
  run_restore restore-keyswap-conflict-running.log
  started_after="$(started_at)" || started_after=unknown
  keyring_after="$(keyring_sha)" || keyring_after=unreadable
  if (( RESTORE_STATUS != 0 )) && grep -q 'sib_conflict' "$RESTORE_LOG"; then
    pass 'keyswap conflict-running: the restore refused, naming sib_conflict'
  else
    fail "keyswap conflict-running: the restore did not refuse the conflicting key (exit $RESTORE_STATUS)"
  fi
  if ! grep -q 'Stopping all services' "$RESTORE_LOG" && [[ "$started_before" == "$started_after" ]]; then
    pass 'keyswap conflict-running: no service was stopped and postgres was not restarted'
  else
    fail 'keyswap conflict-running: services were stopped or postgres restarted before the conflict was found'
  fi
  if grep -q 'Refused before anything changed' "$RESTORE_LOG"; then
    pass 'keyswap conflict-running: the refusal says everything is as it was'
  else
    fail 'keyswap conflict-running: the refusal does not state the state it leaves'
  fi
  [[ "$keyring_before" == "$keyring_after" ]] || fail 'keyswap conflict-running: the live keyring changed'

  printf '\n--- keyswap conflict-stopped ---\n'
  if ! "$REAL_DOCKER" stop "$PG" >/dev/null; then fail 'keyswap conflict-stopped: postgres could not be stopped'; return $?; fi
  run_restore restore-keyswap-conflict-stopped.log
  if (( RESTORE_STATUS != 0 )) && grep -q 'sib_conflict' "$RESTORE_LOG"; then
    pass 'keyswap conflict-stopped: the restore refused, naming sib_conflict'
  else
    fail "keyswap conflict-stopped: the restore did not refuse the conflicting key (exit $RESTORE_STATUS)"
  fi
  # Review 2A-r3 item 1: the conflict is found from a postgres the restore started alone for its
  # checks, before any service stops, and the refusal stops it again and says so.
  if grep -q 'started alone for these checks and is stopped again' "$RESTORE_LOG" && ! grep -q 'Stopping all services' "$RESTORE_LOG" &&
     [[ "$("$REAL_DOCKER" inspect --format '{{.State.Running}}' "$PG")" == false ]]; then
    pass 'keyswap conflict-stopped: postgres was started alone for the checks and is stopped again, as the refusal reports'
  else
    fail 'keyswap conflict-stopped: the refusal does not leave postgres as it found it, or does not report it'
  fi
  "$REAL_DOCKER" start "$PG" >/dev/null && wait_for_sql || { fail 'keyswap conflict-stopped: postgres did not come back'; return $?; }
  [[ "$(keyring_sha)" == "$keyring_after" ]] || fail 'keyswap conflict-stopped: the live keyring changed'
  expect_old_target_readable 'keyswap conflict'
  expect_rows 'keyswap conflict: encrypted sibling sib_conflict is readable' sib_conflict \
    "SELECT string_agg(note, ',') FROM sibling_rows" 'sib_conflict row'

  printf '\n--- keyswap complete ---\n'
  sql postgres 'DROP DATABASE sib_conflict' >/dev/null || { fail 'keyswap complete: sib_conflict could not be dropped'; return $?; }
  run_restore restore-keyswap-complete.log
  if restore_reached_startup; then
    pass "keyswap complete: the restore ran every database step (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "keyswap complete: the restore stopped before its database steps finished (exit $RESTORE_STATUS)"
  fi
  restart_postgres || fail 'keyswap: postgres did not come back after a restart'
  expect_siblings_readable keyswap-complete sib_shared sib_own
  expect_rows "keyswap complete: $DB holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
  expect_rows 'keyswap complete: every database accepts connections again and no control database is left' postgres \
    "SELECT count(*) FROM pg_database WHERE (NOT datallowconn AND datname <> 'template0') OR datname LIKE 'chronicle\\_restore\\_control\\_%'" 0

  # Review 2A-r4 finding 5: after the restore has checked that only the target uses the live
  # chronicle-principal-key, another session gives that key to a new database through pg_tde's SQL
  # functions (no keyring lock): the record is not replaced, and that database stays readable.
  printf '\n--- keyswap sql-race ---\n'
  if ! keyswap_live || ! live_key="$(keyring_record_sha chronicle-principal-key)"; then
    fail 'keyswap sql-race: the live deployment could not be set up'
    return $?
  fi
  /bin/rm -f -- "$DEPLOY/sql-raced"
  RIK_KEYRING_SQL_RACE=1
  run_restore restore-keyswap-sql-race.log
  RIK_KEYRING_SQL_RACE=""
  if [[ "$(cat "$DEPLOY/sql-raced" 2>/dev/null)" == assigned ]]; then
    pass 'keyswap sql-race: after the check, another session assigned chronicle-principal-key to sib_race through pg_tde_set_key_using_database_key_provider'
  else
    fail "keyswap sql-race: the SQL assignment did not happen ($(cat "$DEPLOY/sql-raced" 2>/dev/null || echo 'not reached'))"
  fi
  if (( RESTORE_STATUS != 0 )) && grep -q 'A pg_tde key was assigned or changed after the check' "$RESTORE_LOG" &&
     [[ "$(keyring_record_sha chronicle-principal-key)" == "$live_key" ]]; then
    pass 'keyswap sql-race: the restore did not replace the live record, naming the key change'
  else
    fail "keyswap sql-race: the live record was replaced or the refusal does not name the change (exit $RESTORE_STATUS)"
  fi
  restart_postgres || fail 'keyswap sql-race: postgres did not come back after a restart'
  expect_rows 'keyswap sql-race: sib_race, given the live key through SQL, is readable after a restart' sib_race \
    "SELECT string_agg(note, ',') FROM sibling_rows" 'sib_race row'
  expect_siblings_readable keyswap-sql-race sib_shared sib_own
  expect_rows 'keyswap sql-race: every database accepts connections again and no control database is left' postgres \
    "SELECT count(*) FROM pg_database WHERE (NOT datallowconn AND datname <> 'template0') OR datname LIKE 'chronicle\\_restore\\_control\\_%'" 0
}

# ---------------------------------------------------------------------------------------------
# scripts/deploy.sh --rollback from a second checkout of the same deployment: the same Docker daemon,
# Compose project and record root, its own copy of deploy.sh and env file. Sets ROLLBACK_STATUS.
ROLLBACK_STATUS=0
run_second_checkout_rollback() { # <log name>
  local second="$DEPLOY/second-checkout"
  /bin/mkdir -p "$second/scripts" "$second/docker"
  /bin/cp "$ROOT_DIR/scripts/deploy.sh" "$second/scripts/deploy.sh"
  /bin/cp "$ROOT_DIR/docker/deployment-state.sh" "$ROOT_DIR/docker/backup-format.sh" "$second/docker/"
  [[ -e "$second/selfhost" ]] || /bin/ln -s "$ROOT_DIR/selfhost" "$second/selfhost"
  {
    printf 'DOMAIN=chronicle.restore-test.internal\nCOMPOSE_PROJECT_NAME=%s\n' "$PROJECT"
    printf 'POSTGRES_USER=%s\nPOSTGRES_DB=%s\nPOSTGRES_PASSWORD=%s\n' "$ROLE" "$DB" "$PG_PASSWORD"
    printf 'JWT_SECRET=%s\nHAZELCAST_SERVER_PASSWORD=%s\nHAZELCAST_CLIENT_PASSWORD=%s\n' \
      "$(openssl rand -hex 16)" "$(openssl rand -hex 16)" "$(openssl rand -hex 16)"
  } >"$second/docker/.env.staging"
  ROLLBACK_STATUS=0
  ( cd "$second" && env -u POSTGRES_DB -u POSTGRES_USER -u COMPOSE_PROJECT_NAME \
      PATH="$RUN_DIR/bin:$BASE_PATH" RIK_REAL_DOCKER="$REAL_DOCKER" RIK_PROJECT="$PROJECT" RIK_STATE="$DEPLOY" \
      CHRONICLE_DEPLOY_STATE_ROOT="$DEPLOY/deploy-state" \
      bash scripts/deploy.sh --environment staging --rollback ) >"$DEPLOY/$1" 2>&1 || ROLLBACK_STATUS=$?
  sed "s/^/    [$1] /" "$DEPLOY/$1"
}

case_fence() {
  printf '\n=== fence: an interrupted restore of chronicle_fe fences deploy.sh until a restore completes ===\n'
  if ! start_deployment fence chronicle_fe chronicle; then fail 'fence: deployment did not start'; return $?; fi
  if ! seed_target || ! run_backup; then fail 'fence: seeding or backup failed'; return $?; fi
  sql "$DB" "INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null
  local daemon state record started_before
  daemon="$("$REAL_DOCKER" info --format '{{.ID}}' | tr ':' '_')"
  state="$DEPLOY/deploy-state/$daemon/$PROJECT"
  record="$state/restore-in-progress"

  # Review 2A-r3 (restore fence before the first change): interrupted as step 3 stops the services,
  # with step 2's config files installed, the restore has already written its record.
  printf '\n--- fence interrupted as the services stop ---\n'
  local started_recorded
  RIK_TERM_AT=down
  RIK_CONFIG_ANSWER=y
  run_restore restore-fence-term-down.log
  RIK_CONFIG_ANSWER=n
  RIK_TERM_AT=""
  if (( RESTORE_STATUS != 0 )) && [[ -s "$DEPLOY/signalled" ]] && grep -q 'Config and secrets restored' "$RESTORE_LOG" &&
     ! grep -q 'Database .* dropped' "$RESTORE_LOG"; then
    pass "fence: the restore was interrupted as step 3 stopped the services, after installing the config (exit $RESTORE_STATUS)"
  else
    fail "fence: the restore was not interrupted at step 3 after the config install (exit $RESTORE_STATUS)"
  fi
  if [[ -f "$record" ]] && grep -qx "BACKUP=$BUNDLE" "$record" && grep -qx 'STEP=stopping-services' "$record" &&
     grep -qx 'PHASE=none' "$record"; then
    pass 'fence: the record was written before the config install, and names the bundle and the step reached'
  else
    fail "fence: no record of the restore interrupted after its config install: $(tr '\n' ' ' <"$record" 2>/dev/null)"
  fi
  started_recorded="$(sed -n 's/^STARTED=//p' "$record" 2>/dev/null)" || started_recorded=""

  printf '\n--- fence interrupted after the dump loaded ---\n'
  RIK_TERM_AT=migrate
  run_restore restore-fence-interrupted.log
  RIK_TERM_AT=""
  if (( RESTORE_STATUS != 0 )) && [[ -s "$DEPLOY/signalled" ]] && grep -q 'Database restored' "$RESTORE_LOG"; then
    pass "fence: the restore was interrupted after the dump loaded, at the Flyway run (exit $RESTORE_STATUS)"
  else
    fail "fence: the restore was not interrupted after loading the dump (exit $RESTORE_STATUS)"
  fi
  if [[ -f "$record" ]] && grep -qx "BACKUP=$BUNDLE" "$record" && grep -qx "DATABASE=$DB" "$record" &&
     grep -qx 'PHASE=migrating' "$record" && [[ -n "$started_recorded" ]] && grep -qx "STARTED=$started_recorded" "$record"; then
    pass 'fence: the record of the rerun names the bundle, the database and the phase reached, and keeps the first run'"'"'s STARTED'
  else
    fail "fence: the restore-in-progress record does not carry the bundle, phase and first start: $(tr '\n' ' ' <"$record" 2>/dev/null)"
  fi

  printf '\n--- fence rerun for another database ---\n'
  run_restore restore-fence-other-target.log chronicle_other
  if (( RESTORE_STATUS != 0 )) && grep -q "was of DATABASE $DB, not chronicle_other" "$RESTORE_LOG" && grep -qx "DATABASE=$DB" "$record"; then
    pass 'fence: a run for another database is refused while the record of the unfinished one stays'
  else
    fail "fence: a run for another database was not refused on the unfinished restore of $DB (exit $RESTORE_STATUS)"
  fi

  printf '\n--- fence deploy.sh --rollback from a second checkout ---\n'
  /bin/mkdir -p "$state"
  printf 'TAG=sha-1111111\nBACKEND_IMAGE=ghcr.io/restore-test/chronicle-backend\nBACKEND_DIGEST=%s\nFRONTEND_IMAGE=ghcr.io/restore-test/chronicle-frontend\nFRONTEND_DIGEST=%s\nSCHEMA=2|2|2\n' \
    "$(printf 'a%.0s' {1..64})" "$(printf 'd%.0s' {1..64})" >"$state/rollback"
  /bin/cp "$state/rollback" "$state/verified"
  started_before="$(started_at)"
  run_second_checkout_rollback rollback-fence.log
  if (( ROLLBACK_STATUS != 0 )) && grep -q 'restore-in-progress' "$DEPLOY/rollback-fence.log" &&
     grep -q "$BUNDLE" "$DEPLOY/rollback-fence.log"; then
    pass 'fence: deploy.sh --rollback refuses, naming the unfinished restore and its bundle'
  else
    fail "fence: deploy.sh --rollback did not refuse on the unfinished restore (exit $ROLLBACK_STATUS)"
  fi
  if ! grep -q 'Initiating manual rollback' "$DEPLOY/rollback-fence.log" && [[ "$(started_at)" == "$started_before" ]]; then
    pass 'fence: the refused rollback did not touch the stack'
  else
    fail 'fence: the refused rollback started the rollback or restarted postgres'
  fi

  printf '\n--- fence rerun, application startup fails ---\n'
  run_restore restore-fence-rerun.log
  if restore_reached_startup; then
    pass "fence: the rerun ran every database step (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "fence: the rerun stopped before its database steps finished (exit $RESTORE_STATUS)"
  fi
  if [[ -f "$record" ]]; then
    pass 'fence: a restore that did not pass its final checks keeps the record'
  else
    fail 'fence: the record was removed by a restore whose application startup failed'
  fi

  printf '\n--- fence rerun, every final check passes ---\n'
  RIK_SERVING=1
  run_restore restore-fence-complete.log
  RIK_SERVING=""
  if (( RESTORE_STATUS == 0 )) && grep -q 'Recovery Complete' "$RESTORE_LOG"; then
    pass 'fence: the serving-mode rerun passed step 10 and reported Recovery Complete'
  else
    fail "fence: the serving-mode rerun did not complete (exit $RESTORE_STATUS)"
    replica_diagnostics
  fi
  if [[ ! -e "$record" ]]; then
    pass 'fence: the completed restore removed the record'
  else
    fail 'fence: the record is still there after a completed restore'
  fi
  expect_rows "fence: $DB holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
}

# ---------------------------------------------------------------------------------------------
# A bundle's encrypted artifacts, as backup-chronicle.sh writes and restore-chronicle.sh reads them.
PBKDF2_ITERATIONS="$(sed -n 's/^BACKUP_PBKDF2_ITERATIONS=//p' "$ROOT_DIR/docker/backup-format.sh")"
bundle_decrypt() { # <encrypted file> <plain file>
  openssl enc -aes-256-cbc -d -salt -pbkdf2 -iter "$PBKDF2_ITERATIONS" -in "$1" -out "$2" -pass "file:$DEPLOY/backup-key"
}
bundle_encrypt() { # <plain file> <encrypted file>
  openssl enc -aes-256-cbc -salt -pbkdf2 -iter "$PBKDF2_ITERATIONS" -in "$1" -out "$2" -pass "file:$DEPLOY/backup-key"
}
archive_member() { # <tar.gz> <path suffix>: prints the first member whose name ends with it
  python3 -I - "$1" "$2" <<'PY'
import sys, tarfile
with tarfile.open(sys.argv[1], "r:gz") as archive:
    for member in archive.getmembers():
        if member.isfile() and member.name.endswith(sys.argv[2]):
            sys.stdout.write(archive.extractfile(member).read().decode())
            break
    else:
        sys.exit(1)
PY
}

# The pg_hba-ssl.conf and postgresql-ssl.conf the pre-2026-12 init-postgres-ssl.sh wrote over the
# repository's (origin/main 07b90c19 generate_postgres_ssl_config).
write_old_generator_ssl_config() { # <postgres-ssl dir>
  cat >"$1/postgresql-ssl.conf" <<'EOF'
# PostgreSQL SSL Configuration
# Add these settings to postgresql.conf or mount as a config file

# Enable SSL
ssl = on

# Certificate files (paths relative to data directory or absolute)
ssl_cert_file = '/var/lib/postgresql/ssl/server.crt'
ssl_key_file = '/var/lib/postgresql/ssl/server.key'
ssl_ca_file = '/var/lib/postgresql/ssl/ca.crt'

# SSL protocol settings
ssl_min_protocol_version = 'TLSv1.2'
ssl_prefer_server_ciphers = on
EOF
  cat >"$1/pg_hba-ssl.conf" <<'EOF'
# PostgreSQL Host-Based Authentication with SSL
# Add these lines to pg_hba.conf

# TYPE  DATABASE        USER            ADDRESS                 METHOD

# Require SSL for all remote connections
hostssl all             all             0.0.0.0/0               scram-sha-256
hostssl all             all             ::/0                    scram-sha-256

# Local connections (within container) - SSL optional
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256

# Docker network connections with SSL required
hostssl all             all             172.16.0.0/12           scram-sha-256
hostssl all             all             10.0.0.0/8              scram-sha-256
hostssl all             all             192.168.0.0/16          scram-sha-256
EOF
}

case_hba() {
  printf '\n=== hba: the restored config keeps the checkout'"'"'s pg_hba-ssl.conf and postgresql-ssl.conf ===\n'
  if ! start_deployment hba chronicle_hb chronicle; then fail 'hba: deployment did not start'; return $?; fi
  local ssl="$DEPLOY/docker/postgres-ssl" file archived="$DEPLOY/config-secrets.tar.gz"
  if ! seed_target; then fail 'hba: seeding failed'; return $?; fi
  write_old_generator_ssl_config "$ssl"
  local host_ca_key_digest
  host_ca_key_digest="$(sha256sum "$ssl/ca/ca.key")"
  if ! run_backup; then fail 'hba: backup failed'; return $?; fi
  for file in pg_hba-ssl.conf postgresql-ssl.conf; do /bin/cp -p "$ROOT_DIR/docker/postgres-ssl/$file" "$ssl/$file"; done
  if bundle_decrypt "$BUNDLE/config-secrets.tar.gz.enc" "$archived" &&
     archive_member "$archived" postgres-ssl/pg_hba-ssl.conf | grep '^hostssl all  *all  *0.0.0.0/0' >/dev/null &&
     ! archive_member "$archived" postgres-ssl/pg_hba-ssl.conf | grep '^local' >/dev/null; then
    pass "hba: the bundle carries the old generator's pg_hba-ssl.conf (no local rule)"
  else
    fail "hba: the bundle does not carry the old generator's pg_hba-ssl.conf (the case does not test the finding)"
  fi
  RIK_CONFIG_ANSWER=y
  run_restore restore-hba.log
  RIK_CONFIG_ANSWER=n
  if restore_reached_startup && grep -q 'Config and secrets restored' "$RESTORE_LOG"; then
    pass "hba: the restore installed the bundle's config and ran every database step (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "hba: the restore did not install the config and run its database steps (exit $RESTORE_STATUS)"
  fi
  for file in pg_hba-ssl.conf postgresql-ssl.conf; do
    if cmp -s "$ssl/$file" "$ROOT_DIR/docker/postgres-ssl/$file"; then
      pass "hba: the restored host has the checkout's postgres-ssl/$file"
    else
      fail "hba: the restore installed the backup's postgres-ssl/$file, not the checkout's"
    fi
  done
  if [[ -f "$ssl/server/server.key" && -f "$ssl/ca/ca.crt" ]]; then
    pass "hba: the bundle's TLS certificates and keys were installed beside them"
  else
    fail "hba: the bundle's TLS material is missing after the restore"
  fi
  # The config archive never carries the CA private key (BACKUP_CONFIG_SSL_FILES); the host's, which
  # signed the restored ca.crt, must survive the config install, unchanged and private.
  if [[ -f "$ssl/ca/ca.key" && "$(sha256sum "$ssl/ca/ca.key")" == "$host_ca_key_digest" &&
        "$(stat -c %a "$ssl/ca/ca.key" 2>/dev/null || stat -f %Lp "$ssl/ca/ca.key")" == 600 ]]; then
    pass "hba: the host's CA private key, which signed the restored ca.crt, is kept (mode 600)"
  else
    fail "hba: the config restore dropped or changed the host's postgres-ssl/ca/ca.key"
  fi
  # A host key that is not the restored CA's is kept aside, never installed as that CA's key.
  local unrelated_digest
  openssl genrsa -out "$ssl/ca/ca.key" 2048 2>/dev/null && /bin/chmod 600 "$ssl/ca/ca.key"
  unrelated_digest="$(sha256sum "$ssl/ca/ca.key")"
  RIK_CONFIG_ANSWER=y
  run_restore restore-hba-unrelated-key.log
  RIK_CONFIG_ANSWER=n
  local kept="$DEPLOY/docker/postgres-ssl-kept-keys"
  # The CA private keys kept on the host (postgres-ssl/ca and the archive beside it) whose bytes are <digest>.
  kept_ca_keys() { # <sha256>
    local file
    for file in "$ssl"/ca/ca.key* "$kept"/ca.key.*; do
      [[ -f "$file" && "$(sha256sum "$file" | cut -d' ' -f1)" == "$1" ]] && printf '%s\n' "$file"
    done
    return 0
  }
  if restore_reached_startup && [[ ! -e "$ssl/ca/ca.key" ]] &&
     [[ "$(kept_ca_keys "${unrelated_digest%% *}")" == "$kept"/ca.key.* ]] &&
     grep -q "kept as $kept/ca.key." "$RESTORE_LOG"; then
    pass "hba: a host CA key that is not the restored ca.crt's is kept aside in postgres-ssl-kept-keys, beside postgres-ssl, with a warning"
  else
    fail "hba: a host CA key that is not the restored ca.crt's was installed, lost or not reported (exit $RESTORE_STATUS): $(kept_ca_keys "${unrelated_digest%% *}" | tr '\n' ' ')"
  fi
  # Review 2A-r4 should-fix: a later config restore keeps the key the first one kept aside.
  RIK_CONFIG_ANSWER=y
  run_restore restore-hba-unrelated-key-again.log
  RIK_CONFIG_ANSWER=n
  local first_kept
  first_kept="$(kept_ca_keys "${unrelated_digest%% *}" | sed -n 1p)"
  if restore_reached_startup && [[ -n "$first_kept" ]] &&
     [[ "$(stat -c %a "$first_kept" 2>/dev/null || stat -f %Lp "$first_kept")" == 600 ]]; then
    pass "hba: after a second config restore the key the first one kept aside is still on the host (mode 600): $(kept_ca_keys "${unrelated_digest%% *}" | tr '\n' ' ')"
  else
    fail "hba: a second config restore lost the CA private key the first one kept aside (exit $RESTORE_STATUS)"
  fi

  # Coordinator's item (2A-r4): a disaster-recovery restore onto a fresh host. The project has no
  # postgres container, no volumes and no TLS material at all (no ca.key either: backups never carry
  # it), only the checkout's two postgres-ssl files. The restore, with its config confirmed and
  # nothing else done by the operator, must leave postgres, the replica and the backend's path
  # serving over TLS with the restored ca.crt; and the first certificate renewal afterwards
  # (init-postgres-ssl.sh --renew) must work without a manual step.
  printf '\n--- hba fresh host without the CA private key ---\n'
  local primary_ca replica_tls
  if ! remove_run_project "$PROJECT"; then fail 'hba fresh-host: the project could not be removed'; return $?; fi
  /bin/rm -rf -- "${ssl:?}/ca" "${ssl:?}/server" "${ssl:?}/client"
  RIK_CONFIG_ANSWER=y
  RIK_SERVING=1
  run_restore restore-hba-fresh-host.log
  RIK_SERVING=""
  RIK_CONFIG_ANSWER=n
  if (( RESTORE_STATUS == 0 )) && grep -q 'Recovery Complete' "$RESTORE_LOG" && grep -q 'a fresh host' "$RESTORE_LOG"; then
    pass 'hba fresh-host: the restore onto a host with no postgres, no volumes and no TLS material completed'
  else
    fail "hba fresh-host: the restore onto a fresh host did not complete (exit $RESTORE_STATUS)"
    replica_diagnostics
  fi
  if [[ -f "$ssl/ca/ca.crt" && -f "$ssl/server/server.crt" && ! -e "$ssl/ca/ca.key" ]]; then
    pass 'hba fresh-host: the restored ca.crt and server certificate are installed, and the host has no CA private key'
  else
    fail 'hba fresh-host: the restored TLS material is not what the case tests (ca.crt and server.crt, no ca.key)'
  fi
  expect_rows 'hba fresh-host: the replica streams from the primary over TLS' postgres \
    "SELECT count(*) > 0 AND bool_and(s.ssl) FROM pg_stat_replication r JOIN pg_stat_ssl s ON s.pid = r.pid WHERE r.state = 'streaming'" t
  # The backend's path: host postgres on the project network, sslmode=verify-full against the
  # restored ca.crt (the backend mounts it as /app/ssl/ca.crt); from the replica container, whose
  # ssl-run/ca.crt is its copy of that file.
  replica_tls_login() {
    # shellcheck disable=SC2016 # expanded by the container's shell
    "$REAL_DOCKER" exec "${PROJECT}-chronicle-postgres-replica" sh -euc '
      exec psql -X -qAt "host=postgres port=5432 dbname=${POSTGRES_DB:-chronicle} user=${POSTGRES_USER:-chronicle} sslmode=verify-full sslrootcert=/var/lib/postgresql/ssl-run/ca.crt" \
        -c "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"' 2>&1
  }
  primary_ca="$(sha256sum <"$ssl/ca/ca.crt" | cut -d' ' -f1)"
  if replica_tls="$(replica_tls_login)" && [[ "$replica_tls" == t ]] &&
     [[ "$("$REAL_DOCKER" exec "${PROJECT}-chronicle-postgres-replica" sha256sum /var/lib/postgresql/ssl-run/ca.crt | cut -d' ' -f1)" == "$primary_ca" ]]; then
    pass 'hba fresh-host: a TLS login to host postgres with sslmode=verify-full against the restored ca.crt succeeds (the backend'"'"'s path)'
  else
    fail "hba fresh-host: a verify-full TLS login with the restored ca.crt failed: $(tr '\n' ' ' <<<"$replica_tls")"
  fi

  printf '\n--- hba fresh host, first certificate renewal ---\n'
  local image renew_log="$DEPLOY/renew.log"
  image="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["services"]["postgres"]["image"])' "$DEPLOY/compose.json")"
  if "$REAL_DOCKER" run --rm --network none -u 0 --entrypoint bash -v "$DEPLOY/docker:/work" "$image" \
       /work/init-postgres-ssl.sh --renew >"$renew_log" 2>&1 &&
     [[ "$(sha256sum <"$ssl/ca/ca.crt" | cut -d' ' -f1)" != "$primary_ca" ]] &&
     openssl verify -CAfile "$ssl/ca/ca.crt" "$ssl/server/server.crt" >/dev/null 2>&1; then
    pass 'hba fresh-host: init-postgres-ssl.sh --renew issued a new CA and server certificate with no CA private key on the host'
  else
    fail "hba fresh-host: init-postgres-ssl.sh --renew failed after the restore: $(tail -n 3 "$renew_log" | tr '\n' ' ')"
  fi
  if "$REAL_DOCKER" restart "$PG" "${PROJECT}-chronicle-postgres-replica" >/dev/null && wait_for_sql; then
    local _attempt
    for _attempt in $(seq 1 30); do
      [[ "$(sql postgres "SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming'" 2>/dev/null)" == 0 ]] || break
      sleep 3
    done
  fi
  expect_rows 'hba fresh-host renewed: the replica streams from the primary over TLS' postgres \
    "SELECT count(*) > 0 AND bool_and(s.ssl) FROM pg_stat_replication r JOIN pg_stat_ssl s ON s.pid = r.pid WHERE r.state = 'streaming'" t
  if replica_tls="$(replica_tls_login)" && [[ "$replica_tls" == t ]]; then
    pass 'hba fresh-host renewed: a verify-full TLS login against the renewed ca.crt succeeds'
  else
    fail "hba fresh-host renewed: a verify-full TLS login against the renewed ca.crt failed: $(tr '\n' ' ' <<<"$replica_tls")"
  fi
}

# ---------------------------------------------------------------------------------------------
# A v2 bundle, as the published release writes it, made from a v3 bundle of this deployment (see the
# header): <v2 bundle> must not exist.
make_v2_bundle() { # <v3 bundle> <v2 bundle>
  local work="$DEPLOY/v2-work"
  /bin/mkdir -p "$work"
  /bin/cp -R "$1" "$2" &&
    bundle_decrypt "$2/deployment-manifest.tar.gz.enc" "$work/deployment.tar.gz" &&
    bundle_decrypt "$2/config-secrets.tar.gz.enc" "$work/config.tar.gz" &&
    python3 -I - "$work/deployment.tar.gz" "$work/config.tar.gz" "$DEPLOY/docker/postgres-ssl/ca/ca.key" <<'PY' &&
import io, json, sys, tarfile
def rewrite(path, edit):
    with tarfile.open(path, "r:gz") as source:
        members = [(m, source.extractfile(m).read() if m.isfile() else None) for m in source.getmembers()]
    with tarfile.open(path, "w:gz") as out:
        for member, data in edit(members):
            if data is None:
                out.addfile(member)
            else:
                member.size = len(data)
                out.addfile(member, io.BytesIO(data))
def evidence_v2(members):
    for member, data in members:
        if data is not None and member.name.endswith("deployment/deployment-manifest.json"):
            document = json.loads(data)
            document["schema_version"] = 2
            data = (json.dumps(document, indent=4) + "\n").encode()
        yield member, data
def with_ca_key(members):
    yield from members
    crt = next(m for m, data in members if data is not None and m.name.endswith("postgres-ssl/ca/ca.crt"))
    key = tarfile.TarInfo(crt.name[: -len("ca.crt")] + "ca.key")
    key.mode, key.mtime, key.uid, key.gid, key.uname, key.gname = 0o600, crt.mtime, crt.uid, crt.gid, crt.uname, crt.gname
    yield key, open(sys.argv[3], "rb").read()
rewrite(sys.argv[1], evidence_v2)
rewrite(sys.argv[2], with_ca_key)
PY
    bundle_encrypt "$work/deployment.tar.gz" "$2/deployment-manifest.tar.gz.enc" &&
    bundle_encrypt "$work/config.tar.gz" "$2/config-secrets.tar.gz.enc" &&
    python3 -I - "$2" <<'PY'
import hashlib, json, os, sys
bundle = sys.argv[1]
path = os.path.join(bundle, "manifest.json")
manifest = json.load(open(path))
del manifest["deployment"]
manifest["schema_version"] = 2
for name in ("deployment-manifest.tar.gz.enc", "config-secrets.tar.gz.enc"):
    manifest["checksums"][name] = hashlib.sha256(open(os.path.join(bundle, name), "rb").read()).hexdigest()
with open(path, "w") as out:
    json.dump(manifest, out, indent=4)
    out.write("\n")
PY
}

case_legacy() {
  printf '\n=== legacy: v2 bundles of the published release ===\n'
  local bundles="$RUN_DIR/legacy-bundles" shared_key="$RUN_DIR/legacy-backup-key" other_v2 live_v2
  local keyring_before started_before
  /bin/mkdir -p "$bundles"
  other_v2="$bundles/20261201_010000"
  # The other deployment: the same database and role names, its own TDE key and Flyway history.
  if ! start_deployment legacyother chronicle chronicle; then fail 'legacy: the other deployment did not start'; return $?; fi
  /bin/cp "$DEPLOY/backup-key" "$shared_key"
  if ! seed_target || ! run_backup || ! make_v2_bundle "$BUNDLE" "$other_v2"; then
    fail 'legacy: the other deployment'"'"'s v2 bundle could not be made'
    return $?
  fi
  # The deployment restored (start_deployment removes the other one first), its backups encrypted with the same backup key.
  if ! start_deployment legacy chronicle chronicle; then fail 'legacy: deployment did not start'; return $?; fi
  /bin/cp "$shared_key" "$DEPLOY/backup-key"
  live_v2="$DEPLOY/backups/20261201_020000"   # under the backup root, where --verify takes a bundle
  if ! seed_target || ! run_backup || ! make_v2_bundle "$BUNDLE" "$live_v2"; then
    fail 'legacy: the v2 bundle could not be made'
    return $?
  fi
  sql "$DB" "INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null || { fail 'legacy: seeding failed'; return $?; }

  printf '\n--- legacy verify ---\n'
  BUNDLE="$live_v2"
  run_verify verify-legacy.log
  if (( VERIFY_STATUS != 0 )) && grep -q 'v2 bundle' "$DEPLOY/verify-legacy.log" && grep -q 'restore-chronicle.sh' "$DEPLOY/verify-legacy.log"; then
    pass 'legacy verify: backup-chronicle.sh --verify refuses a v2 bundle and names the restore that identifies it'
  else
    fail "legacy verify: --verify did not refuse the v2 bundle naming the restore (exit $VERIFY_STATUS): $(grep -m1 ERROR "$DEPLOY/verify-legacy.log" | sed 's/^.*ERROR[^ ]* //')"
  fi

  printf '\n--- legacy other ---\n'
  BUNDLE="$other_v2"
  keyring_before="$(keyring_sha)" || keyring_before=unreadable
  started_before="$(started_at)" || started_before=unknown
  run_restore restore-legacy-other.log
  if (( RESTORE_STATUS != 0 )) && grep -q 'another deployment' "$RESTORE_LOG"; then
    pass 'legacy other: the v2 bundle of another deployment with the same names is refused'
  else
    fail "legacy other: the other deployment's v2 bundle was not refused as another deployment's (exit $RESTORE_STATUS)"
  fi
  if ! grep -q 'Stopping all services' "$RESTORE_LOG" && [[ "$(started_at)" == "$started_before" && "$(keyring_sha)" == "$keyring_before" ]]; then
    pass 'legacy other: nothing was stopped, restarted or rekeyed'
  else
    fail 'legacy other: the refused restore changed the services or the keyring'
  fi
  expect_rows 'legacy other: the live database keeps its rows' "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'after-backup,before-backup'

  printf '\n--- legacy no-live ---\n'
  BUNDLE="$live_v2"
  "$REAL_DOCKER" stop "$PG" >/dev/null || { fail 'legacy no-live: postgres could not be stopped'; return $?; }
  run_restore restore-legacy-nolive.log
  if (( RESTORE_STATUS != 0 )) && grep -q 'identified only against the live database' "$RESTORE_LOG" &&
     ! grep -q 'Stopping all services' "$RESTORE_LOG"; then
    pass 'legacy no-live: with no running target the v2 bundle is refused before anything changes'
  else
    fail "legacy no-live: the v2 bundle was not refused for want of a live target (exit $RESTORE_STATUS)"
  fi
  if [[ "$("$REAL_DOCKER" inspect --format '{{.State.Running}}' "$PG")" == false ]]; then
    pass 'legacy no-live: postgres was not started'
  else
    fail 'legacy no-live: the refused restore started postgres'
  fi
  "$REAL_DOCKER" start "$PG" >/dev/null && wait_for_sql || { fail 'legacy: postgres did not come back'; return $?; }

  # Review 2A-r3 (v2 identity for cloned deployments): the target's own v2 bundle matches the live
  # database, but so would one of a clone of this deployment (same names, key and Flyway history):
  # without the operator's confirmation of the bundle's sha256 it is refused before anything
  # changes, naming the variable and the digest; a confirmation of another digest is refused too.
  printf '\n--- legacy unconfirmed ---\n'
  local digest
  keyring_before="$(keyring_sha)" || keyring_before=unreadable
  started_before="$(started_at)" || started_before=unknown
  run_restore restore-legacy-unconfirmed.log
  digest="$(sed -n 's/.*CHRONICLE_RESTORE_V2_CONFIRM=\([0-9a-f]\{64\}\).*/\1/p' "$RESTORE_LOG" | sed -n 1p)"
  if (( RESTORE_STATUS != 0 )) && grep -q 'a clone of this deployment' "$RESTORE_LOG" && [[ -n "$digest" ]] &&
     grep -q 'Refused before anything changed' "$RESTORE_LOG" && [[ "$(started_at)" == "$started_before" && "$(keyring_sha)" == "$keyring_before" ]]; then
    pass 'legacy unconfirmed: a v2 bundle that matches the live database is refused without the operator'"'"'s confirmation, naming its sha256; nothing changed'
  else
    fail "legacy unconfirmed: the v2 bundle was not refused for want of the operator's confirmation (exit $RESTORE_STATUS)"
  fi
  # The refusal's last line is the command that restores the bundle once confirmed, every part
  # filled in: the operator works nothing out.
  local printed
  printed="$(tail -n 1 "$RESTORE_LOG")"
  if [[ "$printed" == *"CHRONICLE_RESTORE_V2_CONFIRM=${digest} "* && "$printed" == *"/docker/restore-chronicle.sh $BUNDLE "* &&
        "$printed" == *" $DEPLOY/backup-key" ]]; then
    pass 'legacy unconfirmed: the refusal ends with the full command, the confirmation of this bundle filled in'
  else
    fail "legacy unconfirmed: the refusal does not end with the full command: ${printed}"
  fi
  RIK_V2_CONFIRM="$(printf 'f%.0s' {1..64})"
  run_restore restore-legacy-misconfirmed.log
  if (( RESTORE_STATUS != 0 )) && grep -q 'CHRONICLE_RESTORE_V2_CONFIRM names bundle sha256 f*, not this one' "$RESTORE_LOG"; then
    pass 'legacy unconfirmed: a confirmation of another bundle is refused'
  else
    fail "legacy unconfirmed: a confirmation naming another bundle was not refused (exit $RESTORE_STATUS)"
  fi
  if [[ "$(tail -n 1 "$RESTORE_LOG")" == "$printed" ]]; then
    pass 'legacy unconfirmed: the refusal of another bundle'"'"'s confirmation ends with the same command, this bundle'"'"'s digest filled in'
  else
    fail "legacy unconfirmed: the refusal of the wrong confirmation does not end with the command: $(tail -n 1 "$RESTORE_LOG")"
  fi
  RIK_V2_CONFIRM=""

  # Coordinator, on 675a1e68: the printed command, run exactly as printed, restores the bundle; the
  # restore-in-progress record keeps the same command (RERUN) for deploy.sh to print.
  printf '\n--- legacy unconfirmed, the printed command run as it is ---\n'
  run_printed_command restore-legacy-printed.log "$printed"
  if restore_reached_startup && grep -q 'LEGACY_V2_RESTORE confirmed by the operator' "$RESTORE_LOG"; then
    pass 'legacy printed: the command the refusal printed, run as it is, restores the bundle'
  else
    fail "legacy printed: the printed command did not restore the bundle (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  expect_rows "legacy printed: $DB holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
  local printed_record
  printed_record="$DEPLOY/deploy-state/$("$REAL_DOCKER" info --format '{{.ID}}' | tr ':' '_')/$PROJECT/restore-in-progress"
  if [[ "$(sed -n 's/^RERUN=//p' "$printed_record" 2>/dev/null)" == "$printed" ]]; then
    pass 'legacy printed: the restore-in-progress record'"'"'s RERUN is the printed command'
  else
    fail "legacy printed: the record's RERUN is not the printed command: $(sed -n 's/^RERUN=//p' "$printed_record" 2>&1)"
  fi
  RIK_V2_CONFIRM="$digest"

  # Review 2A-r3 item 4: a v2 restore interrupted on either side of CREATE DATABASE (after its DROP)
  # is finished by running it again with the same bundle: the proof of identity it took against
  # the live database before the DROP is in its record, bound to the bundle's digest.
  local daemon record variant
  daemon="$("$REAL_DOCKER" info --format '{{.ID}}' | tr ':' '_')"
  record="$DEPLOY/deploy-state/$daemon/$PROJECT/restore-in-progress"
  for variant in create created; do
    printf '\n--- legacy interrupted %s CREATE DATABASE, then run again ---\n' "$([[ $variant == create ]] && echo before || echo after)"
    RIK_TERM_AT="$variant"
    run_restore "restore-legacy-term-$variant.log"
    RIK_TERM_AT=""
    if (( RESTORE_STATUS != 0 )) && [[ -s "$DEPLOY/signalled" ]] && grep -q 'Database chronicle dropped' "$RESTORE_LOG"; then
      pass "legacy term-$variant: the v2 restore was interrupted after its DROP (exit $RESTORE_STATUS)"
    else
      fail "legacy term-$variant: the v2 restore was not interrupted after its DROP (exit $RESTORE_STATUS)"
    fi
    if [[ -f "$record" ]] && grep -q '^FORMAT=2$' "$record" && grep -Eq '^BUNDLE_SHA256=[0-9a-f]{64}$' "$record" &&
       grep -q '^IDENTITY=LEGACY_V2_RESTORE ' "$record" &&
       grep -qx 'PHASE=creating' "$record" &&
       [[ "$(sql postgres "SELECT count(*) FROM pg_database WHERE datname = '$DB'")" == "$([[ $variant == create ]] && echo 0 || echo 1)" ]]; then
      pass "legacy term-$variant: the record binds the v2 proof to the bundle's digest and names the phase reached (creating; $DB $([[ $variant == create ]] && echo absent || echo created))"
    else
      fail "legacy term-$variant: the record does not bind the v2 proof and phase: $(tr '\n' ' ' <"$record" 2>/dev/null)"
    fi
    # Review 2A-r5: a record written before the operator's confirmation existed (its IDENTITY
    # without operator_confirmed), at phase dropping (the database gone) or created: resumed only
    # once the operator confirms the bundle's digest, on the recorded proof.
    local old_phase old_count
    old_phase="$([[ $variant == create ]] && echo dropping || echo created)"
    sed -i.bak -e 's/ operator_confirmed=CHRONICLE_RESTORE_V2_CONFIRM$//' -e "s/^PHASE=.*/PHASE=${old_phase}/" "$record" &&
      /bin/rm -f -- "$record.bak"
    old_count="$(sql postgres "SELECT count(*) FROM pg_database WHERE datname = '$DB'")"
    RIK_V2_CONFIRM=""
    run_restore "restore-legacy-oldrecord-$old_phase.log"
    if (( RESTORE_STATUS != 0 )) && grep -q 'before the operator'"'"'s confirmation existed' "$RESTORE_LOG" &&
       ! grep -q 'LEGACY_V2_RESTORE resumed' "$RESTORE_LOG" && ! grep -q 'Stopping all services' "$RESTORE_LOG" &&
       [[ "$(tail -n 1 "$RESTORE_LOG")" == *"CHRONICLE_RESTORE_V2_CONFIRM=${digest} "* ]] &&
       ! grep -q 'operator_confirmed' "$record" && grep -qx "PHASE=${old_phase}" "$record" &&
       [[ "$(sql postgres "SELECT count(*) FROM pg_database WHERE datname = '$DB'")" == "$old_count" ]]; then
      pass "legacy oldrecord-$old_phase: a record without the operator's confirmation, at phase $old_phase, is not resumed without it; the refusal ends with the command, its digest filled in, and changes nothing"
    else
      fail "legacy oldrecord-$old_phase: the unconfirmed old record was resumed or the refusal was not as expected (exit $RESTORE_STATUS): $(tail -n 1 "$RESTORE_LOG")"
    fi
    RIK_V2_CONFIRM="$digest"
    run_restore "restore-legacy-retry-$variant.log"
    if restore_reached_startup && grep -q 'LEGACY_V2_RESTORE resumed' "$RESTORE_LOG" &&
       grep -q 'LEGACY_V2_RESTORE confirmed by the operator for the unfinished restore' "$RESTORE_LOG" &&
       grep -q '^IDENTITY=LEGACY_V2_RESTORE .* operator_confirmed=CHRONICLE_RESTORE_V2_CONFIRM$' "$record"; then
      pass "legacy retry-$variant: the same v2 bundle, run again with the operator's confirmation, resumed on its recorded proof (now holding the confirmation) and ran every database step"
    else
      fail "legacy retry-$variant: the v2 bundle could not be restored again after the interruption (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
    fi
    expect_rows "legacy retry-$variant: $DB holds the backup's rows" "$DB" \
      "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
  done

  printf '\n--- legacy live ---\n'
  # With its config (step 2 confirmed): the v2 archive's own ca.key is left out, the host's kept.
  local host_ca_key_digest
  host_ca_key_digest="$(sha256sum "$DEPLOY/docker/postgres-ssl/ca/ca.key")"
  RIK_CONFIG_ANSWER=y
  run_restore restore-legacy-live.log
  RIK_CONFIG_ANSWER=n
  if restore_reached_startup && grep -q 'LEGACY_V2_RESTORE' "$RESTORE_LOG"; then
    pass "legacy live: the target's own v2 bundle, confirmed by the operator, was identified (or resumed on its recorded proof) and restored (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "legacy live: the target's own v2 bundle was not restored (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  if grep -q 'ca/ca.key is not part of the restore contract' "$RESTORE_LOG"; then
    pass 'legacy live: the v2 config archive'"'"'s ca.key is left out of the install'
  else
    fail 'legacy live: the restore does not say it leaves the v2 archive'"'"'s ca.key out'
  fi
  if grep -q 'Config and secrets restored' "$RESTORE_LOG" && [[ -f "$DEPLOY/docker/postgres-ssl/ca/ca.key" &&
       "$(sha256sum "$DEPLOY/docker/postgres-ssl/ca/ca.key")" == "$host_ca_key_digest" ]] &&
     grep -q 'belongs to the restored ca.crt and is kept' "$RESTORE_LOG"; then
    pass "legacy live: the v2 config was installed and the host's own CA private key kept"
  else
    fail "legacy live: the v2 config install dropped or changed the host's postgres-ssl/ca/ca.key"
  fi
  expect_rows "legacy live: $DB holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
  RIK_V2_CONFIRM=""
}

case_legacy_vault() {
  printf '\n=== legacy-vault: v2 bundles of deployments whose principal keys are in Vault ===\n'
  local bundles="$RUN_DIR/legacy-vault-bundles" shared_key="$RUN_DIR/legacy-vault-backup-key" other_v2 live_v2
  local started_before custody
  /bin/mkdir -p "$bundles"
  other_v2="$bundles/20261201_010000"
  RIK_TDE_PROVIDER=vault
  # The other deployment: the same database, role, key and provider names, its own Vault, key and Flyway history.
  if ! start_deployment vaultother chronicle chronicle; then
    RIK_TDE_PROVIDER="file"; fail 'legacy-vault: the other deployment did not start'; return $?
  fi
  /bin/cp "$DEPLOY/backup-key" "$shared_key"
  if ! seed_target || ! run_backup || ! make_v2_bundle "$BUNDLE" "$other_v2"; then
    RIK_TDE_PROVIDER="file"; fail 'legacy-vault: the other deployment'"'"'s v2 bundle could not be made'; return $?
  fi
  if ! start_deployment vault chronicle chronicle; then
    RIK_TDE_PROVIDER="file"; fail 'legacy-vault: deployment did not start'; return $?
  fi
  RIK_TDE_PROVIDER="file"
  /bin/cp "$shared_key" "$DEPLOY/backup-key"
  live_v2="$DEPLOY/backups/20261201_020000"
  if ! seed_target || ! run_backup || ! make_v2_bundle "$BUNDLE" "$live_v2"; then
    fail 'legacy-vault: the v2 bundle could not be made'; return $?
  fi
  custody="$(sql "$DB" "SELECT k.key_name || '|' || k.provider_name || '|' || p.type FROM pg_tde_key_info() k JOIN pg_tde_list_all_database_key_providers() p ON p.name = k.provider_name")"
  if [[ "$custody" == 'chronicle-principal-key|chronicle-vault|vault-v2' ]]; then
    pass "legacy-vault: $DB is encrypted under chronicle-principal-key in the deployment's Vault (provider vault-v2)"
  else
    fail "legacy-vault: $DB is not under the Vault provider (${custody:-no key}); the case does not test the Vault path"
    return $?
  fi
  # The clone's v2 bundle: a backup of the target's database holding a row the target then loses,
  # as a copy of its volumes (or a restore of one of its backups) that went on by itself would
  # be backed up. It names the same database and role, its key is the same key in the same Vault
  # and its Flyway history is the target's.
  local clone_v2="$bundles/20261201_030000"
  if ! sql "$DB" "INSERT INTO restore_marker VALUES ('clone-only')" >/dev/null || ! run_backup ||
     ! make_v2_bundle "$BUNDLE" "$clone_v2" || ! sql "$DB" "DELETE FROM restore_marker WHERE note = 'clone-only'" >/dev/null; then
    fail 'legacy-vault: the clone'"'"'s v2 bundle could not be made'; return $?
  fi
  sql "$DB" "INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null || { fail 'legacy-vault: seeding failed'; return $?; }

  printf '\n--- legacy-vault other ---\n'
  BUNDLE="$other_v2"
  started_before="$(started_at)" || started_before=unknown
  run_restore restore-legacy-vault-other.log
  if (( RESTORE_STATUS != 0 )) && grep -q 'Flyway history is not .*another deployment' "$RESTORE_LOG"; then
    pass 'legacy-vault other: the v2 bundle of another Vault deployment with the same names is refused by its Flyway history'
  else
    fail "legacy-vault other: the other deployment's v2 bundle was not refused as another deployment's (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  if ! grep -q 'Stopping all services' "$RESTORE_LOG" && [[ "$(started_at)" == "$started_before" ]]; then
    pass 'legacy-vault other: nothing was stopped or restarted'
  else
    fail 'legacy-vault other: the refused restore changed the services'
  fi
  expect_rows 'legacy-vault other: the live database keeps its rows' "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'after-backup,before-backup'

  # Review 2A-r3 (v2 identity for cloned deployments), with Vault custody: nothing in a v2 bundle
  # tells the target's own from a clone's, so either is refused before anything changes until
  # the operator confirms the bundle's sha256, and the confirmation of one does not admit the other.
  printf '\n--- legacy-vault clone ---\n'
  local clone_digest own_digest
  v2_digest_of() { sed -n 's/.*CHRONICLE_RESTORE_V2_CONFIRM=\([0-9a-f]\{64\}\).*/\1/p' "$RESTORE_LOG" | sed -n 1p; }
  RIK_V2_CONFIRM=""
  BUNDLE="$clone_v2"
  started_before="$(started_at)" || started_before=unknown
  run_restore restore-legacy-vault-clone.log
  clone_digest="$(v2_digest_of)"
  if (( RESTORE_STATUS != 0 )) && grep -q 'a clone of this deployment' "$RESTORE_LOG" && [[ -n "$clone_digest" ]] &&
     grep -q 'Refused before anything changed' "$RESTORE_LOG" && [[ "$(started_at)" == "$started_before" ]]; then
    pass 'legacy-vault clone: the v2 bundle of a clone of the target (same names, Vault key and Flyway history) is refused without the operator'"'"'s confirmation; nothing changed'
  else
    fail "legacy-vault clone: the clone's v2 bundle was not refused for want of the operator's confirmation (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  BUNDLE="$live_v2"
  run_restore restore-legacy-vault-unconfirmed.log
  own_digest="$(v2_digest_of)"
  if (( RESTORE_STATUS != 0 )) && grep -q 'a clone of this deployment' "$RESTORE_LOG" && [[ -n "$own_digest" && "$own_digest" != "$clone_digest" ]]; then
    pass 'legacy-vault clone: the target'"'"'s own v2 bundle is refused the same way without the confirmation, under its own sha256'
  else
    fail "legacy-vault clone: the target's own v2 bundle was not refused for want of the confirmation, or under the clone's digest (exit $RESTORE_STATUS)"
  fi
  BUNDLE="$clone_v2"
  RIK_V2_CONFIRM="$own_digest"
  run_restore restore-legacy-vault-clone-misconfirmed.log
  if (( RESTORE_STATUS != 0 )) && grep -q "CHRONICLE_RESTORE_V2_CONFIRM names bundle sha256 ${own_digest}, not this one" "$RESTORE_LOG"; then
    pass 'legacy-vault clone: the confirmation of the target'"'"'s own bundle does not admit the clone'"'"'s'
  else
    fail "legacy-vault clone: the clone's v2 bundle was not refused under the own bundle's confirmation (exit $RESTORE_STATUS)"
  fi
  expect_rows 'legacy-vault clone: the live database keeps its rows' "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'after-backup,before-backup'

  printf '\n--- legacy-vault live ---\n'
  BUNDLE="$live_v2"
  run_restore restore-legacy-vault-live.log
  RIK_V2_CONFIRM=""
  if restore_reached_startup && grep -q 'LEGACY_V2_RESTORE .*key_custody=vault' "$RESTORE_LOG" &&
     grep -q 'LEGACY_V2_RESTORE confirmed by the operator' "$RESTORE_LOG"; then
    pass "legacy-vault live: the target's own v2 bundle, confirmed by the operator, was identified (key_custody=vault) and restored (exit $RESTORE_STATUS at the shimmed application startup)"
  else
    fail "legacy-vault live: the target's own v2 bundle was not restored (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  expect_rows "legacy-vault live: $DB holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'
  custody="$(sql "$DB" "SELECT k.key_name || '|' || k.provider_name || '|' || p.type || '|' || pg_tde_is_encrypted('restore_marker') FROM pg_tde_key_info() k JOIN pg_tde_list_all_database_key_providers() p ON p.name = k.provider_name")"
  if [[ "$custody" == 'chronicle-principal-key|chronicle-vault|vault-v2|true' ]]; then
    pass "legacy-vault live: the restored $DB is encrypted under the Vault key again"
  else
    fail "legacy-vault live: the restored $DB is not under the Vault key (${custody:-no key})"
  fi
  if restart_postgres && expect_rows "legacy-vault live: after a restart $DB is read with the key from Vault" "$DB" \
       "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'; then
    :
  fi
}

# ---------------------------------------------------------------------------------------------
# Every privilege of database <db> as sorted text lines (tests/security/lib/privilege-snapshot.sql).
privilege_snapshot() { # <db>
  sql "$1" "$(<"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql")"
}

case_privileges() {
  printf '\n=== privileges: the restored chronicle_pv has the backup'"'"'s privileges, grants and revokes ===\n'
  if ! start_deployment privileges chronicle_pv chronicle; then fail 'privileges: deployment did not start'; return $?; fi
  local before after daemon record
  daemon="$("$REAL_DOCKER" info --format '{{.ID}}' | tr ':' '_')"
  record="$DEPLOY/deploy-state/$daemon/$PROJECT/restore-in-progress"
  # The application's tables, an audit table and the participant token key, a sequence and a
  # function, owned by the deployment's role and so granted to the runtime roles by the default
  # privileges docker/init-db-roles.sql set at first initialization; pg_stat_statements with V17's
  # revoke of pg_stat_statements_reset (its members' privileges are dumped relative to what they
  # had when the extension was created under those default privileges); then init-db-roles.sql again,
  # as after the application created its tables, revoking what it revokes; and database privileges
  # of the deployment's own.
  if ! seed_target || ! sql "$DB" "
      CREATE TABLE audit (id integer); CREATE TABLE chronicle_participant_token_key (k bytea);
      CREATE SEQUENCE app_sequence;
      CREATE FUNCTION app_function() RETURNS integer LANGUAGE sql AS 'SELECT 1';
      REVOKE ALL ON FUNCTION app_function() FROM PUBLIC;
      CREATE EXTENSION pg_stat_statements WITH SCHEMA public;
      REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM PUBLIC, chronicle_app, chronicle_admin, chronicle;
      REVOKE CONNECT, TEMPORARY ON DATABASE chronicle_pv FROM PUBLIC;
      GRANT CONNECT ON DATABASE chronicle_pv TO chronicle_app, chronicle_admin" >/dev/null ||
     ! "$REAL_DOCKER" exec -e PGPASSWORD="$PG_PASSWORD" "$PG" psql -X -v ON_ERROR_STOP=1 -q -h 127.0.0.1 \
        -U "$ROLE" -d "$DB" -f /docker-entrypoint-initdb.d/10-init-db-roles.sql >/dev/null 2>&1; then
    fail 'privileges: seeding failed'
    return $?
  fi
  if ! before="$(privilege_snapshot "$DB")" || ! run_backup; then fail 'privileges: snapshot or backup failed'; return $?; fi
  if grep '^relation studies r .*chronicle_app=arwd/' <<<"$before" >/dev/null &&
     grep '^relation audit r .*chronicle_app=a/' <<<"$before" >/dev/null &&
     grep '^default ' <<<"$before" >/dev/null && grep '^database .*chronicle_app=c/' <<<"$before" >/dev/null &&
     grep '^function pg_stat_statements_reset(' <<<"$before" | grep -v 'chronicle_app=' >/dev/null; then
    pass 'privileges: before the backup chronicle_app reads studies, only appends to audit, and has default and database privileges'
  else
    fail "privileges: the seeded privileges are not what the case tests: $(tr '\n' ' ' <<<"$before")"
  fi

  printf '\n--- privileges restore, every final check passes ---\n'
  RIK_SERVING=1
  run_restore restore-privileges.log
  RIK_SERVING=""
  if (( RESTORE_STATUS == 0 )) && grep -q 'Recovery Complete' "$RESTORE_LOG"; then
    pass 'privileges: the restore passed step 10 and reported Recovery Complete'
  else
    fail "privileges: the restore did not complete (exit $RESTORE_STATUS)"
    replica_diagnostics
  fi
  if ! after="$(privilege_snapshot "$DB")"; then
    fail 'privileges: the restored database'"'"'s privileges could not be read'
  elif [[ "$after" == "$before" ]]; then
    pass "privileges: every relation ACL, default ACL, the schema ACL and the database ACL are the backup's ($(wc -l <<<"$before" | tr -d ' ') rows)"
  else
    fail "privileges: the restored privileges differ from the backup's: $(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed -n '/^[<>]/p' | tr '\n' ' ')"
  fi
  expect_rows 'privileges: chronicle_app reads studies' "$DB" \
    "SET ROLE chronicle_app; SELECT count(*) FROM studies" '0'
  local denied
  if denied="$(sql "$DB" "SET ROLE chronicle_app; SELECT count(*) FROM audit" 2>&1)"; then
    fail "privileges: chronicle_app reads audit, which init-db-roles.sql revokes ($denied)"
  elif grep 'permission denied for table audit' <<<"$denied" >/dev/null; then
    pass 'privileges: chronicle_app is denied SELECT on audit'
  else
    fail "privileges: reading audit as chronicle_app failed for another reason: $(tr '\n' ' ' <<<"$denied")"
  fi

  printf '\n--- privileges restore of a backup that grants to a role the cluster no longer has ---\n'
  if ! sql "$DB" "CREATE ROLE rik_gone NOLOGIN; GRANT SELECT ON studies TO rik_gone" >/dev/null || ! run_backup ||
     ! sql "$DB" "REVOKE SELECT ON studies FROM rik_gone; DROP ROLE rik_gone; INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null; then
    fail 'privileges missing-role: setup failed'
    return $?
  fi
  # Review 2A-r3 item 1: the missing grantee is found in the live preflight, before step 2 replaces
  # the config files (confirmed here) and before any service stops.
  local config_before started_before
  config_before="$(config_state)"
  started_before="$(started_at)"
  RIK_CONFIG_ANSWER=y
  run_restore restore-privileges-missing-role.log
  RIK_CONFIG_ANSWER=n
  if (( RESTORE_STATUS != 0 )) && grep -q 'role(s) rik_gone, which this PostgreSQL cluster does not have' "$RESTORE_LOG" &&
     grep -q 'Refused before anything changed' "$RESTORE_LOG" && ! grep -q 'Dropping and recreating database' "$RESTORE_LOG"; then
    pass 'privileges missing-role: the restore refuses before anything changes, naming the role'
  else
    fail "privileges missing-role: the restore did not refuse on the missing role before changing anything (exit $RESTORE_STATUS)"
  fi
  if ! grep -q 'Stopping all services' "$RESTORE_LOG" && [[ "$(started_at)" == "$started_before" ]]; then
    pass 'privileges missing-role: no service was stopped and postgres was not restarted'
  else
    fail 'privileges missing-role: services were stopped or postgres restarted before the missing role was found'
  fi
  if ! grep -q 'Config and secrets restored' "$RESTORE_LOG" && [[ "$(config_state)" == "$config_before" ]]; then
    pass 'privileges missing-role: the config files were not replaced (step 2 was confirmed)'
  else
    fail 'privileges missing-role: the config files were replaced before the missing role was found'
  fi
  expect_rows "privileges missing-role: $DB is unchanged" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'after-backup,before-backup'
  if [[ ! -e "$record" ]]; then
    pass 'privileges missing-role: no restore-in-progress record was written'
  else
    fail 'privileges missing-role: the refused restore wrote a restore-in-progress record'
  fi

  # The same with postgres stopped beforehand: the restore starts postgres alone for the check, and
  # stops it again when it refuses.
  printf '\n--- privileges missing role, postgres stopped ---\n'
  "$REAL_DOCKER" stop "$PG" >/dev/null || { fail 'privileges missing-role stopped: postgres could not be stopped'; return $?; }
  RIK_CONFIG_ANSWER=y
  run_restore restore-privileges-missing-role-stopped.log
  RIK_CONFIG_ANSWER=n
  if (( RESTORE_STATUS != 0 )) && grep -q 'role(s) rik_gone, which this PostgreSQL cluster does not have' "$RESTORE_LOG" &&
     grep -q 'started alone for these checks and is stopped again' "$RESTORE_LOG" &&
     ! grep -q 'Stopping all services' "$RESTORE_LOG"; then
    pass 'privileges missing-role stopped: postgres was started alone for the check, and the restore refused naming the role'
  else
    fail "privileges missing-role stopped: the restore did not refuse on the missing role from a postgres it started alone (exit $RESTORE_STATUS)"
  fi
  if [[ "$("$REAL_DOCKER" inspect --format '{{.State.Running}}' "$PG")" == false ]] &&
     ! grep -q 'Config and secrets restored' "$RESTORE_LOG" && [[ "$(config_state)" == "$config_before" ]] && [[ ! -e "$record" ]]; then
    pass 'privileges missing-role stopped: postgres is stopped again, the config files and the record are as they were'
  else
    fail 'privileges missing-role stopped: the refusal left postgres running, the config replaced or a record written'
  fi
  "$REAL_DOCKER" start "$PG" >/dev/null && wait_for_sql || fail 'privileges: postgres did not come back'
  expect_rows "privileges missing-role stopped: $DB is unchanged" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'after-backup,before-backup'

  # Review 2A-r3 (effective privileges): the backup grants a monitoring role EXECUTE on
  # pg_stat_statements_reset, which V17 revokes from the runtime roles; on this cluster chronicle_app
  # has since become a member of that role. The dump's statements and roles all match, yet
  # chronicle_app could reset the statistics: the restore refuses, before anything changes.
  printf '\n--- privileges restore where a runtime role reaches the statistics reset through a role ---\n'
  if ! sql "$DB" "CREATE ROLE rik_monitor NOLOGIN;
        DO \$\$ BEGIN EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO rik_monitor',
          (SELECT oid::regprocedure FROM pg_proc WHERE proname = 'pg_stat_statements_reset')); END \$\$" >/dev/null ||
     ! run_backup || ! sql "$DB" "GRANT rik_monitor TO chronicle_app; INSERT INTO restore_marker VALUES ('after-monitor-backup')" >/dev/null; then
    fail 'privileges inherited-reset: setup failed'
    return $?
  fi
  started_before="$(started_at)"
  RIK_SERVING=1
  run_restore restore-privileges-inherited-reset.log
  RIK_SERVING=""
  if (( RESTORE_STATUS != 0 )) && grep -q 'chronicle_app (through rik_monitor) can execute .*pg_stat_statements_reset' "$RESTORE_LOG" &&
     ! grep -q 'Recovery Complete' "$RESTORE_LOG"; then
    pass 'privileges inherited-reset: the restore refused, naming chronicle_app'"'"'s EXECUTE on the reset through rik_monitor'
  else
    fail "privileges inherited-reset: the restore did not refuse a runtime role that can reset the statistics through a role (exit $RESTORE_STATUS)"
  fi
  if grep -q 'Refused before anything changed' "$RESTORE_LOG" && ! grep -q 'Stopping all services' "$RESTORE_LOG" &&
     [[ "$(started_at)" == "$started_before" ]]; then
    pass 'privileges inherited-reset: the refusal came before anything changed'
  else
    fail 'privileges inherited-reset: the refusal came only after services or the database changed'
  fi
  expect_rows "privileges inherited-reset: $DB is unchanged" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'after-backup,after-monitor-backup,before-backup'
  sql postgres 'REVOKE rik_monitor FROM chronicle_app' >/dev/null || fail 'privileges inherited-reset: the membership could not be revoked'

  # Review 2A-r5 (25dffd08): a membership with both INHERIT and SET disabled gives chronicle_app
  # none of rik_monitor's privileges, and a function named pg_stat_statements_reset outside the
  # extension is not the statistics reset: neither refuses the restore.
  printf '\n--- privileges restore where a runtime role'"'"'s membership grants neither route ---\n'
  if ! sql "$DB" "CREATE SCHEMA rik_tools; CREATE FUNCTION rik_tools.pg_stat_statements_reset() RETURNS void LANGUAGE sql AS ''" >/dev/null ||
     ! run_backup || ! sql postgres 'GRANT rik_monitor TO chronicle_app WITH INHERIT FALSE, SET FALSE' >/dev/null; then
    fail 'privileges noroute: setup failed'
    return $?
  fi
  run_restore restore-privileges-noroute.log
  if restore_reached_startup && grep -q 'no runtime role can execute pg_stat_statements_reset' "$RESTORE_LOG" &&
     ! grep -q 'runtime-role privileges are wrong' "$RESTORE_LOG"; then
    pass 'privileges noroute: with a NOINHERIT NOSET membership in rik_monitor and a same-named function outside the extension, the restore ran every database step'
  else
    fail "privileges noroute: the restore was refused (exit $RESTORE_STATUS): $(grep -m1 'runtime-role privileges are wrong' "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  sql postgres 'REVOKE rik_monitor FROM chronicle_app' >/dev/null || fail 'privileges noroute: the membership could not be revoked'
}

case_target() {
  printf '\n=== target: the restore acts on its own project'"'"'s postgres container ===\n'
  if ! start_deployment target chronicle_tg chronicle; then fail 'target: deployment did not start'; return $?; fi
  local image other_pg="${PROJECT}-other-postgres" other_pg_id
  image="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["services"]["postgres"]["image"])' "$DEPLOY/compose.json")"
  # Another project's postgres container, never started: the restore must not reach it.
  if ! seed_target || ! run_backup ||
     ! other_pg_id="$("$REAL_DOCKER" create --name "$other_pg" --network none \
        --label "com.docker.compose.project=${PROJECT}-other" --label com.docker.compose.service=postgres "$image")"; then
    fail 'target: seeding, backup or the other project'"'"'s container failed'
    "$REAL_DOCKER" rm -f "$other_pg" >/dev/null 2>&1
    return $?
  fi
  sql "$DB" "INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null || fail 'target: seeding failed'

  # Review 2A-r4 finding 1.
  printf '\n--- target inherited CHRONICLE_TDE_CONTAINER ---\n'
  : >"$DEPLOY/docker-commands"
  RIK_INHERITED_TDE_CONTAINER="$other_pg"
  run_restore restore-target-inherited-tde.log
  RIK_INHERITED_TDE_CONTAINER=""
  if restore_reached_startup && grep -q 'Principal key ready' "$RESTORE_LOG"; then
    pass 'target inherited-tde: with CHRONICLE_TDE_CONTAINER naming another project'"'"'s container in its environment, the restore set the key and migrated in its own'
  else
    fail "target inherited-tde: the restore did not set the key in its own container (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  if ! grep -q -e "$other_pg" -e "$other_pg_id" "$DEPLOY/docker-commands" &&
     [[ "$("$REAL_DOCKER" inspect --format '{{.State.Status}}' "$other_pg" 2>&1)" == created ]]; then
    pass 'target inherited-tde: no docker command of the restore named the other project'"'"'s container, and it never started'
  else
    fail "target inherited-tde: the restore reached the other project's container: $(grep -m3 -e "$other_pg" -e "$other_pg_id" "$DEPLOY/docker-commands" | tr '\n' ';')"
  fi
  expect_rows "target inherited-tde: $DB holds the backup's rows" "$DB" \
    "SELECT string_agg(note, ',' ORDER BY note) FROM restore_marker" 'before-backup'

  # Review 2A-r4 finding 3: the rehearsal's scratch database is created under a name of its own,
  # never dropping one first, and only a database this run created is dropped.
  printf '\n--- target with the rehearsal'"'"'s scratch database name taken first ---\n'
  /bin/rm -f -- "$DEPLOY/rehearsal-collided"
  RIK_REHEARSAL_COLLIDE=1
  run_restore restore-target-rehearsal-collide.log
  RIK_REHEARSAL_COLLIDE=""
  local taken
  taken="$(cat "$DEPLOY/rehearsal-collided" 2>/dev/null || true)"
  if [[ -n "$taken" ]] && restore_reached_startup && grep -q 'exists already (attempt 1); it is left as it is' "$RESTORE_LOG"; then
    pass "target rehearsal-collide: with $taken taken just before its CREATE DATABASE, the restore took another name and restored"
  else
    fail "target rehearsal-collide: the restore did not go on under another name (exit $RESTORE_STATUS, taken '${taken}'): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  if [[ -n "$taken" ]] && [[ "$(sql "$taken" 'SELECT note FROM rehearsal_sentinel' 2>&1)" == "not the restore's" ]]; then
    pass 'target rehearsal-collide: the other party'"'"'s database of that name survives with its contents'
  else
    fail "target rehearsal-collide: the other party's database ${taken:-?} is gone or changed: $(sql "${taken:-postgres}" 'SELECT note FROM rehearsal_sentinel' 2>&1 | tr '\n' ' ')"
  fi
  expect_rows 'target rehearsal-collide: no scratch database of the restore is left' postgres \
    "SELECT count(*) FROM pg_database WHERE datname LIKE 'chronicle\\_restore\\_rehearsal\\_%' AND datname <> '${taken:-}'" 0
  [[ -z "$taken" ]] || sql postgres "DROP DATABASE \"$taken\"" >/dev/null || fail 'target rehearsal-collide: the other party'"'"'s database could not be dropped'

  # Review 2A-r4 finding 2: the preflight starts the project's own stopped postgres, found by its
  # labels, and never another project's.
  printf '\n--- target with the project'"'"'s postgres stopped ---\n'
  sql "$DB" "INSERT INTO restore_marker VALUES ('after-backup')" >/dev/null || fail 'target stopped: seeding failed'
  "$REAL_DOCKER" stop "$PG" >/dev/null || { fail 'target stopped: postgres could not be stopped'; return $?; }
  : >"$DEPLOY/docker-commands"
  run_restore restore-target-stopped.log
  if restore_reached_startup && grep -q 'starting it alone for the checks' "$RESTORE_LOG"; then
    pass 'target stopped: the restore started the project'"'"'s own postgres for the checks and restored'
  else
    fail "target stopped: the restore did not start its own postgres and restore (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  if ! grep -q -e "$other_pg" -e "$other_pg_id" "$DEPLOY/docker-commands" &&
     [[ "$("$REAL_DOCKER" inspect --format '{{.State.StartedAt}}' "$other_pg" 2>&1)" == 0001-01-01T00:00:00Z ]]; then
    pass 'target stopped: the other project'"'"'s postgres was never named or started'
  else
    fail "target stopped: the restore reached the other project's container: $(grep -e "$other_pg" -e "$other_pg_id" "$DEPLOY/docker-commands" | tr '\n' ' ')"
  fi
  "$REAL_DOCKER" rm -f "$other_pg" >/dev/null 2>&1 || fail 'target: the other project'"'"'s container could not be removed'

  # The project's postgres container gone (as after a `docker rm`), its data volume kept, and its
  # name (chronicle-postgres, this run's $PG) held by a stopped container of another project.
  printf '\n--- target with chronicle-postgres held by another project'"'"'s stopped container ---\n'
  local holder_id
  if ! "$REAL_DOCKER" rm -f "$PG" >/dev/null ||
     ! holder_id="$("$REAL_DOCKER" create --name "$PG" --network none \
        --label "com.docker.compose.project=${PROJECT}-holder" --label com.docker.compose.service=postgres "$image")"; then
    fail 'target name-held: setup failed'
    return $?
  fi
  : >"$DEPLOY/docker-commands"
  run_restore restore-target-name-held.log
  if (( RESTORE_STATUS != 0 )) && grep -q "the name chronicle-postgres its postgres service needs is held by container ${holder_id}" "$RESTORE_LOG" &&
     grep -q 'Refused before anything changed' "$RESTORE_LOG" && ! grep -q 'Stopping all services' "$RESTORE_LOG"; then
    pass 'target name-held: the restore refused before anything changed, naming the container that holds chronicle-postgres'
  else
    fail "target name-held: the restore did not refuse naming the holder (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  if [[ "$("$REAL_DOCKER" inspect --format '{{.State.StartedAt}}' "$holder_id" 2>&1)" == 0001-01-01T00:00:00Z ]] &&
     ! grep -Eq "^(start|compose .*up)" "$DEPLOY/docker-commands"; then
    pass 'target name-held: the other project'"'"'s container was never started, and nothing was started'
  else
    fail "target name-held: the restore started a container: $("$REAL_DOCKER" inspect --format '{{.State.StartedAt}}' "$holder_id" 2>&1); $(grep -E '^(start|compose .*up)' "$DEPLOY/docker-commands" | tr '\n' ' ')"
  fi
  "$REAL_DOCKER" rm -f "$holder_id" >/dev/null 2>&1 || fail 'target name-held: the holder could not be removed'
}

# A copy of <bundle> at <copy> without the record of its extension members' privileges, as a
# bundle written before backups recorded them: the deployment evidence archive without
# deployment/extension-member-acls.csv, its checksum in manifest.json updated.
make_unrecorded_bundle() { # <bundle> <copy>
  local work="$DEPLOY/unrecorded-work"
  /bin/mkdir -p "$work"
  /bin/cp -R "$1" "$2" &&
    bundle_decrypt "$2/deployment-manifest.tar.gz.enc" "$work/deployment.tar.gz" &&
    python3 -I - "$work/deployment.tar.gz" <<'PY' &&
import io, sys, tarfile
with tarfile.open(sys.argv[1], "r:gz") as source:
    members = [(m, source.extractfile(m).read() if m.isfile() else None) for m in source.getmembers()]
kept = [(m, data) for m, data in members if not m.name.endswith("deployment/extension-member-acls.csv")]
if len(kept) != len(members) - 1:
    sys.exit("the bundle has no record to take out")
with tarfile.open(sys.argv[1], "w:gz") as out:
    for member, data in kept:
        out.addfile(member, None if data is None else io.BytesIO(data))
PY
    bundle_encrypt "$work/deployment.tar.gz" "$2/deployment-manifest.tar.gz.enc" &&
    python3 -I - "$2" <<'PY'
import hashlib, json, os, sys
path = os.path.join(sys.argv[1], "manifest.json")
manifest = json.load(open(path))
manifest["checksums"]["deployment-manifest.tar.gz.enc"] = hashlib.sha256(
    open(os.path.join(sys.argv[1], "deployment-manifest.tar.gz.enc"), "rb").read()).hexdigest()
with open(path, "w") as out:
    json.dump(manifest, out, indent=4)
    out.write("\n")
PY
}

case_extacl() {
  printf '\n=== extacl: extension members keep the privileges the source gave them ===\n'
  if ! start_deployment extacl chronicle_xe chronicle; then fail 'extacl: deployment did not start'; return $?; fi
  local before after recorded_bundle
  view_acl() { grep '^relation pg_stat_statements v ' <<<"$1" | sed 's/^relation pg_stat_statements v //'; }

  # The source creates pg_stat_statements under init-db-roles.sql's default privileges, then takes
  # back chronicle_app's default INSERT on new public tables: the views keep arwd.
  printf '\n--- extacl revoke after CREATE EXTENSION ---\n'
  if ! seed_target || ! sql "$DB" "
      CREATE EXTENSION pg_stat_statements WITH SCHEMA public;
      REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM PUBLIC, chronicle_app, chronicle_admin, chronicle;
      ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE INSERT ON TABLES FROM chronicle_app" >/dev/null ||
     ! before="$(privilege_snapshot "$DB")" || ! run_backup; then
    fail 'extacl after: seeding or backup failed'
    return $?
  fi
  recorded_bundle="$BUNDLE"
  if [[ "$(view_acl "$before")" == *'chronicle_app=arwd/'* ]] && grep -q '^default .* r .*chronicle_app=rwd/' <<<"$before"; then
    pass 'extacl after: the source'"'"'s pg_stat_statements views grant chronicle_app arwd, its default for new tables rwd'
  else
    fail "extacl after: the source is not the shape the case tests: $(view_acl "$before")"
  fi
  run_restore restore-extacl-after.log
  if restore_reached_startup && after="$(privilege_snapshot "$DB")" && [[ "$after" == "$before" ]]; then
    pass "extacl after: the restored views grant chronicle_app arwd as the source's did, and every other privilege is the backup's ($(wc -l <<<"$before" | tr -d ' ') rows)"
  else
    fail "extacl after: the restored privileges are not the source's (exit $RESTORE_STATUS): $(diff <(printf '%s\n' "$before") <(printf '%s\n' "${after:-}") | sed -n '/^[<>]/p' | tr '\n' ' ')$(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi

  # The same steps the other way round: the default INSERT is gone when the extension is created,
  # so the views grant rwd, and the dump is the same as before.
  printf '\n--- extacl revoke before CREATE EXTENSION ---\n'
  if ! sql "$DB" "
      DROP EXTENSION pg_stat_statements;
      CREATE EXTENSION pg_stat_statements WITH SCHEMA public;
      REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM PUBLIC, chronicle_app, chronicle_admin, chronicle" >/dev/null ||
     ! before="$(privilege_snapshot "$DB")" || ! run_backup; then
    fail 'extacl before: seeding or backup failed'
    return $?
  fi
  if [[ "$(view_acl "$before")" == *'chronicle_app=rwd/'* ]]; then
    pass 'extacl before: the source'"'"'s pg_stat_statements views grant chronicle_app rwd'
  else
    fail "extacl before: the source is not the shape the case tests: $(view_acl "$before")"
  fi
  run_restore restore-extacl-before.log
  if restore_reached_startup && after="$(privilege_snapshot "$DB")" && [[ "$after" == "$before" ]]; then
    pass "extacl before: the restored views grant chronicle_app rwd as the source's did, and every other privilege is the backup's"
  else
    fail "extacl before: the restored privileges are not the source's (exit $RESTORE_STATUS): $(diff <(printf '%s\n' "$before") <(printf '%s\n' "${after:-}") | sed -n '/^[<>]/p' | tr '\n' ' ')$(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi

  # The first bundle without its record: restorable, with a warning; its views get what the
  # target's default privileges (the backup's, rwd for new tables) give at CREATE EXTENSION.
  printf '\n--- extacl bundle without the record ---\n'
  if ! make_unrecorded_bundle "$recorded_bundle" "$DEPLOY/backups/20261201_040000"; then
    fail 'extacl unrecorded: the bundle could not be made'
    return $?
  fi
  BUNDLE="$DEPLOY/backups/20261201_040000"
  run_restore restore-extacl-unrecorded.log
  if restore_reached_startup && grep -q "carries no record of its extension members' privileges" "$RESTORE_LOG"; then
    pass 'extacl unrecorded: a bundle without the record is restored, with a warning naming what its extension members get'
  else
    fail "extacl unrecorded: a bundle without the record was not restored with the warning (exit $RESTORE_STATUS): $(grep -m1 ERROR "$RESTORE_LOG" | sed 's/^.*ERROR[^ ]* //')"
  fi
  if after="$(privilege_snapshot "$DB")" && [[ "$(view_acl "$after")" == *'chronicle_app=rwd/'* ]]; then
    pass 'extacl unrecorded: its views have what the target'"'"'s default privileges gave them (chronicle_app rwd, not the source'"'"'s arwd)'
  else
    fail "extacl unrecorded: the views of the restore without the record are not the target's defaults: $(view_acl "${after:-}")"
  fi
}

df -h "$RUN_PARENT" | tail -n 1
[[ "$CASES" != identifiers && "$CASES" != all ]] || case_identifiers
[[ "$CASES" != keyring && "$CASES" != all ]] || case_keyring
[[ "$CASES" != keyswap && "$CASES" != all ]] || case_keyswap
[[ "$CASES" != fence && "$CASES" != all ]] || case_fence
[[ "$CASES" != hba && "$CASES" != all ]] || case_hba
[[ "$CASES" != legacy && "$CASES" != all ]] || case_legacy
[[ "$CASES" != legacy-vault && "$CASES" != all ]] || case_legacy_vault
[[ "$CASES" != privileges && "$CASES" != all ]] || case_privileges
[[ "$CASES" != target && "$CASES" != all ]] || case_target
[[ "$CASES" != extacl && "$CASES" != all ]] || case_extacl

printf '\n'
if (( failures > 0 )); then
  printf 'restore identifiers/keyring test failed: %d check(s)\n' "$failures"
  exit 1
fi
printf 'restore identifiers/keyring test passed\n'
