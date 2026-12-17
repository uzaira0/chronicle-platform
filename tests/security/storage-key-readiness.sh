#!/usr/bin/env bash
# Exercise the current server and both pg_tde providers only on disposable PG18 and PG19 instances.
set -euo pipefail
cd "$(dirname "$0")/../.."
image=schema-bench-pg19:19.0.1-3
fresh=false
if (( $# )); then
    [[ $# == 2 && $1 == --fresh && $2 =~ ^sha256:[0-9a-f]{64}$ ]] || {
        echo 'Usage: storage-key-readiness.sh [--fresh PG19_IMAGE_ID]' >&2
        exit 2
    }
    image=$2
    fresh=true
fi
export PYTHONOPTIMIZE=0
POSTGRES_PASSWORD=$(openssl rand -hex 24)
export POSTGRES_PASSWORD
start() {
    cid=$(docker run --pull=never -d --network none --memory=2g --memory-swap=2g --cpus=2 \
        --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700 \
        -v "$PWD/selfhost/init-tde.sh:/init-tde.sh:ro" \
        -e POSTGRES_USER=fresh_owner -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
        -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' \
        "$@")
    trap 'docker rm -fv "$cid" >/dev/null' EXIT
    for attempt in {1..60}; do
        if docker exec "$cid" pg_isready -qh 127.0.0.1 -U fresh_owner -d chronicle; then break; fi
        if [[ $attempt == 60 ]]; then exit 1; fi
        sleep 1
    done
}
sql() { docker exec -i "$cid" psql -Xq -U fresh_owner -d chronicle -v ON_ERROR_STOP=1 -1 -f -; }
check() {
    PYTHONPATH=selfhost python3 -B - "$cid" "$1" <<'PY'
import contextlib
import io
import sys
from types import SimpleNamespace
from unittest.mock import patch
from chronicle_ops import key_readiness, upgrade
from chronicle_ops.ui import OperatorError

container, expected = sys.argv[1:]
output = io.StringIO()
with patch.object(key_readiness, 'postgres_container', return_value=container), contextlib.redirect_stdout(output):
    assert key_readiness.doctor() == int(expected not in ('ok', 'legacy'))
print(output.getvalue(), end='')
try:
    with patch.object(upgrade, 'compose_release', return_value=SimpleNamespace(stdout=container)):
        assert upgrade.check_running_database(None, None, None) == (container, 18 if expected == 'legacy' else 19)
except OperatorError as error:
    assert expected != 'ok' and expected in error.fields['detail'], error
    assert error.fields['detail'] in output.getvalue()
    if expected == 'database key':
        assert 'Expected database generation chronicle_key.' in error.fields['detail'], error
    if expected == 'global key':
        assert 'Expected WAL generation new_wal.' in error.fields['detail'], error
else:
    assert expected in ('ok', 'legacy')
PY
}
dir=/var/lib/postgresql/tde-keyring
file=$dir/chronicle-keyring.per
if ! $fresh; then
start percona/percona-distribution-postgresql:18.4-5 postgres
check legacy
PYTHONPATH=selfhost python3 -B - "$cid" <<'PYTHON'
from pathlib import Path
import sys
import tempfile
from chronicle_ops import key_readiness as keys

with tempfile.TemporaryDirectory(dir=Path.cwd()) as root:
    state = Path(root)
    (state / '.chronicle-database').mkdir(mode=0o700)
    keys.check_versions(state, '1234', sys.argv[1], 'schema-bench-pg19:19.0.1-3', 18, 19)
    assert (state / '.chronicle-database/pg-tde-1234').read_text().strip() == '0:2.2.1-2.el9'
PYTHON
docker rm -fv "$cid" >/dev/null
trap - EXIT
fi
# Mask the WAL initialization script only for the deliberately invalid preload case.
start --tmpfs /docker-entrypoint-initdb.d:ro "$image" postgres -c shared_preload_libraries=pg_stat_statements
docker exec -u 26 "$cid" install -m 600 /etc/hostname "$file"
check 'shared_preload_libraries'
docker rm -fv "$cid" >/dev/null
trap - EXIT
wal=()
if ! $fresh; then
    wal=(-v "$PWD/selfhost/storage-wal-init.sql:/docker-entrypoint-initdb.d/95-chronicle-wal.sql:ro")
fi
start "${wal[@]}" \
    "$image" postgres -c wal_compression=zstd -c shared_preload_libraries=pg_tde,pg_stat_statements -c pg_tde.cipher=aes_256
docker exec "$cid" bash /init-tde.sh --database-sql chronicle | sql
check ok
PYTHONPATH=selfhost python3 -B - "$cid" "$image" "$fresh" <<'PYTHON'
import json
from pathlib import Path
import sys
import tempfile
from chronicle_ops import key_readiness as keys

container, image, fresh = sys.argv[1:]
with tempfile.TemporaryDirectory() as root:
    state = Path(root)
    directory = state / '.chronicle-database'
    directory.mkdir(mode=0o700)
    cluster = keys.postgres_sql(container, 'SELECT system_identifier FROM pg_control_system()')
    keys.check_versions(state, cluster, container, image, 19, 19)
    version = keys.package_version(container, 19)
    floor = directory / ('pg-tde-' + cluster)
    assert floor.read_text().strip() == version
    [first] = directory.glob('pg-tde-update-*.json')
    evidence = json.loads(first.read_text())
    assert evidence['cluster'] == cluster and evidence['recorded_pg_tde'] is None
    assert evidence['previous_pg_tde'] == evidence['candidate_pg_tde'] == version
    if fresh == 'true':
        # Simulate a keyring last used by a newer binary, without changing either image.
        major, minor, patch = keys.version_order(version)
        newer = f'0:{major}.{minor}.{patch+1}-1.el9'
        keys.write_text(floor, newer + '\n')
        try:
            keys.check_versions(state, cluster, container, image, 19, 19)
        except ValueError as error:
            assert 'Cannot downgrade' in str(error) and newer in str(error), error
        else:
            raise AssertionError('PG19 accepted a binary older than the keyring version floor')
        [refusal] = set(directory.glob('pg-tde-update-*.json')) - {first}
        record = json.loads(refusal.read_text())
        assert record == dict(evidence, recorded_pg_tde=newer)
        assert floor.read_text().strip() == newer
        print('PASS PG19 recorded the running and candidate pg_tde version', version,
              'and refused the injected newer keyring floor without lowering it')
    else:
        try:
            keys.check_versions(state, cluster, container, 'percona/percona-distribution-postgresql:18.4-5', 19, 18)
        except ValueError as error:
            assert 'Cannot downgrade' in str(error) and '2.3.0' in str(error) and '2.2.1' in str(error), error
        else:
            raise AssertionError('pg_tde downgrade accepted')
PYTHON
docker exec -u 26 "$cid" chmod 0000 "$file"
check '0600'
docker exec -u 26 "$cid" chmod 0644 "$file"
check '0600'
docker exec -u 26 "$cid" chmod 0600 "$file"
docker exec -u 0 "$cid" chown 0 "$file"
check 'uid 26'
docker exec -u 0 "$cid" chown 26 "$file"
docker exec -u 26 "$cid" mv "$file" "$dir/original"
check 'regular file'
docker exec -u 26 "$cid" ln -s "$dir/original" "$file"
check 'regular file'
docker exec -u 26 "$cid" mv -f "$dir/original" "$file"
check ok
# A newly generated key with the same name cannot decrypt the old principal key header.
sql <<'SQL'
SELECT pg_tde_add_database_key_provider_file('spare', '/var/lib/postgresql/tde-keyring/spare.per');
SELECT pg_tde_create_key_using_database_key_provider('chronicle_key', 'spare');
SELECT pg_tde_create_key_using_database_key_provider('chronicle_wal_key', 'spare');
SQL
docker exec -u 26 "$cid" cp "$file" "$dir/original"
docker exec -u 26 "$cid" cp "$dir/spare.per" "$file"
check 'database key'
docker exec -u 26 "$cid" cp "$dir/original" "$file"
# Rotate only the WAL key, then replace the file with the previous generation.
sql <<'SQL'
SELECT pg_tde_create_key_using_global_key_provider('new_wal', 'chronicle_wal');
SELECT pg_tde_set_server_key_using_global_key_provider('new_wal', 'chronicle_wal');
SQL
check ok
docker exec -u 26 "$cid" cp "$file" "$dir/current"
docker exec -u 26 "$cid" cp "$dir/original" "$file"
check 'global key'
docker exec -u 26 "$cid" cp "$dir/current" "$file"
check ok
# A valid key in the spare file passes pg_tde verification but is outside the backed-up provider.
sql <<'SQL'
SELECT pg_tde_set_key_using_database_key_provider('chronicle_key', 'spare');
SQL
sql <<'SQL'
SELECT pg_tde_verify_key();
SQL
[[ $(docker exec "$cid" psql -XqAt -U fresh_owner -d chronicle -c 'SELECT provider_name FROM pg_tde_key_info()') == spare ]]
check 'database key'
echo 'PASS PG19 preload, keyring ownership, mode, file type and database and WAL generations'
