#!/usr/bin/env bash
# Enable encryption at rest (Percona pg_tde) and keep it enabled.
#
# Called by `./chronicle up` on every start, not just the first one, because it has to be
# idempotent anyway and because Flyway keeps adding tables. Running it every time is what
# stops the production failure mode where init-db-encryption.sh runs only at database
# initialisation and every table added by a later migration silently stays unencrypted.
#
# WHAT THIS PROTECTS, AND WHAT IT DOES NOT
#   Protects encrypted table files copied without their separate keyring.
#   Fresh PG19 images set up a separate WAL key during initdb.
#   Use encrypted backing storage for the database volume.
#   Does not protect: anyone with root on this running box. The key is on the box by
#             design -- that is the price of not having a passphrase that can be lost.
#
# ON BEING LOCKED OUT
#   Losing the keyring is unrecoverable. Verified directly: delete the keyring file,
#   restart, and the server answers
#       ERROR: key "..." not found in key provider "..."
#   and pg_dump cannot rescue it either. The protection against that is NOT a second copy
#   of the key -- it is the plain-SQL dumps in ./backups, which are written through the
#   running server and therefore contain no encryption at all. A dump taken while the key
#   was alive needs no old keyring. Recover with `./chronicle restore`, which prepares the
#   required extensions and replays with ON_ERROR_STOP. Raw replay into stock Postgres can
#   miss tables and functions even when some row counts match.
#
#   That is why `./chronicle up` refuses to enable encryption when backups are disabled.

set -euo pipefail

# Shared with db-init.sh. Restore supplies the journaled cluster ID. Use the same
# session for its check and each operation, including queries that guide a write.
psql_run() {
  local -a guard=()
  if [[ "${CHRONICLE_RESTORE_TARGET+x}" ]]; then
    [[ "$CHRONICLE_RESTORE_TARGET" =~ ^[1-9][0-9]{0,19}$ ]] || {
      echo "Invalid restore target for database initialization" >&2
      return 1
    }
    guard=(-c "DO \$\$ BEGIN
      IF (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) IS DISTINCT FROM '$CHRONICLE_RESTORE_TARGET'
      THEN RAISE EXCEPTION 'restore target changed'; END IF;
    END \$\$;")
  fi
  PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD must be set}" psql -Xq -v ON_ERROR_STOP=1 \
    -h "${POSTGRES_HOST:-postgres}" -p "${POSTGRES_PORT:-5432}" \
    -U "${POSTGRES_USER:-chronicle_owner}" -d "${POSTGRES_DB:-chronicle}" "${guard[@]}" "$@"
}
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then return 0; fi

KEYRING_DIR="/var/lib/postgresql/tde-keyring"
KEYRING_FILE="${KEYRING_DIR}/chronicle-keyring.per"
PROVIDER="chronicle_keyring"
KEY_NAME="chronicle_key"

database_tde_sql() {
  local POSTGRES_DB="$1" purpose="${2:-initializer}" temporary="" evidence_schema=chronicle_secret_generation
  case "$purpose" in
    initializer) echo "CREATE SCHEMA IF NOT EXISTS ${evidence_schema};" ;;
    restore-check) temporary=TEMP; evidence_schema=pg_temp ;;
    *) echo 'unknown TDE bootstrap purpose' >&2; return 1 ;;
  esac
  echo "CREATE EXTENSION IF NOT EXISTS pg_tde;"

  # A restored database can carry an older extension version.
  echo "ALTER EXTENSION pg_tde UPDATE;"

  # The provider and bootstrap key are created only when no principal key is active. An online
  # rotation deliberately gives the active key a timestamped name; forcing KEY_NAME on every
  # db-init run would silently undo that rotation after the next `down`/`up` or release upgrade.
  cat <<SQL
-- Key creation date, read by ./chronicle doctor for the key's age until its first rotation receipt.
CREATE ${temporary} TABLE IF NOT EXISTS ${evidence_schema}.chronicle_generated_key (
  key_name text PRIMARY KEY, generated_at timestamptz NOT NULL
) USING heap;
-- pg_tde_list_all_database_key_providers() returns (id, name, type, options): the column
-- is "name", not "provider_name".
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_tde_list_all_database_key_providers()
                 WHERE name = '${PROVIDER}') THEN
    PERFORM pg_tde_add_database_key_provider_file('${PROVIDER}', '${KEYRING_FILE}');
    RAISE NOTICE 'created key provider ${PROVIDER}';
  END IF;
END
\$\$;

-- A restored database may need to adopt an existing keyring key. Only successful
-- key creation records evidence; adoption must not invent a generation date.
DO \$\$
BEGIN
  IF (SELECT key_name FROM pg_tde_key_info()) IS NULL THEN
    BEGIN
      PERFORM pg_tde_create_key_using_database_key_provider('${KEY_NAME}', '${PROVIDER}');
      INSERT INTO ${evidence_schema}.chronicle_generated_key VALUES ('${KEY_NAME}', clock_timestamp())
        ON CONFLICT (key_name) DO UPDATE SET generated_at = EXCLUDED.generated_at;
      RAISE NOTICE 'created principal key ${KEY_NAME}';
    EXCEPTION WHEN OTHERS THEN
      -- Narrow on purpose: only "it is already there" is survivable. A missing provider or
      -- an unreadable keyring file must still stop the deployment.
      IF SQLERRM NOT LIKE '%already exists%' THEN
        RAISE;
      END IF;
      RAISE NOTICE 'adopting principal key ${KEY_NAME} already present in ${PROVIDER}';
    END;
    PERFORM pg_tde_set_key_using_database_key_provider('${KEY_NAME}', '${PROVIDER}');
    RAISE NOTICE 'set principal key ${KEY_NAME}';
  ELSE
    RAISE NOTICE 'preserving the active principal key selected by the database';
  END IF;
END
\$\$;

-- Rewriting an unchanged default breaks the xmin pairing with the replacement grant.
SELECT NOT EXISTS (
  SELECT FROM pg_catalog.pg_db_role_setting s JOIN pg_catalog.pg_database d ON d.oid = s.setdatabase
  WHERE d.datname = current_database() AND s.setrole = 0
    AND 'default_table_access_method=tde_heap' = ANY(s.setconfig)
) AS needs_tde_default \gset
\if :needs_tde_default
ALTER DATABASE "${POSTGRES_DB}" SET default_table_access_method = 'tde_heap';
\endif
SQL
}

# Reuse exactly this database bootstrap for the backup scratch restore.
if [[ "${1:-}" == --database-sql ]]; then
  database_tde_sql "${2:?database name is required}" restore-check
  exit 0
fi

# Runs INSIDE the db-init service, not on the host, so that `docker compose up -d` performs
# encryption setup with no wrapper script and no access to the Docker socket. It reaches
# Postgres over the compose network and prepares the keyring through the same
# postgres_tde_keyring volume, mounted here as well.
POSTGRES_DB="${POSTGRES_DB:-chronicle}"

psql_q() { psql_run -Atc "$1"; }

# A restore already verified PostgreSQL is running. Refuse a wrong target before
# touching its keyring. Ordinary startup can briefly race server readiness.
if [[ "${CHRONICLE_RESTORE_TARGET+x}" ]]; then
  psql_q 'SELECT 1' >/dev/null
else
  for _ in $(seq 1 30); do
    psql_q 'SELECT 1' >/dev/null 2>&1 && break
    sleep 2
  done
fi

# Docker creates the keyring volume owned by root, but the server runs as uid 26 (postgres)
# and cannot create the keyring file inside a root-owned directory. This container runs as
# root with CHOWN, so it hands the directory over before pg_tde is asked to write a key.
# 26:26 rather than the name: this image resolves `postgres` to the same uid, but the
# numeric form cannot be wrong if that ever changes.
if ! mkdir -p "$KEYRING_DIR" || ! chown 26:26 "$KEYRING_DIR" || ! chmod 700 "$KEYRING_DIR"; then
  echo "could not prepare $KEYRING_DIR" >&2
  exit 1
fi

database_tde_sql "$POSTGRES_DB" | psql_run -f -

# Convert anything still on plain heap. ALTER TABLE ... SET ACCESS METHOD rewrites the
# table, so this is the expensive step on first run and a no-op on every run after.
pending=$(psql_q "
  SELECT count(*) FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_am a        ON a.oid = c.relam
  WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname <> 'tde_heap';")

if [[ "$pending" -gt 0 ]]; then
  echo "  encrypting ${pending} table(s) — this rewrites them, so first run takes a while"
  psql_run -f - >/dev/null <<'SQL'
DO $$
DECLARE t text;
BEGIN
  FOR t IN
    SELECT c.relname FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
      JOIN pg_am a        ON a.oid = c.relam
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname <> 'tde_heap'
  LOOP
    EXECUTE format('ALTER TABLE public.%I SET ACCESS METHOD tde_heap', t);
  END LOOP;
END
$$;
SQL
fi

enc=$(psql_q "
  SELECT count(*) FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_am a        ON a.oid = c.relam
  WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname = 'tde_heap';")
plain=$(psql_q "
  SELECT count(*) FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_am a        ON a.oid = c.relam
  WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname <> 'tde_heap';")

echo "  encryption at rest: ${enc} table(s) encrypted, ${plain} on plain heap"
[[ "$plain" -eq 0 ]] || { echo "  WARNING: ${plain} table(s) could not be converted" >&2; exit 1; }
