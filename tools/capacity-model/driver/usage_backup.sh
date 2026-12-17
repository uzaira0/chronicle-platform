#!/usr/bin/env bash
# Replay a small inline study on the paired gate's installed PG19, then run the backup image's own verification.
set -euo pipefail
model=$(cd "$(dirname "$0")/.." && pwd -P)
cd "${1:?frozen PG19 gate directory required}"
gate=tests/security/storage-postgres19.sh
[[ $(shasum -a 256 "$gate" | cut -d' ' -f1) == 0ff0c238f7c7a483943bd1ec85cd7a03fbf1fd99c26f7e0d913085a1c18c9806 ]]
[[ $(df -Pk . | awk 'NR==2 {print $4}') -ge 36700160 ]]
set -- ./chronicle-server sha256:8720fe421536fb8881acd728a73ae6d3b45e7ed21562ebc680b7c224aa307c83 sha256:21cb273555cbc255598a769cd38e48b742341137a9319b09fff7ed460f88e16f
# Reuse only this frozen gate's setup, migration, AES/WAL and grant checks. Keep its EXIT cleanup.
# shellcheck source=/dev/null
source <(sed -e '/^cd /d' -e 's@options=(-v /var/lib/postgresql/tde-keyring@options=(--tmpfs /data/db:uid=26,gid=26,mode=0700,size=1536m --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700,size=8m@' -e '/^\[\[ $(sql -c "\$privileges") == t \]\]$/q' "$gate")
[[ -n "$cid" && -n "$vault" && -n "${distribution:?}" && -n "${image:?}" && -n "${backup:?}" ]]
profile=$(cat "$model/studies/usage-10x30.json")
cat "$model/driver/usage_holdout.sql" "$model/driver/fresh_usage.sql" |
    sql -v fresh=1 -v "profile=$profile" -v "distribution=$distribution" -v "image=$image"
check_distribution
docker exec -i -e POSTGRES_PASSWORD "$vault" python3 - "$backup" <<'PY'
import json
import os
import subprocess
import sys
import time

def sample():
    disk = os.statvfs("/backups")
    sql = """SELECT coalesce(sum(pg_database_size(oid)) FILTER (
        WHERE datname LIKE 'chronicle_restore_selfcheck_%'),0),
        (SELECT sum(size) FROM pg_ls_waldir()), pg_current_wal_insert_lsn() - '0/0'::pg_lsn
        FROM pg_database"""
    query = ["psql", "-XqAtw", "-h", os.environ["POSTGRES_HOST"], "-U", os.environ["POSTGRES_USER"],
             "-d", os.environ["POSTGRES_DB"], "-v", "ON_ERROR_STOP=1", "-c", sql]
    output = subprocess.check_output(query, env={**os.environ, "PGPASSWORD": os.environ["POSTGRES_PASSWORD"]}, timeout=10)
    return [(disk.f_blocks - disk.f_bfree) * disk.f_frsize, *map(int, output.split(b"|"))]

before = sample()
start = time.monotonic()
samples = [before]
with subprocess.Popen(["bash", "/check.sh", "--inside"], stdout=subprocess.DEVNULL) as check:
    while check.poll() is None:
        samples.append(sample())
        time.sleep(0.1)
    if check.returncode:
        raise SystemExit("Backup verification failed")
end = sample()
samples.append(end)
peak = list(map(max, zip(*samples)))
assert end[0] > before[0] and peak[1] > 0 and end[1] == 0
print(json.dumps(dict(backup_image=sys.argv[1], samples=len(samples), seconds=round(time.monotonic()-start, 3),
    backup_fs_initial_bytes=before[0], backup_fs_peak_bytes=peak[0], backup_fs_end_bytes=end[0],
    restored_database_peak_bytes=peak[1], pg_wal_initial_bytes=before[2], pg_wal_peak_bytes=peak[2],
    backup_and_verification_generated_wal_bytes=end[3]-before[3], both_passwords_verified=True)))
PY
check_distribution
