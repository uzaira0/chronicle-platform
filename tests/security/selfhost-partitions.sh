#!/usr/bin/env bash
# Encrypted PG19 only, isolated from the network and existing installations.
set -euo pipefail
cd "$(dirname "$0")/../.."
export PYTHONPATH="$PWD/selfhost"
POSTGRES_PASSWORD=$(openssl rand -hex 24)
export POSTGRES_PASSWORD
clock=(--pull=never)
if [[ -n ${PARTITION_TEST_CLOCK:-} ]]; then
    # Only the verified Debian bookworm arm64 fixture belongs in the disposable database.
    [[ $(shasum -a 256 <"$PARTITION_TEST_CLOCK") == '1e31a6ea22d03e56a141ba41b3ebaf155e07d438506a60f5559e177c0c1a1b08  -' ]] ||
        { echo 'Unexpected partition test clock library' >&2; exit 1; }
    clock+=(-v "$PARTITION_TEST_CLOCK:/lab/clock.so:ro" -e LD_PRELOAD=/lab/clock.so
           -e FAKETIME_TIMESTAMP_FILE=/tmp/partition-clock -e FAKETIME_NO_CACHE=1 -e FAKETIME_DONT_FAKE_MONOTONIC=1)
fi
cid=$(docker run "${clock[@]}" -d --network none --memory=2g --memory-swap=2g --cpus=2 \
    --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700 \
    -v "$PWD/selfhost:/host:ro" \
    -v "$PWD/selfhost/storage-wal-init.sql:/docker-entrypoint-initdb.d/95-chronicle-wal.sql:ro" \
    -e POSTGRES_USER=chronicle -e POSTGRES_PASSWORD \
    -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' \
    schema-bench-pg19:19.0.1-3 postgres -c wal_compression=zstd \
    -c shared_preload_libraries=pg_tde,pg_stat_statements -c pg_tde.cipher=aes_256)
trap 'docker rm -fv "$cid" >/dev/null' EXIT
unset POSTGRES_PASSWORD
for attempt in {1..60}; do
    if docker exec "$cid" pg_isready -qh 127.0.0.1 -U chronicle; then break; fi
    if [[ $attempt == 60 ]]; then exit 1; fi
    sleep 1
done
cd chronicle-server/src/test/docker/storage
sql() { docker exec -i "$cid" psql -Xq -U chronicle -v ON_ERROR_STOP=1 -1 -f -; }
docker exec "$cid" bash /host/init-tde.sh --database-sql chronicle | sql
sql < control.sql
for file in ../../../main/resources/db/storage/{V,R}*.sql; do sql < "$file"; done
sql <<'SQL'
-- Model the baseline marker here. The full bootstrap owns its separate catalog assertions.
CREATE TABLE public.chronicle_storage_history (baseline text PRIMARY KEY) USING tde_heap;
INSERT INTO public.chronicle_storage_history VALUES ('pg19-1');
INSERT INTO public.studies (study_id, settings)
SELECT gen_random_uuid(), '{"DataCollection":{"android":{"sources":{"android_sensor_accelerometer":{"enabled":true}}}}}'
FROM generate_series(1, 2);
INSERT INTO public.studies (study_id, settings) VALUES (gen_random_uuid(), '{}');
SQL
env -u PYTHONOPTIMIZE python3 -B - "$cid" <<'PY'
from datetime import datetime, timezone
import os
import subprocess
import sys
import time

from chronicle_ops.partitions import INVENTORY, LEGACY, REPAIR, maintain, postgres_sql

cid = sys.argv[1]

def shift(days):
    # Keep both repairs midweek and cross the ISO year even during a Sunday test run.
    target = datetime(2026, 12, 16, 12, tzinfo=timezone.utc).timestamp() + days * 86400
    offset = round(target - time.time())
    subprocess.run(['docker', 'exec', '-i', cid, 'sh', '-c', 'cat >/tmp/partition-clock'],
                   input=f'{offset:+}s\n', text=True, check=True, timeout=10)
    epoch = float(postgres_sql(cid, 'SELECT extract(epoch FROM now());'))
    if abs(epoch - target) > 10:
        raise RuntimeError(f'PostgreSQL clock did not reach {target}')
    print('Verified PostgreSQL UTC time', datetime.fromtimestamp(epoch, timezone.utc))


if os.environ.get('PARTITION_TEST_CLOCK'):
    shift(0)
assert postgres_sql(cid, LEGACY) == 'f'
before = maintain(cid)
assert before['backlog'] == 6 and before['alarms'] == ['missing:1', 'missing:2'], before
with subprocess.Popen(['docker', 'exec', '-i', cid, 'psql', '-XqAt', '-U', 'chronicle', '-v', 'ON_ERROR_STOP=1'],
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
    holder.stdin.write("BEGIN; SELECT pg_try_advisory_xact_lock(83411, 1);\n")
    holder.stdin.flush()
    assert holder.stdout.readline().strip() == 't'
    busy = maintain(cid, repair=True)
    assert busy['alarms'] == ['busy:1', 'missing:1'] and busy['repaired'] == [2], busy
    holder.communicate('ROLLBACK;\n', timeout=10)
    assert holder.returncode == 0
fixed = maintain(cid, repair=True)
assert fixed['repaired'] == [1] and fixed['backlog'] == 0 and not fixed['alarms'], fixed
again = maintain(cid, repair=True)
assert not again['repaired'] and not again['alarms'] and again['studies'] == fixed['studies'], again

postgres_sql(cid, """
    INSERT INTO public.study_participants SELECT study_id, 'clock' FROM public.studies WHERE study_key=1;
    INSERT INTO public.devices (study_id, participant_id, random_device_id)
        SELECT study_id, 'clock', gen_random_uuid() FROM public.study_participants;
    INSERT INTO public.streams (study_id, study_key, participant_id, device_id, source_id)
        SELECT study_id, study_key, participant_id, device_id, source_id FROM public.devices
        JOIN public.studies USING (study_id) CROSS JOIN public.sources WHERE name='android_sensor_accelerometer';
    INSERT INTO public.time_zones (name) VALUES ('UTC');
    INSERT INTO public.builds (platform, distribution, version, build_number) VALUES ('android','direct','test','102');
""")
as_app = """
    SELECT set_config('app.authorized_studies', study_id::text, false) FROM public.studies WHERE study_key=1;
    SET ROLE chronicle_app;
"""
write = """
    INSERT INTO public.android_sensor_bursts
    SELECT now(), now(), now(), 1, 1, {seq}, 1, 0, 1, 1, 1, 1, 1, 0, 'x'::bytea;
"""
postgres_sql(cid, as_app + write.format(seq=1))

if not os.environ.get("PARTITION_TEST_CLOCK"):
    # libfaketime shifts PostgreSQL timer deadlines as well as the receipt clock.
    # A backup must never seal a week across an uncommitted sensor write.
    with subprocess.Popen(['docker', 'exec', '-i', cid, 'psql', '-XqAt', '-U', 'chronicle', '-v', 'ON_ERROR_STOP=1'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as writer:
        writer.stdin.write('BEGIN; ' + as_app + write.format(seq=2) + "SELECT 'written';\n")
        writer.stdin.flush()
        assert writer.stdout.readline().strip()  # set_config returns the authorized study
        assert writer.stdout.readline().strip() == 'written'
        postgres_sql(cid, """
            DO $$ BEGIN
                PERFORM public.chronicle_close_sensor_weeks();
                RAISE EXCEPTION 'backup advanced past an uncommitted write';
            EXCEPTION WHEN lock_not_available THEN NULL;
            END $$;
        """)
        assert postgres_sql(cid, 'SELECT closed_before FROM public.sensor_week_closure;') == '-infinity'
        writer.communicate('ROLLBACK;\n', timeout=10)
        assert writer.returncode == 0
    print('PASS backup left the cutoff unchanged while a writer was in flight')
else:
    shift(35)
    assert maintain(cid)['backlog'] == 6
    jumped = maintain(cid, repair=True)
    assert jumped['repaired'] == [1, 2] and not jumped['alarms'], jumped
    assert [s['weeks'] for s in jumped['studies']] == [6, 6], jumped
    repeat = maintain(cid, repair=True)
    assert not repeat['repaired'] and repeat['studies'] == jumped['studies'], repeat
    cutoff = postgres_sql(cid, 'SELECT public.chronicle_close_sensor_weeks();')
    shift(0)
    postgres_sql(cid, 'SELECT public.chronicle_close_sensor_weeks();')
    assert postgres_sql(cid, 'SELECT closed_before FROM public.sensor_week_closure;') == cutoff
    postgres_sql(cid, as_app + """
        DO $$ BEGIN
            """ + write.format(seq=2) + """
            RAISE EXCEPTION 'insert into a closed sensor week succeeded';
        EXCEPTION WHEN SQLSTATE 'CH019' THEN NULL;
        END $$;
    """)
    assert postgres_sql(cid, 'SELECT count(*) FROM public.android_sensor_bursts;') == '1'
    for repair in (False, True):
        back = maintain(cid, repair=repair)
        assert back['alarms'] == ['clock_behind_closed_week', 'future:1', 'future:2'] and not back['repaired'], back
        assert [(s['weeks'], s['future']) for s in back['studies']] == [(6, 3), (6, 3)], back
    shift(-35)
    postgres_sql(cid, as_app + """
        DO $$ BEGIN
            PERFORM public.chronicle_sensor_partitions_ensure(1);
            RAISE EXCEPTION 'created partitions before the closed boundary';
        EXCEPTION WHEN SQLSTATE 'CH019' THEN NULL;
        END $$;
    """)
    absent = maintain(cid, repair=True)
    assert not absent['repaired'] and 'clock_behind_closed_week' in absent['alarms'], absent
    assert [s['weeks'] for s in absent['studies']] == [6, 6], absent
    print('PASS closed week refused both a late insert and preparation of a missing week')
    print('PASS 35-day clock advance, repeat repair and reversal with six future weeks retained')
    shift(35)
    postgres_sql(cid, as_app + write.format(seq=2))
    assert postgres_sql(cid, 'SELECT count(*) FROM public.android_sensor_bursts;') == '2'

postgres_sql(cid, '''
CREATE SCHEMA chronicle_v17;
CREATE TABLE public.v17_record_identity (id integer) USING tde_heap;
INSERT INTO public.chronicle_storage_history VALUES ('v17-converted');
''')
for query in (INVENTORY, REPAIR.format(key=1)):
    refused = subprocess.run(['docker', 'exec', '-i', cid, 'psql', '-XqAt', '-U', 'chronicle',
                              '-v', 'ON_ERROR_STOP=1'], input=query, capture_output=True, text=True, timeout=30)
    assert refused.returncode and 'Incomplete or inactive storage baseline' in refused.stderr, refused
postgres_sql(cid, "INSERT INTO public.chronicle_storage_history VALUES ('v17-cutover-approved')")
assert not maintain(cid, repair=True)['alarms']
print('Sensor partition contention, repair, repeat and cutover gates passed')
PY
