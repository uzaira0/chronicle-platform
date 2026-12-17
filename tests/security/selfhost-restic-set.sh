#!/usr/bin/env bash
# Run with a local schema-bench-pg19:19.0.1-3 image and the matching Linux restic executable.
# The database and the repository are disposable. No Docker network or host secrets.
set -euo pipefail
if [[ ${1:-} != --inside ]]; then
    cd "$(dirname "$0")/../.."
    POSTGRES_PASSWORD=$(openssl rand -hex 24)
    export POSTGRES_PASSWORD
    cid=$(docker run --pull=never -d --network none --memory=2g --memory-swap=2g --cpus=2 \
        --tmpfs /tmp:mode=1777,size=64m --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700 \
        --tmpfs /backups:uid=26,gid=26,mode=0700,size=512m \
        -v "${1:?supply an absolute path to the Linux restic 0.20.0 executable}:/usr/local/bin/restic:ro" -v "$PWD/selfhost:/host:ro" \
        -v "$PWD/chronicle-server/src/main/resources/db:/db:ro" \
        -v "$PWD/selfhost/storage-wal-init.sql:/docker-entrypoint-initdb.d/95-chronicle-wal.sql:ro" \
        -v "$PWD/tests/security/fixtures/restic-withdrawal.sh:/restic-withdrawal.sh:ro" \
        -v "$PWD/tests/security/selfhost-restic-set.sh:/check.sh:ro" -e POSTGRES_USER=fresh_owner -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
        -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' \
        schema-bench-pg19:19.0.1-3 postgres -c wal_compression=zstd -c shared_preload_libraries=pg_tde,pg_stat_statements -c pg_tde.cipher=aes_256)
    trap 'docker rm -fv "$cid" >/dev/null' EXIT
    for attempt in {1..60}; do
        if docker exec "$cid" pg_isready -qh 127.0.0.1 -U fresh_owner -d chronicle; then break; fi
        if [[ $attempt == 60 ]]; then exit 1; fi
        sleep 1
    done
    cd chronicle-server/src/test/docker/storage
    sql() { docker exec -i "$cid" psql -Xq -U fresh_owner -d chronicle -v ON_ERROR_STOP=1 -1 -f -; }
    docker exec "$cid" bash /host/init-tde.sh --database-sql chronicle | sql
    sql <<'SQL'
DO $$ BEGIN
    IF current_setting('wal_compression') <> 'zstd' OR current_setting('pg_tde.wal_encrypt') <> 'on'
        OR current_setting('pg_tde.cipher') <> 'aes_256' THEN
        RAISE EXCEPTION 'WAL encryption, compression or AES settings missing';
    END IF;
END $$;
SQL
    echo 'CREATE ROLE chronicle NOLOGIN;' | sql
    sql < ../../../../../docker/init-db-roles.sql
    docker exec "$cid" bash /db/storage-bootstrap/install.sh -q -U fresh_owner -d chronicle
    sql <<'SQL'
INSERT INTO public.studies(study_id,title) VALUES ('00000000-0000-0000-0000-000000000001','Recovery');
UPDATE public.studies SET settings = '{"DataCollection":{"settingsVersion":1}}';
WITH candidate AS (INSERT INTO public.candidates(candidate_id) VALUES (gen_random_uuid()) RETURNING candidate_id)
INSERT INTO public.study_participants(study_id,participant_id,candidate_id,participation_status)
SELECT study_id,'participant',candidate_id,'ENROLLED' FROM public.studies CROSS JOIN candidate;
INSERT INTO public.devices(study_id, participant_id, random_device_id, device_type, source_device)
SELECT study_id,participant_id,gen_random_uuid(),'Android','{}' FROM public.study_participants;
INSERT INTO public.streams(study_id,study_key,participant_id,device_id,source_id)
SELECT study_id,study_key,participant_id,device_id,source_id
FROM public.devices JOIN public.studies USING (study_id) CROSS JOIN public.sources
WHERE name IN ('android_sensor_accelerometer','android_usage_events') ORDER BY source_id DESC;
INSERT INTO public.time_zones(name) VALUES ('America/Santiago');
INSERT INTO public.builds(platform,distribution,version,build_number) VALUES ('android','direct','test','102');
INSERT INTO public.uploads(received_at,device_id,settings_revision,decision_seq,records_sent,records_stored,
                          records_duplicate,records_rejected,body_bytes,wire_bytes,family,outcome)
VALUES (now(),1,1,1,2,2,0,0,4096,2048,1,1),(now(),1,1,1,2,2,0,0,300,200,23,1);
INSERT INTO public.android_usage_events
SELECT '1970-01-01 00:00:00.001999+00',2,'00000000-0001-7000-8000-000000000000'::uuid,
       stream_id,now(),-14400,-10800,2147483646,1,999,23,2,2,false,'org.example',NULL,'  Exact.Ö  ',
       'device','America/Santiago','Unrecognized'
FROM public.streams JOIN public.sources USING (source_id) WHERE name='android_usage_events';
SELECT public.chronicle_sensor_partitions_prepare(1,'2010-01-11');
SQL
    sql < records.sql
    sql <<'SQL'
-- Restoring a coverage mark could cause phones to drop accepted records before a new backup.
INSERT INTO public.backup_coverage SELECT system_identifier, timeline, current_lsn FROM public.chronicle_coverage();
INSERT INTO public.android_sensor_bursts VALUES ('2010-01-11', now(), now() + interval '30 seconds',1, 1, 3, 1, -10800, 1, 1, 1500, 5, 1, 0, decode(repeat('ab', 4096), 'hex'));
SQL
    docker exec "$cid" bash /check.sh --inside
    exit 0
fi

umask 077
export MIN_FREE_DISK_GIB=0 BACKUP_DIR=/backups RESTIC_REPOSITORY=/backups/restic RELEASE_VERSION=development BACKUP_KEEP_DAYS=15 BACKUP_KEEP_MONTHS=4 BACKUP_KEEP_WEEKS=5
export GOMAXPROCS=2 PYTHONDONTWRITEBYTECODE=1 POSTGRES_DB=chronicle POSTGRES_HOST=/var/run/postgresql PGUSER=fresh_owner PGDATABASE=chronicle
export CHRONICLE_POSTGRES_ID_FILE=/tmp/system-id RESTIC_PASSWORD_FILE=/tmp/password1 POSTGRES_PASSWORD_FILE=/tmp/postgres-password
psql -XqAt -c 'select system_identifier from pg_control_system()' >/tmp/system-id
printf '%s' "$POSTGRES_PASSWORD" >/tmp/postgres-password
python3 -c 'import secrets; print(secrets.token_hex(32))' >/tmp/password1
python3 -c 'import secrets; print(secrets.token_hex(32))' >/tmp/password2
cd /host/backup-image
python3 - <<'PYSQL'
import subprocess
import selfcheck
guard = selfcheck.CATALOG_GATE_SQL
selfcheck.psql("chronicle", guard)
probe = subprocess.run(["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", "chronicle"], text=True,
    input="BEGIN; CREATE ROLE unrelated; ALTER TABLE public.android_sensor_bursts_s1_2010w02 OWNER TO unrelated;" + guard,
    capture_output=True, check=False)
assert probe.returncode and "Unclassified database object" in probe.stderr
PYSQL
mkdir -m 700 /tmp/enrollment /tmp/authority
python3 restic_set.py init - </tmp/password2 | python3 -c '
import sys, json
json.dump({"entries": json.load(sys.stdin)}, open("/tmp/enrollment/setup.json", "w"))'

echo Initialized
export BACKUP_SUCCESS_MARKER=/tmp/verified CHRONICLE_BACKUP_ENGINE=restic BACKUP_ON_START=TRUE
export POSTGRES_DB_FILE='**None**' POSTGRES_USER_FILE='**None**' POSTGRES_PORT=5432 BACKUP_KEEP_MINS=1440
coverage_before=$(psql -XqAt -c 'TABLE public.backup_coverage')
test -n "$coverage_before"
CHRONICLE_OPTIONAL_REPOSITORY=/no-such-mount/restic bash backup.sh
python3 selfcheck.py health
test "$(head -1 /tmp/verified.first)" = chronicle
test "$(tail -1 /tmp/verified.first)" = "$(cat /tmp/system-id)"
python3 restic_set.py keyring-check
sha256sum /var/lib/postgresql/tde-keyring/chronicle-keyring.per | cut -d' ' -f1 | python3 restic_set.py keyring-copy
test "$(psql -XqAt -c 'TABLE public.backup_coverage')" = "$coverage_before"
id=$(python3 restic_set.py status | python3 -c '
import sys, json
status = json.load(sys.stdin)
assert status["receipt"]["manifest_id"] == status["manifest_id"]
assert status["receipt"]["phone_coverage_published"] is False
print(status["manifest_id"])')
RESTIC_PASSWORD_FILE=/dev/stdin python3 restic_set.py verify "$id" </tmp/password2
test "$(psql -XqAt -c "SELECT count(*) FROM pg_database WHERE datname LIKE 'chronicle_restore_selfcheck_%'")" = 0
python3 - "$id" <<'PYSQL'
import os
import sys
from datetime import datetime, timezone
import restic_set as backup

database = backup.postgres()
repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
manifest = repo.load(sys.argv[1])
assert manifest["schema_rank"] == "pg19-1" and manifest["consent"]["missing"] == []
assert "public.flyway_schema_history" not in manifest["fingerprints"]
assert all(manifest["fingerprints"]["public." + name]["bytes"] > 0
           for name in ("participant_token_keys", "android_usage_events", "ios_screen_time_captures"))
closed, = (part for part in manifest["components"] if part.get("closed"))
leaf = "public.android_sensor_bursts_s1_2010w02"
now = datetime.now(timezone.utc)
reused, pair = backup.closed_partitions(repo, database, now, manifest)
assert reused[leaf] == closed and pair["timeline"] == manifest["timeline"]
backup.selfcheck.psql(database, "DELETE FROM " + leaf)
updated, _ = backup.closed_partitions(repo, database, now, manifest)
redump = updated[leaf]
assert redump["snapshot"] != closed["snapshot"]
assert redump["fingerprint"]["bytes"] == 0 < closed["fingerprint"]["bytes"]
PYSQL
# shellcheck source=tests/security/fixtures/restic-withdrawal.sh
source /restic-withdrawal.sh
# Test replay rejection against an actual restored set with its original triggers.
python3 - "${confirmed:?withdrawal fixture did not verify a manifest}" <<'PYSQL'
import json
import os
import subprocess
import sys

import restic_set as backup

repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
database = backup.postgres()
manifest = repo.load(sys.argv[1])
scratch = backup.selfcheck.SCRATCH
with backup.verified_scratch(repo, database, manifest) as (guard, fingerprints):
    events = backup.consent_check.authenticated_suffix(scratch, guard, manifest["consent"], fingerprints, repo, manifest)
    withdrawal, revoke, second, second_revoke = events

    def replay(suffix):
        return backup.consent_check.replay_restrictions(scratch, guard, suffix)

    def change(event, index, value):
        fields = json.loads(event)
        fields[index] = value
        return json.dumps(fields, ensure_ascii=False)

    def refused(suffix):
        try:
            replay(suffix)
        except subprocess.CalledProcessError as error:
            assert error.returncode == 3
        else:
            raise AssertionError("conflicting restrictions accepted")

    refused([withdrawal])
    refused([withdrawal, change(revoke, 4, "other")])
    refused([withdrawal, change(revoke, 2, "00000000-0000-4000-8000-000000000099")])
    refused([withdrawal, revoke, revoke])
    # The original ordinals can contain gaps and commit order need not match them.
    assert replay([change(revoke, 0, 500), change(withdrawal, 0, 499)]) == {"WITHDRAWAL": 1, "REVOKE": 1, "additional_keys": 1}
    assert replay([revoke]) == {"WITHDRAWAL": 0, "REVOKE": 1, "additional_keys": 0}
    # The older copy says ENROLLED. A later pause before withdrawal changed the cutoff.
    # The request time alone must never certify that the intervening days were collectible.
    paused = backup.selfcheck.psql(scratch, guard + f"""
        BEGIN;
        UPDATE public.study_participants SET participation_status='PAUSED'
            WHERE participant_id='synthetic-revocation-marker';
        INSERT INTO public.mobile_withdrawal_requests
            (request_id,api_key_id,study_id,participant_id,random_device_id,is_already_withdrawn,created_at)
        SELECT gen_random_uuid(),key_id,study_id,participant_id,random_device_id,false,now()+interval '2 days'
            FROM public.api_keys WHERE key_hash=repeat('d',64);
        SELECT {backup.consent_check.EVENT} FROM public.consent_recovery_outbox WHERE durable_at IS NULL;
        ROLLBACK;
    """).strip()
    def prior_capture(event):
        return json.loads(json.loads(event)[5])["prior_capture_sha256"]

    assert prior_capture(paused) != prior_capture(withdrawal)
    refused([paused, revoke])
    refused([second, second_revoke])
    assert replay(events[::-1]) == {"WITHDRAWAL": 2, "REVOKE": 2, "additional_keys": 0}
    # Model an older trigger emitting no request timestamp. Change only the disposable copy.
    backup.selfcheck.psql(scratch, guard + """
        CREATE FUNCTION public.legacy_withdrawal() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.payload := NEW.payload - 'created_at';
            RETURN NEW;
        END $$;
        CREATE TRIGGER legacy_withdrawal BEFORE INSERT ON public.consent_recovery_outbox
        FOR EACH ROW WHEN (NEW.kind = 'WITHDRAWAL') EXECUTE FUNCTION public.legacy_withdrawal();
    """, False)
    try:
        replay(events)
    except ValueError as error:
        assert "original request time" in str(error)
    else:
        raise AssertionError("timestamp-free withdrawal accepted")
    assert backup.selfcheck.psql(scratch, guard + """
        SELECT count(*) FROM public.mobile_withdrawal_requests
        UNION ALL SELECT count(*) FROM public.api_keys WHERE is_revoked
        UNION ALL SELECT count(*) FROM public.consent_recovery_outbox WHERE durable_at IS NULL
        UNION ALL SELECT count(*) FROM public.backup_coverage
    """).splitlines() == ["0"] * 4
print("Conflicting restrictions refused. Revocation-only and out-of-order rehearsal rolled back.")
PYSQL
# Exercise the publication race in rolled-back transactions without changing the verified mark.
python3 - <<'PYSQL'
import json
from unittest.mock import patch
import restic_set as backup

database = "chronicle"
sql = backup.selfcheck.psql
cursor = json.loads(sql(database, "SELECT json_build_array(chain, seq, digest) FROM public.consent_cursor"))
identity, timeline, boundary, _ = sql(database, backup.PAIR).split("|")
manifest = dict(database=database, system_identifier=identity, timeline=int(timeline), boundary=boundary,
                consent={"cursor": cursor})
original = sql(database, "TABLE public.backup_coverage")
assert cursor[1] > 0 and original

def attempt(change, expected):
    def rollback(db, statement):
        return sql(db, statement.replace("BEGIN;", "BEGIN;" + change, 1).replace("COMMIT;", "ROLLBACK;"))
    with patch.object(backup.selfcheck, "psql", side_effect=rollback):
        try:
            result = backup.publish_coverage(database, manifest)
        except ValueError as error:
            assert str(error) == "database rejected backup coverage" and expected is None, error
        else:
            assert result is expected, (result, expected)
    assert sql(database, "TABLE public.backup_coverage") == original

attempt("", True)
attempt("""INSERT INTO public.consent_recovery_outbox (kind,event_id,study_id,participant_id,payload)
           VALUES ('REVOKE',gen_random_uuid(),gen_random_uuid(),'concurrent','{}');""", False)
attempt("UPDATE public.consent_cursor SET seq=seq+1, digest=repeat('e',64);", False)
attempt("UPDATE public.consent_cursor SET digest=repeat('e',64);", None)
attempt("UPDATE public.consent_cursor SET chain=gen_random_uuid();", None)
print("Coverage publication, pending restriction, cursor advance, digest and chain changes verified")
PYSQL
# Structural conversion test in this disposable database only. These markers exercise the
# layout gate. No historical conversion or production cutover is implied.
python3 - <<'PYSQL'
import os
import subprocess
import restic_set as backup

database = backup.postgres()
repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
sql = backup.selfcheck.psql
guard = backup.guard_sql(backup.check_identity())
sql(database, """
    CREATE SCHEMA chronicle_v17;
    CREATE TABLE chronicle_v17.android_sensor_data (legacy_row_id bigint PRIMARY KEY, payload text) USING tde_heap;
    INSERT INTO chronicle_v17.android_sensor_data VALUES (1, 'synthetic archive record');
    INSERT INTO public.chronicle_storage_history(baseline) VALUES ('v17-converted'), ('v17-cutover-approved');
""")

def refusal(prefix, statement, message):
    probe = subprocess.run(backup.psql_command(database), input="BEGIN;" + prefix + statement + "ROLLBACK;",
                           text=True, capture_output=True, check=False)
    assert probe.returncode and message in probe.stderr, message

refusal("", backup.ACTIVE, "Incomplete or inactive storage baseline")
sql(database, "CREATE TABLE public.v17_record_identity (legacy_row_id bigint PRIMARY KEY) USING tde_heap")
refusal("DELETE FROM public.chronicle_storage_history WHERE baseline='v17-cutover-approved';",
        backup.ACTIVE, "Incomplete or inactive storage baseline")
refusal("INSERT INTO public.chronicle_storage_history(baseline) VALUES ('unknown');",
        backup.ACTIVE, "Incomplete or inactive storage baseline")
refusal("", backup.selfcheck.CATALOG_GATE_SQL, "Unclassified database object")
refusal("CREATE SCHEMA unrelated;", backup.CONVERTED_CATALOG_GATE_SQL, "Unclassified database object")
assert backup.checked_catalog(database, guard) == backup.CONVERTED
manifest = backup.capture(repo, database, "2026-12-13 03:00:00", {})
assert manifest["schema_rank"] == backup.CONVERTED
assert manifest["fingerprints"]["chronicle_v17.android_sensor_data"]["bytes"] > 0
assert not backup.verify(repo, database, manifest)
assert sql(database, "SELECT count(*) FROM public.jwt_session_states") == "0"
print("Converted archive verified without publishing coverage")
PYSQL
echo Verified
