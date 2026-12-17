"""Prepare a planned PG19 source under the installed replacement operation lock."""
import os
import re

from . import database_identity as db
from . import partitions
from .common import require
from .replacement_target import _database, _isolated, maintenance, require_isolated


def _catalog(database):
    # A seal is only a candidate for replay. The backup image authenticates the exact request.
    return f"""
        SELECT d.oid, d.datallowconn,
               NOT EXISTS (SELECT FROM pg_roles r WHERE NOT r.rolsuper
                           AND has_database_privilege(r.oid, d.oid, 'CONNECT')) AS blocked
        FROM pg_database d
        LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
        WHERE d.datname = '{database}' AND NOT d.datistemplate
          AND d.datdba = (SELECT oid FROM pg_roles WHERE rolname = current_user AND rolsuper)
          AND current_setting('server_version_num')::int / 10000 = 19
          AND current_setting('fsync') = 'on' AND NOT pg_is_in_recovery()
          AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datid = d.oid)
          AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database = d.datname)
          AND CASE WHEN d.datallowconn THEN NOT EXISTS (
                    SELECT FROM unnest(s.setconfig) v WHERE starts_with(v, 'chronicle.handoff_sha256='))
                   ELSE d.xmin = s.xmin AND EXISTS (
                    SELECT FROM unnest(s.setconfig) v WHERE v ~ '^chronicle[.]handoff_sha256=[a-f0-9]{{64}}$')
              END
    """


def _inspect(state, project, source_id, pin=None):
    require(project == os.environ['CHRONICLE_OPS_PROJECT'] and re.fullmatch(db.SYSTEM_ID, source_id)
            and db.recorded(state) == source_id and db.restore_reservation(state) is None,
            'Expected the original installed PostgreSQL source')
    _isolated(state)
    container = db.postgres_container()
    config = db.config_json()
    database = _database(config)
    require(container and (pin is None or container == pin) and db.verify_container(container, config) == 'running'
            and db.volume_identity(config) == source_id, 'Source PostgreSQL container or volume changed')
    digest = db.keyring_identity(config)
    require(re.fullmatch('[a-f0-9]{64}', digest), 'Source requires an encrypted PostgreSQL keyring')
    source = {"container": container, "system_id": source_id}
    row = maintenance(source, _catalog(database))
    match = re.fullmatch(r'([1-9][0-9]{0,9})\|([tf])\|([tf])', row)
    if match is None:
        raise ValueError('Source changed or busy. Drain all sessions and resolve prepared transactions first.')
    oid, allowed, blocked = match.groups()
    if allowed == 't':
        db.verify_provider(container, source_id, digest)
        baseline = db.postgres_sql(container, f"""
            BEGIN READ ONLY;
            SET LOCAL search_path = pg_catalog;
            {partitions.ACTIVE}
            SELECT string_agg(baseline, '+') FROM public.chronicle_storage_history
            WHERE current_database() = '{database}' AND (SELECT oid FROM pg_database
                  WHERE datname = current_database()) = {oid};
            COMMIT;
        """)
        require(baseline == 'pg19-1', 'Expected a fresh PG19 source')
    return source, database, oid, digest, allowed == 't', blocked == 't'


def preflight_source(state, project, source_id):
    """Read the pins for the journal before changing any database privileges."""
    source, _, oid, digest, allowed, _ = _inspect(state, project, source_id)
    require(allowed, 'Cannot start a new transfer from a disabled source')
    return source['container'], oid, digest


def prepare_source(state, project, source_id, oid, keyring_digest, *, allow_sealed=False, pin=None):
    """Return True for a disabled source. After selecting the manifest only verify isolation."""
    source, database, actual, digest, allowed, blocked = _inspect(state, project, source_id, pin)
    require(actual == oid and digest == keyring_digest, 'Source database or keyring changed')
    require(allowed or allow_sealed, 'Unexpected disabled source')
    require_isolated(project, source['container'])
    if allow_sealed or blocked:
        require(blocked, 'Source access reopened after backup')
        return not allowed

    catalog = _catalog(database)
    maintenance(source, f"""
        BEGIN;
        SET LOCAL synchronous_commit = on;
        SET LOCAL lock_timeout = '3s';
        DO $$ DECLARE member_name text; BEGIN
          IF NOT EXISTS (SELECT FROM ({catalog}) d WHERE oid = {actual} AND datallowconn)
          THEN RAISE EXCEPTION 'Source changed or busy'; END IF;
          REVOKE CONNECT ON DATABASE "{database}" FROM PUBLIC;
          FOR member_name IN SELECT rolname FROM pg_roles WHERE NOT rolsuper
              AND has_database_privilege(oid, '{database}', 'CONNECT')
          LOOP
            EXECUTE format('REVOKE CONNECT ON DATABASE "{database}" FROM %I', member_name);
          END LOOP;
          PERFORM pg_stat_clear_snapshot();
          IF NOT EXISTS (SELECT FROM ({catalog}) d WHERE oid = {actual} AND datallowconn AND blocked)
          THEN RAISE EXCEPTION 'Source changed or busy'; END IF;
        END $$;
        COMMIT;
    """)
    require(maintenance(source, catalog) == f'{oid}|t|t', 'Cannot confirm isolated source after revocation')
    return False
