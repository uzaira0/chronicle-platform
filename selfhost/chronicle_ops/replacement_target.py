"""Private PG19 replacement. The caller owns the operation journal and ingress fence."""
import json
import os
import re
from pathlib import Path

from . import backup_setup, database_identity as db
from .common import compose, holds_operation_lock, require, run


def require_isolated(project, container):
    """Include orphan and one-shot containers omitted from the active Compose configuration."""
    rows = run(['docker', 'ps', '-a', '--no-trunc', '--filter', 'label=com.docker.compose.project=' + project,
                '--format', '{{.ID}}|{{.State}}|{{.Label "com.docker.compose.service"}}'],
               capture=True, check=True, timeout=30).stdout.splitlines()
    active = []
    for row in rows:
        identifier, status, service = row.split('|')
        if status not in ('created', 'exited'):
            active.append((identifier, status, service))
    expected = [(container, 'running', 'postgres')] if container else []
    require(active == expected, 'Only the verified PostgreSQL container may run during replacement')


def _isolated(state):
    require(holds_operation_lock(state) and Path(os.environ['CHRONICLE_OPS_STATE']).resolve() == Path(state).resolve(),
            'Replacement requires the installed state lock')
    db.require_installed_storage(state)
    require(backup_setup.fresh_restic_supported() and db.restore_fence(state) is None,
            'Replacement requires a fresh PG19 installation without a SQL restore')
    require_isolated(os.environ['CHRONICLE_OPS_PROJECT'], db.postgres_container())


def require_empty_target(state):
    """Run under the lock before recording a new replacement request."""
    _isolated(state)
    require(db.recorded(state) == db.FRESH and db.restore_reservation(state) is None,
            'Replacement requires an unused database installation')
    require(db.restore_preflight(state) == (None, True), 'Replacement needs empty PostgreSQL storage')


def _database(config):
    name = config['services']['postgres']['environment']['POSTGRES_DB']
    backup = config['services']['db-backup']['environment']
    require(re.fullmatch('[a-zA-Z_][a-zA-Z_0-9]{0,62}', name) and name not in ('postgres', 'template0', 'template1')
            and not name.startswith(('chronicle_restore_selfcheck_', 'chronicle_bootstrap_'))
            and backup['POSTGRES_DB'] == name and not backup.get('CHRONICLE_OPTIONAL_REPOSITORY'),
            'Replacement requires one application database and one backup location')
    return name


def _bootstrap_oid(container, system_id, database):
    # db-init records one table for key generation. No storage baseline or user data is allowed.
    oid = db.postgres_sql(container, f"""
        SET search_path = pg_catalog;
        SELECT oid FROM pg_database WHERE datname = current_database() AND datname = '{database}'
          AND current_setting('server_version_num')::int / 10000 = 19
          AND (SELECT system_identifier::text FROM pg_control_system()) = '{system_id}'
          AND NOT EXISTS (SELECT FROM pg_database WHERE datname NOT IN ('postgres','template0','template1','{database}'))
          AND NOT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
                            AND c.relkind IN ('r','p','S','f','m','v')
                            AND (n.nspname, c.relname) <> ('chronicle_secret_generation','chronicle_generated_key'))
          AND NOT EXISTS (SELECT FROM pg_largeobject_metadata)
          AND NOT EXISTS (SELECT FROM pg_prepared_xacts)
          AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database()
                          AND pid <> pg_backend_pid() AND backend_type = 'client backend');
    """)
    require(re.fullmatch('[1-9][0-9]{0,9}', oid), 'Expected only the empty PG19 bootstrap database')
    return oid


def prepare_target(state, *, resume=False):
    """Leave the reservation intact until the caller journals the returned pins."""
    if resume:
        _isolated(state)
        require(db.recorded(state) == db.FRESH, 'Cannot prepare an initialized replacement')
        db.restore_preflight(state)
    else:
        require_empty_target(state)
    config = db.config_json()
    database = _database(config)
    initializer = config['services']['db-init']['environment']
    require(initializer['POSTGRES_DB'] == database and initializer['CHRONICLE_BACKUP_ENGINE'] == 'restic'
            and initializer['ENABLE_ENCRYPTION'] == 'true', 'Replacement requires encrypted PG19 initialization')
    compose('run', '--rm', '--no-deps', 'secrets-init', check=True, timeout=300)
    backup_setup.require_fresh_registration()
    system_id = db.restore_target(state=state, fresh=True)
    container = db.postgres_container()
    proof = re.fullmatch(db.RESTORE_RESERVATION, db.restore_reservation(state) or '')
    if proof is None or proof[1] != container or proof[5] != system_id:
        raise ValueError('Replacement reservation changed')
    require_isolated(os.environ['CHRONICLE_OPS_PROJECT'], container)
    oid = _bootstrap_oid(container, system_id, database)
    if not proof[6]:
        compose('run', '--rm', '--no-deps', '-e', 'CHRONICLE_RESTORE_TARGET=' + system_id,
                'db-init', check=True, timeout=300)
    db.record_init_keyring(state, system_id, container)
    proof = re.fullmatch(db.RESTORE_RESERVATION, db.restore_reservation(state) or '')
    if (proof is None or proof[1] != container or proof[5] != system_id or proof[6] in (None, 'plain')
            or _bootstrap_oid(container, system_id, database) != oid):
        raise ValueError('Replacement initialization changed the bootstrap database or disabled encryption')
    # Scratch verification restores object ownership before recover-empty can create this role.
    db.postgres_sql(container, f"""
        SET search_path = pg_catalog;
        DO $$ BEGIN
          IF (SELECT system_identifier::text FROM pg_control_system()) IS DISTINCT FROM '{system_id}'
             OR (SELECT oid FROM pg_database WHERE datname = current_database()) IS DISTINCT FROM {oid}::oid
          THEN RAISE EXCEPTION 'Replacement database changed'; END IF;
          IF to_regrole('chronicle_maintenance') IS NULL THEN CREATE ROLE chronicle_maintenance NOLOGIN; END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'chronicle_maintenance'
                     AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))
             OR EXISTS (SELECT FROM pg_auth_members WHERE 'chronicle_maintenance'::regrole IN (roleid, member))
          THEN RAISE EXCEPTION 'Unexpected partition owner privileges'; END IF;
        END $$;
    """)
    return dict(system_id=system_id, container=container, bootstrap_oid=oid, keyring_sha256=proof[6])


def _pinned(state, target, *, confirming=False):
    _isolated(state)
    container, system_id = target['container'], target['system_id']
    require(re.fullmatch(db.SYSTEM_ID, system_id) and re.fullmatch('[1-9][0-9]{0,9}', target['bootstrap_oid'])
            and re.fullmatch('[a-f0-9]{64}', target['keyring_sha256'])
            and db.postgres_container() == container, 'Replacement target changed')
    marker, pending = db.recorded(state), db.restore_reservation(state)
    if confirming and pending:
        proof = re.fullmatch(db.RESTORE_RESERVATION, pending)
        require(marker in (db.FRESH, system_id) and proof and proof[1] == container and proof[5] == system_id
                and proof[6] == target['keyring_sha256'], 'Replacement reservation changed')
    else:
        require(marker == system_id and pending is None, 'Replacement identity changed')
    config = db.config_json()
    require(db.verify_container(container, config) == 'running' and db.volume_identity(config) == system_id,
            'Replacement volume changed')
    db.paired_keyring(config, target['keyring_sha256'])
    return config


def confirm_target(state, target):
    """Only publish the numeric identity after the caller has persisted these exact pins."""
    config = _pinned(state, target, confirming=True)
    container, system_id = target['container'], target['system_id']
    require(_bootstrap_oid(container, system_id, _database(config)) == target['bootstrap_oid'],
            'Replacement bootstrap changed')
    db.verify_provider(container, system_id, target['keyring_sha256'])
    db.bind_running(state, container, config, target=system_id)


def maintenance(target, sql):
    require(re.fullmatch(db.SYSTEM_ID, target['system_id']) and re.fullmatch('[0-9a-f]{64}', target['container']),
            'Invalid PostgreSQL maintenance target')
    # release.postgres_sql connects to the application name, which is absent during recovery.
    return run(['docker', 'exec', '-i', target['container'], '/bin/bash', '-ceu',
                'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" exec psql -X -v ON_ERROR_STOP=1 '
                '-h 127.0.0.1 -U "${POSTGRES_USER:-chronicle_owner}" -d postgres -tAq -f -'],
               capture=True, check=True, timeout=30, input=f"""
        SET search_path = pg_catalog;
        DO $$ BEGIN
          IF (SELECT system_identifier::text FROM pg_control_system()) IS DISTINCT FROM '{target["system_id"]}'
          THEN RAISE EXCEPTION 'Replacement cluster changed'; END IF;
        END $$;
        {sql}
    """).stdout.strip()


def preserve_bootstrap(state, target):
    """Keep the exact empty database offline under an OID-specific name, including on retry."""
    name = _database(_pinned(state, target))
    oid = target['bootstrap_oid']
    kept = 'chronicle_bootstrap_' + oid
    status = maintenance(target, f"""
        SELECT datname, datallowconn FROM pg_database WHERE oid = {oid}::oid
        AND NOT EXISTS (SELECT FROM pg_database WHERE datname NOT IN ('postgres','template0','template1')
                        AND oid <> {oid}::oid);
    """)
    if status == kept + '|f':
        return
    require(status in (name + '|t', name + '|f'), 'Expected the original bootstrap database alone')
    if status == name + '|t':
        require(_bootstrap_oid(target['container'], target['system_id'], name) == oid, 'Bootstrap database changed')
    maintenance(target, f"""
        DO $$ BEGIN
          IF (SELECT oid FROM pg_database WHERE datname = '{name}') IS DISTINCT FROM {oid}::oid
          THEN RAISE EXCEPTION 'Bootstrap database changed'; END IF;
        END $$;
        ALTER DATABASE "{name}" ALLOW_CONNECTIONS false;
        ALTER DATABASE "{name}" RENAME TO "{kept}";
    """)
    require(verify_target(state, target) is None, 'Replacement database already exists')


def verify_target(state, target):
    """Check the preserved database and return the current application OID, if restored."""
    name = _database(_pinned(state, target))
    oid = target['bootstrap_oid']
    result = maintenance(target, f"""
        SELECT COALESCE((SELECT CASE WHEN datname = '{name}' THEN oid::text ELSE datname || '|' || oid END
                         FROM pg_database WHERE datname NOT IN ('postgres','template0','template1')
                         AND oid <> {oid}::oid), 'absent')
        FROM pg_database WHERE datname = 'chronicle_bootstrap_{oid}' AND oid = {oid}::oid AND NOT datallowconn;
    """)
    if result == 'absent':
        return None
    # recover-empty journals its scratch OID before renaming it. Permit only that interrupted rename.
    if re.fullmatch(r'chronicle_restore_selfcheck_[0-9a-f]{24}\|[1-9][0-9]{0,9}', result):
        path = Path(state) / '.chronicle-consent' / f"replacement-{target['system_id']}.json"
        record = json.loads(db.read_identity(path, limit=16384) or '{}')
        require(record.get('request', {}).get('target') == target['system_id']
                and result == f"{record['scratch']}|{record['oid']}", 'Unrecognized recovery scratch database')
        return None
    require(re.fullmatch('[1-9][0-9]{0,9}', result) and result != oid, 'Replacement bootstrap missing or changed')
    db.verify_provider(target['container'], target['system_id'], target['keyring_sha256'])
    return result
