#!/usr/bin/env bash
# Disposable owner and catalog rehearsal. Supply the two installDist build roots.
# This covers SQL and the packaged migrator. Signed update orchestration is a separate drill.
set -euo pipefail
src=$(cd "${1:?Pass rebuilt 2026.12.12 root}" && pwd -P)
dist=$(cd "${2:?Pass candidate build root}" && pwd -P)
image=${3:?Pass the candidate PostgreSQL image}
cd "$(dirname "$0")/../.."
for root in "$src" "$dist"; do
    test -d "$root/chronicle-server/build/install/chronicle-server/lib"
done
export POSTGRES_APP_PASSWORD POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 20)
POSTGRES_APP_PASSWORD=$(openssl rand -hex 20)
start() {
 local base=$1 owner=$2 image=$3
 shift 3
 docker run --pull=never --network none --hostname localhost --cpus=2 --memory=2g --memory-swap=2g -d \
    -e POSTGRES_USER="$owner" -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
    -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' \
    -v "$base/docker/init-db-roles.sql:/docker-entrypoint-initdb.d/10-init-db-roles.sql:ro" \
    -v "$base/selfhost/db-init.sh:/selfhost/db-init.sh:ro" -v "$base/selfhost/init-tde.sh:/selfhost/init-tde.sh:ro" \
    -v "$base/selfhost/database-app-role.sql:/selfhost/database-app-role.sql:ro" "$@" \
    "$image" postgres -c wal_compression=zstd -c shared_preload_libraries=pg_tde,pg_stat_statements -c pg_tde.cipher=aes_256
}
old=$(start "$src" chronicle percona/percona-distribution-postgresql@sha256:f4749a863c836416261ad31f5b2af77a4841c39314dff92310f8a8dd08e86638 --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700)
trap 'docker rm -fv "$old" ${new:+"$new"} >/dev/null' EXIT
new=$(start "$PWD" chronicle_owner "$image" -v /var/lib/postgresql/tde-keyring -v "$PWD/selfhost/record-init.sql:/docker-entrypoint-initdb.d/99-record-init.sql:ro")
sql() {
 local id="$1";shift
 docker exec -i "$id" bash -c 'exec psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d chronicle "$@"' -- "$@"
}
for id in "$old" "$new"; do
 for attempt in {1..100};do
  if docker exec "$id" bash -c 'pg_isready -qh 127.0.0.1 -U "$POSTGRES_USER" -d chronicle';then break;fi
  if [[ $attempt == 100 || $(docker inspect -f '{{.State.Running}}' "$id") != true ]];then docker logs --tail 9 "$id";exit 1;fi
  sleep 1
 done
 docker exec -u 0 -e POSTGRES_APP_PASSWORD -e CHRONICLE_BACKUP_ENGINE=restic -e POSTGRES_HOST=127.0.0.1 "$id" bash /selfhost/db-init.sh
done
export CHRONICLE_RESTORE_SOURCE CHRONICLE_RESTORE_TARGET
CHRONICLE_RESTORE_SOURCE=$(sql "$old" -c 'select system_identifier from pg_control_system()')
CHRONICLE_RESTORE_TARGET=$(sql "$new" -c 'select system_identifier from pg_control_system()')
migrate() {
 local id=$1 owner=$2 base=$3 build=$4;shift 4
 docker run --pull=never --rm --network "container:$id" --user 100:101 --memory=1g --cpus=2 \
  --tmpfs /var/log/chronicle:uid=100,gid=101,mode=0700 -v "$build/chronicle-server/build/install/chronicle-server/lib:/server/lib:ro" \
  -v "$base/selfhost/backend-entrypoint.sh:/server/entrypoint.sh:ro" -e POSTGRES_USER="$owner" -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
  -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_SSL_MODE=disable -e POSTGRES_MIGRATION_PROFILE=selfhost \
  "$@" --entrypoint /bin/sh eclipse-temurin:25-jdk /server/entrypoint.sh --migrate
}
migrate "$old" chronicle "$src" "$src"
[[ $(sql "$old" -c 'select version from public.flyway_schema_history where success order by installed_rank desc limit 1') == 17 ]]
sql "$old" -c 'update id_gen set lsb=17 where partition_index=0'
policy() { PYTHONPATH=selfhost python3 -B -c 'from chronicle_ops import dump;import sys;print(getattr(dump,sys.argv[1]))' "$1"; }
flags=()
while read -r flag;do flags+=("$flag");done < <(PYTHONPATH=selfhost python3 -B -c 'from chronicle_ops.dump import DUMP_EXCLUDE_OPTIONS; print(*DUMP_EXCLUDE_OPTIONS, sep="\n")')
{
 policy RESTORE_EXTENSIONS_SQL
 policy CATALOG_CAPTURE_SQL
 grep '^ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE' selfhost/restore.sh
 policy RESTORE_PREPARE_SQL
 docker exec "$old" pg_dump -U chronicle -d chronicle --no-owner "${flags[@]}"
 echo 'SET LOCAL search_path = pg_catalog, public, pg_temp;'
 policy RESTORE_RECOVER_SCHEMAS_SQL
 policy CATALOG_VERIFY_LIVE_SQL
 PYTHONPATH=selfhost python3 -B -c 'from chronicle_ops.verify import DATABASE_PRIVILEGES_SQL; print("SELECT 1 / (" + DATABASE_PRIVILEGES_SQL + ")::integer;")'
} | sql "$new" -1 -f -
for mode in install-v17 convert-v17; do
 migrate "$new" chronicle_owner "$PWD" "$dist" -e CHRONICLE_RESTORE_SOURCE -e CHRONICLE_RESTORE_TARGET -e POSTGRES_MIGRATION_MODE="$mode"
done
[[ $(sql "$new" -c "select string_agg(baseline, ',' order by baseline) from chronicle_storage_history") == pg19-1,v17-converted ]]
if output=$(migrate "$new" chronicle_owner "$PWD" "$dist" 2>&1); then
    echo 'Normal startup accepted a conversion without independent approval' >&2
    exit 1
fi
grep -Fq 'Missing storage baseline or incomplete V17 cutover' <<<"$output"
for id in "$old" "$new"; do
    [[ $(sql "$id" -c 'select lsb from public.id_gen where partition_index=0') == 17 ]]
done
echo 'PG18/V17 owner conversion passed. Source and target ID ranges agree. Unapproved startup refused.'
