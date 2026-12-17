#!/usr/bin/env bash
# Exercise the actual same-major safety dump and automatic rollback on an isolated fresh PG19 store.
# Supply a locally built release image. The fixture never connects to the installed deployment.
cd "$(dirname "$0")/../.." || exit 1
set -euo pipefail
image=$(docker image inspect "${1:?supply the local PostgreSQL 19 image}" --format '{{.Id}}')
echo "Testing $image"
export POSTGRES_PASSWORD POSTGRES_APP_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 24)
POSTGRES_APP_PASSWORD=$(openssl rand -hex 24)
mounts=()
for name in selfhost/restore*.sql selfhost/restore-continuity.version selfhost/restore.sh selfhost/chronicle_ops selfhost/.env.example; do
    mounts+=(-v "$PWD/$name:/$name:ro")
done
cid=$(docker run "${mounts[@]}" --pull=never -d --network none --hostname localhost --memory=2g --memory-swap=2g --cpus=2 \
    -v /var/lib/postgresql/tde-keyring \
    -v "$PWD/selfhost/db-init.sh:/selfhost/db-init.sh:ro" \
    -v "$PWD/selfhost/init-tde.sh:/selfhost/init-tde.sh:ro" \
    -v "$PWD/selfhost/database-app-role.sql:/selfhost/database-app-role.sql:ro" \
    -v "$PWD/docker/init-db-roles.sql:/docker-entrypoint-initdb.d/10-init-db-roles.sql:ro" \
    -v "$PWD/selfhost/record-init.sql:/docker-entrypoint-initdb.d/99-record-init.sql:ro" \
    -v "$PWD/chronicle-server/src/main/resources/db:/fixture:ro" \
    -e POSTGRES_USER=chronicle_owner -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
    -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' "$image" \
    postgres -c wal_compression=zstd -c shared_preload_libraries=pg_tde,pg_stat_statements -c pg_tde.cipher=aes_256)
trap 'docker rm -fv "$cid" >/dev/null' EXIT
for attempt in {1..60}; do
    if docker exec "$cid" pg_isready -qh 127.0.0.1 -U chronicle_owner -d chronicle; then break; fi
    if [[ $attempt == 60 || $(docker inspect -f '{{.State.Running}}' "$cid") != true ]]; then docker logs --tail 12 "$cid" >&2; exit 1; fi
    sleep 1
done
docker exec -u 0 -e POSTGRES_APP_PASSWORD -e CHRONICLE_BACKUP_ENGINE=restic -e POSTGRES_HOST=127.0.0.1 "$cid" bash /selfhost/db-init.sh
sql() { docker exec -i "$cid" psql -XqAt -v ON_ERROR_STOP=1 -U chronicle_owner -d chronicle "$@"; }
identity=$(sql -c "SELECT system_identifier FROM pg_control_system()")
replay() {
    local file=/backups/$1.sql.gz digest
    shift
    digest=$(docker exec -u 0 "$cid" sha256sum "$file" | cut -d' ' -f1)
    docker exec -u 0 -e POSTGRES_HOST=127.0.0.1 -e CHRONICLE_RESTORE_ORCHESTRATED=true -e CHRONICLE_RESTORE_TARGET="$identity" \
        -e RESTORE_FILE="$file" -e CHRONICLE_RESTORE_TRUSTED_SHA256="$digest" "$@" "$cid" bash /selfhost/restore.sh
}
expected=$(PYTHONPATH=selfhost python3 -B -c 'from chronicle_ops.dump import EXIT_RESTORE_TRANSACTION_ROLLED_BACK as code; print(code)')
# The PG19 volume has been initialized but has no application tables. A legacy
# layout must fail in the transaction before even the Flyway marker can commit.
docker exec -i -u 0 "$cid" bash -ceu 'gzip >/backups/legacy.sql.gz' <<'SQL'
-- PostgreSQL database dump
\restrict LegacyFixture
CREATE TABLE public.flyway_schema_history (version text, installed_rank int, success boolean);
COPY public.flyway_schema_history (version, installed_rank, success) FROM stdin;
17	17	t
\.
-- PostgreSQL database dump complete
\unrestrict LegacyFixture
SQL
status=0
output=$(replay legacy 2>&1) || status=$?
if [[ "$status" != "$expected" || "$output" != *"PostgreSQL 19 requires a modern Chronicle backup"* ]]; then
    printf '%s\n' "$output" >&2
    exit 1
fi
[[ $(sql -c "SELECT to_regclass('public.flyway_schema_history') IS NULL") == t ]]
docker exec "$cid" bash /fixture/storage-bootstrap/install.sh -q -U chronicle_owner -d chronicle
dump=$(PYTHONPATH=selfhost python3 -B -c "from chronicle_ops.release import ROLLBACK_DUMP;print(ROLLBACK_DUMP)")
docker exec -u 0 "$cid" bash -ceu 'set -o pipefail; bash -ceu "$1" chronicle-dump "$2" | gzip > /backups/previous.sql.gz' bash "$dump" "$identity"
sql -c 'UPDATE public.id_gen SET lsb=44 WHERE partition_index=0'
restore() {
    replay previous -e CHRONICLE_RESTORE_ROLLBACK=true -e CHRONICLE_RESTORE_KEEP_FILE=/backups/transient.json
}
no_json() {
    docker exec -u 0 "$cid" bash -ceu 'test ! -e /backups/transient.json && test ! -e /backups/transient.json.partial'
}
sql <<'SQL'
CREATE TABLE public.new_family (id int) PARTITION BY RANGE (id);
CREATE TABLE public.new_leaf PARTITION OF public.new_family FOR VALUES FROM (0) TO (10);
INSERT INTO public.new_family VALUES (7);
SQL
status=0
output=$(restore 2>&1) || status=$?
if [[ "$status" != "$expected" || "$output" != *"Rollback backup lacks a populated PG19 table or partition"* ]]; then
    printf '%s\n' "$output" >&2
    exit 1
fi
no_json
[[ $(sql -c 'SELECT id FROM public.new_leaf') == 7 ]]
[[ $(sql -c 'SELECT lsb FROM public.id_gen WHERE partition_index=0') == 44 ]]
# Empty new partitions have no records to preserve.
sql -c 'DELETE FROM public.new_family WHERE id=7'
restore
[[ $(sql -c 'SELECT lsb FROM public.id_gen WHERE partition_index=0') == -9223372036854775808 ]]
no_json
[[ $(sql -c "SELECT to_regclass('public.new_leaf') IS NULL") == t ]]
[[ $(sql -c "SELECT count(*) FROM pg_class c JOIN pg_am a ON c.relam=a.oid
    WHERE c.relnamespace='public'::regnamespace AND c.relkind='r' AND a.amname <> 'tde_heap'") == 0 ]]
echo 'Fresh same-major rollback passed'

# A standalone restore must never replace an archive, even with approval markers.
sql <<'SQL'
CREATE SCHEMA chronicle_v17;
CREATE TABLE public.v17_record_identity (id int);
CREATE TABLE chronicle_v17.diagnostic_text_erasures (event_sha256 bytea);
INSERT INTO chronicle_v17.diagnostic_text_erasures VALUES (sha256('fixture'::bytea));
INSERT INTO public.chronicle_storage_history (baseline) VALUES ('v17-converted'), ('v17-cutover-approved');
SQL
status=0
output=$(replay previous 2>&1) || status=$?
rejected=$(PYTHONPATH=selfhost python3 -B -c 'from chronicle_ops.dump import EXIT_REJECTED_BEFORE_MUTATION as code; print(code)')
if [[ "$status" != "$rejected" ]]; then
    printf '%s\n' "$output" >&2
    exit 1
fi
[[ $(sql -c "SELECT event_sha256 = sha256('fixture'::bytea) FROM chronicle_v17.diagnostic_text_erasures") == t ]]
echo 'Standalone PG19 legacy and archive restore refusals passed'
