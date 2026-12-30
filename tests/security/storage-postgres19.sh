#!/usr/bin/env bash
# Private PG19 package gate. Use the image's own command, SQL and installer.
set -euo pipefail
profile=
http_backend=
planned_handoff=false
if [[ ${1:-} == --planned-handoff ]]; then
    [[ $# == 4 ]] || { echo "Usage: $0 --planned-handoff server-install-directory release-image backup-image" >&2; exit 2; }
    planned_handoff=true
    shift
fi
if [[ ${1:-} == --http ]]; then
    [[ $# == 6 ]] || exit 2
    http_backend=$(docker image inspect "$2" --format '{{.Id}}')
    proxy_image=$(docker image inspect "$3" --format '{{.Id}}')
    client_image=$(docker image inspect "$4" --format '{{.Id}}')
    shift 4
fi
if [[ ${1:-} == --usage ]]; then
    [[ $# == 4 && $2 =~ ^usage-(10x30|100x90|200x30)$ ]] || exit 2
    profile=$2
    shift 2
fi
if (( $# > 3 )); then echo "Usage: $0 [--http backend proxy client] [server-install-directory [release-image [backup-image]]]" >&2; exit 2; fi
if (( $# )); then lib=$(cd "$1/lib" && pwd -P); fi
cd "$(dirname "$0")/../.."
distribution_digest() {
    python3 -B - "$lib" <<'PY'
import hashlib
import sys
from pathlib import Path
from zipfile import ZipFile

jar, = Path(sys.argv[1]).glob("chronicle-server-*.jar")
root = Path("chronicle-server/src/main/resources")
directories = ("db/storage/", "db/storage-bootstrap/")
expected = {str(p.relative_to(root)): p.read_bytes() for directory in directories
            for p in (root / directory).iterdir() if p.suffix in (".sql", ".list")}
with ZipFile(jar) as package:
    actual = {name: package.read(name) for name in package.namelist()
              if name.startswith(directories) and name.endswith((".sql", ".list"))}
if not expected or expected != actual:
    raise SystemExit(f"PG19 migrations differ from the checkout in {jar}. Rebuild installDist.")
# Gradle can replace installDist between the initial and replacement owner runs.
digest = hashlib.sha256()
for file in sorted(Path(sys.argv[1]).iterdir()):
    digest.update(file.name.encode() + b"\0")
    digest.update(hashlib.sha256(file.read_bytes()).digest())
print(digest.hexdigest())
PY
}
if (( $# )); then
    distribution=$(distribution_digest)
    echo "Testing server distribution $distribution"
fi
owner=offline_owner
options=(--tmpfs "/var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700")
args=()
if (( $# >= 2 )); then
    owner=chronicle_owner
    options=(-v /var/lib/postgresql/tde-keyring
        -v "$PWD/selfhost/db-init.sh:/selfhost/db-init.sh:ro"
        -v "$PWD/selfhost/init-tde.sh:/selfhost/init-tde.sh:ro"
        -v "$PWD/selfhost/database-app-role.sql:/selfhost/database-app-role.sql:ro"
        -v "$PWD/docker/init-db-roles.sql:/docker-entrypoint-initdb.d/10-init-db-roles.sql:ro"
        -v "$PWD/selfhost/record-init.sql:/docker-entrypoint-initdb.d/99-record-init.sql:ro")
    args=(postgres -c wal_compression=zstd -c "shared_preload_libraries=pg_tde,pg_stat_statements" -c pg_tde.cipher=aes_256)
else
    python3 -B scripts/build-storage-postgres.py
fi
image=$(docker image inspect "${2:-chronicle-private-postgres19:rehearsal}" --format '{{.Id}}')
echo "Testing $image"
cid=''
source_cid=''
vault=''
app=''
replica=''
replica_config=''
receipt_socket=''
web=''
client_id=''
pg_tls=''
app_tls=''
web_tls=''
cleanup() {
    local container volume
    for container in "$client_id" "$web" "$app" "$replica" "$cid" "$source_cid" "$vault"; do
        if [[ -n "$container" ]]; then docker rm -fv "$container" >/dev/null; fi
    done
    for volume in "$replica_config" "$receipt_socket" "$pg_tls" "$app_tls" "$web_tls"; do
        if [[ -n "$volume" ]]; then docker volume rm "$volume" >/dev/null; fi
    done
}
trap cleanup EXIT
network=(--network none --hostname localhost)
if [[ -n "$http_backend" ]]; then
    # shellcheck source=tests/security/storage-http19.sh
    source tests/security/storage-http19.sh
    http_certificates
fi
if (( $# == 3 )); then
    # Keep the synthetic repository, recovery passwords and independent consent authority across source loss.
    backup=$(docker image inspect "$3" --format '{{.Id}}')
    echo "Testing encrypted backup $backup"
    vault=$(docker run -d --pull=never "${network[@]}" --read-only --memory=1g --memory-swap=1g --cpus=2 \
        --tmpfs /tmp:mode=1777,size=64m --tmpfs /backups:uid=26,gid=26,mode=0700,size=512m \
        -v "$PWD/tests/security/fixtures/restic-withdrawal.sh:/restic-withdrawal.sh:ro" \
        -v "$PWD/tests/security/storage-backup19.sh:/check.sh:ro" \
        -e CHRONICLE_BACKUP_ENGINE=restic -e RESTIC_REPOSITORY=/backups/restic \
        -e POSTGRES_USER="$owner" -e POSTGRES_DB=chronicle -e POSTGRES_HOST=127.0.0.1 \
        "$backup" sleep infinity)
    network=(--network "container:$vault")
fi
start_database() {
    export POSTGRES_PASSWORD
    POSTGRES_PASSWORD=$(openssl rand -hex 24)
    # With no external network, resolve the shared test namespace on loopback.
    cid=$(docker run --pull=never -d "${network[@]}" --memory=2g --memory-swap=2g --cpus=2 \
        "${options[@]}" \
        -e POSTGRES_USER="$owner" -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
        -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' "$image" "${args[@]}")
    for attempt in {1..60}; do
        if docker exec "$cid" pg_isready -qh 127.0.0.1 -U "$owner" -d chronicle; then break; fi
        if [[ $attempt == 60 || $(docker inspect -f '{{.State.Running}}' "$cid") != true ]]; then docker logs --tail 12 "$cid" >&2; echo "PostgreSQL startup failed" >&2; exit 1; fi
        sleep 1
    done
}
sql() { docker exec -i "$cid" psql -XqAt -v ON_ERROR_STOP=1 -U "$owner" -d chronicle "$@"; }
initialize_keys() {
    export POSTGRES_APP_PASSWORD
    POSTGRES_APP_PASSWORD=$(openssl rand -hex 24)
    docker exec -u 0 -e POSTGRES_APP_PASSWORD -e CHRONICLE_BACKUP_ENGINE=restic -e POSTGRES_HOST=127.0.0.1 \
        "$cid" bash /selfhost/db-init.sh
}
check_distribution() {
    [[ $(distribution_digest) == "$distribution" ]] || {
        echo "Server distribution changed during rehearsal. Repeat on a frozen installDist." >&2
        return 1
    }
}
install_owner() {
    check_distribution
    docker run --pull=never --rm --network "container:$cid" --user 100:101 --memory=1g --cpus=2 \
        --tmpfs /var/log/chronicle:uid=100,gid=101,mode=0700 \
        --mount "type=bind,source=$lib,target=/server/lib,readonly" \
        --mount "type=bind,source=$PWD/selfhost/backend-entrypoint.sh,target=/server/entrypoint.sh,readonly" \
        -e POSTGRES_USER="$owner" -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
        -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_SSL_MODE=disable -e POSTGRES_MIGRATION_PROFILE=selfhost \
        --entrypoint /bin/sh eclipse-temurin:25-jdk /server/entrypoint.sh --migrate
    check_distribution
}
recover_empty_target() {
    local initial port=$1
    shift
    [[ $(sql -c "SELECT to_regrole('chronicle_maintenance') IS NULL AND to_regclass('public.id_gen') IS NULL") == t ]]
    initial=$(sql -c "SELECT oid FROM pg_database WHERE datname = 'chronicle'")
    [[ -n "$initial" ]]
    docker exec -u 0 "$vault" bash /check.sh --inside --stage-grant
    docker exec -e POSTGRES_PASSWORD -e POSTGRES_APP_PASSWORD -e POSTGRES_PORT="$port" \
        "$vault" bash /check.sh --inside --empty "$@"
    [[ $(sql -c "SELECT oid FROM pg_database WHERE datname = 'bootstrap_control'") == "$initial" ]]
    [[ $(sql -c "SELECT NOT rolcanlogin FROM pg_roles WHERE rolname='chronicle_maintenance'") == t ]]
    [[ $(sql -c 'SELECT lsb FROM public.id_gen WHERE partition_index = 0') == 17 ]]
}
start_database
if (( $# >= 2 )); then
    initialize_keys
else
    install_baseline() { docker exec "$cid" bash /opt/chronicle/db/storage-bootstrap/install.sh -q -U "$owner" -d chronicle; }
    sql -f /opt/chronicle/init-db-roles.sql
    sql -c 'CREATE ROLE chronicle NOLOGIN'
    docker exec "$cid" bash /opt/chronicle/init-tde.sh --database-sql chronicle | sql
    install_baseline
    if install_baseline >/dev/null 2>&1; then echo 'Reinstalled over an existing cluster' >&2; exit 1; fi
fi
if (( $# )); then
    # Re-enter the installed owner's migration path twice on the isolated database.
    # The test JVM shares its loopback only. No published port or host database.
    for attempt in 1 2; do
        if [[ -n $http_backend && $attempt == 1 ]]; then
            docker run --pull=never --rm --network "container:$cid" --user 100:101 --memory=1g --cpus=2 \
                --tmpfs /var/log/chronicle:uid=100,gid=101,mode=0700 -v "$pg_tls:/etc/postgres-tls:ro" \
                -e POSTGRES_USER="$owner" -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
                -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_SSL_ROOT_CERT=/etc/postgres-tls/postgres.crt \
                -e POSTGRES_MIGRATION_PROFILE=selfhost --entrypoint /bin/sh "$http_backend" /server/backend-entrypoint.sh --migrate
        else
            install_owner
        fi
        if [[ $attempt == 1 ]]; then
            sql -c "UPDATE public.id_gen SET lsb = 17 WHERE partition_index = 0"
        fi
    done
    [[ $(sql -c 'SELECT lsb FROM public.id_gen WHERE partition_index = 0') == 17 ]]
fi
sql <<'SQL'
DO $$ BEGIN
    IF current_setting('wal_compression') <> 'zstd' OR current_setting('pg_tde.wal_encrypt') <> 'on'
       OR current_setting('pg_tde.cipher') <> 'aes_256'
       OR (SELECT count(*) FROM public.id_gen) <> 65536
       OR to_regclass('public.flyway_schema_history') IS NOT NULL
       OR (SELECT array_agg(baseline) FROM public.chronicle_storage_history) IS DISTINCT FROM ARRAY['pg19-1']
    THEN RAISE EXCEPTION 'Unexpected encryption settings or baseline history'; END IF;
END $$;
SELECT version(), current_setting('wal_compression'), current_setting('pg_tde.wal_encrypt'),
       current_setting('pg_tde.cipher'), baseline FROM public.chronicle_storage_history;
SQL
privileges=$(PYTHONPATH=selfhost python3 -B -c 'from chronicle_ops.verify import DATABASE_PRIVILEGES_SQL; print(DATABASE_PRIVILEGES_SQL)')
[[ $(sql -c "$privileges") == t ]]
if (( $# )); then
    # Exercise every release-smoke receipt query against the installed schema.
    python3 -IB tests/security/storage-schema-dump.py "$cid" "$owner" chronicle
    python3 -B - "$cid" "$owner" <<'PY'
import runpy
import subprocess
import sys

client = runpy.run_path("tests/deployment/selfhost-client.py")
tables = list(client["TABLES"].values())

def query(statement):
    return subprocess.run(["docker", "exec", "-i", sys.argv[1], "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                           "-U", sys.argv[2], "-d", "chronicle"], input=statement, capture_output=True,
                          text=True, check=True, timeout=30).stdout

client["assert_persisted"]({"study": "00000000-0000-0000-0000-000000000001", "participant": "smoke-fixture",
                            "tables": tables, "counts": dict.fromkeys(tables, 0)}, query)
print(f"PASS {len(tables)} upload count queries on empty PG19 (zero rows expected, no device uploads)")
PY
fi
if [[ -n "$http_backend" ]]; then
    http_downloads
    exit 0
fi
if (( $# == 3 )); then
    docker exec -e POSTGRES_PASSWORD "$vault" bash /check.sh --inside --withdrawal
    source_id=$(sql -c 'SELECT system_identifier FROM pg_control_system()')
    if [[ "$planned_handoff" == true ]]; then
        # The SQL restore rehearsal below changes the source's JWT cutoff. Seal the untouched set instead.
        # Both clusters share the vault's isolated loopback until the source has sealed this exact target.
        source_cid=$cid
        source_password=$POSTGRES_PASSWORD
        cid=''
        options+=(-e PGPORT=5433 -e POSTGRES_PORT=5433)
        args+=(-c port=5433)
        start_database
        initialize_keys
        target_id=$(sql -c 'SELECT system_identifier FROM pg_control_system()')
        [[ "$target_id" =~ ^[1-9][0-9]*$ && "$target_id" != "$source_id" ]]
        POSTGRES_PASSWORD="$source_password" docker exec -e POSTGRES_PASSWORD "$vault" \
            bash /check.sh --inside --seal-source "$target_id"
        # Keep the sealed source and its volumes offline through target verification.
        docker stop "$source_cid" >/dev/null
        recover_empty_target 5433 --planned-handoff
        exit 0
    fi
    # Exercise the release restore transaction before discarding this synthetic source.
    mounts=()
    for file in selfhost/{restore.sh,restore-*.sql,restore-continuity.version,chronicle_ops,.env.example,secret-files.sh}; do
        mounts+=(-v "$PWD/$file:/$file:ro")
    done
    # Exercise the release smoke invocation from stdin, without a mounted Python fixture.
    digest=$(docker exec -i -w / -e RELEASE_VERSION=development -e GOMAXPROCS=2 \
        -e POSTGRES_PASSWORD_FILE=/tmp/db-password -e CHRONICLE_POSTGRES_ID_FILE=/tmp/system-id \
        -e RESTIC_PASSWORD_FILE=/tmp/password1 -e MIN_FREE_DISK_GIB=0 -e PGDATABASE=chronicle \
        -e CHRONICLE_CONSENT_AUTHORITY_DIR=/tmp/authority -e CHRONICLE_CONSENT_SETUP_FILE=/tmp/enrollment/setup.json \
        -e CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=/tmp/working-signing \
        -e POSTGRES_DBS=chronicle -e BACKUP_ON_START=TRUE -e BACKUP_SUCCESS_MARKER=/tmp/smoke-marker \
        "$vault" python3 - <tests/smoke/restic_restore_fixture.py)
    [[ $(docker exec "$vault" cat /tmp/smoke-marker.first) == unchanged ]]
    printf '%s  %s\n' "$digest" /backups/clean-restore-smoke.sql.gz | docker exec -i "$vault" sha256sum -c -
    sql -c 'UPDATE public.id_gen SET lsb = 18 WHERE partition_index = 0'
    docker exec "$vault" cat /backups/clean-restore-smoke.sql.gz |
        docker run --rm -i --pull=never "${network[@]}" "${mounts[@]}" --read-only \
            --tmpfs /backups:uid=26,gid=26,mode=0700,size=512m --tmpfs /tmp:mode=1777,size=64m \
            -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_USER="$owner" -e POSTGRES_PASSWORD -e POSTGRES_DB=chronicle \
            -e CHRONICLE_RESTORE_ORCHESTRATED=true -e CHRONICLE_RESTORE_TARGET="$source_id" \
            -e RESTORE_FILE=/backups/smoke.sql.gz -e CHRONICLE_RESTORE_TRUSTED_SHA256="$digest" \
            --entrypoint /bin/bash "$image" -ceu 'cat >"$RESTORE_FILE"; exec bash /selfhost/restore.sh'
    docker exec "$vault" rm /backups/clean-restore-smoke.sql.gz
    [[ $(sql -c 'SELECT lsb FROM public.id_gen WHERE partition_index = 0') == 17 ]]
    [[ $(sql -c 'SELECT count(*) FROM public.mobile_withdrawal_requests') == 2 ]]
    sql <<'SQL'
BEGIN;
SELECT set_config('app.authorized_studies', study_id::text, true) FROM public.studies;
SET LOCAL ROLE chronicle_maintenance;
SELECT public.chronicle_sensor_partitions_ensure(study_key) FROM public.studies;
ROLLBACK;
SQL
    echo 'Restored encrypted snapshot through restore.sh and exercised partition maintenance'
    docker rm -fv "$cid" >/dev/null
    cid=''
    start_database
    initialize_keys
    [[ "$(sql -c 'SELECT system_identifier FROM pg_control_system()')" != "$source_id" ]]
    [[ "$(sql -c "SELECT to_regclass('public.id_gen') IS NULL")" == t ]]
    # A replacement installation must provide the non-login owner of the partitioned tables.
    [[ $(sql -c "SELECT to_regrole('chronicle_maintenance') IS NULL") == t ]]
    install_owner
    [[ $(sql -c "SELECT NOT rolcanlogin FROM pg_roles WHERE rolname='chronicle_maintenance'") == t ]]
    docker exec -e POSTGRES_PASSWORD "$vault" bash /check.sh --inside --source-lost
    # Repeat on an initialized cluster that has never run the migration owner.
    docker rm -fv "$cid" >/dev/null
    cid=''
    start_database
    initialize_keys
    recover_empty_target 5432
fi
if [[ -n "$profile" ]]; then
    model=tools/capacity-model
    check_distribution
    cat "$model/driver/usage_holdout.sql" "$model/driver/fresh_usage.sql" |
        sql -v fresh=1 -v "profile=$(cat "$model/studies/$profile.json")" \
            -v "distribution=$distribution" -v "image=$image"
    check_distribution
fi
if (( $# >= 2 )); then exit 0; fi
tested=$(docker image inspect "$image" --format '{{index .Config.Labels "org.chronicle.storage.context"}}')
current=$(python3 -B scripts/build-storage-postgres.py --digest)
if [[ "$tested" != "$current" ]]; then
    echo "PG19 inputs changed during rehearsal. Tested $tested, checkout now $current." >&2
    exit 1
fi
