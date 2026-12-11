#!/usr/bin/env bash
# The restore drills establish privilege fidelity: what a drill restores has the privileges the
# backup was taken with, or the drill fails naming what differs.
#
# A source database initialized as the Docker deployment's postgres service initializes one
# (init-db-roles.sql, set-app-role-password.sh, init-db-encryption.sh with the file key provider,
# init-audit-immutability.sh's pgaudit; pg_tde, pgaudit and pg_stat_statements preloaded, tde_heap
# the default access method) gets the
# application's anchor tables with rows, grants and revokes made outside init-db-roles.sql as the
# server's migrations make them (V1's audit grants, a table chronicle_admin may only read, V17's
# pg_stat_statements with its reset revoked from PUBLIC and the runtime roles) and a database-level
# CONNECT restriction (CONNECT and TEMPORARY revoked from PUBLIC, CONNECT granted to the runtime
# roles). Each case takes a bundle of it as docker/backup-chronicle.sh lays one out (the custom
# dump encrypted with the backup key, the other artifacts, manifest checksums) and runs the drill:
#
#   heap-fidelity    The source's tables are heap. The drill passes, and the drill database's
#                    privileges (tests/security/lib/privilege-snapshot.sql, taken before the drill
#                    drops it) are the source's: its database ACL included.
#   inherited-reset  After the backup, a monitoring role holding EXECUTE on pg_stat_statements_reset
#                    is granted to chronicle_app WITH INHERIT TRUE: the backup's privilege statements
#                    still match, but chronicle_app can reset statistics V17 denies it. The drill
#                    fails, naming chronicle_app and pg_stat_statements_reset.
#   set-role-reset   As inherited-reset, the membership WITH INHERIT FALSE, SET TRUE (chronicle_app is
#                    NOINHERIT; it can still SET ROLE to the monitoring role): the drill fails alike.
#   missing-role     The backup grants to a role dropped since: the drill fails naming the role,
#                    and never creates the drill database.
#   tde-fidelity     The source's tables are tde_heap, as a deployment's are: as heap-fidelity.
#   inherited-column After the backup, a role granted SELECT on the column audit.id alone is granted
#                    to chronicle_app WITH INHERIT TRUE: its table-level privileges are unchanged, but
#                    it can read that column, which the backup denies it. The drill fails, naming it.
#   concurrent       Two drills and a refused one at once: see concurrent_cases.
#   drop-blocked     A connection to the drill database is open when the drill drops it (tde_heap
#                    tables): the DROP fails, and the drill keeps the database and the work directory
#                    holding its key, names both, prints the command that finishes the cleanup and
#                    exits nonzero; that command, run as printed once the connection is gone,
#                    removes both. The drill reports the failure as a failed drill does: quarterly
#                    replaces a previous run's success metrics (chronicle_restore_drill_success 1)
#                    with its failure metrics (0, this run's timestamp), restore-drill appends a
#                    result=FAIL line to drill-results.log.
#   production-hba   The cluster asks every connection for a password (docker/postgres-ssl/
#                    pg_hba-ssl.conf, as the deployment's postgres service runs): the drill passes.
#
# Drills: restore-drill (docker/restore-drill.sh <bundle> <key>) and quarterly
# (docker/quarterly-restore-drill.sh on its backup root, the bundle the latest). Each runs from a
# copy of docker/ whose container name, backup root and metrics path name this run's; a `docker`
# first on PATH logs every command the drill gives and, on the drill's DROP DATABASE, records the
# drill database's privileges first.
#
# dr: tests/security/backup-dr-test.sh --full-dr, whose test 4 restores the latest bundle into a
# new cluster initialized as a deployment's (init-db-roles.sql's roles, nothing created for the
# backup). It runs from a copy of the checkout's files it reads, with this run's container name
# and backup root, a docker/backup-chronicle.sh that does nothing (test 1 takes no backup here;
# the bundle is made as above) and GNU stat and date first on PATH. Its cases (tde_heap tables):
#   dr-fidelity        Test 4 passes: the restored database has the backup's privilege statements,
#                      each role's effective privileges are what its ACLs grant and what the role
#                      holds on the source.
#   dr-missing-role    The backup grants to a role the source has and init-db-roles.sql does not
#                      create: test 4 fails naming it, before anything is loaded.
#   dr-inherited-reset pg_monitor holds EXECUTE on pg_stat_statements_reset and, after the backup,
#                      the source's chronicle_app inherits pg_monitor: chronicle_app can reset on
#                      the source and not on the restored database, and test 4 fails naming it.
#
# k8s: k8s/backup/local/scripts/restore-drill.sh as the chronicle-local-restore-drill CronJob runs
# it (no cluster here): in a container of the job's image as UID 26 with the job's mounts, /scripts
# the ConfigMap's files (k8s/backup/local/scripts), /postgres-init k8s/base/postgres-init, /work and
# /tmp empty, /backups what k8s/backup/local/scripts/backup.sh wrote, itself run in a container
# that shares the source's network as the backup CronJob connects to postgres. pg_ctl and createdb
# first on the drill's PATH log createdb and, before the drill stops its cluster, record the drill
# database's privileges. Cases (tde_heap tables):
#   k8s-fidelity       The drill passes, reports each role's effective privileges as the backup's
#                      (pg_stat_statements_reset included), and its database's privileges are the
#                      source's, the database ACL included.
#   k8s-missing-role   The backup grants to a role the source has and 10-init-db-roles.sql does not
#                      create: the drill fails naming it, before createdb.
#
# Usage: restore-drill-privileges.sh [restore-drill|quarterly|dr|k8s]...   (default: all)
#        Needs Docker, openssl, python3, flock; the image is docker-compose.traefik.yml's postgres.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
RUN_PARENT="${DRILL_PRIVILEGES_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/restore-drill-privileges}"
IMAGE="$(sed -n 's|^ *image: \(percona/percona-distribution-postgresql:[^ ]*\)$|\1|p' "$ROOT_DIR/docker/docker-compose.traefik.yml" | sed -n 1p)"
for tool in docker openssl python3 flock; do
  command -v "$tool" >/dev/null || { printf 'missing prerequisite: %s\n' "$tool" >&2; exit 2; }
done
[[ -n "$IMAGE" ]] || { printf 'no postgres image in docker/docker-compose.traefik.yml\n' >&2; exit 2; }
[[ "$RUN_PARENT" == /* ]] || { printf 'test run parent must be absolute\n' >&2; exit 2; }
DRILLS=("$@")
(( ${#DRILLS[@]} > 0 )) || DRILLS=(restore-drill quarterly dr k8s)
for drill in "${DRILLS[@]}"; do
  [[ "$drill" == restore-drill || "$drill" == quarterly || "$drill" == dr || "$drill" == k8s ]] || { printf 'unknown drill: %s\n' "$drill" >&2; exit 2; }
done

failures=0
pass() { printf 'PASS: %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*"; failures=$((failures + 1)); }

umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
RUN_ID="$(basename "$RUN_DIR" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9')"
SOURCE="drp-source-${RUN_ID}"
REAL_DOCKER="$(command -v docker)"
export REAL_DOCKER SOURCE

cleanup() {
  local status=$?
  "$REAL_DOCKER" rm -f -v "$SOURCE" >/dev/null 2>&1 || true
    if "$REAL_DOCKER" ps -a --format '{{.Names}}' | grep -xF "$SOURCE" >/dev/null; then
    printf 'FAIL: the run left container %s\n' "$SOURCE"
    status=1
  fi
  # On Linux the k8s backup container (uid 26) leaves 0700 backup folders this user cannot delete; uid 26 removes them.
  # Each backups folder is mounted on its own: the folders above it are 0700 under umask 077.
  local backups
  for backups in "$RUN_DIR"/k8s/*/backups; do
    [[ -n "${K8S_IMAGE:-}" && -d "$backups" ]] || continue
    "$REAL_DOCKER" run --rm --network none --user 26:26 -v "$backups:/b" --entrypoint /bin/sh "$K8S_IMAGE" \
      -c 'rm -rf /b/*' >/dev/null 2>&1 || true
  done
  /bin/rm -rf -- "${RUN_DIR:?}"
  exit "$status"
}
trap cleanup EXIT

/bin/mkdir -p "$RUN_DIR/bin" "$RUN_DIR/tmp"
PGPASSWORD="$(openssl rand -hex 24)"
APP_PASSWORD="$(openssl rand -hex 24)"
export PGPASSWORD
KEY_FILE="$RUN_DIR/backup-key"
openssl rand -hex 32 >"$KEY_FILE"

# docker for the drills: logs each command to $DRP_DOCKER_LOG; before a DROP of the drill
# database, its privileges go to $DRP_SNAPSHOT (when it exists); before the DR test removes its
# container, that cluster's roles go to $DRP_DR_ROLES.
cat >"$RUN_DIR/bin/docker" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >>"\$DRP_DOCKER_LOG"
if [[ "\${1:-}" == rm ]]; then
  for argument in "\$@"; do
    if [[ "\$argument" == chronicle-dr-test-* ]] && roles="\$("$REAL_DOCKER" exec "\$argument" psql -X -qAt -U chronicle -d postgres -c 'SELECT rolname FROM pg_roles ORDER BY 1' 2>/dev/null)"; then
      printf '%s\n' "\$roles" >"\$DRP_DR_ROLES"
    fi
  done
fi
for argument in "\$@"; do
  if [[ "\$argument" =~ DROP\ DATABASE\ IF\ EXISTS\ (chronicle_drill_[a-z0-9_]+) ]]; then
    if snapshot="\$("$REAL_DOCKER" exec -i -e PGPASSWORD "$SOURCE" psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U chronicle -d "\${BASH_REMATCH[1]}" <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql" 2>/dev/null)"; then
      printf '%s\n' "\$snapshot" >"\$DRP_SNAPSHOT"
    fi
    break
  fi
done
# With DRP_HOLD_DIR set, the drill's first DROP of its database finds a connection to it open (held
# until the test ends it); DRP_HOLD_DIR/held names the database.
for argument in "\$@"; do
  if [[ -n "\${DRP_HOLD_DIR:-}" && ! -e "\$DRP_HOLD_DIR/held" && "\$argument" =~ DROP\ DATABASE\ IF\ EXISTS\ (chronicle_drill_[a-z0-9_]+) ]]; then
    held="\${BASH_REMATCH[1]}"
    nohup "$REAL_DOCKER" exec -e PGPASSWORD "$SOURCE" psql -X -h 127.0.0.1 -U chronicle -d "\$held" -c 'SELECT pg_sleep(900)' >"\$DRP_HOLD_DIR/hold.log" 2>&1 </dev/null &
    for _ in \$(seq 1 60); do
      count="\$("$REAL_DOCKER" exec -e PGPASSWORD "$SOURCE" psql -X -qAt -h 127.0.0.1 -U chronicle -d postgres -c "SELECT count(*) FROM pg_stat_activity WHERE datname = '\$held' AND state = 'active' AND query LIKE '%pg_sleep(900)%'" 2>/dev/null)"
      [[ "\${count:-0}" == 0 ]] || break
      sleep 0.5
    done
    printf '%s\n' "\$held" >"\$DRP_HOLD_DIR/held"
    break
  fi
done
# With DRP_PAUSE_DIR set, the drill's loading pg_restore waits (after it created its database and
# key) until DRP_PAUSE_DIR/resume exists; DRP_PAUSE_DIR/paused says it is waiting.
if [[ -n "\${DRP_PAUSE_DIR:-}" && " \$* " == *" pg_restore "* && " \$* " == *" --exit-on-error "* ]]; then
  : >"\$DRP_PAUSE_DIR/paused"
  for _ in \$(seq 1 1200); do
    [[ ! -e "\$DRP_PAUSE_DIR/resume" ]] || break
    sleep 0.5
  done
fi
exec "$REAL_DOCKER" "\$@"
EOF
/bin/chmod 0755 "$RUN_DIR/bin/docker"

source_sql() { # <sql on stdin>: psql as chronicle on the source
  "$REAL_DOCKER" exec -i -e PGPASSWORD "$SOURCE" psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U chronicle -d chronicle
}

# The source: the Docker deployment's postgres initialization on its image and settings.
"$REAL_DOCKER" run -d --name "$SOURCE" --network none \
  -e POSTGRES_USER=chronicle -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD="$PGPASSWORD" \
  -e POSTGRES_APP_PASSWORD="$APP_PASSWORD" -e POSTGRES_INITDB_ARGS=--encoding=UTF8 \
  -e ENABLE_PG_TDE=1 -e PG_TDE_KEY_PROVIDER=file \
  -v "$ROOT_DIR/docker/init-db-roles.sql:/docker-entrypoint-initdb.d/10-init-db-roles.sql:ro" \
  -v "$ROOT_DIR/docker/hetzner/postgres/set-app-role-password.sh:/docker-entrypoint-initdb.d/15-set-app-role-password.sh:ro" \
  -v "$ROOT_DIR/selfhost/database-app-role.sql:/etc/chronicle/database-app-role.sql:ro" \
  -v "$ROOT_DIR/docker/init-db-encryption.sh:/docker-entrypoint-initdb.d/20-init-db-encryption.sh:ro" \
  -v "$ROOT_DIR/docker/init-audit-immutability.sh:/docker-entrypoint-initdb.d/30-init-audit-immutability.sh:ro" \
  "$IMAGE" postgres -c password_encryption=scram-sha-256 \
  -c shared_preload_libraries=pg_tde,pgaudit,pg_stat_statements -c default_table_access_method=tde_heap >/dev/null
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
CREATE TABLE studies (id integer) USING heap; CREATE TABLE study_participants (id integer) USING heap;
CREATE TABLE candidates (id integer) USING heap; CREATE TABLE devices (id integer) USING heap;
CREATE TABLE android_sensor_data (id integer) USING heap; CREATE TABLE chronicle_usage_events (id integer) USING heap;
CREATE TABLE audit (id integer) USING heap; CREATE TABLE organizations (id integer) USING heap;
INSERT INTO studies VALUES (1); INSERT INTO study_participants VALUES (1), (2); INSERT INTO devices VALUES (1);
INSERT INTO android_sensor_data VALUES (1); INSERT INTO chronicle_usage_events VALUES (1), (2), (3);
-- Grants and revokes a migration makes, outside init-db-roles.sql.
REVOKE ALL ON TABLE public.audit FROM PUBLIC, chronicle_app, chronicle_admin;
GRANT INSERT ON TABLE public.audit TO chronicle_app;
GRANT SELECT, INSERT, REFERENCES, TRIGGER, MAINTAIN ON TABLE public.audit TO chronicle_admin;
REVOKE ALL ON TABLE public.devices FROM chronicle_admin;
GRANT SELECT ON TABLE public.devices TO chronicle_admin;
CREATE EXTENSION pg_stat_statements;
REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM PUBLIC, chronicle_app, chronicle_admin, chronicle;
-- Only the runtime roles (and the owner) connect.
REVOKE CONNECT, TEMPORARY ON DATABASE chronicle FROM PUBLIC;
GRANT CONNECT ON DATABASE chronicle TO chronicle_app, chronicle_admin;
SQL
then
  fail 'seeding the source failed'
  exit 1
fi

# A bundle as docker/backup-chronicle.sh lays one out, in <root>/<timestamp>/.
make_bundle() { # <root>
  local bundle="$1/20261207_120000" stage="$1/stage" name
  /bin/mkdir -p "$bundle" "$stage/deployment"
  "$REAL_DOCKER" exec -e PGPASSWORD "$SOURCE" pg_dump -h 127.0.0.1 -U chronicle -d chronicle -Fc -Z6 >"$stage/database.dump"
  printf 'FIXTURE=1\n' >"$stage/.env"
  printf '{}\n' >"$stage/deployment/deployment-manifest.json"
  printf 'fixture\n' >"$stage/keyring"
  printf 'fixture\n' >"$stage/chronicle.log"
  tar -czf "$stage/tde-keyring.tar.gz" -C "$stage" keyring
  tar -czf "$stage/config-secrets.tar.gz" -C "$stage" .env
  tar -czf "$stage/deployment-manifest.tar.gz" -C "$stage" deployment/deployment-manifest.json
  tar -czf "$stage/audit-logs.tar.gz" -C "$stage" chronicle.log
  for name in database.dump tde-keyring.tar.gz config-secrets.tar.gz deployment-manifest.tar.gz audit-logs.tar.gz; do
    openssl enc -aes-256-cbc -salt -pbkdf2 -iter 600000 -in "$stage/$name" -out "$bundle/$name.enc" -pass "file:$KEY_FILE"
  done
  /bin/rm -rf -- "${1:?}/stage"
  python3 -I -c '
import hashlib, json, pathlib, sys
bundle = pathlib.Path(sys.argv[1])
checksums = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(bundle.glob("*.enc"))}
manifest = {"timestamp": "2026-12-07T12:00:00+00:00", "table_count": int(sys.argv[2]), "checksums": checksums}
(bundle / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")))
' "$bundle" "$(source_sql <<<"SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace")"
  : >"$1/.backup.lock"
}

# Runs <drill> on the bundle under <root>: DRILL_STATUS, <root>/drill.log, <root>/docker.log,
# <root>/snapshot.
run_drill() { # <drill> <root>
  local drill="$1" root="$2" script
  /bin/mkdir -p "$root/docker"
  for script in backup-format.sh restore-privileges.sh drill-privileges.sh; do
    [[ ! -f "$ROOT_DIR/docker/$script" ]] || /bin/cp -p "$ROOT_DIR/docker/$script" "$root/docker/$script"
  done
  case "$drill" in
    restore-drill) script=restore-drill.sh ;;
    quarterly) script=quarterly-restore-drill.sh ;;
  esac
  python3 -I -c '
import pathlib, sys
source, target, container, root = sys.argv[1:5]
text = pathlib.Path(source).read_text()
for old, new in (("CONTAINER=\"chronicle-postgres\"", "CONTAINER=\"" + container + "\""),
                 ("/opt/chronicle/backups", root),
                 ("/var/log/chronicle/restore-drill-metrics.prom", root + "/metrics.prom")):
    if old.startswith("CONTAINER=") and old not in text:
        sys.exit("the drill has no " + old)
    text = text.replace(old, new)
pathlib.Path(target).write_text(text)
' "$ROOT_DIR/docker/$script" "$root/docker/$script" "$SOURCE" "$root"
  DRILL_STATUS=0
  case "$drill" in
    restore-drill)
      DRP_DOCKER_LOG="$root/docker.log" DRP_SNAPSHOT="$root/snapshot" PATH="$RUN_DIR/bin:$PATH" TMPDIR="$RUN_DIR/tmp" \
        bash "$root/docker/$script" "$root/20261207_120000" "$KEY_FILE" >"$root/drill.log" 2>&1 || DRILL_STATUS=$?
      ;;
    quarterly)
      DRP_DOCKER_LOG="$root/docker.log" DRP_SNAPSHOT="$root/snapshot" PATH="$RUN_DIR/bin:$PATH" TMPDIR="$RUN_DIR/tmp" \
        CHRONICLE_BACKUP_KEY="$KEY_FILE" bash "$root/docker/$script" >"$root/drill.log" 2>&1 || DRILL_STATUS=$?
      ;;
  esac
  sed "s|^|    [$drill $(basename "$root")] |" "$root/drill.log"
}

# The drill passed and the drill database had the source's privileges, <before>.
expect_fidelity() { # <drill> <case> <root> <before>
  local after
  if (( DRILL_STATUS == 0 )); then
    pass "$1 $2: the drill passed"
  else
    fail "$1 $2: the drill failed (exit $DRILL_STATUS)"
  fi
  if grep -q "Effective privileges on chronicle_drill_[a-z0-9_]* are the backup's" "$3/drill.log"; then
    pass "$1 $2: the drill compared each role's effective privileges with the backup's"
  else
    fail "$1 $2: the drill did not compare effective privileges"
  fi
  after="$(cat "$3/snapshot" 2>/dev/null || true)"
  if [[ -n "$after" && "$after" == "$4" ]]; then
    pass "$1 $2: the drill database's privileges are the source's ($(wc -l <<<"$4" | tr -d ' ') rows)"
  else
    fail "$1 $2: the drill database's privileges differ from the source's: $(diff <(printf '%s\n' "$4") <(printf '%s\n' "$after") | sed -n '/^[<>]/p' | sed -n '1,40p' | tr '\n' ' ')"
  fi
}

# Every public table of the source uses access method <heap|tde_heap>.
set_access_method() { # <access method>
  source_sql >/dev/null <<SQL
DO \$\$ DECLARE t record; BEGIN
  FOR t IN SELECT c.oid::regclass AS name FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' LOOP
    EXECUTE format('ALTER TABLE %s SET ACCESS METHOD $1', t.name);
  END LOOP;
END \$\$;
SQL
}

# The heap cases first, then the tde_heap ones.
drill_cases() { # <drill>
  local drill="$1" root before
  set_access_method heap
  printf '\n=== %s heap-fidelity ===\n' "$drill"
  root="$RUN_DIR/$drill/heap-fidelity"
  make_bundle "$root"
  before="$(source_sql <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql")"
  if grep -q '^database .*chronicle_app=c/' <<<"$before" && ! grep -q '^database .*[{,]=' <<<"$before" \
     && grep '^function pg_stat_statements_reset(' <<<"$before" | grep -v 'chronicle_app=' >/dev/null; then
    pass "$drill heap-fidelity: the source restricts CONNECT to the runtime roles and denies them pg_stat_statements_reset"
  else
    fail "$drill heap-fidelity: the source's privileges are not what the case tests: $(grep -e '^database' -e 'pg_stat_statements_reset' <<<"$before" | tr '\n' ' ')"
  fi
  run_drill "$drill" "$root"
  expect_fidelity "$drill" heap-fidelity "$root" "$before"

  printf '\n=== %s inherited-reset ===\n' "$drill"
  root="$RUN_DIR/$drill/inherited-reset"
  source_sql >/dev/null <<<'CREATE ROLE drp_monitor NOLOGIN; GRANT EXECUTE ON FUNCTION public.pg_stat_statements_reset TO drp_monitor;'
  make_bundle "$root"
  source_sql >/dev/null <<<'GRANT drp_monitor TO chronicle_app WITH INHERIT TRUE;'
  run_drill "$drill" "$root"
  if (( DRILL_STATUS != 0 )) && grep -q 'chronicle_app holds EXECUTE on function pg_stat_statements_reset(' "$root/drill.log"; then
    pass "$drill inherited-reset: the drill fails: chronicle_app can execute pg_stat_statements_reset, which the backup does not grant it"
  else
    fail "$drill inherited-reset: the drill did not refuse chronicle_app's inherited EXECUTE on pg_stat_statements_reset (exit $DRILL_STATUS)"
  fi
  source_sql >/dev/null <<<'REVOKE drp_monitor FROM chronicle_app;'

  printf '\n=== %s set-role-reset ===\n' "$drill"
  root="$RUN_DIR/$drill/set-role-reset"
  make_bundle "$root"
  source_sql >/dev/null <<<'GRANT drp_monitor TO chronicle_app WITH INHERIT FALSE, SET TRUE;'
  run_drill "$drill" "$root"
  if (( DRILL_STATUS != 0 )) && grep -q 'chronicle_app holds EXECUTE on function pg_stat_statements_reset(' "$root/drill.log"; then
    pass "$drill set-role-reset: the drill fails: chronicle_app can SET ROLE to a role that executes pg_stat_statements_reset"
  else
    fail "$drill set-role-reset: the drill did not refuse chronicle_app's EXECUTE on pg_stat_statements_reset through SET ROLE (exit $DRILL_STATUS)"
  fi
  source_sql >/dev/null <<'SQL'
REVOKE drp_monitor FROM chronicle_app;
REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM drp_monitor; DROP ROLE drp_monitor;
SQL

  printf '\n=== %s inherited-column ===\n' "$drill"
  root="$RUN_DIR/$drill/inherited-column"
  source_sql >/dev/null <<<'CREATE ROLE drp_colreader NOLOGIN; GRANT SELECT (id) ON public.audit TO drp_colreader;'
  make_bundle "$root"
  source_sql >/dev/null <<<'GRANT drp_colreader TO chronicle_app WITH INHERIT TRUE;'
  run_drill "$drill" "$root"
  if (( DRILL_STATUS != 0 )) && grep -q 'chronicle_app holds SELECT on column audit.id, which the backup' "$root/drill.log"; then
    pass "$drill inherited-column: the drill fails: chronicle_app reads audit.id through a role with only that column, which the backup does not grant it"
  else
    fail "$drill inherited-column: the drill did not refuse chronicle_app's inherited SELECT on column audit.id (exit $DRILL_STATUS)"
  fi
  source_sql >/dev/null <<'SQL'
REVOKE drp_colreader FROM chronicle_app;
REVOKE SELECT (id) ON public.audit FROM drp_colreader; DROP ROLE drp_colreader;
SQL

  printf '\n=== %s missing-role ===\n' "$drill"
  root="$RUN_DIR/$drill/missing-role"
  source_sql >/dev/null <<<'CREATE ROLE drp_gone NOLOGIN; GRANT SELECT ON studies TO drp_gone;'
  make_bundle "$root"
  source_sql >/dev/null <<<'REVOKE SELECT ON studies FROM drp_gone; DROP ROLE drp_gone;'
  run_drill "$drill" "$root"
  if (( DRILL_STATUS != 0 )) && grep -q 'role(s) drp_gone, which this PostgreSQL cluster does not have' "$root/drill.log"; then
    pass "$drill missing-role: the drill refuses, naming the role"
  else
    fail "$drill missing-role: the drill did not refuse naming drp_gone (exit $DRILL_STATUS)"
  fi
  if ! grep -q 'CREATE DATABASE' "$root/docker.log" 2>/dev/null; then
    pass "$drill missing-role: no drill database was created"
  else
    fail "$drill missing-role: the drill created its database before finding the missing role"
  fi

  printf '\n=== %s tde-fidelity ===\n' "$drill"
  root="$RUN_DIR/$drill/tde-fidelity"
  set_access_method tde_heap
  if [[ "$(source_sql <<<"SELECT count(*) FROM pg_class c JOIN pg_am a ON a.oid = c.relam WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND a.amname = 'tde_heap'")" == 8 ]]; then
    pass "$drill tde-fidelity: the source's 8 tables are tde_heap"
  else
    fail "$drill tde-fidelity: the source's tables are not tde_heap"
  fi
  make_bundle "$root"
  before="$(source_sql <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql")"
  run_drill "$drill" "$root"
  expect_fidelity "$drill" tde-fidelity "$root" "$before"

  printf '\n=== %s production-hba ===\n' "$drill"
  root="$RUN_DIR/$drill/production-hba"
  make_bundle "$root"
  # The deployment's rules for local and loopback connections; its hostssl rules need TLS, which
  # this source does not run and no drill connection uses.
  grep -v '^hostssl' "$ROOT_DIR/docker/postgres-ssl/pg_hba-ssl.conf" |
    "$REAL_DOCKER" exec -i "$SOURCE" sh -euc 'cp "$PGDATA/pg_hba.conf" "$PGDATA/pg_hba.conf.drp"; cat >"$PGDATA/pg_hba.conf"'
  source_sql >/dev/null <<<'SELECT pg_reload_conf();'
  if "$REAL_DOCKER" exec "$SOURCE" psql -X -w -U chronicle -d chronicle -c 'SELECT 1' >/dev/null 2>&1; then
    fail "$drill production-hba: a connection without a password was admitted"
  else
    pass "$drill production-hba: the source refuses a connection without the password"
  fi
  run_drill "$drill" "$root"
  if (( DRILL_STATUS == 0 )); then
    pass "$drill production-hba: the drill passes where every connection needs the password"
  else
    fail "$drill production-hba: the drill failed (exit $DRILL_STATUS)"
  fi
  "$REAL_DOCKER" exec "$SOURCE" sh -euc 'cp "$PGDATA/pg_hba.conf.drp" "$PGDATA/pg_hba.conf"'
  source_sql >/dev/null <<<'SELECT pg_reload_conf();'

  printf '\n=== %s drop-blocked ===\n' "$drill"
  root="$RUN_DIR/$drill/drop-blocked"
  make_bundle "$root"
  /bin/mkdir -p "$root/hold"
  printf 'chronicle_restore_drill_success 1\nchronicle_restore_drill_timestamp_seconds 1700000000\n' >"$root/metrics.prom"
  export DRP_HOLD_DIR="$root/hold"
  run_drill "$drill" "$root"
  unset DRP_HOLD_DIR
  drop_blocked_checks "$drill" "$root"

  concurrent_cases "$drill"
}

# Whether <database> exists on the source and <directory> in its container: "<yes|no> <yes|no>".
drill_leftovers() { # <database> <directory>
  local database=no directory=no
  [[ "$(source_sql <<<"SELECT count(*) FROM pg_database WHERE datname = '${1:-none}'")" != 1 ]] || database=yes
  ! "$REAL_DOCKER" exec "$SOURCE" test -d "${2:-/nonexistent}" || directory=yes
  printf '%s %s\n' "$database" "$directory"
}

#   drop-blocked     The drill under <root> ran with a connection to its database held open from
#                    its first DROP on.
drop_blocked_checks() { # <drill> <root>
  local drill="$1" root="$2" database workdir command finish
  database="$(cat "$root/hold/held" 2>/dev/null || true)"
  workdir="$(grep -o 'keyring=[^ ]*' "$root/docker.log" | sed -n '$s/keyring=//p')"
  workdir="${workdir%/keyring.per}"
  if [[ -z "$database" || -z "$workdir" ]]; then
    fail "$drill drop-blocked: the drill never dropped a TDE drill database (database '${database}', work directory '${workdir}')"
    return $?
  fi
  if (( DRILL_STATUS != 0 )); then
    pass "$drill drop-blocked: the drill exits nonzero when its database cannot be dropped"
  else
    fail "$drill drop-blocked: the drill passed although its database ${database} could not be dropped"
  fi
  if [[ "$(drill_leftovers "$database" "$workdir")" == "yes yes" ]] && "$REAL_DOCKER" exec "$SOURCE" test -f "$workdir/keyring.per"; then
    pass "$drill drop-blocked: the drill kept the database ${database} and the work directory holding its key"
  else
    fail "$drill drop-blocked: database and work directory with its key (yes yes) after the failed DROP: $(drill_leftovers "$database" "$workdir")"
  fi
  if [[ "$drill" == quarterly ]]; then
    if grep -qx 'chronicle_restore_drill_success 0' "$root/metrics.prom" \
       && ! grep -q '^chronicle_restore_drill_timestamp_seconds 1700000000$' "$root/metrics.prom"; then
      pass "$drill drop-blocked: the drill wrote its failure metrics over the previous success"
    else
      fail "$drill drop-blocked: the metrics are not this failed drill's: $(grep -e '^chronicle_restore_drill_success' -e '^chronicle_restore_drill_timestamp' "$root/metrics.prom" | tr '\n' ' ')"
    fi
  else
    if grep -q 'errors=[1-9][0-9]* .*result=FAIL$' <<<"$(tail -n 1 "$root/drill-results.log" 2>/dev/null)"; then
      pass "$drill drop-blocked: the drill recorded result=FAIL in drill-results.log"
    else
      fail "$drill drop-blocked: drill-results.log has no result=FAIL line for this drill: $(tail -n 1 "$root/drill-results.log" 2>/dev/null || printf 'absent')"
    fi
  fi
  command="$(sed -n '/finish the cleanup with this command:/{n;p;q;}' "$root/drill.log")"
  if grep -q "database ${database}" "$root/drill.log" && grep -qF "work directory ${workdir}" "$root/drill.log" && [[ -n "$command" ]]; then
    pass "$drill drop-blocked: the drill names the database and the work directory's path and prints the cleanup command"
  else
    fail "$drill drop-blocked: the drill does not name ${database} and ${workdir} and print the cleanup command"
  fi
  source_sql >/dev/null <<<"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${database}'"
  for _ in $(seq 1 30); do
    [[ "$(source_sql <<<"SELECT count(*) FROM pg_stat_activity WHERE datname = '${database}'")" != 0 ]] || break
    sleep 1
  done
  finish=1
  if [[ -n "$command" ]]; then
    printf '    running: %s\n' "$command"
    finish=0
    eval "$command" >"$root/finish.log" 2>&1 || finish=$?
    sed 's/^/    [finish] /' "$root/finish.log"
  fi
  if (( finish == 0 )) && [[ "$(drill_leftovers "$database" "$workdir")" == "no no" ]]; then
    pass "$drill drop-blocked: the printed command, run as printed, dropped the database and then removed the work directory"
  else
    fail "$drill drop-blocked: the printed command (exit $finish) left: $(drill_leftovers "$database" "$workdir")"
    source_sql >/dev/null <<<"DROP DATABASE IF EXISTS ${database}" || true
    "$REAL_DOCKER" exec -u root "$SOURCE" rm -rf -- "$workdir" || true
  fi
}

# Drill 1's database (same OID), key and staged dump, as recorded when it paused, still exist.
first_drill_intact() { # <drill 1 root> <recorded state>
  local now
  now="$(first_drill_state "$1")"
  [[ -n "$2" && "$now" == "$2" ]]
}

# "<database> <oid> <keyring> <dump>" of the paused drill under <root>, each "-" when absent.
first_drill_state() { # <root>
  local database keyring dump oid
  database="$(grep -o 'CREATE DATABASE chronicle_drill_[a-z0-9_]*' "$1/docker.log" | sed -n '$s/CREATE DATABASE //p')"
  keyring="$(grep -o 'keyring=[^ ]*' "$1/docker.log" | sed -n '$s/keyring=//p')"
  dump="$(grep -e ' pg_restore ' "$1/docker.log" | grep -e '--exit-on-error' | sed -n '$s/.* //p')"
  oid="$(source_sql <<<"SELECT oid FROM pg_database WHERE datname = '${database:-none}'")"
  "$REAL_DOCKER" exec "$SOURCE" test -e "${keyring:-/nonexistent}" || keyring=-
  "$REAL_DOCKER" exec "$SOURCE" test -e "${dump:-/nonexistent}" || dump=-
  printf '%s %s %s %s\n' "${database:--}" "${oid:--}" "$keyring" "$dump"
}

#   concurrent       While one drill waits in its pg_restore with its database and key created, a
#                    second drill of the same backup runs to completion, then a third refuses a
#                    backup granting to a missing role: the first drill's database (same OID), key
#                    and staged dump are still there after each, and the first drill then passes.
concurrent_cases() { # <drill>
  local drill="$1" first second third state status
  printf '\n=== %s concurrent ===\n' "$drill"
  first="$RUN_DIR/$drill/concurrent-first"
  second="$RUN_DIR/$drill/concurrent-second"
  third="$RUN_DIR/$drill/concurrent-missing-role"
  make_bundle "$first"
  make_bundle "$second"
  source_sql >/dev/null <<<'CREATE ROLE drp_gone_concurrent NOLOGIN; GRANT SELECT ON studies TO drp_gone_concurrent;'
  make_bundle "$third"
  source_sql >/dev/null <<<'REVOKE SELECT ON studies FROM drp_gone_concurrent; DROP ROLE drp_gone_concurrent;'
  /bin/mkdir -p "$first/pause"
  ( export DRP_PAUSE_DIR="$first/pause"
    run_drill "$drill" "$first" >"$first/output" 2>&1
    printf '%s\n' "$DRILL_STATUS" >"$first/status" ) &
  for _ in $(seq 1 300); do
    [[ ! -e "$first/pause/paused" && ! -e "$first/status" ]] || break
    sleep 1
  done
  if [[ ! -e "$first/pause/paused" ]]; then
    fail "$drill concurrent: the first drill never reached its pg_restore"
    : >"$first/pause/resume"
    wait
    cat "$first/output"
    return $?
  fi
  state="$(first_drill_state "$first")"
  printf '    first drill paused holding: %s\n' "$state"
  run_drill "$drill" "$second"
  if first_drill_intact "$first" "$state"; then
    pass "$drill concurrent: a second drill (exit $DRILL_STATUS) left the first drill's database, key and dump intact"
  else
    fail "$drill concurrent: a second drill (exit $DRILL_STATUS) removed or replaced the first drill's resources: had $state, now $(first_drill_state "$first")"
  fi
  run_drill "$drill" "$third"
  if (( DRILL_STATUS != 0 )) && grep -q 'role(s) drp_gone_concurrent' "$third/drill.log" && first_drill_intact "$first" "$state"; then
    pass "$drill concurrent: a missing-role refusal removed nothing it did not create"
  else
    fail "$drill concurrent: the missing-role drill (exit $DRILL_STATUS) removed or replaced the first drill's resources: had $state, now $(first_drill_state "$first")"
  fi
  : >"$first/pause/resume"
  wait
  cat "$first/output"
  status="$(cat "$first/status" 2>/dev/null || echo missing)"
  if [[ "$status" == 0 ]]; then
    pass "$drill concurrent: the first drill then passed"
  else
    fail "$drill concurrent: the first drill then failed (exit $status)"
  fi
  if [[ "$(first_drill_state "$first")" == "- - - -" || "$(first_drill_state "$first" | cut -d' ' -f2-)" == "- - -" ]]; then
    pass "$drill concurrent: the first drill removed its own database, key and dump"
  else
    fail "$drill concurrent: the first drill left $(first_drill_state "$first")"
  fi
}

# backup-dr-test.sh's test <number> lines in <log>.
dr_lines() { # <log> <number>
  grep -E "^.{0,12}\[(PASS|FAIL|SKIP|WARN)\].{0,8}Test $2" "$1" || true
}

# Runs tests/security/backup-dr-test.sh --full-dr on the bundle under <root>: DRILL_STATUS,
# <root>/drill.log, <root>/docker.log.
run_dr() { # <root>
  local root="$1" file name
  /bin/mkdir -p "$root/tests/security" "$root/docker/hetzner/postgres" "$root/selfhost" "$root/gnubin"
  # -p keeps the tracked modes: backup-dr-test.sh bind-mounts these into a PostgreSQL container, whose
  # postgres user cannot read a 0600 copy (umask 077) on Linux.
  for file in backup-format.sh restore-privileges.sh drill-privileges.sh init-db-roles.sql init-db-encryption.sh \
              init-audit-immutability.sh hetzner/postgres/set-app-role-password.sh; do
    [[ ! -f "$ROOT_DIR/docker/$file" ]] || /bin/cp -p "$ROOT_DIR/docker/$file" "$root/docker/$file"
  done
  /bin/cp -p "$ROOT_DIR/selfhost/database-app-role.sql" "$root/selfhost/database-app-role.sql"
  printf '#!/usr/bin/env bash\nexit 0\n' >"$root/docker/backup-chronicle.sh"
  for name in stat date readlink; do
    if command -v "g$name" >/dev/null; then /bin/ln -s "$(command -v "g$name")" "$root/gnubin/$name"; fi
  done
  python3 -I -c '
import pathlib, sys
source, target, container, root = sys.argv[1:5]
text = pathlib.Path(source).read_text()
for old, new in (("CONTAINER=\"chronicle-postgres\"", "CONTAINER=\"" + container + "\""),
                 ("BACKUP_ROOT=\"/opt/chronicle/backups\"", "BACKUP_ROOT=\"" + root + "\"")):
    if old not in text:
        sys.exit("the DR test has no " + old)
    text = text.replace(old, new)
pathlib.Path(target).write_text(text)
' "$ROOT_DIR/tests/security/backup-dr-test.sh" "$root/tests/security/backup-dr-test.sh" "$SOURCE" "$root"
  DRILL_STATUS=0
  DRP_DOCKER_LOG="$root/docker.log" DRP_SNAPSHOT="$root/snapshot" DRP_DR_ROLES="$root/dr-roles" \
    PATH="$RUN_DIR/bin:$root/gnubin:$PATH" TMPDIR="$RUN_DIR/tmp" CHRONICLE_BACKUP_KEY="$KEY_FILE" bash "$root/tests/security/backup-dr-test.sh" --full-dr >"$root/drill.log" 2>&1 || DRILL_STATUS=$?
  sed "s|^|    [dr $(basename "$root")] |" "$root/drill.log"
  # The DR test removes its container; one it left fails the run.
  for name in $(grep -o 'chronicle-dr-test-[0-9]*' "$root/docker.log" | sort -u); do
    if "$REAL_DOCKER" container inspect "$name" >/dev/null 2>&1; then
      fail "dr $(basename "$root"): the DR test left container $name"
      "$REAL_DOCKER" rm -f -v "$name" >/dev/null 2>&1 || true
    fi
  done
}

K8S_IMAGE="$(sed -n 's|^ *image: \(percona/percona-distribution-postgresql:[^ ]*\)$|\1|p' "$ROOT_DIR/k8s/backup/local/backup.yaml" | sed -n 1p)"
K8S_PASSPHRASE="$(openssl rand -hex 32)"
export K8S_PASSPHRASE

# A bundle of the source as the backup CronJob takes one: k8s/backup/local/scripts/backup.sh in a
# container of its image sharing the source's network, writing <root>/backups.
k8s_bundle() { # <root>
  local root="$1"
  /bin/mkdir -p "$root/backups" "$root/source/tde-keyring" "$root/source/audit-logs" "$root/deployment-evidence"
  printf 'fixture\n' >"$root/source/tde-keyring/keyring"
  printf 'fixture\n' >"$root/source/audit-logs/chronicle.log"
  printf '{}\n' >"$root/deployment-evidence/deployment-manifest.json"
  /bin/chmod -R a+rwX "$root"
  "$REAL_DOCKER" run --rm --network "container:$SOURCE" --user 26:26 \
    -v "$ROOT_DIR/k8s/backup/local/scripts:/scripts:ro" -v "$root/backups:/backups" \
    -v "$root/source:/source:ro" -v "$root/deployment-evidence:/deployment-evidence:ro" \
    --tmpfs /work:uid=26,gid=26 --tmpfs /tmp:uid=26,gid=26 \
    -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_PORT=5432 -e POSTGRES_DB=chronicle -e POSTGRES_USER=chronicle \
    -e PGPASSWORD -e BACKUP_ENCRYPTION_PASSPHRASE="$K8S_PASSPHRASE" -e BACKUP_PROFILE=chronicle-k8s-local-backup-v1 \
    -e BACKUP_REQUIRED_ARTIFACTS=database.dump.enc,tde-keyring.tar.gz.enc,audit-logs.tar.gz.enc,deployment-evidence.tar.gz.enc,artifact-sha256sums.txt,manifest.json,manifest.json.sha256 \
    -e BACKUP_RPO_TIER=degraded-local -e BACKUP_MAX_DATA_LOSS=24h-if-latest-backup-verified -e BACKUP_MAX_AGE_HOURS=25 \
    -e BACKUP_STORAGE_SCOPE=single-node-local-pvc -e BACKUP_PRODUCTION_CUTOVER_REQUIREMENT=off-host-or-operator-managed-pitr-evidence \
    --entrypoint /bin/bash "$K8S_IMAGE" /scripts/backup.sh >"$root/backup.log" 2>&1
}

# Runs the Kubernetes drill on <root>/backups: DRILL_STATUS, <root>/drill.log, <root>/out/commands,
# <root>/out/snapshot.
run_k8s() { # <root>
  local root="$1"
  /bin/mkdir -p "$root/shim" "$root/out"
  cat >"$root/shim/pg_ctl" <<'EOF'
#!/bin/bash
if [[ " $* " == *" stop "* ]] && snapshot="$(psql -X -qAt -v ON_ERROR_STOP=1 -h /work/pgsocket -U chronicle -d chronicle_restore -f /drp/privilege-snapshot.sql 2>/dev/null)"; then
  printf '%s\n' "$snapshot" >/out/snapshot
fi
exec /usr/pgsql-18/bin/pg_ctl "$@"
EOF
  cat >"$root/shim/createdb" <<'EOF'
#!/bin/bash
printf 'createdb %s\n' "$*" >>/out/commands
exec /usr/pgsql-18/bin/createdb "$@"
EOF
  # The drill runs as uid 26: under umask 077 a 0700 shim directory hides the shims and the real pg_ctl runs, so
  # no snapshot is written.
  /bin/chmod 0755 "$root/shim" "$root/shim/pg_ctl" "$root/shim/createdb"
  /bin/chmod a+rwx "$root/out"
  DRILL_STATUS=0
  "$REAL_DOCKER" run --rm --network none --user 26:26 \
    -v "$ROOT_DIR/k8s/backup/local/scripts:/scripts:ro" -v "$root/backups:/backups:ro" \
    -v "$ROOT_DIR/k8s/base/postgres-init:/postgres-init:ro" -v "$ROOT_DIR/tests/security/lib:/drp:ro" \
    -v "$root/shim:/shim:ro" -v "$root/out:/out" \
    --tmpfs /work:uid=26,gid=26 --tmpfs /tmp:uid=26,gid=26 \
    -e PATH=/shim:/pgdata:/usr/pgsql-18/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    -e BACKUP_ENCRYPTION_PASSPHRASE="$K8S_PASSPHRASE" -e BACKUP_MAX_AGE_HOURS=25 \
    --entrypoint /bin/bash "$K8S_IMAGE" /scripts/restore-drill.sh >"$root/drill.log" 2>&1 || DRILL_STATUS=$?
  sed "s|^|    [k8s $(basename "$root")] |" "$root/drill.log"
}

k8s_cases() {
  local root before after
  set_access_method tde_heap

  printf '\n=== k8s k8s-fidelity ===\n'
  root="$RUN_DIR/k8s/k8s-fidelity"
  if k8s_bundle "$root"; then
    pass "k8s k8s-fidelity: backup.sh took the source's bundle"
  else
    fail "k8s k8s-fidelity: backup.sh failed: $(tail -n 5 "$root/backup.log" | tr '\n' ' ')"
  fi
  before="$(source_sql <"$ROOT_DIR/tests/security/lib/privilege-snapshot.sql")"
  run_k8s "$root"
  if (( DRILL_STATUS == 0 )) && grep -q 'Chronicle Kubernetes restore drill passed' "$root/drill.log"; then
    pass "k8s k8s-fidelity: the drill passed"
  else
    fail "k8s k8s-fidelity: the drill failed (exit $DRILL_STATUS)"
  fi
  if grep -q "Effective privileges on chronicle_restore are the backup's .*EXECUTE on pg_stat_statements_reset: none of them" "$root/drill.log"; then
    pass "k8s k8s-fidelity: the drill compared each role's effective privileges with the backup's, pg_stat_statements_reset included"
  else
    fail "k8s k8s-fidelity: the drill did not compare effective privileges"
  fi
  after="$(cat "$root/out/snapshot" 2>/dev/null || true)"
  if [[ -n "$after" && "$after" == "$before" ]]; then
    pass "k8s k8s-fidelity: the drill database's privileges are the source's ($(wc -l <<<"$before" | tr -d ' ') rows)"
  else
    fail "k8s k8s-fidelity: the drill database's privileges differ from the source's: $(diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed -n '/^[<>]/p' | sed -n '1,40p' | tr '\n' ' ')"
  fi

  printf '\n=== k8s k8s-missing-role ===\n'
  root="$RUN_DIR/k8s/k8s-missing-role"
  source_sql >/dev/null <<<'CREATE ROLE drp_k8s_analyst NOLOGIN; GRANT SELECT ON studies TO drp_k8s_analyst;'
  k8s_bundle "$root" || fail "k8s k8s-missing-role: backup.sh failed: $(tail -n 5 "$root/backup.log" | tr '\n' ' ')"
  source_sql >/dev/null <<<'REVOKE SELECT ON studies FROM drp_k8s_analyst; DROP ROLE drp_k8s_analyst;'
  run_k8s "$root"
  if (( DRILL_STATUS != 0 )) && grep -q 'role(s) drp_k8s_analyst, which this PostgreSQL cluster does not have' "$root/drill.log"; then
    pass "k8s k8s-missing-role: the drill refuses, naming the role"
  else
    fail "k8s k8s-missing-role: the drill did not refuse naming drp_k8s_analyst (exit $DRILL_STATUS)"
  fi
  if ! grep -q '^createdb ' "$root/out/commands" 2>/dev/null; then
    pass "k8s k8s-missing-role: no drill database was created"
  else
    fail "k8s k8s-missing-role: the drill created its database before finding the missing role"
  fi
}

dr_cases() {
  local root lines
  set_access_method tde_heap

  printf '\n=== dr dr-fidelity ===\n'
  root="$RUN_DIR/dr/dr-fidelity"
  make_bundle "$root"
  run_dr "$root"
  lines="$(dr_lines "$root/drill.log" 4)"
  if grep -q 'Test 4a: Backup restored successfully' <<<"$lines" \
     && grep -q "Test 4a: the restored database has the backup's privileges" <<<"$lines" \
     && grep -q "Test 4a: each role's effective privileges on the restored database are what the backup's ACLs grant" <<<"$lines" \
     && grep -q "Test 4a: each role's effective privileges on the restored database are the source's" <<<"$lines" \
     && grep -q "Test 4a: the runtime roles' needs and denials hold" <<<"$lines" \
     && grep -q 'Test 4b: Row counts match across 8 tables' <<<"$lines" \
     && ! grep -q 'FAIL' <<<"$lines"; then
    pass "dr dr-fidelity: test 4 restores the backup with its privileges, statement and effective, and the source's"
  else
    fail "dr dr-fidelity: test 4 did not establish the backup's privileges: $(tr '\n' ' ' <<<"$lines")"
  fi

  printf '\n=== dr dr-missing-role ===\n'
  root="$RUN_DIR/dr/dr-missing-role"
  source_sql >/dev/null <<<'CREATE ROLE drp_analyst NOLOGIN; GRANT SELECT ON studies TO drp_analyst;'
  make_bundle "$root"
  run_dr "$root"
  lines="$(dr_lines "$root/drill.log" 4)"
  if grep -q 'FAIL.*Test 4a: the backup grants to a role' <<<"$lines" \
     && grep -q 'role(s) drp_analyst, which this PostgreSQL cluster does not have' "$root/drill.log" \
     && ! grep -q 'Backup restored successfully' <<<"$lines" && ! grep -q 'pg_restore -U .* -d ' "$root/docker.log"; then
    pass "dr dr-missing-role: test 4 fails naming drp_analyst, and nothing was restored"
  else
    fail "dr dr-missing-role: test 4 did not refuse the role a rebuilt deployment lacks: $(tr '\n' ' ' <<<"$lines")"
  fi
  if grep -qx chronicle_app "$root/dr-roles" 2>/dev/null && ! grep -qx drp_analyst "$root/dr-roles"; then
    pass "dr dr-missing-role: the DR cluster's roles are init-db-roles.sql's: no drp_analyst was created for the backup"
  else
    fail "dr dr-missing-role: the DR cluster's roles were not a deployment's ($(tr '\n' ' ' <"$root/dr-roles" 2>/dev/null))"
  fi
  source_sql >/dev/null <<<'REVOKE SELECT ON studies FROM drp_analyst; DROP ROLE drp_analyst;'

  printf '\n=== dr dr-inherited-reset ===\n'
  root="$RUN_DIR/dr/dr-inherited-reset"
  source_sql >/dev/null <<<'GRANT EXECUTE ON FUNCTION public.pg_stat_statements_reset TO pg_monitor;'
  make_bundle "$root"
  source_sql >/dev/null <<<'GRANT pg_monitor TO chronicle_app WITH INHERIT TRUE;'
  run_dr "$root"
  lines="$(dr_lines "$root/drill.log" 4)"
  if grep -q 'FAIL.*Test 4a: effective privileges differ from the source.s: source only: held|chronicle_app|EXECUTE|function pg_stat_statements_reset(' <<<"$lines"; then
    pass "dr dr-inherited-reset: test 4 fails: chronicle_app can execute pg_stat_statements_reset on the source and not on the restore"
  else
    fail "dr dr-inherited-reset: test 4 did not report chronicle_app's EXECUTE on pg_stat_statements_reset: $(tr '\n' ' ' <<<"$lines")"
  fi
  source_sql >/dev/null <<'SQL'
REVOKE pg_monitor FROM chronicle_app; REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM pg_monitor;
SQL
}

for drill in "${DRILLS[@]}"; do
  if [[ "$drill" == dr ]]; then
    dr_cases
  elif [[ "$drill" == k8s ]]; then
    k8s_cases
  else
    drill_cases "$drill"
  fi
done

printf '\n'
if (( failures > 0 )); then
  printf 'drill privileges test failed: %d check(s)\n' "$failures"
  exit 1
fi
printf 'drill privileges test passed\n'
