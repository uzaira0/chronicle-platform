#!/usr/bin/env bash
# Missing-key rehearsal only. No project, container, key or backup may be supplied.
set -euo pipefail
(( $# == 0 )) || exit 2
cd "$(dirname "$0")/../.."
image=$(docker image inspect chronicle-private-backup19:rehearsal --format '{{.Id}}')
keydir=/var/lib/postgresql/tde-keyring
fixture() {
    docker run --pull=never --network none -d --no-healthcheck --memory=2g --memory-swap=2g --cpus=2 \
        --tmpfs /lab:uid=26,gid=26,mode=0700,size=800m --tmpfs "$keydir:uid=26,gid=26,mode=0700" \
        --tmpfs /run/chronicle-keyring:uid=26,gid=26,mode=0700,size=16m \
        --tmpfs /backups:uid=26,gid=26,mode=0700,size=512m --tmpfs /tmp:mode=1777,size=64m \
        -e PGDATA=/lab/data -e PGDATABASE=chronicle -e PGUSER=offline_owner -e PGHOST=/lab \
        -e POSTGRES_DB=chronicle -e POSTGRES_HOST=/lab -e POSTGRES_USER=offline_owner \
        -e CHRONICLE_POSTGRES_ID_FILE=/lab/system-id -e POSTGRES_PASSWORD_FILE=/lab/db-password \
        -e CHRONICLE_BACKUP_ENGINE=restic -e RESTIC_REPOSITORY=/backups/restic \
        -e RESTIC_PASSWORD_FILE=/lab/password1 -e RELEASE_VERSION=development -e GOMAXPROCS=2 \
        -e MIN_FREE_DISK_GIB=0 -e BACKUP_ON_START=TRUE -e KEYDIR="$keydir" \
        "$@" --entrypoint sleep "$image" infinity
}
source_id=$(fixture -v "$PWD/chronicle-server/src/main/resources/db:/db:ro" \
    -v "$PWD/docker/init-db-roles.sql:/roles.sql:ro" -v "$PWD/selfhost/storage-wal-init.sql:/wal.sql:ro")
trap 'docker rm -fv "$source_id" >/dev/null' EXIT
clone_id=$(fixture)
trap 'docker rm -fv "$source_id" "$clone_id" >/dev/null' EXIT
stale_id=$(fixture)
trap 'docker rm -fv "$source_id" "$clone_id" "$stale_id" >/dev/null' EXIT
for id in "$source_id" "$clone_id" "$stale_id"; do
    docker exec -i "$id" bash -se <<'SH'
umask 077
cat >/lab/helpers <<'EOF'
set -euo pipefail
umask 077
key=$KEYDIR/chronicle-keyring.per
sql() { psql -XqAt -v ON_ERROR_STOP=1 "$@"; }
start() {
    pg_ctl -w -s -l /lab/log -o "-k /lab -c listen_addresses='' -c pg_tde.cipher=aes_256 -c wal_compression=zstd -c shared_preload_libraries=pg_tde,pg_stat_statements" start || { tail -10 /lab/log; exit 1; }
}
identity() {
    sql <<'SQL'
SELECT system_identifier, current_database(), d.key_name, d.provider_name, d.provider_id,
       extract(epoch FROM d.key_creation_time), w.key_name, w.provider_name, w.provider_id,
       extract(epoch FROM w.key_creation_time)
FROM pg_control_system(), public.pg_tde_key_info() d, public.pg_tde_server_key_info() w
WHERE current_setting('pg_tde.wal_encrypt') = 'on'
  AND d.provider_name = 'chronicle_keyring' AND w.provider_name = 'chronicle_wal';
SQL
}
verify() {
    [[ $(stat -c '%u:%a' "$key") == 26:600 && -s $key && ! -L $key ]]
    sql -c 'SELECT pg_tde_verify_key(), pg_tde_verify_server_key()' >/dev/null
    [[ $(identity) == "$(cat /lab/expected)" ]]
    [[ $(sql -c "SELECT sample FROM key_probe WHERE pg_tde_is_encrypted(tableoid)") == "$(cat /lab/sample)" ]]
}
EOF
SH
done

docker exec -i "$source_id" bash -se <<'SH'
source /lab/helpers
initdb -U offline_owner -A trust >/dev/null
start
createdb chronicle
sql -f /wal.sql
pg_ctl -w -s stop
start
sql -f /roles.sql
sql -c 'CREATE ROLE chronicle NOLOGIN'
bash /init-tde.sh --database-sql chronicle | sql
bash /db/storage-bootstrap/install.sh -q -U offline_owner -d chronicle
sql -c 'SELECT system_identifier FROM pg_control_system()' >"$CHRONICLE_POSTGRES_ID_FILE"
for name in db-password password1 password2; do
    python3 -c 'import secrets; print(secrets.token_hex(32))' >"/lab/$name"
done
python3 /restic_set.py init - </lab/password2 > /lab/setup
/backup.sh
sql -c 'SELECT pg_postmaster_start_time()' >/lab/original_start
# An older keyring must survive. It lacks the active database generation.
cp "$key" /lab/previous
sha256sum /lab/previous >/lab/previous.sha256
sql <<'SQL'
SELECT pg_tde_create_key_using_database_key_provider('rotated_key','chronicle_keyring');
SELECT pg_tde_set_key_using_database_key_provider('rotated_key','chronicle_keyring');
SQL
# The verified head still describes the old generation. Refuse before staging or stopping.
python3 - <<'PY'
import os
import secrets
from restic_set import KEYRING_STAGE, Repository, postgres, stage_keyring

repo = Repository(os.environ["RESTIC_REPOSITORY"])
try:
    stage_keyring(repo, postgres(), repo.status()["manifest_id"], secrets.token_hex(16))
except ValueError as error:
    if str(error) != "live keyring generation differs from backup":
        raise
else:
    raise ValueError("Staged an obsolete database key")
if any(KEYRING_STAGE.iterdir()):
    raise ValueError("Stale generation left a candidate")
PY
[[ $(sql -c 'SELECT pg_postmaster_start_time()') == "$(cat /lab/original_start)" ]]
echo 'Stale verified backup refused before staging. PostgreSQL is still running.'
identity >/lab/expected
test -s /lab/expected
/backup.sh
python3 /restic_set.py status > /lab/status
# Only the later physical copy can contain this encrypted row.
sql -c "CREATE TABLE key_probe(sample uuid NOT NULL) USING tde_heap; INSERT INTO key_probe VALUES (gen_random_uuid())"
sql -c 'SELECT sample FROM key_probe' >/lab/sample
test -s /lab/sample
verify
# Fault injection on the private tmpfs. No copy of the active generation remains outside restic.
unlink "$key"
for function in pg_tde_verify_key pg_tde_verify_server_key; do
    if sql -c "SELECT $function()" >/dev/null 2>&1; then exit 1; fi
done
[[ $(identity) == "$(cat /lab/expected)" ]]
echo 'Both keys unavailable on disk. Checking the scheduled backup.'
python3 - <<'PY'
import hashlib
import json
import os
from pathlib import Path
import secrets
from chronicle_ops.key_recovery import _files
from restic_set import Repository, SCHEDULED, postgres, snapshot_id, stage_keyring

status = json.loads(Path('/lab/status').read_text())
repo = Repository(os.environ['RESTIC_REPOSITORY'])
enrolled = json.loads(Path('/lab/setup').read_text())[str(repo.path)]['repository_id']
receipt = status['receipt']
locator = snapshot_id(receipt['manifest_id'])
manifest = repo.load(locator)
repo.check_dependencies(repo.snapshots(), locator, manifest, SCHEDULED)
def candidate(cluster):
    if not (enrolled == repo.identity() == receipt['repository_id'] and locator == status['manifest_id']
            and manifest['database'] == receipt['database'] == 'chronicle'
            and manifest['system_identifier'] == receipt['system_identifier'] == cluster
            and manifest['scheduled_at'] == receipt['scheduled_at']):
        raise ValueError('Unverified or foreign set')
    part, = [item for item in manifest['components'] if item['name'] == 'chronicle-keyring.per']
    data = repo.run('dump', snapshot_id(part['snapshot']), '/' + part['name'])
    if not data or len(data) != part['bytes'] or hashlib.sha256(data).hexdigest() != part['sha256']:
        raise ValueError('Damaged keyring')
    return data

cluster = Path('/lab/expected').read_text().split('|')[0]
if cluster != Path('/lab/system-id').read_text().strip():
    raise ValueError('Cluster changed')
try:
    candidate('0')
except ValueError as error:
    if str(error) != 'Unverified or foreign set':
        raise
else:
    raise ValueError('Accepted another cluster')
expected = candidate(cluster)
proof = stage_keyring(repo, postgres(), locator, secrets.token_hex(16))
digest = hashlib.sha256(expected).hexdigest()
size = len(expected)
if proof["keyring_proof"]["sha256"] != digest or proof["bytes"] != size:
    raise ValueError("Wrong staged keyring")
inode = _files("copy", digest, size, None, os.geteuid())
if inode != _files("copy", digest, size, None, os.geteuid()):
    raise ValueError("Resuming copy replaced the staged file")
_files("check", digest, size, inode, os.geteuid())
Path('/lab/manifest.sha256').write_text(digest)
Path('/lab/inode').write_text(str(inode))
PY
test ! -e "$key"
mkdir /lab/export
cp /lab/{sample,expected,previous} /lab/export/
cp "$KEYDIR/.restore-$(cat /lab/manifest.sha256)" /lab/export/candidate
# Percona documents the warning for fetch. No WAL streaming or decrypting on the host.
pg_tde_basebackup -D /lab/export/data -X fetch -c fast --manifest-checksums=SHA256
pg_verifybackup --no-parse-wal /lab/export/data
SH
# Transfer only the synthetic base backup and its proof to each private tmpfs.
# Copy from the running process mount namespace. The archive stays in a pipe.
copy_to() {
    docker exec "$source_id" tar -C /lab/export -cf - data sample expected "$1" |
        docker exec -i "$2" tar -C /lab -xf -
    docker exec "$2" pg_verifybackup --no-parse-wal /lab/data
}
copy_to previous "$stale_id"
docker exec -i "$stale_id" bash -se <<'SH'
source /lab/helpers
mv /lab/previous "$key"
start
[[ $(sql -c 'SELECT system_identifier FROM pg_control_system()') == "$(cut -d'|' -f1 /lab/expected)" ]]
# The cold clone cannot even read database key metadata with the stale provider file.
for query in 'SELECT pg_tde_verify_key()' 'SELECT sample FROM key_probe'; do
    if failure=$(sql -c "$query" 2>&1); then exit 1; fi
    [[ $failure == *'key "rotated_key" not found'* ]] || { echo "$failure" >&2; exit 1; }
done
echo 'Older ring rejected by the offline clone.'
SH
copy_to candidate "$clone_id"
docker exec -i "$clone_id" bash -se <<'SH'
source /lab/helpers
mv /lab/candidate "$key"
start
verify
echo 'Independent clone decrypted the post-backup row using only the restic candidate.'
SH
proof=$(docker exec "$clone_id" sha256sum "$keydir/chronicle-keyring.per" | cut -d' ' -f1)
[[ $proof =~ ^[0-9a-f]{64}$ ]]
docker exec -i -e PROOF="$proof" "$source_id" bash -se <<'SH'
source /lab/helpers
# One writer, no rotation or other processes in this private fixture. Any changed
# identity, generation, file or unverified candidate refuses before the first stop.
staged=$KEYDIR/.restore-$PROOF
ready() {
    [[ ! -e $key && ! -L $key && ! -L $staged && -s $staged ]] &&
        [[ $(identity) == "$(cat /lab/expected)" ]] &&
        [[ $(sql -c 'SELECT pg_postmaster_start_time()') == "$(cat /lab/original_start)" ]] &&
        [[ $(cat /lab/manifest.sha256) == "$PROOF" ]] &&
        [[ $(sha256sum "$staged" | cut -d' ' -f1) == "$PROOF" ]] &&
        sha256sum --status -c /lab/previous.sha256
}
if PROOF=wrong ready; then exit 1; fi
ready
pg_ctl -w -s stop
# Atomic creation without replacement. Keep the candidate and the older file even on failure.
python3 - <<'PY'
import os
from pathlib import Path
from chronicle_ops.key_recovery import _files
digest = Path('/lab/manifest.sha256').read_text()
inode = int(Path('/lab/inode').read_text())
size = Path('/lab/export/candidate').stat().st_size
for action in ('check', 'publish', 'publish'):
    if _files(action, digest, size, inode, os.geteuid()) != inode:
        raise ValueError("Changed publication inode")
PY
[[ $(stat -c %i "$key") == "$(cat /lab/inode)" && ! -e "$KEYDIR/.restore-$PROOF" ]]
start
verify
sha256sum --status -c /lab/previous.sha256
[[ $(sha256sum "$key" | cut -d' ' -f1) == "$PROOF" ]]
echo 'Private PG19 source restarted and read the encrypted row. The older keyring was preserved.'
SH
