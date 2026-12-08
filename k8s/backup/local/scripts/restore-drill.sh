#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -z "${BACKUP_ENCRYPTION_PASSPHRASE:-}" ]; then
  echo "FATAL: missing BACKUP_ENCRYPTION_PASSPHRASE" >&2
  exit 1
fi
if [ -z "${BACKUP_MAX_AGE_HOURS:-}" ]; then
  echo "FATAL: missing BACKUP_MAX_AGE_HOURS" >&2
  exit 1
fi

latest="/backups/latest"
if [ ! -L "$latest" ]; then
  echo "FATAL: latest backup symlink missing" >&2
  exit 1
fi

latest_dir="$(readlink -f "$latest")"
case "$latest_dir" in
  /backups/*) ;;
  *)
    echo "FATAL: latest backup symlink resolves outside /backups: ${latest_dir}" >&2
    exit 1
    ;;
esac
test -d "$latest_dir"
cd "$latest_dir"

validate_backup_freshness() {
  local timestamp now_epoch backup_epoch age_seconds max_age_seconds
  timestamp="$(basename "$latest_dir")"
  if ! [[ "$timestamp" =~ ^[0-9]{8}T[0-9]{6}Z(\.[1-9][0-9]*)?$ ]]; then
    echo "FATAL: latest backup directory is not a UTC timestamp: ${timestamp}" >&2
    exit 1
  fi
  now_epoch="$(date -u +%s)"
  backup_epoch="$(date -u -d "${timestamp:0:4}-${timestamp:4:2}-${timestamp:6:2} ${timestamp:9:2}:${timestamp:11:2}:${timestamp:13:2} UTC" +%s)"
  if [ "$backup_epoch" -gt "$now_epoch" ]; then
    echo "FATAL: latest backup timestamp is in the future: ${timestamp}" >&2
    exit 1
  fi
  max_age_seconds=$(( BACKUP_MAX_AGE_HOURS * 3600 ))
  age_seconds=$(( now_epoch - backup_epoch ))
  if [ "$age_seconds" -gt "$max_age_seconds" ]; then
    echo "FATAL: latest backup age ${age_seconds}s exceeds ${BACKUP_MAX_AGE_HOURS}h threshold" >&2
    exit 1
  fi
}

validate_required_artifacts() {
  local required_artifacts artifact missing=0
  required_artifacts="$(sed -n 's/.*"required_artifacts": "\([^"]*\)".*/\1/p' manifest.json)"
  if [ -z "$required_artifacts" ]; then
    echo "FATAL: manifest missing required_artifacts" >&2
    exit 1
  fi

  IFS=',' read -r -a artifact_list <<< "$required_artifacts"
  for artifact in "${artifact_list[@]}"; do
    artifact="${artifact//[[:space:]]/}"
    if [ -z "$artifact" ]; then
      continue
    fi
    if [ ! -s "$artifact" ]; then
      echo "FATAL: manifest-declared required artifact missing or empty: $artifact" >&2
      missing=1
    fi
  done
  if [ "$missing" -ne 0 ]; then
    exit 1
  fi
}

sha256sum -c manifest.json.sha256
validate_required_artifacts
test -s artifact-sha256sums.txt
expected_checksum_file_sha="$(sed -n 's/.*"artifact_checksum_file_sha256": "\([0-9a-f]\{64\}\)".*/\1/p' manifest.json)"
if [ -z "$expected_checksum_file_sha" ]; then
  echo "FATAL: manifest missing artifact_checksum_file_sha256" >&2
  exit 1
fi
printf '%s  artifact-sha256sums.txt\n' "$expected_checksum_file_sha" | sha256sum -c -
sha256sum -c artifact-sha256sums.txt
validate_backup_freshness

openssl enc -aes-256-cbc -d -salt -pbkdf2 -iter 600000 \
  -in database.dump.enc \
  -out /work/database.dump \
  -pass env:BACKUP_ENCRYPTION_PASSPHRASE

# The database and role the backup was taken of (backup.sh's manifest): the drill cluster's
# bootstrap superuser is that role, as the deployment's postgres is (POSTGRES_USER), and owns what
# the restore creates.
source_role="$(python3 -I -c '
import json, sys
role = json.load(open(sys.argv[1]))["database"]["user"]
if not isinstance(role, str) or not role:
    sys.exit(1)
print(role)
' manifest.json)" || { echo "FATAL: manifest names no database role" >&2; exit 1; }

mkdir -p /work/pgdata /work/pgsocket /work/tde-keyring
initdb -D /work/pgdata -U "$source_role" --encoding=UTF8 --auth-local=trust --auth-host=reject >/work/initdb.log

pg_ctl -D /work/pgdata \
  -l /work/postgres.log \
  -o "-c listen_addresses='' -c unix_socket_directories=/work/pgsocket -c shared_preload_libraries=pg_tde,pgaudit,pg_stat_statements -c default_table_access_method=tde_heap" \
  -w start

cleanup() {
  pg_ctl -D /work/pgdata -m fast -w stop >/dev/null 2>&1 || true
}
trap cleanup EXIT

# docker/restore-privileges.sh and docker/drill-privileges.sh (their copies in this ConfigMap) run
# here against the drill cluster, as the backup's role, and read the decrypted dump.
log_ok() { printf 'OK %s\n' "$*"; }
log_err() { printf 'FATAL: %s\n' "$*" >&2; }
privilege_exec() {
  [ "${1:-}" != -i ] || shift
  PGHOST=/work/pgsocket PGUSER="$source_role" "$@"
}
backup_privilege_sql() {
  privilege_exec pg_restore --create --schema-only -f - /work/database.dump
}
# shellcheck source=docker/restore-privileges.sh
source "$script_dir/restore-privileges.sh"
# shellcheck source=docker/drill-privileges.sh
source "$script_dir/drill-privileges.sh"

# The roles of the deployment the backup would be restored to, from its own first-start script
# (the chronicle-postgres-init ConfigMap's 10-init-db-roles.sql, run here in the maintenance
# database), not from the backup. Every role the backup's privileges name must be one of them:
# checked before the drill database exists, as restore-chronicle.sh checks before it changes
# anything; a missing grantee is refused by name.
if ! privilege_exec psql -X -q -v ON_ERROR_STOP=1 -d postgres -f /postgres-init/10-init-db-roles.sql >/work/init-db-roles.log 2>&1; then
  cat /work/init-db-roles.log >&2
  echo "FATAL: the deployment's roles could not be created from /postgres-init/10-init-db-roles.sql" >&2
  exit 1
fi
if ! load_backup_privilege_statements || ! verify_backup_privilege_roles || ! read_backup_source_database; then
  echo "FATAL: the backup cannot be restored with its privileges; no drill database was created" >&2
  exit 1
fi

createdb -h /work/pgsocket -U "$source_role" -O "$source_role" chronicle_restore

# As restore-chronicle.sh restores (docker/restore-privileges.sh): the backup's extensions are
# created under its default privileges, pg_tde with a principal key of the drill database's own for
# the tde_heap tables, and the database holds no default privileges while pg_restore creates the
# other objects; pg_restore keeps the dump's GRANTs and REVOKEs. Then the backup's database
# privileges are taken onto chronicle_restore and its privileges, statement and effective
# (pg_stat_statements_reset included), must be the backup's, and the runtime roles' needs and
# denials must hold.
if ! apply_backup_default_privileges chronicle_restore \
  || ! set_drill_tde_key chronicle_restore /work/tde-keyring/drill.per \
  || ! create_backup_extensions chronicle_restore || ! reset_target_privileges chronicle_restore; then
  echo "FATAL: the drill database could not be prepared as a restore prepares its target" >&2
  exit 1
fi
if ! pg_restore \
  -h /work/pgsocket \
  -U "$source_role" \
  -d chronicle_restore \
  --no-owner \
  --exit-on-error \
  /work/database.dump \
  >/work/pg_restore.log 2>&1; then
  echo "FATAL: pg_restore failed" >&2
  tail -120 /work/pg_restore.log >&2 || true
  exit 1
fi
if ! apply_backup_database_privileges chronicle_restore "${DRILL_SOURCE_DATABASE:-chronicle_restore}" \
  || ! verify_restored_privileges_equal_backup chronicle_restore "${DRILL_SOURCE_DATABASE:-chronicle_restore}" \
  || ! verify_effective_privileges chronicle_restore \
  || ! verify_runtime_role_privileges Drill chronicle_restore; then
  echo "FATAL: the restored database's privileges are not the backup's" >&2
  exit 1
fi

table_count="$(psql -h /work/pgsocket -U "$source_role" -d chronicle_restore -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog','information_schema');")"
extension_count="$(psql -h /work/pgsocket -U "$source_role" -d chronicle_restore -tAc "SELECT count(*) FROM pg_extension WHERE extname IN ('pg_tde','pgaudit');")"

if [ "${table_count}" -lt 1 ]; then
  echo "FATAL: restored database has no application tables" >&2
  exit 1
fi

if [ "${extension_count}" -lt 2 ]; then
  echo "FATAL: restored database missing pg_tde or pgaudit extension" >&2
  exit 1
fi

echo "Chronicle Kubernetes restore drill passed: tables=${table_count}, extensions=${extension_count}, privileges=the backup's, source=${latest_dir}"
