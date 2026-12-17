"""PG19 sensor weeks. Call with the verified PostgreSQL container ID only."""
from datetime import datetime, time
import json
import os
from pathlib import Path
import subprocess

from .common import require
from .release import postgres_sql

LIMIT = 520  # V2__sensor_weeks.sql refuses to attach leaf 521.
# Match StorageLayout.kt. A converted database needs both conversion and approval.
LEGACY = """
BEGIN READ ONLY;
SELECT current_setting('server_version_num')::int / 10000 < 19 OR (
    current_setting('server_version_num')::int / 10000 = 19
    AND to_regclass('public.chronicle_usage_events') IS NOT NULL
    AND to_regclass('public.chronicle_storage_history') IS NULL
    AND to_regnamespace('chronicle_v17') IS NULL
    AND to_regclass('public.v17_record_identity') IS NULL
    AND to_regclass('public.streams') IS NULL);
COMMIT;
"""
ACTIVE = """
DO $$
DECLARE
    converted boolean := to_regnamespace('chronicle_v17') IS NOT NULL;
BEGIN
    IF current_setting('server_version_num')::int / 10000 <> 19
       OR to_regclass('public.streams') IS NULL
       OR to_regclass('public.chronicle_usage_events') IS NOT NULL
       OR converted <> (to_regclass('public.v17_record_identity') IS NOT NULL)
       OR (SELECT array_agg(baseline ORDER BY baseline COLLATE "C")
           FROM public.chronicle_storage_history) IS DISTINCT FROM
           (CASE WHEN converted THEN ARRAY['pg19-1', 'v17-converted', 'v17-cutover-approved']
                ELSE ARRAY['pg19-1'] END)
    THEN RAISE EXCEPTION 'Incomplete or inactive storage baseline'; END IF;
END $$;
"""
INVENTORY = """
BEGIN READ ONLY;
SET LOCAL timezone = 'UTC';
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '25s';
SET LOCAL search_path = pg_catalog;
""" + ACTIVE + """
WITH targets AS (
    SELECT st.study_key AS key, 'android_sensor_bursts_s' || st.study_key AS branch
    FROM public.studies st
    WHERE to_regclass('public.android_sensor_bursts_s' || st.study_key) IS NOT NULL
       OR EXISTS (SELECT FROM public.sources s WHERE s.is_active AND s.is_sensor
          AND st.settings #> ARRAY['DataCollection','android','sources',s.name,'enabled'] = 'true'::jsonb)
), horizon AS (
    SELECT date_trunc('week', now() + interval '24 hours') - interval '24 hours'
           + n * interval '168 hours' AS start_at FROM generate_series(0, 2) n
), leaves AS (
    SELECT t.key, c.oid,
           h.start_at IS NOT NULL AND NOT i.inhdetachpending
              AND pg_get_expr(c.relpartbound, c.oid) = format('FOR VALUES FROM (%L) TO (%L)',
                  h.start_at, h.start_at + interval '168 hours') AS ready,
           c.relname > (t.branch || '_' || to_char((SELECT max(start_at) FROM horizon)
               + interval '24 hours', 'IYYY"w"IW')) AS future,
           c.relrowsecurity AND c.relforcerowsecurity AND b.relrowsecurity AND b.relforcerowsecurity
              AND NOT i.inhdetachpending AND pg_get_expr(b.relpartbound, b.oid) = format('FOR VALUES IN (%s)', t.key)
              AND c.reloptions @> ARRAY['fillfactor=100', 'autovacuum_freeze_min_age=0',
                                         'autovacuum_vacuum_insert_scale_factor=0.02']
              AND toast.reloptions @> ARRAY['autovacuum_freeze_min_age=0',
                                             'autovacuum_vacuum_insert_scale_factor=0.02']
              AND EXISTS (SELECT FROM pg_index x WHERE x.indrelid = c.reltoastrelid AND x.indisvalid)
              AND public.pg_tde_is_encrypted(c.oid) AND public.pg_tde_is_encrypted(c.reltoastrelid)
              AND NOT EXISTS (SELECT FROM pg_index x WHERE x.indrelid IN (c.oid, c.reltoastrelid)
                  AND (NOT x.indisvalid OR public.pg_tde_is_encrypted(x.indexrelid) IS DISTINCT FROM true))
              AS secure
    FROM targets t
    JOIN pg_class b ON b.oid = to_regclass('public.' || t.branch)
    JOIN pg_inherits root ON root.inhrelid = b.oid AND NOT root.inhdetachpending
        AND root.inhparent = 'public.android_sensor_bursts'::regclass
    JOIN pg_inherits i ON i.inhparent = b.oid
    JOIN pg_class c ON c.oid = i.inhrelid
    LEFT JOIN pg_class toast ON toast.oid = c.reltoastrelid
    LEFT JOIN horizon h ON c.relname = t.branch || '_' || to_char(h.start_at + interval '24 hours', 'IYYY"w"IW')
        AND c.relnamespace = 'public'::regnamespace
), studies AS (
    SELECT key, count(oid) AS weeks, 3 - count(*) FILTER (WHERE ready) AS missing,
           count(*) FILTER (WHERE future) AS future,
           count(oid) FILTER (WHERE secure IS DISTINCT FROM true) AS unsafe
    FROM targets LEFT JOIN leaves USING (key) GROUP BY key
)
SELECT json_build_object(
    'studies', coalesce((SELECT json_agg(studies ORDER BY key) FROM studies), '[]'),
    'clock_behind', (SELECT now() < closed_before FROM public.sensor_week_closure),
    'xid_age', age(datfrozenxid),
    'invalid_indexes', (SELECT count(*) FROM pg_index WHERE NOT indisvalid),
    'wal_bytes', (SELECT sum(size) FROM pg_ls_waldir()),
    'wal_encrypted', current_setting('pg_tde.wal_encrypt', true) IS NOT DISTINCT FROM 'on',
    'wal_compression', current_setting('wal_compression'))
FROM pg_database WHERE datname = current_database()
    AND current_setting('server_version_num')::int / 10000 = 19
    AND NOT row_security_active('public.studies')
    AND to_regprocedure('public.chronicle_sensor_partitions_ensure(integer)') IS NOT NULL;
COMMIT;
"""

# Authorize exactly one database-resolved study for the RLS-protected V2 call.
# Catch lock loss inside the transaction so unrelated studies can still run.
REPAIR = """
BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '25s';
SET LOCAL search_path = pg_catalog;
LOCK TABLE public.chronicle_storage_history IN SHARE MODE;
""" + ACTIVE + """
DO $$
BEGIN
    IF current_setting('pg_tde.wal_encrypt', true) IS DISTINCT FROM 'on' THEN
        RAISE EXCEPTION 'WAL encryption unavailable';
    END IF;
    PERFORM set_config('app.authorized_studies', study_id::text, true)
    FROM public.studies WHERE study_key = {key};
    IF NOT FOUND THEN RAISE EXCEPTION 'Study unavailable'; END IF;
END $$;
SET LOCAL ROLE chronicle_maintenance;
DO $$
BEGIN
    IF NOT pg_try_advisory_xact_lock(83411, 0) OR NOT pg_try_advisory_xact_lock(83411, {key})
       OR NOT pg_try_advisory_xact_lock(83412, 0) THEN
        PERFORM set_config('app.partition_result', 'busy', true);
        RETURN;
    END IF;
    PERFORM public.chronicle_sensor_partitions_ensure({key});
    ANALYZE ONLY public.android_sensor_bursts_s{key};
    ANALYZE ONLY public.android_sensor_bursts;
    PERFORM set_config('app.partition_result', 'ok', true);
EXCEPTION
    WHEN lock_not_available OR deadlock_detected THEN
        PERFORM set_config('app.partition_result', 'busy', true);
    WHEN OTHERS THEN
        PERFORM set_config('app.partition_result', 'failed', true);
END $$;
SELECT current_setting('app.partition_result');
COMMIT;
"""


def inventory(container):
    reply = postgres_sql(container, INVENTORY)
    require(reply, 'Partition maintenance requires a complete PG19 storage installation')
    data = json.loads(reply)
    error = 'Incomplete PG19 partition inventory'
    require(isinstance(data, dict) and isinstance(data.get('studies'), list)
            and type(data.get('clock_behind')) is bool
            and type(data.get('wal_encrypted')) is bool and isinstance(data.get('wal_compression'), str)
            and all(type(data.get(k)) is int and data[k] >= 0 for k in ('xid_age', 'invalid_indexes', 'wal_bytes')),
            error)
    for study in data['studies']:
        require(isinstance(study, dict) and all(type(study.get(k)) is int and study[k] >= 0
                for k in ('key', 'weeks', 'missing', 'future', 'unsafe'))
                and 0 < study['key'] <= 2147483647 and study['missing'] <= 3, error)
    return data


def maintain(container, *, repair=False):
    data = inventory(container)
    alarms, attempted, repaired = [], set(), []
    if repair and not data['clock_behind']:
        # Retrying a timed-out pass should reach missing weeks before rechecking healthy studies.
        for study in sorted(data['studies'], key=lambda row: not row['missing']):
            key = study['key']
            if study['unsafe'] or study['weeks'] + study['missing'] > LIMIT:
                continue
            result = postgres_sql(container, REPAIR.format(key=key))
            require(result in ('ok', 'busy', 'failed'), 'Missing partition maintenance result')
            if result != 'ok':
                alarms.append(f'{result}:{key}')
            elif study['missing']:
                attempted.add(key)
        data = inventory(container)
    if data['clock_behind']:
        alarms.append('clock_behind_closed_week')
    if data['xid_age'] > 500_000_000:
        alarms.append('xid_age')
    if data['invalid_indexes']:
        alarms.append('invalid_indexes')
    if not data['wal_encrypted']:
        alarms.append('wal_encryption')
    if data['wal_compression'] != 'zstd':
        alarms.append('wal_compression')
    for study in data['studies']:
        key = study['key']
        if study['weeks'] >= LIMIT or study['weeks'] + study['missing'] > LIMIT:
            alarms.append(f'cap:{key}')
        elif study['weeks'] >= LIMIT * 4 // 5:
            alarms.append(f'near_cap:{key}')
        for field in ('missing', 'future', 'unsafe'):
            if study[field]:
                alarms.append(f'{field}:{key}')
        if key in attempted and not study['missing'] and not study['unsafe']:
            repaired.append(key)
    return dict(data, alarms=alarms, repaired=repaired, backlog=sum(s['missing'] for s in data['studies']))


def scheduled():
    """Run once per local day after 03:10, inside a successful locked reconciliation."""
    from . import database_identity, reconcile
    from .common import compose_project, holds_operation_lock
    from .envfile import read_env, state_directory, value
    from .receipts import write_text
    from .release import current_owner
    from .startup import StartupBudget

    state = Path(os.environ['CHRONICLE_OPS_STATE'])
    require(holds_operation_lock(state), 'Partition maintenance requires the operation lock')
    now = datetime.now()
    if now.time() < time(3, 10) or os.path.lexists(state / reconcile.STOP_MARKER):
        return 0
    identity = database_identity.recorded(state)
    if not identity or not identity.isdigit():
        return 0
    marker = state / '.chronicle-database/partition-check'
    stamp = f'{identity} {now.date()}'
    if database_identity.read_identity(marker) == stamp:
        return 0
    directory = Path.cwd()
    settings = read_env(directory / '.env')
    require(current_owner(state) == directory and state_directory(directory, settings) == state,
            'Partition schedule no longer belongs to the active installation')
    reconcile.check_mutations(state, directory)
    os.environ['CHRONICLE_OPS_PROJECT'] = compose_project(settings)
    os.environ['COMPOSE_FILE'] = value(settings, 'COMPOSE_FILE')
    with StartupBudget(240).stage('partition maintenance'):
        container = database_identity.postgres_container()
        require(container, 'Missing running PostgreSQL container')
        legacy = postgres_sql(container, LEGACY)
        if legacy == 't':
            return 0
        require(legacy == 'f', 'Could not determine PostgreSQL layout')
        database_identity.running_cluster(state, database_identity.config_json(), pin=container)
        report = maintain(container, repair=True)
    print(f"Weekly sensor storage: {len(report['repaired'])} repaired, {report['backlog']} missing")
    if report['alarms']:
        print('Run ./chronicle partitions status to review', ', '.join(report['alarms']))
        if any(not alarm.startswith('near_cap:') for alarm in report['alarms']):
            return 1
    write_text(marker, stamp + '\n')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(scheduled())
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit('Weekly storage check failed. Run ./chronicle partitions status.')
