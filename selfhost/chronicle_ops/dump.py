"""Logical restore policy, catalog ownership and restricted pg_dump validation (Python 3.9)."""

from dataclasses import dataclass
import configparser
from enum import Enum
import gzip
import shutil
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
import zlib

from . import cron

COMPLETE = b"-- PostgreSQL database dump complete"
_SESSION_CONTRACT = configparser.ConfigParser()
_SESSION_CONTRACT.read_string("[session]\n" + (Path(__file__).resolve().parent / "restore-session.properties").read_text())
_SESSION_VALUES = _SESSION_CONTRACT["session"]
class TableRestorePolicy(str, Enum):
    SNAPSHOT = "snapshot"
    LIVE_AUTHORITY = "merge-live"
    SESSION_CUTOFF = "revoke-sessions"


APPLICATION_TABLE_POLICIES = {
    name: TableRestorePolicy(policy) for name, policy in json.loads(
        (Path(__file__).resolve().parent / "restore-table-policy.json").read_text()).items()
}
SESSION_STATE_TABLE, = (name for name, policy in APPLICATION_TABLE_POLICIES.items()
                        if policy == TableRestorePolicy.SESSION_CUTOFF)
_SESSION_CUTOFF = """
INSERT INTO {table} (state_group, state_key, state_value, expires_at)
VALUES ('{}', '{}', floor(extract(epoch FROM clock_timestamp()))::bigint, NULL)
ON CONFLICT (state_group, state_key) DO UPDATE
SET state_value = GREATEST({table}.state_value, EXCLUDED.state_value), expires_at = NULL;
""".format(*(_SESSION_VALUES[key].replace("'", "''") for key in ("blocklistMap", "revokeAllBeforeKey")), table=SESSION_STATE_TABLE)
SESSION_CUTOFF_SQL = f"""
DO $session_cutoff$
BEGIN
    IF to_regclass('public.chronicle_storage_history') IS NOT NULL THEN
        IF to_regclass('{SESSION_STATE_TABLE}') IS NOT NULL THEN
            RAISE EXCEPTION 'Ambiguous Chronicle session state';
        END IF;
        {_SESSION_CUTOFF.replace(SESSION_STATE_TABLE, 'public.jwt_session_states')}
    ELSE
        {_SESSION_CUTOFF}
    END IF;
END $session_cutoff$;
"""
RESTORE_MUTATION_MARKER = ".chronicle-restore-mutation-started"
EXIT_REJECTED_BEFORE_MUTATION = 46
EXIT_RESTORE_TRANSACTION_ROLLED_BACK = 47
# overlays/backups.yml hands go-cron this when BACKUP_SCHEDULE is empty.
DEFAULT_BACKUP_SCHEDULE = "TZ=UTC @daily"
# Grace after a missed run: today's 36 h window for the default daily schedule, less its 24 h.
BACKUP_OVERDUE_MARGIN_SECONDS = 12 * 60 * 60
BACKUP_SCRATCH_FACTOR = 2
BACKUP_VERIFICATION_CACHE = ".backup-verification.json"
class RestoreSource(str, Enum):
    DUMP = "restored from dump"
    LIVE = "preserved from live"


TDE_GENERATION_SCHEMA = "chronicle_secret_generation"
SCHEMA_SOURCES = {
    "public": RestoreSource.DUMP,
    "chronicle_restore_continuity": RestoreSource.LIVE,
    TDE_GENERATION_SCHEMA: RestoreSource.LIVE,
}
# Extension members (including access methods) follow their extension, not their schema.
# pg_stat_statements: V17 installs it in public (the server preloads it); its view holds this
# server's statement statistics, not study data.
EXTENSION_SOURCES = {"plpgsql": RestoreSource.LIVE, "pg_tde": RestoreSource.LIVE, "pgcrypto": RestoreSource.LIVE,
                     "pg_stat_statements": RestoreSource.LIVE}
GLOBAL_SOURCES = dict.fromkeys(("pg_authid", "pg_database", "pg_tablespace"), RestoreSource.LIVE)
PLATFORM_SOURCES = {
    "pg_am": dict.fromkeys(("heap", "btree", "hash", "gist", "spgist", "gin", "brin"), RestoreSource.LIVE),
    "pg_language": dict.fromkeys(("internal", "c", "sql"), RestoreSource.LIVE),
}
RELATION_DROP_TYPES = {"r": "TABLE", "p": "TABLE", "v": "VIEW", "m": "MATERIALIZED VIEW", "S": "SEQUENCE"}
ROUTINE_DROP_TYPES = {"f": "FUNCTION", "w": "FUNCTION", "p": "PROCEDURE"}
TYPE_DROP_TYPES = {"c": "TYPE", "d": "DOMAIN", "e": "TYPE"}
UNCLASSIFIED_OBJECTS = "Unclassified database object; review the restore policy before continuing"
LIVE_OBJECTS_CHANGED = "Live database objects changed during restore"


def _catalog_policy(schemas):
    policy = {
        "schemas": schemas, "extensions": EXTENSION_SOURCES, "globals": GLOBAL_SOURCES, "platform": PLATFORM_SOURCES,
        "relations": RELATION_DROP_TYPES, "routines": ROUTINE_DROP_TYPES, "types": TYPE_DROP_TYPES,
        "messages": {"unclassified": UNCLASSIFIED_OBJECTS, "live_changed": LIVE_OBJECTS_CHANGED},
    }
    return "'" + json.dumps(policy).replace("'", "''") + "'"


_POLICY_SQL = _catalog_policy(SCHEMA_SOURCES)
PRESERVED_SCHEMAS = tuple(name for name, source in SCHEMA_SOURCES.items() if source == RestoreSource.LIVE)
PRESERVED_EXTENSIONS = tuple(name for name, source in EXTENSION_SOURCES.items() if source == RestoreSource.LIVE)
# A restored database must earn its own coverage before phones discard their accepted copies.
DUMP_EXCLUDE_OPTIONS = (("--exclude-table-data=public.backup_coverage",) +
                        tuple("--exclude-schema=" + name for name in PRESERVED_SCHEMAS) +
                        tuple("--exclude-extension=" + name for name in PRESERVED_EXTENSIONS))
# Dumps carry no CREATE EXTENSION for live extensions, and Flyway never re-runs V1 or V17 over a
# restored history: a fresh volume lacks pgcrypto and pg_stat_statements unless restore creates
# them, and plpgsql callers of public.hmac then fail only when called. PostgreSQL ships plpgsql;
# init-tde.sh owns pg_tde. What V17 does after creating pg_stat_statements is repeated here: the
# public schema's default privileges (docker/init-db-roles.sql) give the runtime roles every new
# function, and resetting the statistics stays with the schema owner.
_EXTENSION_FOLLOW_UP_SQL = {"pg_stat_statements": """DO $pg_stat_statements$
DECLARE runtime_role text;
BEGIN
  REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM PUBLIC;
  FOREACH runtime_role IN ARRAY ARRAY['chronicle_app', 'chronicle_admin', 'chronicle'] LOOP
    IF to_regrole(quote_ident(runtime_role)) IS NOT NULL THEN
      EXECUTE format('REVOKE EXECUTE ON FUNCTION public.pg_stat_statements_reset FROM %I', runtime_role);
    END IF;
  END LOOP;
END $pg_stat_statements$;
"""}
RESTORE_EXTENSIONS_SQL = "".join(f'CREATE EXTENSION IF NOT EXISTS "{name}" WITH SCHEMA public;\n'
                                 + _EXTENSION_FOLLOW_UP_SQL.get(name, "")
                                 for name in PRESERVED_EXTENSIONS if name not in ("plpgsql", "pg_tde"))

# pg_shdepend catches role-owned objects outside the enumerated catalogs too. Unsupported
# global objects or object kinds fail closed; their restore/drop semantics need review first.
CATALOG_SQL = """
WITH RECURSIVE extension_members(classid, objid, extension) AS (
  SELECT d.classid, d.objid, e.extname FROM pg_depend d
    JOIN pg_extension e ON d.refclassid = 'pg_extension'::regclass AND d.refobjid = e.oid
    WHERE d.deptype = 'e'
  UNION
  SELECT d.classid, d.objid, m.extension FROM pg_depend d
    JOIN extension_members m ON d.refclassid = m.classid AND d.refobjid = m.objid
    WHERE d.deptype = 'i'
), extension_dependents(classid, objid) AS (
  SELECT classid, objid FROM extension_members
  UNION
  SELECT d.classid, d.objid FROM pg_depend d
    JOIN extension_dependents p ON d.refclassid = p.classid AND d.refobjid = p.objid
    WHERE d.deptype IN ('i', 'a')
), objects(classid, objid, objsubid) AS (
  SELECT classid, objid, objsubid FROM pg_shdepend
    WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) AND deptype = 'o'
  UNION SELECT 'pg_namespace'::regclass, oid, 0 FROM pg_namespace
  UNION SELECT 'pg_extension'::regclass, oid, 0 FROM pg_extension
  UNION SELECT 'pg_class'::regclass, oid, 0 FROM pg_class
  UNION SELECT 'pg_class'::regclass, a.attrelid, a.attnum FROM pg_attribute a
    JOIN pg_class c ON c.oid = a.attrelid
    WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'v', 'm', 'c', 'f')
  UNION SELECT 'pg_proc'::regclass, oid, 0 FROM pg_proc
  UNION SELECT 'pg_type'::regclass, oid, 0 FROM pg_type
  UNION SELECT 'pg_am'::regclass, oid, 0 FROM pg_am
  UNION SELECT 'pg_language'::regclass, oid, 0 FROM pg_language
  UNION SELECT 'pg_authid'::regclass, oid, 0 FROM pg_roles
  UNION SELECT 'pg_database'::regclass, oid, 0 FROM pg_database WHERE datname = current_database()
  UNION SELECT 'pg_tablespace'::regclass, oid, 0 FROM pg_tablespace
  UNION SELECT 'pg_foreign_data_wrapper'::regclass, oid, 0 FROM pg_foreign_data_wrapper
  UNION SELECT 'pg_foreign_server'::regclass, oid, 0 FROM pg_foreign_server
  UNION SELECT 'pg_event_trigger'::regclass, oid, 0 FROM pg_event_trigger
  UNION SELECT 'pg_publication'::regclass, oid, 0 FROM pg_publication
  UNION SELECT 'pg_subscription'::regclass, oid, 0 FROM pg_subscription
    WHERE subdbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  UNION SELECT 'pg_largeobject_metadata'::regclass, oid, 0 FROM pg_largeobject_metadata
  UNION SELECT classid, objid, objsubid FROM pg_depend
  UNION SELECT classid, objid, 0 FROM extension_members
), details AS (
  SELECT o.*, i.type AS kind, i.identity,
    CASE WHEN o.classid = 'pg_namespace'::regclass THEN n.nspname
         WHEN o.classid = 'pg_default_acl'::regclass THEN dn.nspname
         ELSE coalesce(i.schema, cn.nspname, pn.nspname, rn.nspname) END AS schema,
    coalesce(e.extname, m.extension) AS extension, dependent.objid IS NOT NULL AS extension_dependent,
    pg_get_userbyid(coalesce(s.refobjid, c.relowner, p.proowner, t.typowner,
                            n.nspowner, e.extowner, a.defaclrole, parent.relowner)) AS owner,
    c.relkind, p.prokind, t.typtype, coalesce(am.amname, lang.lanname) AS platform_name,
    EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid
            AND d.refclassid = 'pg_type'::regclass AND d.deptype = 'i') AS automatic_type
  FROM objects o CROSS JOIN LATERAL pg_identify_object(o.classid, o.objid, o.objsubid) i
  LEFT JOIN pg_namespace n ON o.classid = 'pg_namespace'::regclass AND n.oid = o.objid
  LEFT JOIN pg_extension e ON o.classid = 'pg_extension'::regclass AND e.oid = o.objid
  LEFT JOIN extension_members m ON m.classid = o.classid AND m.objid = o.objid
  LEFT JOIN extension_dependents dependent ON dependent.classid = o.classid AND dependent.objid = o.objid
  LEFT JOIN pg_shdepend s ON s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
    AND s.classid = o.classid AND s.objid = o.objid AND s.deptype = 'o'
  LEFT JOIN pg_class c ON o.classid = 'pg_class'::regclass AND c.oid = o.objid
  LEFT JOIN pg_namespace rn ON rn.oid = c.relnamespace
  LEFT JOIN pg_proc p ON o.classid = 'pg_proc'::regclass AND p.oid = o.objid
  LEFT JOIN pg_type t ON o.classid = 'pg_type'::regclass AND t.oid = o.objid
  LEFT JOIN pg_default_acl a ON o.classid = 'pg_default_acl'::regclass AND a.oid = o.objid
  LEFT JOIN pg_namespace dn ON dn.oid = a.defaclnamespace
  LEFT JOIN pg_constraint k ON o.classid = 'pg_constraint'::regclass AND k.oid = o.objid
  LEFT JOIN pg_namespace cn ON cn.oid = k.connamespace
  LEFT JOIN pg_attrdef ad ON o.classid = 'pg_attrdef'::regclass AND ad.oid = o.objid
  LEFT JOIN pg_trigger tr ON o.classid = 'pg_trigger'::regclass AND tr.oid = o.objid
  LEFT JOIN pg_rewrite rw ON o.classid = 'pg_rewrite'::regclass AND rw.oid = o.objid
  LEFT JOIN pg_policy pol ON o.classid = 'pg_policy'::regclass AND pol.oid = o.objid
  LEFT JOIN pg_class parent ON parent.oid = coalesce(k.conrelid, ad.adrelid, tr.tgrelid, rw.ev_class, pol.polrelid)
  LEFT JOIN pg_namespace pn ON pn.oid = parent.relnamespace
  LEFT JOIN pg_am am ON o.classid = 'pg_am'::regclass AND am.oid = o.objid
  LEFT JOIN pg_language lang ON o.classid = 'pg_language'::regclass AND lang.oid = o.objid
), classified AS (
  SELECT *, CASE
    WHEN owner IS NOT NULL AND owner NOT IN (current_user, 'chronicle', 'chronicle_app',
                                            'chronicle_admin', 'chronicle_maintenance', 'pg_database_owner') THEN NULL
    WHEN extension IS NOT NULL THEN (__POLICY__::jsonb -> 'extensions' ->> extension)
    -- Auto-dependency allows user-created objects too; it is not extension membership.
    WHEN extension_dependent THEN NULL
    WHEN (__POLICY__::jsonb -> 'globals') ? classid::regclass::text
      THEN (__POLICY__::jsonb -> 'globals' ->> classid::regclass::text)
    WHEN classid IN ('pg_am'::regclass, 'pg_language'::regclass)
      THEN (__POLICY__::jsonb -> 'platform' -> classid::regclass::text ->> platform_name)
    WHEN classid IN ('pg_namespace'::regclass, 'pg_constraint'::regclass,
                    'pg_attrdef'::regclass, 'pg_trigger'::regclass, 'pg_rewrite'::regclass, 'pg_policy'::regclass)
      OR (classid = 'pg_default_acl'::regclass AND owner = current_user)
      OR (classid = 'pg_class'::regclass AND (relkind IN ('i', 'I', 'c', 't')
          OR (__POLICY__::jsonb -> 'relations') ? relkind::text))
      OR (classid = 'pg_proc'::regclass AND (__POLICY__::jsonb -> 'routines') ? prokind::text)
      OR (classid = 'pg_type'::regclass AND (automatic_type OR (__POLICY__::jsonb -> 'types') ? typtype::text))
    THEN (__POLICY__::jsonb -> 'schemas' ->> schema)
    END AS source
  FROM details
  WHERE extension IS NOT NULL OR schema IS NULL OR (schema <> 'information_schema' AND schema !~ '^pg_')
)
SELECT * FROM classified
""".replace("__POLICY__", _POLICY_SQL)
CATALOG_GATE_SQL = "DO $catalog_gate$ BEGIN IF EXISTS (" + CATALOG_SQL + """
 WHERE source IS NULL) THEN
 RAISE EXCEPTION '%', """ + _POLICY_SQL + """::jsonb -> 'messages' ->> 'unclassified';
 END IF; END $catalog_gate$;
"""
# Only the approved PG19 conversion may include the restricted archive. The V17 gate remains unchanged.
CONVERTED_CATALOG_GATE_SQL = CATALOG_GATE_SQL.replace(
    _POLICY_SQL, _catalog_policy({**SCHEMA_SOURCES, "chronicle_v17": RestoreSource.DUMP}))
LIVE_CATALOG_TABLE = "chronicle_restore_live_objects"
PRESERVED_SCHEMA_TABLE = "chronicle_preserved_schemas"
_LIVE_SOURCE_SQL = "'" + RestoreSource.LIVE.value + "'"
_LIVE_OBJECTS_SQL = "SELECT classid, objid, objsubid FROM (" + CATALOG_SQL + ") c WHERE source = " + _LIVE_SOURCE_SQL
CATALOG_CAPTURE_SQL = (CATALOG_GATE_SQL + "\nCREATE TEMP TABLE " + LIVE_CATALOG_TABLE +
                       " USING heap ON COMMIT DROP AS " + _LIVE_OBJECTS_SQL + ";")
CATALOG_VERIFY_LIVE_SQL = (CATALOG_GATE_SQL + "\nDO $live_catalog$ BEGIN IF EXISTS (WITH expected AS (" +
                         "SELECT classid, objid, objsubid FROM pg_temp." + LIVE_CATALOG_TABLE +
                         "), observed AS (" + _LIVE_OBJECTS_SQL + """
) (SELECT * FROM expected EXCEPT SELECT * FROM observed)
UNION ALL (SELECT * FROM observed EXCEPT SELECT * FROM expected)
) THEN RAISE EXCEPTION '%', """ + _POLICY_SQL + """::jsonb -> 'messages' ->> 'live_changed';
END IF; END $live_catalog$;
""")

# The same classification drives replacement: extension members and their internal
# children stay live. Identity sequences must be removed through their owning tables.
RESTORE_PREPARE_SQL = f"""
CREATE TEMP TABLE {PRESERVED_SCHEMA_TABLE} (original_name name, saved_name name) USING heap ON COMMIT DROP;
INSERT INTO {PRESERVED_SCHEMA_TABLE}
SELECT policy.name, 'chronicle_restore_saved_' || n.oid
FROM (
  SELECT key AS name FROM jsonb_each_text({_POLICY_SQL}::jsonb -> 'schemas') WHERE value = {_LIVE_SOURCE_SQL}
  UNION
  SELECT n.nspname FROM pg_namespace n JOIN pg_temp.{LIVE_CATALOG_TABLE} live
    ON live.classid = 'pg_namespace'::regclass AND live.objid = n.oid AND live.objsubid = 0
    WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
) policy LEFT JOIN pg_namespace n ON n.nspname = policy.name;
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT * FROM pg_temp.{PRESERVED_SCHEMA_TABLE} WHERE saved_name IS NOT NULL LOOP
    EXECUTE format('ALTER SCHEMA %I RENAME TO %I', r.original_name, r.saved_name);
  END LOOP;
  FOR r IN SELECT oid, nspname FROM pg_namespace
    WHERE nspname <> 'public' AND nspname <> 'information_schema' AND nspname !~ '^pg_'
      AND nspname NOT IN (SELECT saved_name FROM pg_temp.{PRESERVED_SCHEMA_TABLE} WHERE saved_name IS NOT NULL)
  LOOP
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extnamespace = r.oid) THEN
      RAISE EXCEPTION 'Cannot replace extension schema safely';
    END IF;
    EXECUTE format('DROP SCHEMA %I CASCADE', r.nspname);
  END LOOP;
  FOR r IN SELECT c.oid, format('%I.%I', n.nspname, c.relname) AS ident, c.relkind
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND ({_POLICY_SQL}::jsonb -> 'relations') ? c.relkind::text
      AND NOT EXISTS (SELECT 1 FROM pg_temp.{LIVE_CATALOG_TABLE} live
        WHERE live.classid = 'pg_class'::regclass AND live.objid = c.oid AND live.objsubid = 0)
    ORDER BY c.relkind = 'S'
  LOOP
    EXECUTE format('DROP %s IF EXISTS %s CASCADE', {_POLICY_SQL}::jsonb -> 'relations' ->> r.relkind::text, r.ident);
  END LOOP;
  FOR r IN SELECT p.oid, format('%I.%I(%s)', n.nspname, p.proname,
                               pg_get_function_identity_arguments(p.oid)) AS ident, p.prokind
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'
      AND ({_POLICY_SQL}::jsonb -> 'routines') ? p.prokind::text
      AND NOT EXISTS (SELECT 1 FROM pg_temp.{LIVE_CATALOG_TABLE} live
        WHERE live.classid = 'pg_proc'::regclass AND live.objid = p.oid AND live.objsubid = 0)
  LOOP
    EXECUTE format('DROP %s IF EXISTS %s CASCADE', {_POLICY_SQL}::jsonb -> 'routines' ->> r.prokind::text, r.ident);
  END LOOP;
  FOR r IN SELECT t.oid, format('%I.%I', n.nspname, t.typname) AS ident, t.typtype
    FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = 'public'
      AND ({_POLICY_SQL}::jsonb -> 'types') ? t.typtype::text
      AND NOT EXISTS (SELECT 1 FROM pg_depend d
        WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid AND d.deptype = 'i')
      AND NOT EXISTS (SELECT 1 FROM pg_temp.{LIVE_CATALOG_TABLE} live
        WHERE live.classid = 'pg_type'::regclass AND live.objid = t.oid AND live.objsubid = 0)
  LOOP
    EXECUTE format('DROP %s IF EXISTS %s CASCADE', {_POLICY_SQL}::jsonb -> 'types' ->> r.typtype::text, r.ident);
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
      AND NOT EXISTS (SELECT 1 FROM pg_temp.{LIVE_CATALOG_TABLE} live
        WHERE live.classid = 'pg_class'::regclass AND live.objid = c.oid AND live.objsubid = 0)) THEN
    RAISE EXCEPTION 'Application tables survived replacement';
  END IF;
END $$;
"""
RESTORE_RECOVER_SCHEMAS_SQL = f"""
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT * FROM pg_temp.{PRESERVED_SCHEMA_TABLE} LOOP
    EXECUTE format('DROP SCHEMA IF EXISTS %I CASCADE', r.original_name);
    IF r.saved_name IS NOT NULL THEN
      EXECUTE format('ALTER SCHEMA %I RENAME TO %I', r.saved_name, r.original_name);
    END IF;
  END LOOP;
  -- A V17 --no-owner dump still names its original owner in ALTER DEFAULT PRIVILEGES.
  -- Remove only the shipped defaults on the retired role. Keep object grants and
  -- let the catalog check reject any other defaults after replay.
  IF current_setting('server_version_num')::integer / 10000 = 19 AND current_user <> 'chronicle'
     AND to_regclass('public.flyway_schema_history') IS NOT NULL
     AND EXISTS (SELECT FROM pg_roles WHERE rolname = 'chronicle'
                 AND NOT rolcanlogin AND NOT rolsuper AND NOT rolbypassrls) THEN
    ALTER DEFAULT PRIVILEGES FOR ROLE chronicle IN SCHEMA public
      REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM chronicle_app;
    ALTER DEFAULT PRIVILEGES FOR ROLE chronicle IN SCHEMA public
      REVOKE USAGE, SELECT ON SEQUENCES FROM chronicle_app;
    ALTER DEFAULT PRIVILEGES FOR ROLE chronicle IN SCHEMA public
      REVOKE ALL ON TABLES FROM chronicle_admin;
    ALTER DEFAULT PRIVILEGES FOR ROLE chronicle IN SCHEMA public
      REVOKE ALL ON SEQUENCES FROM chronicle_admin;
    ALTER DEFAULT PRIVILEGES FOR ROLE chronicle IN SCHEMA public
      REVOKE EXECUTE ON FUNCTIONS FROM chronicle_app, chronicle_admin;
  END IF;
END $$;
"""


def backup_scratch_bytes(database_bytes, archive_bytes):
    return BACKUP_SCRATCH_FACTOR * max(database_bytes, archive_bytes)


def backup_marker(backups, database):
    if not database or any(c in database for c in "/\\\r\n\0"):
        raise DumpError("unsafe backup database name")
    return Path(backups) / "last" / f"{database}-verified.json"


_SCHEDULED_BACKUP_LABELS = {
    "last": r"[0-9]{8}-[0-9]{6}(?:-[1-9][0-9]*)?",
    "daily": r"[0-9]{8}(?:-[0-9a-f]{32})?",
    "weekly": r"[0-9]{6}(?:-[0-9a-f]{32})?",
    "monthly": r"[0-9]{6}(?:-[0-9a-f]{32})?",
}


def scheduled_backup_pattern(database, tier, suffix=".sql.gz"):
    """Match the complete database name and date label written by backup.sh."""
    return re.compile(re.escape(database) + "-" + _SCHEDULED_BACKUP_LABELS[tier] + re.escape(suffix))


@dataclass(frozen=True)
class VerifiedBackup:
    path: Path
    marker: dict
    uncompressed_bytes: int


BACKUP_RELEASE_PREFIX = b"-- Chronicle release: "


def backup_release_header(version):
    from .release import parse_version
    parse_version(version, "backup release")
    return BACKUP_RELEASE_PREFIX + version.encode("ascii") + b"\n"


def stamp_backup(path, version):
    """Prepend a gzip member so pg_dump bytes stay streaming and psql sees a comment."""
    from .receipts import durable_replace
    path = Path(path)
    temporary = path.with_name(path.name + '.release.partial')
    try:
        with temporary.open('xb') as output, path.open('rb') as source:
            os.chmod(temporary, 0o600)
            output.write(gzip.compress(backup_release_header(version), mtime=0))
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        durable_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def installed_backup_version(selfhost):
    """Resolve provenance at the dump producer, including source-clone operation."""
    from .envfile import read_env, value
    from .release import UPGRADE_FROM_MINIMUM
    selfhost = Path(selfhost)
    manifest = selfhost.parent / 'release-manifest.json'
    version = os.environ.get('RELEASE_VERSION')
    if not version and manifest.is_file():
        version = json.loads(manifest.read_text())['release_version']
    if not version:
        version = value(read_env(selfhost / '.env.example'), 'RELEASE_VERSION')
    return UPGRADE_FROM_MINIMUM + '+development' if version in ('development', '') else version


def stamp_installed_backup(path, selfhost):
    stamp_backup(path, installed_backup_version(selfhost))


def require_restore_version(path, current):
    from .release import FRESH_INSTALL_REQUIRED, UPGRADE_FROM_MINIMUM, parse_version
    with gzip.open(path, 'rb') as stream:
        header = stream.readline()
    if not header.startswith(BACKUP_RELEASE_PREFIX):
        # Every post-reset producer stamps its release.
        raise DumpError('restore.dump-too-old', version=current, detail=FRESH_INSTALL_REQUIRED)
    version = header[len(BACKUP_RELEASE_PREFIX):].decode('ascii').strip()
    if parse_version(version, path) < parse_version(UPGRADE_FROM_MINIMUM, 'reset floor'):
        raise DumpError('restore.dump-too-old', version=current, detail=FRESH_INSTALL_REQUIRED)
    if parse_version(version, path) > parse_version(current, 'restore target'):
        raise DumpError('restore.dump-newer', version=version,
                        detail='backup comes from a newer release; restore into that release or a newer one')


def publish_backup(path, database, source, *, pending=None):
    path = Path(path)
    stamp_installed_backup(pending or path, Path(__file__).resolve().parents[1])
    if pending is not None:
        os.replace(pending, path)
    marker = backup_marker(path.parent.parent, database)
    temporary = marker.with_name(marker.name + ".partial")
    try:
        with temporary.open("w") as output:
            os.chmod(temporary, 0o600)
            json.dump(dict(source, database=database, file=path.name, sha256=file_sha256(path), verified_at=time.time(), uncompressed_bytes=validate_dump(path)), output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, marker)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def tell(message_id, **fields):
    from .ui import tell as show_on_stderr
    show_on_stderr(message_id, **fields)


def retention_time(backups, *, new_dumps=()):
    """Return conservative pruning time, proven elapsed time since a clock break, and the tier suffix."""
    import errno
    import subprocess
    import uuid
    from .receipts import write_json
    root = Path(backups)
    path = root / ".backup-retention-clock.json"
    try:
        if sys.platform == "darwin":
            boot = subprocess.check_output(["sysctl", "-n", "kern.bootsessionuuid"], text=True).strip()
            uptime = time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        else:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            uptime = time.clock_gettime(time.CLOCK_BOOTTIME)
        wall = time.time()
        try:
            previous = json.loads(path.read_text())
        except FileNotFoundError:
            previous = None
        suffix, elapsed, prune_wall = "-", -1, wall
        continuity_checked = False
        if previous is None:
            # On upgrade an old dump's mtime may already be a year behind the host.
            tiers = (root / name for name in ("last", "daily", "weekly", "monthly", "secret-rotation"))
            if any(root.glob("*.sql.gz")) or any(path not in new_dumps for tier in tiers for path in tier.glob("*.sql.gz")):
                elapsed, suffix = 0, uuid.uuid4().hex
                tell("restore.retention-new-record")
        else:
            if (not isinstance(previous, dict) or not isinstance(previous.get("boot"), str)
                    or not all(type(previous.get(k)) in (int, float) and math.isfinite(previous[k])
                               for k in ("wall", "uptime", "elapsed"))
                    or not isinstance(previous.get("suffix"), str)
                    or not re.fullmatch(r"-|[0-9a-f]{32}", previous["suffix"])):
                raise ValueError("invalid backup retention clock record")
            # Not .get(key, default): with an Any default mypy types that as "Any | None".
            prior_prune_wall = previous["prune_wall"] if "prune_wall" in previous else previous["wall"]
            if (type(prior_prune_wall) not in (int, float) or not math.isfinite(prior_prune_wall)
                    or prior_prune_wall > previous["wall"] or previous["uptime"] < 0
                    or (previous["suffix"] == "-" and previous["elapsed"] != -1)
                    or (previous["suffix"] != "-" and previous["elapsed"] < 0)):
                raise ValueError("invalid backup retention clock record")
            same_boot = boot == previous["boot"]
            interval = uptime - previous["uptime"] if same_boot else uptime
            if interval < 0:
                raise ValueError("backup retention uptime moved backwards")
            gap = wall - previous["wall"] - interval
            if gap < -300 or (same_boot and gap > 300):
                elapsed, suffix = 0, uuid.uuid4().hex
                tell("restore.retention-clock-jump", detail="host clock discontinuity of {:.0f} seconds".format(gap))
            else:
                # A reboot gives no proof of the wall gap before this boot. Small wall adjustments
                # within the tolerance cannot advance pruning any faster than the elapsed clock.
                prune_wall = min(wall, prior_prune_wall + interval)
                continuity_checked = same_boot
                suffix = previous["suffix"]
                if suffix != "-":
                    elapsed = previous["elapsed"] + interval
        try:
            write_json(path, dict(boot=boot, wall=wall, uptime=uptime, suffix=suffix,
                                  elapsed=elapsed, prune_wall=prune_wall))
        except OSError as error:
            if not continuity_checked or error.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            tell("restore.retention-record-not-written", detail=str(error))
        return prune_wall, elapsed, suffix
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        tell("restore.retention-paused", detail="cannot verify the host clock: {}".format(error))
        return None


def backup_max_age_seconds(schedule):
    """Age at which the newest verified backup is overdue under BACKUP_SCHEDULE: the longest gap
    go-cron leaves between runs plus BACKUP_OVERDUE_MARGIN_SECONDS. Verification, doctor and the
    monitoring alert all read it, so a schedule go-cron runs never fails them early."""
    schedule = schedule or DEFAULT_BACKUP_SCHEDULE
    try:
        return cron.longest_gap_seconds(schedule) + BACKUP_OVERDUE_MARGIN_SECONDS
    except ValueError as error:
        raise ValueError(f"BACKUP_SCHEDULE is not a schedule the backup sidecar can run: {error} "
                         f"(received '{schedule}'; use a cron line such as 0 3 * * *, @daily or @every 6h)") from None


def enrolled_backup_identity(backups):
    from .database_identity import SYSTEM_ID, recorded
    identity = recorded(os.environ.get("CHRONICLE_OPS_STATE", Path(backups).parent))
    if not identity or not re.fullmatch(SYSTEM_ID, identity):
        raise DumpError("missing enrolled PostgreSQL cluster identity")
    return identity


def backup_verify_timeout(raw):
    limit = raw or "3600"
    if not re.fullmatch("[1-9][0-9]{0,8}", limit):
        raise DumpError("invalid BACKUP_VERIFY_TIMEOUT_SECONDS")
    return int(limit)


def validate_backup_dump(path, expected=None):
    # Bound full digest and gzip reads in verify, doctor and the operational probe.
    def expired(_signum, _frame):
        raise DumpError("backup validation timed out")

    limit = backup_verify_timeout(os.environ.get("BACKUP_VERIFY_TIMEOUT_SECONDS"))
    handler = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, limit)
        return validate_dump(path, expected)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, handler)


def verified_backup(backups, database, schedule, *, require_fresh=True, expected_system_identifier=None):
    marker = backup_marker(backups, database)
    data = json.loads(marker.read_text())
    if not isinstance(data, dict) or data.get("database") != database:
        raise DumpError("verified backup belongs to another database or is stale")
    if expected_system_identifier is not None and data.get("system_identifier") != expected_system_identifier:
        raise DumpError("verified backup has missing or mismatched PostgreSQL cluster identity")
    if require_fresh and not 0 <= time.time() - data["verified_at"] <= backup_max_age_seconds(schedule):
        raise DumpError("verified backup belongs to another database or is stale")
    name = data["file"]
    if Path(name).name != name or not name.startswith(database + "-") or not name.endswith(".sql.gz"):
        raise DumpError("invalid verified backup path")
    path = marker.parent / name
    size = validate_backup_dump(path, data["sha256"])
    if size != data["uncompressed_bytes"]:
        raise DumpError("verified backup size does not match its marker")
    return VerifiedBackup(path, data, size)


def file_identity(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def cached_verified_backup(backups, database, cache, schedule):
    from .receipts import write_json
    expected = enrolled_backup_identity(backups)
    marker_text = backup_marker(backups, database).read_text()
    data = json.loads(marker_text)
    if not isinstance(data, dict) or data.get("database") != database or data.get("system_identifier") != expected:
        raise DumpError("verified backup does not match the enrolled PostgreSQL cluster and database")
    cache = Path(cache)
    try:
        previous = json.loads(cache.read_text())
        path = Path(previous['path'])
        unchanged = (previous['marker'] == marker_text and path == Path(backups) / "last" / data['file']
                     and previous['identity'] == file_identity(path))
    except (OSError, ValueError, KeyError, TypeError):
        unchanged = False
    if unchanged:
        if not 0 <= time.time() - data['verified_at'] <= backup_max_age_seconds(schedule):
            raise DumpError('stale verified backup')
        return VerifiedBackup(path, data, data['uncompressed_bytes'])
    backup = verified_backup(backups, database, schedule, expected_system_identifier=expected)
    write_json(cache, dict(path=str(backup.path), marker=marker_text, identity=file_identity(backup.path)))
    return backup


class DumpError(ValueError):
    """A backup file the restore refuses. message is an operator message id (chronicle_ops/text/restore.py),
    which the restore screens show; str() stays the technical detail, which verify and the backup image's
    self-check print in their own lines."""

    def __init__(self, message, **fields):
        from .ui import is_message
        self.message_id = message if is_message(message) else None
        self.fields = fields
        super().__init__(fields.get("detail", message) if self.message_id else message)


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class DumpSqlLexer:
    quote: str = ""
    comment: int = 0  # PostgreSQL block comments nest.
    failed: bool = False

    def code(self, line):
        code, i = "", 0
        while i < len(line):
            c, nextc = line[i], line[i + 1:i + 2]
            if self.comment:
                if c == "*" and nextc == "/":
                    self.comment -= 1
                    i += 1
                elif c == "/" and nextc == "*":
                    self.comment += 1
                    i += 1
            elif self.quote in ("single", "double"):
                mark = "'" if self.quote == "single" else '"'
                if c == mark:
                    if nextc == mark:
                        i += 1
                    else:
                        self.quote = ""
                # A backslash escapes the quote only in E'' strings or with standard_conforming_strings
                # off, which a dump could switch. pg_dump's DDL has none, so refuse rather than guess.
                elif self.quote == "single" and c == "\\":
                    self.failed = True
            elif self.quote:
                if line[i:i + len(self.quote)] == self.quote:
                    i += len(self.quote) - 1
                    self.quote = ""
            elif c == "-" and nextc == "-":
                break
            elif c == "/" and nextc == "*":
                self.comment = 1
                code += " "  # A comment separates tokens, as whitespace does.
                i += 1
            elif c in ("'", '"'):
                self.quote = "single" if c == "'" else "double"
            elif c == "$" and (tag := re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", line[i:])):
                # psql reads foo$tag$ as one identifier; pg_dump quotes identifiers containing $.
                self.failed |= i > 0 and bool(re.match(r"[A-Za-z0-9_$\x80-\xff]", line[i - 1]))
                self.quote = tag[0]
                i += len(self.quote) - 1
            else:
                code += c
            i += 1
        return code


# Allowlist of the statements pg_dump emits for Chronicle's schema, matched on lexer-stripped
# code (quoted text removed, whitespace collapsed, upper case). Anything else is refused,
# including role, system, large-object and transaction-control statements and any extension
# other than the two the schema uses (pg_tde for encryption at rest, pgcrypto from V1).
_IDENT = r'(?:[a-z_][a-z0-9_$]*|"(?:[^"]|"")+")'
_DUMP_STATEMENT = re.compile(r"""
    SET\ (STATEMENT_TIMEOUT|LOCK_TIMEOUT|IDLE_IN_TRANSACTION_SESSION_TIMEOUT|TRANSACTION_TIMEOUT
         |CHECK_FUNCTION_BODIES|XMLOPTION|CLIENT_MIN_MESSAGES|ROW_SECURITY|DEFAULT_TABLESPACE
         |DEFAULT_TABLE_ACCESS_METHOD)\ =(\ [A-Z0-9_]+)?
  | SET\ STANDARD_CONFORMING_STRINGS\ =\ ON
  | CREATE\ EXTENSION\ IF\ NOT\ EXISTS\ (PG_TDE|PGCRYPTO)\ WITH\ SCHEMA\ PUBLIC
  | CREATE\ (UNLOGGED\ TABLE|TABLE|SEQUENCE|(UNIQUE\ )?INDEX|VIEW|MATERIALIZED\ VIEW|FUNCTION|PROCEDURE|AGGREGATE
            |(CONSTRAINT\ )?TRIGGER|POLICY|TYPE|DOMAIN|SCHEMA)\ .*
  | ALTER\ (TABLE|SEQUENCE|FUNCTION|PROCEDURE|AGGREGATE|TYPE|DOMAIN|VIEW|MATERIALIZED\ VIEW|INDEX|SCHEMA|POLICY
           |TRIGGER|DEFAULT\ PRIVILEGES)\ .*
  | (GRANT|REVOKE)\ .*\bON\b.*
  | COMMENT\ ON\ .*
  | REFRESH\ MATERIALIZED\ VIEW\ .*
""", re.X)
# Statements whose quoted arguments decide their effect are matched on the raw text instead.
_DUMP_LITERAL_STATEMENT = re.compile(r"SET client_encoding = '[A-Z0-9_]+'"
                                     r"|SELECT pg_catalog\.set_config\('search_path', '', false\)"
                                     r"|SELECT pg_catalog\.setval\('(?:[^']|'')+', -?[0-9]+, (?:true|false)\)")
_DUMP_COPY = re.compile(rf"COPY {_IDENT}\.{_IDENT} \({_IDENT}(?:, {_IDENT})*\) FROM stdin;")
# Server-side file, network and large-object access has no place in a schema dump, including
# inside function bodies that a CHECK, DEFAULT or index expression could run during the restore.
# Known limit: a name scan; plpgsql dynamic SQL that assembles these names at run time evades it.
_DUMP_SERVER_ACCESS = re.compile(r"\b(lo_import|lo_export|pg_read_file|pg_read_binary_file|pg_ls_\w*dir|"
                                 r"pg_stat_file|pg_file_\w+|dblink\w*|copy|program)\b|\bu&[\"']", re.I)


def safe_dump(lines):
    restricted = finished = copying = header = failed = complete = False
    lexer = DumpSqlLexer()
    token = code_statement = raw_statement = ""
    for raw in lines:
        line = raw.decode("latin1").rstrip("\n")
        # pg_dump writes neither NUL nor CR (COPY escapes both). psql drops a line's text after
        # NUL and ends a -- comment at CR, so either would split what psql runs from what we lex.
        failed |= "\0" in line or "\r" in line
        if copying:
            if line == "\\.":
                copying = False
            continue
        match = None if lexer.quote or lexer.comment else re.fullmatch(r"\\restrict ([A-Za-z0-9]+)", line)
        if match:
            failed |= restricted or finished
            restricted, token = True, match[1]
            continue
        match = None if lexer.quote or lexer.comment else re.fullmatch(r"\\unrestrict ([A-Za-z0-9]+)", line)
        if match:
            failed |= not restricted or finished or match[1] != token
            finished = True
            continue
        if not lexer.quote and not lexer.comment and re.match(r"\s*\\", line, re.ASCII):
            failed = True
            continue
        if not lexer.quote and not lexer.comment:
            if line == "-- PostgreSQL database dump":
                failed |= header or restricted or finished
                header = True
                continue
            if line == COMPLETE.decode("ascii"):
                failed |= complete or not header or not restricted
                complete = True
                continue
            if re.fullmatch(r"\s*(--.*)?", line, re.ASCII):
                continue
        failed |= complete
        failed |= not restricted or finished
        if not (lexer.quote or lexer.comment or code_statement.strip()) and _DUMP_COPY.fullmatch(line):
            copying = True
            continue
        failed |= bool(_DUMP_SERVER_ACCESS.search(line))
        code = lexer.code(line)
        # pg_dump quotes every identifier that is not plain ASCII, so unquoted high-bit bytes (which
        # psql reads as identifier or dollar-tag characters) are not its output.
        failed |= "\\" in code or bool(re.search(r"[\x80-\xff]", code))
        # psql runs a statement at each unquoted semicolon; classify every complete statement.
        code_statement += code + " "
        raw_statement += line + "\n"
        while ";" in code_statement:
            statement, code_statement = code_statement.split(";", 1)
            normalized = " ".join(statement.split()).upper()
            failed |= not (_DUMP_STATEMENT.fullmatch(normalized)
                           or _DUMP_LITERAL_STATEMENT.fullmatch(raw_statement.strip().rstrip(";")))
            raw_statement = ""
    return not (failed or code_statement.strip() or not header or not restricted or not finished or not complete
                or copying or lexer.quote or lexer.comment or lexer.failed)


def canonical_digest(text):
    digest = text.lower()
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("requires a 64-character hexadecimal SHA-256 digest")
    return digest


def validate_dump(path, expected=None):
    if expected is not None:
        try:
            expected = canonical_digest(expected)
        except ValueError as error:
            raise DumpError("restore.digest-mismatch", detail=str(error)) from None
        if file_sha256(path) != expected:
            raise DumpError("restore.digest-mismatch", detail="provenance digest mismatch")
    try:
        with gzip.open(path, "rb") as stream:
            safe = safe_dump(stream)  # Read to EOF so gzip checks the CRC and trailer too.
            size = stream.tell()
    except (OSError, EOFError, zlib.error):
        raise DumpError("restore.dump-incomplete",
                        detail="failed gzip integrity verification (truncated or corrupt)") from None
    if not safe:
        raise DumpError("restore.dump-not-chronicle", detail="lacks safe pg_dump restricted framing or contains "
                        "executable commands or lacks the final PostgreSQL database dump complete marker")

    return size


if __name__ == "__main__":
    try:
        outputs = {"--dump-excludes": "\n".join(DUMP_EXCLUDE_OPTIONS),
                   "--preserved-schemas": json.dumps(PRESERVED_SCHEMAS),
                   "--session-cutoff": SESSION_CUTOFF_SQL,
                   "--catalog-gate": CATALOG_GATE_SQL, "--capture-catalog": CATALOG_CAPTURE_SQL,
                   "--verify-live-catalog": CATALOG_VERIFY_LIVE_SQL,
                   "--prepare-restore": RESTORE_PREPARE_SQL, "--recover-schemas": RESTORE_RECOVER_SCHEMAS_SQL,
                   "--restore-extensions": RESTORE_EXTENSIONS_SQL}
        if len(sys.argv) == 2 and sys.argv[1] in outputs:
            print(outputs[sys.argv[1]])
        elif sys.argv[1] == "--stamp":
            stamp_backup(sys.argv[3], sys.argv[2])
        elif sys.argv[1] == "--stamp-installed":
            stamp_installed_backup(sys.argv[2], sys.argv[3])
        else:
            validate_dump(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
    except (OSError, DumpError) as error:
        from .ui import render
        if isinstance(error, DumpError) and error.message_id:
            fields = dict(error.fields)
            fields.setdefault("file", sys.argv[1] if len(sys.argv) > 1 else "")
            fields.setdefault("backups", "/backups")
            render(error.message_id, sys.stderr, **fields)
        else:
            render("general.stopped", sys.stderr, detail=str(error))
        sys.exit(EXIT_REJECTED_BEFORE_MUTATION)
