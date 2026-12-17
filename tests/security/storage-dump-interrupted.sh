#!/usr/bin/env bash
# SRV-PLAN-29. Supply the absolute path to Linux restic 0.20.0 for the local PG19 test image.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
if [[ $# -lt 1 || $# -gt 2 || ${1:-} != /* || ! -f $1 || ! -x $1 ]]; then
    echo "Usage: $0 /absolute/path/to/linux-restic [local-pg19-image]" >&2
    exit 2
fi
image=$(docker image inspect --format '{{.Id}}' -- "${2:-schema-bench-pg19:19.0.1-3}")
echo "Testing $image"
POSTGRES_PASSWORD=$(openssl rand -hex 24)
export POSTGRES_PASSWORD
cid=$(docker run --pull=never -d --network none --memory=2g --memory-swap=2g --cpus=2 \
    --tmpfs /tmp:mode=1777,size=128m --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700 \
    --tmpfs /backups:uid=26,gid=26,mode=0700,size=512m \
    -v "$1:/usr/local/bin/restic:ro" -v "$PWD/selfhost:/host:ro" \
    -v "$PWD/selfhost/backup-image/restic_set.py:/restic_set.py:ro" \
    -v "$PWD/chronicle-server/src/main/resources/db:/db:ro" \
    -v "$PWD/selfhost/storage-wal-init.sql:/docker-entrypoint-initdb.d/95-chronicle-wal.sql:ro" \
    -v "$PWD/tests/security/fixtures/restic-withdrawal.sh:/restic-withdrawal.sh:ro" \
    -e POSTGRES_USER=fresh_owner -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
    -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' \
    "$image" postgres -c wal_compression=zstd -c shared_preload_libraries=pg_tde,pg_stat_statements -c pg_tde.cipher=aes_256)
trap 'docker rm -fv "$cid" >/dev/null' EXIT
for attempt in {1..60}; do
    if docker exec "$cid" pg_isready -qh 127.0.0.1 -U fresh_owner -d chronicle; then break; fi
    if [[ $attempt == 60 ]]; then echo "PG19 did not become ready" >&2; exit 1; fi
    sleep 1
done
sql() { docker exec -i "$cid" psql -Xq -U fresh_owner -d chronicle -v ON_ERROR_STOP=1 -1 -f -; }
docker exec "$cid" bash /host/init-tde.sh --database-sql chronicle | sql
echo 'CREATE ROLE chronicle NOLOGIN;' | sql
sql < docker/init-db-roles.sql
docker exec "$cid" bash /db/storage-bootstrap/install.sh -q -U fresh_owner -d chronicle
docker exec -i "$cid" bash -seu -o pipefail <<'INSIDE'
umask 077
cd /host/backup-image
export PYTHONPATH=/host:/host/backup-image PYTHONDONTWRITEBYTECODE=1 GOMAXPROCS=2
export POSTGRES_HOST=/var/run/postgresql PGUSER=fresh_owner PGDATABASE=chronicle
export MIN_FREE_DISK_GIB=0 BACKUP_DIR=/backups RESTIC_REPOSITORY=/backups/restic RELEASE_VERSION=development
export BACKUP_KEEP_DAYS=15 BACKUP_KEEP_MONTHS=4 BACKUP_KEEP_WEEKS=5 BACKUP_SUCCESS_MARKER=/tmp/verified
export CHRONICLE_POSTGRES_ID_FILE=/tmp/system-id RESTIC_PASSWORD_FILE=/tmp/password1 POSTGRES_PASSWORD_FILE=/tmp/postgres-password
psql -XqAt -c 'select system_identifier from pg_control_system()' >/tmp/system-id
printf '%s' "$POSTGRES_PASSWORD" >/tmp/postgres-password
mkdir -m 700 /tmp/enrollment /tmp/authority
for slot in 1 2; do python3 -c 'import secrets; print(secrets.token_hex(32))' >"/tmp/password$slot"; done
server=$(psql -XqAt -c 'SHOW server_version_num')
dump=$(pg_dump --version)
version=$(restic version)
printf 'server_version_num=%s\n%s\n%s\n' "$server" "$dump" "$version"
[[ $server =~ ^19[0-9]{4}$ && $dump == "pg_dump (PostgreSQL) 19."* && $version == "restic 0.20.0 "* ]]
python3 -c 'if not __debug__: raise SystemExit("This test requires Python assertions")'

python3 restic_set.py init - </tmp/password2 | python3 -c '
import sys, json
json.dump({"entries": json.load(sys.stdin)}, open("/tmp/enrollment/setup.json", "w"))'
# shellcheck source=tests/security/fixtures/restic-withdrawal.sh
source /restic-withdrawal.sh --initialize-only
python3 - 8>>/backups/.backup.lock 9>>/backups/.selfcheck.lock <<'PY'
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import restic_set as backup

repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
database = backup.postgres()
receipt = Path("/backups/.chronicle-restic-verified.json")

def coverage():
    return backup.selfcheck.psql(database, "SELECT backed_up_through FROM public.backup_coverage")

def scheduled():
    return {s["id"] for s in repo.snapshots() if backup.SCHEDULED in s.get("tags", [])}

backup.entry(["scheduled"])
initial = scheduled()
first, = initial
previous = receipt.read_bytes()
before = coverage()
assert before and json.loads(previous)["phone_coverage_published"] is True
assert repo.load(first)["boundary"] == before
print("Before interruption:", first, before, flush=True)
# Incompressible rows keep the child blocked in the pipe until the injected kill.
backup.selfcheck.psql(database, "INSERT INTO candidates(candidate_id) SELECT gen_random_uuid() FROM generate_series(1, 30000)")
fault = """
import signal, subprocess, sys
from pathlib import Path
with subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE) as child:
    data = child.stdout.read(65536)
    assert len(data) == 65536 and data.startswith(b'PGDMP')
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    child.kill()
    assert child.wait() == -signal.SIGKILL
    Path('/tmp/interrupted').write_text(str(len(data)))
sys.exit(137)
"""
component = backup.Repository.component

def interrupt(self, role, command):
    assert role == "daily" and command[0] == "pg_dump"
    return component(self, role, [sys.executable, "-c", fault, *command])

with patch.object(backup.Repository, "component", interrupt):
    try:
        backup.entry(["scheduled"])
    except subprocess.CalledProcessError as error:
        assert error.cmd[0] == "restic" and "--stdin-from-command" in error.cmd
        assert Path("/tmp/interrupted").read_text() == "65536"
        print("pg_dump killed after 65536 bytes, restic exit", error.returncode, flush=True)
    else:
        raise AssertionError("interrupted pg_dump succeeded")
assert scheduled() == initial and repo.status()["manifest_id"] == first
assert receipt.read_bytes() == previous and coverage() == before
assert backup.verify(repo, database, repo.load(first))
print("Original set restored, receipt and phone coverage unchanged:", first, before, flush=True)
backup.entry(["scheduled"])
second, = scheduled() - initial
assert repo.status()["manifest_id"] == second and json.loads(receipt.read_bytes())["manifest_id"] == second
assert json.loads(receipt.read_bytes())["phone_coverage_published"] is True
after = coverage()
assert after == repo.load(second)["boundary"]
assert int(after.replace("/", ""), 16) > int(before.replace("/", ""), 16)
print("Successful retry published:", second, after)
PY
INSIDE
