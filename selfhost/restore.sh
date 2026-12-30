#!/usr/bin/env bash
# Restore a dump over an EXISTING database, run as a one-shot compose service so the whole
# procedure is owned by `./chronicle restore` rather than a hand-assembled psql pipeline.
#
# Why this exists rather than the operator piping a dump into psql: piping a dump into a
# database that already has the schema does not fail, it CORRUPTS. Every CREATE fails with
# "already exists" and is skipped, and then each COPY appends its rows into the table that is
# already there. Tables with a primary key reject the duplicates -- noisily, but harmlessly.
# Tables WITHOUT one silently end up with every row twice. `audit` is such a table, so the
# compliance trail is precisely what doubles. psql still exits 0 through all of it, so the
# operator is told the restore succeeded. Measured on a real bundle dump: 568 errors,
# exit code 0, audit 216 rows -> 432.
#
# Schema replacement and its postconditions share one transaction with ON_ERROR_STOP so a
# rejected restore rolls back to the live data.
#
#   ./chronicle restore --trusted-sha256=REVIEWED_SHA256 /backups/path/to/dump.sql.gz
#
# The CLI stops the backend, dashboard proxy, database-initialization job, and backup
# sidecar before invoking this one-shot service. It holds a state-directory operation lock
# against upgrade and secret rotation, verifies that the writers really stopped, and starts
# the stack only after this script succeeds. db-init then re-encrypts anything that arrived
# on plain heap (a dump from an unencrypted instance restores as unencrypted tables;
# init-tde.sh fixes that).

set -euo pipefail
umask 077

# Operator lines in the plain style of chronicle_ops/ui.py (this script runs in the restore container):
# ✔ ok, ✖ problem, ▲ warning, • note, with an optional "Details:" line for the technical cause.
# Colour only when the stream is a terminal, NO_COLOR is unset and TERM is not dumb.
style_on() { [[ -t "$1" && -z "${NO_COLOR:-}" && "${TERM:-}" != dumb ]]; }
operator_line() { # fd symbol colour text [detail]
  local on="" off="" dim=""
  if style_on "$1"; then on="$3"; off=$'\033[0m'; dim=$'\033[2m'; fi
  printf '  %s%s%s %s\n' "$on" "$2" "$off" "$4" >&"$1"
  if [[ -n "${5:-}" ]]; then printf '    %sDetails: %s%s\n' "$dim" "$5" "$off" >&"$1"; fi
  return 0
}
ok()     { operator_line 1 "✔" $'\033[1;38;5;28m' "$@"; }
bad()    { operator_line 2 "✖" $'\033[1;31m' "$@"; }
warn()   { operator_line 2 "▲" $'\033[1;38;5;208m' "$@"; }
note()   { operator_line 1 "•" "" "$@"; }
advise() { printf '    %s\n' "$1" >&2; }
command_line() { # a command on its own line, never wrapped
  if style_on 2; then printf '       \033[1;96;48;5;235m%s\033[0m\n' "$1" >&2; else printf '       %s\n' "$1" >&2; fi
}

# The database password arrives as a file from secrets-init (secret-files.sh).
if [[ -n "${CHRONICLE_SECRETS_DIR:-}" ]]; then
  source "$(dirname "${BASH_SOURCE[0]}")/secret-files.sh"
  load_secret_files "$CHRONICLE_SECRETS_DIR" POSTGRES_PASSWORD:postgres-password
fi

if [[ "${CHRONICLE_RESTORE_ORCHESTRATED:-}" != true ]]; then
  bad "Chronicle runs this restore only through the chronicle restore command." \
    "direct restore-service execution is disabled because application writers may still be running"
  advise "Run the restore with this command instead:"
  command_line "chronicle restore --trusted-sha256=YOUR_CODE /backups/daily/FILE_NAME"
  exit 1
fi
unset CHRONICLE_RESTORE_ORCHESTRATED
[[ "${CHRONICLE_RESTORE_TARGET:-}" =~ ^[1-9][0-9]{0,19}$ ]] || {
  bad "Chronicle could not verify which data store to restore." "missing verified restore target"
  exit 1
}

BACKUPS_DIR="${BACKUPS_DIR:-/backups}"
DEFAULT_DUMP="${BACKUPS_DIR}/last/chronicle-latest.sql.gz"
RESTORE_FILE="${RESTORE_FILE:-$DEFAULT_DUMP}"

connection=(-h "${POSTGRES_HOST:-postgres}" -p "${POSTGRES_PORT:-5432}" -U "$POSTGRES_USER" -d "$POSTGRES_DB")

# Every session starts a checked transaction. Writers must explicitly commit, so EOF
# during dump replay still rolls back. Use -f - for stdin after the initial -c.
psql_q() {
  PGPASSWORD="$POSTGRES_PASSWORD" psql "${connection[@]}" -X -v ON_ERROR_STOP=1 -tAq \
    -c "BEGIN; DO \$\$ BEGIN
      IF (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) IS DISTINCT FROM '$CHRONICLE_RESTORE_TARGET'
      THEN RAISE EXCEPTION 'restore target changed'; END IF;
    END \$\$;" "$@"
}

# pg_dump opens its own connection. Pin the checked server's TCP address and require
# its exported snapshot to stay available until pg_dump has read it.
dump_target() {
  local exporter address snapshot status=1
  coproc { psql_q -c 'SELECT pg_catalog.inet_server_addr(), pg_catalog.pg_export_snapshot()' -f -; }
  exporter=$COPROC_PID
  IFS='|' read -r address snapshot <&"${COPROC[0]}" || return 1
  if [[ "$address" =~ ^[0-9A-Fa-f:.]+$ && "$snapshot" =~ ^[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+$ ]] &&
     PGHOSTADDR="$address" PGPASSWORD="$POSTGRES_PASSWORD" pg_dump "${connection[@]}" \
       --no-owner --snapshot="$snapshot" "$@" 2>/dev/null; then
    status=0
  fi
  printf 'ROLLBACK;\n\\q\n' >&"${COPROC[1]}" && wait "$exporter" && return "$status"
}

verify_restore_dump() {
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/selfhost python3 -m chronicle_ops.dump "$@"
}

RESTORE_SQL_DIR="$(dirname "${BASH_SOURCE[0]}")"
EXIT_REJECTED_BEFORE_MUTATION=$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/selfhost python3 -c \
  'from chronicle_ops.dump import EXIT_REJECTED_BEFORE_MUTATION; print(EXIT_REJECTED_BEFORE_MUTATION)')

required_sql() {
  local path="$RESTORE_SQL_DIR/$1" sql
  if [[ ! -f "$path" || -L "$path" ]] || ! sql=$(cat "$path") || [[ ! "$sql" =~ [^[:space:]] ]]; then
    bad "Chronicle could not read a file needed for the restore." "required restore SQL is missing, empty or unreadable: $path"
    return "$EXIT_REJECTED_BEFORE_MUTATION"
  fi
  printf '%s\n' "$sql"
}

# Read before any mutation so a missing file fails here. The backend reconciler runs the same
# containment files (chronicle-server processResources), so both runtimes share one contract.
CHECKPOINT_CAPTURE_SQL=$(required_sql restore-checkpoint-capture.sql)
CHECKPOINT_VERIFY_SQL=$(required_sql restore-checkpoint-verify.sql)
WITHDRAWAL_CONTAINMENT_SQL=$(required_sql restore-withdrawal-containment.sql)
RESTRICTIONS_CONTAINMENT_SQL=$(required_sql restore-restrictions-containment.sql)
RESTRICTIONS_VERIFICATION_SQL=$(required_sql restore-restrictions-verify.sql)
TOKEN_KEY_CONTINUITY_SQL=$(required_sql restore-token-key-continuity.sql)
RESTORE_CONTINUITY_CONTRACT_VERSION=$(cat "$RESTORE_SQL_DIR/restore-continuity.version")
readonly RESTORE_CONTINUITY_CONTRACT_VERSION
[[ "$RESTORE_CONTINUITY_CONTRACT_VERSION" =~ ^[1-9][0-9]*$ ]] || {
  bad "Chronicle could not check the version of the withdrawal record." "invalid restore-continuity.version"
  exit "$EXIT_REJECTED_BEFORE_MUTATION"
}
DATABASE_PRIVILEGES_SQL=$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/selfhost python3 -c \
  'from chronicle_ops.verify import DATABASE_PRIVILEGES_SQL; print(DATABASE_PRIVILEGES_SQL)')
EXIT_RESTORE_TRANSACTION_ROLLED_BACK=$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/selfhost python3 -c \
  'from chronicle_ops.dump import EXIT_RESTORE_TRANSACTION_ROLLED_BACK; print(EXIT_RESTORE_TRANSACTION_ROLLED_BACK)')
DUMP_SCHEMA_EXCLUDES=$(verify_restore_dump --dump-excludes)
mapfile -t DUMP_SCHEMA_OPTIONS <<<"$DUMP_SCHEMA_EXCLUDES"
CATALOG_GATE_SQL=$(verify_restore_dump --catalog-gate)
CATALOG_CAPTURE_SQL=$(verify_restore_dump --capture-catalog)
CATALOG_VERIFY_LIVE_SQL=$(verify_restore_dump --verify-live-catalog)
RESTORE_PREPARE_SQL=$(verify_restore_dump --prepare-restore)
RESTORE_RECOVER_SCHEMAS_SQL=$(verify_restore_dump --recover-schemas)
RESTORE_EXTENSIONS_SQL=$(verify_restore_dump --restore-extensions)
SESSION_CUTOFF_SQL=$(verify_restore_dump --session-cutoff)
for name in DATABASE_PRIVILEGES_SQL DUMP_SCHEMA_EXCLUDES CATALOG_GATE_SQL CATALOG_CAPTURE_SQL CATALOG_VERIFY_LIVE_SQL \
            RESTORE_PREPARE_SQL RESTORE_RECOVER_SCHEMAS_SQL RESTORE_EXTENSIONS_SQL SESSION_CUTOFF_SQL; do
  [[ "${!name}" =~ [^[:space:]] ]] || {
    bad "Chronicle could not prepare all the checks needed for the restore." "missing generated restore input: $name"
    exit "$EXIT_REJECTED_BEFORE_MUTATION"
  }
done

# ---------------------------------------------------------------------------------------
# 1. The dump must exist and be readable BEFORE anything is dropped.
# ---------------------------------------------------------------------------------------
if [[ ! -s "$RESTORE_FILE" ]]; then
  bad "There is no backup file at ${RESTORE_FILE}."
  advise "Name a backup file in the command, for example:"
  command_line "chronicle restore --trusted-sha256=YOUR_CODE /backups/daily/chronicle-20261209.sql.gz"
  advise "The backup files in the backups folder are:"
  find "$BACKUPS_DIR" -name '*.sql.gz' -type f 2>/dev/null | sed 's|^|       |' >&2 || true
  exit 1
fi

# RESTORE_FILE is already the private copy ./chronicle restore pinned and rechecked
# (chronicle_ops/restore.py pin_input); this service refuses any other caller above.
verify_restore_dump "$RESTORE_FILE" "${CHRONICLE_RESTORE_TRUSTED_SHA256:-}" || exit "$?"

ok "The backup file ${RESTORE_FILE} passed the completeness check."

# An update's own rollback (chronicle_ops Rollback for an update journal, never the operator's ./chronicle rollback)
# names a file in the backups directory for facts recorded after the update that the restored release cannot hold:
# rows of tables this backup has none of, and protected collection facts restore-checkpoint-verify.sql cannot prove
# against it. Only legacy rollback writes this file. PG19 refuses a rollback that would need it.
KEEP_FILE="${CHRONICLE_RESTORE_KEEP_FILE:-}"
KEEP_PARTIAL=""
BACKUP_TABLES=""
if [[ -n "$KEEP_FILE" ]]; then
  if [[ "${CHRONICLE_RESTORE_ROLLBACK:-false}" != true || ! "$KEEP_FILE" =~ ^${BACKUPS_DIR}/[A-Za-z0-9][A-Za-z0-9._-]*\.json$ ]]; then
    bad "Chronicle could not use the file for records kept aside. The study's data is unchanged." \
      "CHRONICLE_RESTORE_KEEP_FILE must name a .json file directly in ${BACKUPS_DIR} of a rollback restore"
    exit "$EXIT_REJECTED_BEFORE_MUTATION"
  fi
  KEEP_PARTIAL="${KEEP_FILE}.partial"
  /bin/rm -f -- "$KEEP_PARTIAL"
  # The tables this backup creates; a live table it lacks is copied aside before the schema is replaced.
  BACKUP_TABLES=$(gzip -dc "$RESTORE_FILE" | sed -nE 's/^CREATE (UNLOGGED )?TABLE public\.([a-z0-9_]+) .*/\2/p' | sort -u | paste -sd, -)
  if [[ -z "$BACKUP_TABLES" ]]; then
    bad "Chronicle could not read the list of tables in the backup file ${RESTORE_FILE}. The study's data is unchanged."
    exit "$EXIT_REJECTED_BEFORE_MUTATION"
  fi
fi
psql_q -c "$CATALOG_GATE_SQL" >/dev/null || exit "$EXIT_REJECTED_BEFORE_MUTATION"

# ---------------------------------------------------------------------------------------
# 2. Snapshot what is about to be replaced. This is not optional: a restore is the one
#    operation whose whole purpose is to discard the current contents, and an operator who
#    restores the wrong dump has no other way back.
# ---------------------------------------------------------------------------------------
command -v mktemp >/dev/null 2>&1 || {
  bad "A tool that the safety copy needs is missing. The study's data is unchanged." \
    "mktemp is unavailable; refusing to create an overwrite-prone safety dump"
  exit 1
}
SAFETY_DUMP="$(mktemp "${BACKUPS_DIR}/pre-restore-$(date -u +%Y%m%dT%H%M%SZ).XXXXXX.sql.gz")" || {
  bad "Chronicle could not reserve a name for the safety copy. The study's data is unchanged." \
    "unable to reserve a unique pre-restore safety dump"
  exit 1
}
if dump_target "${DUMP_SCHEMA_OPTIONS[@]}" \
     | gzip > "$SAFETY_DUMP" && [[ -s "$SAFETY_DUMP" ]] &&
     verify_restore_dump "$SAFETY_DUMP" 2>/dev/null &&
     verify_restore_dump --stamp-installed "$SAFETY_DUMP" "$RESTORE_SQL_DIR" && /bin/chmod 0600 "$SAFETY_DUMP"; then
  ok "The data being replaced is saved in the safety copy ${SAFETY_DUMP}."
else
  /bin/rm -f "$SAFETY_DUMP"
  bad "Chronicle could not save a safety copy. The study's data is unchanged." \
    "unable to create pre-restore safety dump; refusing to drop the existing schema"
  advise "Check the free space of this computer, and that the backups folder can be written."
  exit 1
fi

# ---------------------------------------------------------------------------------------
# 3. Preserve post-backup security authorities outside public.
#
#    A restore can move the public schema backward in time. Without this checkpoint, a
#    backup taken before withdrawal could reactivate the participant, their mobile key,
#    and the data that a later deletion proof had already erased. The backend consumes this
#    owner-only schema during its blocking initialization task and drops it only after a
#    fresh reconciliation receipt and any replacement deletion proof commit atomically. It
#    also preserves collection-settings revisions and enrollment-invitation state so an older
#    backup cannot roll back containment or resurrect a consumed/revoked/deleted invitation.
# ---------------------------------------------------------------------------------------
# A fresh PG19 install has no Flyway history. Reject partial installs before treating a target as empty.
layout_check=$(cat <<'SQL'
DO $layout$
DECLARE archived boolean := pg_catalog.to_regnamespace('chronicle_v17') IS NOT NULL;
BEGIN
    IF pg_catalog.to_regclass('public.chronicle_storage_history') IS NOT NULL THEN
        IF current_setting('server_version_num')::int / 10000 <> 19
           OR pg_catalog.to_regclass('public.streams') IS NULL
           OR pg_catalog.to_regclass('public.participant_token_keys') IS NULL
           OR pg_catalog.to_regclass('public.chronicle_usage_events') IS NOT NULL
           OR pg_catalog.to_regclass('public.chronicle_participant_token_key') IS NOT NULL
           OR archived <> (pg_catalog.to_regclass('public.v17_record_identity') IS NOT NULL)
           OR (SELECT array_agg(baseline ORDER BY baseline COLLATE "C") FROM public.chronicle_storage_history)
              IS DISTINCT FROM (CASE WHEN archived THEN ARRAY['pg19-1', 'v17-converted', 'v17-cutover-approved']
                                    ELSE ARRAY['pg19-1'] END)
        THEN RAISE EXCEPTION 'Incomplete or inactive storage baseline'; END IF;
    ELSIF archived OR pg_catalog.to_regclass('public.streams') IS NOT NULL
          OR pg_catalog.to_regclass('public.participant_token_keys') IS NOT NULL
          OR pg_catalog.to_regclass('public.v17_record_identity') IS NOT NULL
          OR (pg_catalog.to_regclass('public.flyway_schema_history') IS NULL AND EXISTS (
              SELECT FROM pg_catalog.pg_class c
              WHERE c.relnamespace = pg_catalog.to_regnamespace('public') AND c.relkind IN ('r','p','m','f')
                AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d
                    WHERE d.classid = 'pg_catalog.pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
          ))
    THEN RAISE EXCEPTION 'Unrecognized or incomplete Chronicle schema'; END IF;
END $layout$;
SQL
)
application_probe="$layout_check
SELECT pg_catalog.to_regclass('public.chronicle_storage_history') IS NOT NULL
    OR pg_catalog.to_regclass('public.flyway_schema_history') IS NOT NULL"
application_schema_exists=$(psql_q -c "$application_probe") || exit "$EXIT_REJECTED_BEFORE_MUTATION"
[[ "$application_schema_exists" == t || "$application_schema_exists" == f ]] || {
  bad "Chronicle could not check whether this computer already holds study data." "cannot determine whether the application schema exists"
  exit "$EXIT_REJECTED_BEFORE_MUTATION"
}
# Only the updater may stage V17 on an empty, verified PG19 target. The
# transaction below rechecks the target identity and the empty-schema probe.
stage_v17=false
if [[ "$application_schema_exists" == f && "${CHRONICLE_RESTORE_MAJOR_TARGET:-}" == "$CHRONICLE_RESTORE_TARGET" &&
      "${CHRONICLE_RESTORE_ROLLBACK:-false}" == false ]]; then
  stage_v17=true
fi
if [[ "$application_schema_exists" == t ]]; then
continuity_schema_exists=$(psql_q -c \
  "SELECT CASE WHEN to_regnamespace('chronicle_restore_continuity') IS NULL THEN 0 ELSE 1 END")
if [[ "$continuity_schema_exists" == "0" ]]; then
  note "Saving the record of withdrawals and data-removal requests before the restore."
  psql_q -f - -c COMMIT <<<"$CHECKPOINT_CAPTURE_SQL" >/dev/null
  ok "The record of withdrawals and data-removal requests is saved."
else
  checkpoint_rows=$(psql_q -c \
    "SELECT count(*) FROM chronicle_restore_continuity.checkpoint")
  [[ "$checkpoint_rows" == "1" ]] || {
    bad "An earlier, unfinished restore left an incomplete record of withdrawals. The restore stops here and changed none of the study's data." \
      "incomplete restore continuity state cannot be resumed safely"
    advise "Settle the earlier restore first: follow the part named Interrupted restore recovery in the restore guide."
    exit 1
  }
  checkpoint_contract=$(psql_q -c \
    "SELECT contract_version FROM chronicle_restore_continuity.checkpoint")
  [[ "$checkpoint_contract" == 8 || "$checkpoint_contract" == "$RESTORE_CONTINUITY_CONTRACT_VERSION" ]] || {
    bad "An earlier, unfinished restore left a record of withdrawals in a form that this version cannot use. The restore stops here and changed none of the study's data." \
      "unresolved continuity checkpoint uses unsupported contract ${checkpoint_contract}"
    advise "Keep the record and the restore files unchanged, and follow the part named Interrupted restore recovery in the restore guide."
    exit 1
  }
  note "Using the record of withdrawals that the earlier, unfinished restore saved."
fi

# Treat a resumed checkpoint as hostile until its privilege boundary has been reasserted.
# This is intentionally unconditional: a failed/manual recovery attempt must not be able to
# leave the evidence readable or writable by either runtime role before a retry continues.
psql_q -f - -c COMMIT <<'SQL' >/dev/null
REVOKE ALL ON SCHEMA chronicle_restore_continuity
    FROM PUBLIC, chronicle_app, chronicle_admin;
REVOKE ALL ON ALL TABLES IN SCHEMA chronicle_restore_continuity
    FROM PUBLIC, chronicle_app, chronicle_admin;
SQL

# Bind the transient evidence to the pre-restore safety backup as a separate protected SQL
# artifact. It is excluded from the main dump so restoring that dump cannot collide with the
# live owner-only schema; the companion is the recovery source if the database volume is lost
# before server reconciliation completes.
CONTINUITY_DUMP="${SAFETY_DUMP%.sql.gz}.continuity.sql.gz"
if dump_target --schema=chronicle_restore_continuity \
     | gzip > "$CONTINUITY_DUMP" && [[ -s "$CONTINUITY_DUMP" ]] &&
     verify_restore_dump "$CONTINUITY_DUMP" 2>/dev/null &&
     verify_restore_dump --stamp-installed "$CONTINUITY_DUMP" "$RESTORE_SQL_DIR" && /bin/chmod 0600 "$CONTINUITY_DUMP"; then
  ok "A copy of the record of withdrawals is saved in ${CONTINUITY_DUMP}."
else
  /bin/rm -f -- "$CONTINUITY_DUMP"
  bad "Chronicle could not save a copy of the record of withdrawals, so the restore stops here. The study's data is unchanged." \
    "could not preserve the restore continuity companion; the owner-only checkpoint remains in PostgreSQL"
  advise "The safety copy ${SAFETY_DUMP} holds the study's data from before the restore."
  exit 1
fi

else
  note "The study has no data yet, so there is no record of withdrawals to save."
fi

# ---------------------------------------------------------------------------------------
# 4. Drop the application schema.
#
#    Objects OWNED BY AN EXTENSION are left alone, which is why this drops objects one by
#    one instead of the obvious `DROP SCHEMA public CASCADE`. pg_tde installs into public,
#    so dropping the schema takes the tde_heap access method with it -- and then the restore
#    below lands every table on plain heap, unencrypted, while reporting success.
# ---------------------------------------------------------------------------------------
note "Replacing the study's data."
# DDL, dump replay and rollback proof commit together. The SQL producer can fail
# after writing COMMIT, so a failed pipeline alone cannot prove rollback.
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/selfhost python3 - "$BACKUPS_DIR" <<'PY_MARKER'
from pathlib import Path
import sys
from chronicle_ops.dump import RESTORE_MUTATION_MARKER
from chronicle_ops.receipts import write_text
write_text(Path(sys.argv[1]) / RESTORE_MUTATION_MARKER, "mutation started\n")
PY_MARKER
# The conditional pipeline disables errexit in its producer. Stop explicitly on
# each failed input so psql never receives COMMIT after a truncated SQL stream.
if {
# Decide containment in this transaction, before replay changes the schema. Refuse
# any disagreement with the probe that determined whether to save a checkpoint.
cat <<SQL || exit 1
$application_probe AS apply_containment \gset
SELECT :'apply_containment'::boolean = '$application_schema_exists'::boolean
   AND :'apply_containment'::boolean = (pg_catalog.to_regnamespace('chronicle_restore_continuity') IS NOT NULL)
   AS continuity_ready \gset
\if :continuity_ready
\else
DO \$\$ BEGIN RAISE EXCEPTION 'restore continuity state changed'; END \$\$;
\endif
SQL
# The dump references this cluster role in grants and policies before we can restore ownership.
if [[ "$stage_v17" == false ]]; then
cat <<'SQL' || exit 1
DO $$
BEGIN
    IF current_setting('server_version_num')::integer / 10000 = 19 THEN
        IF to_regrole('chronicle_maintenance') IS NULL THEN
            CREATE ROLE chronicle_maintenance NOLOGIN;
        ELSIF EXISTS (SELECT FROM pg_roles WHERE rolname = 'chronicle_maintenance'
                      AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))
           OR EXISTS (SELECT FROM pg_auth_members WHERE 'chronicle_maintenance'::regrole IN (roleid, member)) THEN
            RAISE EXCEPTION 'Unexpected partition owner privileges';
        END IF;
    END IF;
END $$;
SQL
fi
# Live extensions the dump leaves out exist before the catalog capture, so they count as live.
printf '%s\n%s\n' "$RESTORE_EXTENSIONS_SQL" "$CATALOG_CAPTURE_SQL" || exit 1
cat <<'SQL' || exit 1
-- pg_dump ACLs describe grants relative to standard creation ACLs. Clear the runtime
-- bootstrap additions first; the dump restores its saved defaults after its ACLs.
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM chronicle_app, chronicle_admin;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM chronicle_app, chronicle_admin;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM chronicle_app, chronicle_admin;
-- Other sessions still holding the old schema would block the drops. The backend should be
-- stopped already; this covers anything else that reconnected in the meantime.
SELECT pg_terminate_backend(pid) FROM pg_stat_activity
 WHERE datname = current_database() AND pid <> pg_backend_pid();
SQL
if [[ -n "$KEEP_FILE" ]]; then
cat <<SQL || exit 1
\if :apply_containment
SELECT to_regclass('public.chronicle_storage_history') IS NOT NULL AS modern_rollback \gset
\if :modern_rollback
-- PG19 may have added partitions since the safety dump. Never export their records to
-- the legacy JSON file. Record names only and compare with the actual restored catalog.
CREATE TEMP TABLE rollback_required_tables (relname name PRIMARY KEY) USING heap ON COMMIT DROP;
DO \$\$
DECLARE live record; populated boolean;
BEGIN
    FOR live IN SELECT c.relname FROM pg_catalog.pg_class c
                WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
    LOOP
        EXECUTE format('SELECT EXISTS (SELECT FROM ONLY public.%I)', live.relname) INTO populated;
        IF populated THEN
            INSERT INTO pg_temp.rollback_required_tables VALUES (live.relname);
        END IF;
    END LOOP;
END \$\$;
\else
CREATE TEMP TABLE rollback_kept_facts (kind text NOT NULL, fact jsonb NOT NULL) ON COMMIT DROP;
CREATE TEMP TABLE rollback_kept_live (source_table text NOT NULL, fact jsonb NOT NULL) ON COMMIT DROP;
SELECT set_config('app.is_admin', 'true', true);
DO \$\$
DECLARE live record;
BEGIN
    FOR live IN SELECT c.relname FROM pg_catalog.pg_class c
                WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
                  AND c.relname <> ALL (string_to_array('${BACKUP_TABLES}', ','))
                ORDER BY c.relname LOOP
        EXECUTE format('INSERT INTO pg_temp.rollback_kept_live (source_table, fact) SELECT %L, to_jsonb(kept) FROM public.%I kept',
                       live.relname, live.relname);
    END LOOP;
END \$\$;
\endif
\endif
SQL
fi
printf '%s\n' "$RESTORE_PREPARE_SQL" || exit 1

# ---------------------------------------------------------------------------------------
# 5. Restore. ON_ERROR_STOP is the entire point: without it psql reports success no matter
#    what happened, which is the failure this script exists to prevent.
# ---------------------------------------------------------------------------------------
note "Applying the backup file ${RESTORE_FILE}." >&2
# stdout is the dump echoing its own SET/COPY results back; only stderr carries anything the
# operator needs, and ON_ERROR_STOP plus the exit status carry the verdict.
gzip -dc "$RESTORE_FILE" || exit 1
# pg_dump empties search_path for the rest of the session. The restored schema's trigger
# functions name tables unqualified, as the application's sessions resolve them in public, so
# every write below would fail inside those triggers. Pinned rather than RESET: the default
# "$user" entry would let a schema in the dump named after this role shadow public tables.
# Invalidate every older researcher JWT in the same transaction, including a fresh target.
printf '%s\n' 'SET LOCAL search_path = pg_catalog, public, pg_temp;' \
  "$RESTORE_RECOVER_SCHEMAS_SQL" "$CATALOG_VERIFY_LIVE_SQL" "$layout_check" || exit 1
cat <<SQL || exit 1
DO \$\$
BEGIN
    IF current_setting('server_version_num')::int / 10000 = 19
       AND pg_catalog.to_regclass('public.chronicle_storage_history') IS NULL THEN
        IF NOT $stage_v17 OR pg_catalog.to_regclass('public.flyway_schema_history') IS NULL THEN
            RAISE EXCEPTION 'PostgreSQL 19 requires a modern Chronicle backup. Restore legacy backups with the previous release.';
        END IF;
        IF (SELECT version FROM public.flyway_schema_history WHERE version IS NOT NULL
            ORDER BY installed_rank DESC LIMIT 1) IS DISTINCT FROM '17'
           OR EXISTS (SELECT FROM public.flyway_schema_history WHERE NOT success) THEN
            RAISE EXCEPTION 'Expected a completed V17 migration history for offline conversion';
        END IF;
    ELSIF current_setting('server_version_num')::int / 10000 = 19
          AND NOT '$application_schema_exists'::boolean THEN
        -- A new cluster can only initialize a new consent head at genesis.
        -- Check after replay but before COMMIT so a refused dump leaves the target empty.
        IF (SELECT seq = 0 AND digest = repeat('0', 64) FROM public.consent_cursor) IS NOT TRUE
           OR EXISTS (SELECT FROM public.consent_recovery_outbox) THEN
            RAISE EXCEPTION 'A SQL dump cannot transfer independent consent history to an empty database. Keep the target offline. Preserve the original repository, signing keys and consent directory. See BACKUP-RESTORE.md.';
        END IF;
    END IF;
END \$\$;
$SESSION_CUTOFF_SQL
SQL
# --no-owner drops V2 ownership, including the SECURITY DEFINER identity and existing weeks.
cat <<'SQL' || exit 1
DO $$
DECLARE sensor_table regclass;
BEGIN
    IF to_regclass('public.chronicle_storage_history') IS NOT NULL
       AND to_regclass('public.android_sensor_bursts') IS NOT NULL THEN
        FOR sensor_table IN SELECT relid FROM pg_partition_tree('public.android_sensor_bursts') LOOP
            EXECUTE format('ALTER TABLE %s OWNER TO chronicle_maintenance', sensor_table);
        END LOOP;
        ALTER FUNCTION public.chronicle_sensor_partitions_prepare(integer, timestamptz) OWNER TO chronicle_maintenance;
        ALTER FUNCTION public.chronicle_sensor_partitions_ensure(integer) OWNER TO chronicle_maintenance;
    END IF;
END $$;
SQL

# ---------------------------------------------------------------------------------------
# 6. Reapply the non-negotiable containment decision before any application starts.
#
#    The current backend later replays immutable receipts and deletion operations, but an
#    older restored schema must never have a window where a withdrawn participant or mobile
#    credential is active. This owner transaction also satisfies V68's mutation guard through
#    the same explicit deletion-worker context used by the canonical erasure worker.
# ---------------------------------------------------------------------------------------
cat <<SQL || exit 1
\if :apply_containment
$TOKEN_KEY_CONTINUITY_SQL
\warn '  • Applying the withdrawals and data-removal requests recorded after the backup.'
DO \$\$
BEGIN
    IF to_regclass('public.api_keys') IS NULL
       OR to_regclass('public.study_participants') IS NULL THEN
        RAISE EXCEPTION 'Restored schema predates the supported withdrawal containment contract';
    END IF;
END \$\$;

SET LOCAL app.is_admin = 'true';
SET LOCAL app.current_user_id = 'chronicle-deletion-worker';
SET LOCAL app.is_deletion_worker = 'true';
$WITHDRAWAL_CONTAINMENT_SQL
$RESTRICTIONS_CONTAINMENT_SQL
$RESTRICTIONS_VERIFICATION_SQL
SQL

# Rollback only (set by chronicle_ops Rollback, never by --no-start): consume only a complete
# current-contract checkpoint whose every fact is already protected by the rollback dump. Proof
# and consumption are one owner transaction. Unsupported, missing, corrupt, or newer evidence
# stays available to the current backend reconciler.
if [[ "${CHRONICLE_RESTORE_ROLLBACK:-false}" == true ]]; then
  printf '%s\n' "\warn '  • Checking that the backup already holds every protected withdrawal record.'" \
    "$CHECKPOINT_VERIFY_SQL" || exit 1
  if [[ -n "$KEEP_FILE" ]]; then
    # ios_battery rows V11 moved out of battery_telemetry rows this backup still holds are not kept: they are restored.
    cat <<'SQL' || exit 1
\if :modern_rollback
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_temp.rollback_required_tables required
               WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_class c
                                 WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
                                   AND c.relname = required.relname)) THEN
        RAISE EXCEPTION 'Rollback backup lacks a populated PG19 table or partition';
    END IF;
END $$;
\else
INSERT INTO pg_temp.rollback_kept_facts (kind, fact)
SELECT live.source_table, live.fact FROM pg_temp.rollback_kept_live live
WHERE to_regclass('public.' || quote_ident(live.source_table)) IS NULL
  AND NOT (live.source_table = 'ios_battery' AND EXISTS (
      SELECT 1 FROM public.battery_telemetry battery
      WHERE battery.study_id = (live.fact ->> 'study_id')::uuid AND battery.participant_id = live.fact ->> 'participant_id'
        AND pg_temp.chronicle_collection_ios_battery_record_v3(battery.sample_id) = (live.fact ->> 'record_id')::uuid));
SQL
    printf '\\o %s\n' "$KEEP_PARTIAL" || exit 1
    cat <<'SQL' || exit 1
SELECT json_build_object('facts', COALESCE(json_agg(json_build_object('kind', kind, 'fact', fact) ORDER BY kind, fact::text),
                                           '[]'::json))::text
FROM pg_temp.rollback_kept_facts;
\o
\endif
SQL
  fi
fi
cat <<SQL || exit 1
\endif
DO \$\$
BEGIN
    IF NOT ($DATABASE_PRIVILEGES_SQL) THEN
        RAISE EXCEPTION 'restored database violates audit/restore least privilege; use a backup that preserves ACLs';
    END IF;
END \$\$;
COMMIT;
SQL
} | psql_q -f - >/dev/null; then
  ok "The backup data, the withdrawals and the access rules are in place together."
  if [[ -n "$KEEP_PARTIAL" && -s "$KEEP_PARTIAL" ]]; then
    kept=$(python3 -I -c 'import json, sys; print(len(json.load(open(sys.argv[1]))["facts"]))' "$KEEP_PARTIAL")
    if [[ "$kept" == 0 ]]; then
      /bin/rm -f -- "$KEEP_PARTIAL"
    else
      [[ ! -e "$KEEP_FILE" ]] || KEEP_FILE="$(mktemp --suffix=.json "${KEEP_FILE%.json}.XXXXXX")"
      /bin/mv -f -- "$KEEP_PARTIAL" "$KEEP_FILE"
      ok "Records kept aside, because the restored version cannot store the records: ${kept}. The records are in ${KEEP_FILE}."
    fi
  fi
else
  restore_status=("${PIPESTATUS[@]}")
  [[ -z "$KEEP_PARTIAL" ]] || /bin/rm -f -- "$KEEP_PARTIAL"
  if [[ "${restore_status[1]}" == 3 ]]; then
    bad "The restore did not finish. Chronicle undid the whole restore, so the study's data is the same as before." \
      "restore transaction did not complete and was rolled back; safety dump: ${SAFETY_DUMP}"
    exit "$EXIT_RESTORE_TRANSACTION_ROLLED_BACK"
  fi
  bad "The restore did not finish, and Chronicle cannot tell whether the restore changed the study's data." \
    "restore transaction did not complete; connection outcome is uncertain; safety dump: ${SAFETY_DUMP}"
  advise "Keep every file of the restore unchanged. The screen after these lines shows what to do."
  exit 1
fi

# ---------------------------------------------------------------------------------------
# 7. Report what landed, including whether it is encrypted. A dump taken from an
#    unencrypted instance restores as plain heap; that is expected and db-init's sweep
#    converts it on the next `docker compose up -d`.
# ---------------------------------------------------------------------------------------
psql_q -c "ANALYZE" -c COMMIT >/dev/null
tables=$(psql_q -c "SELECT count(*) FROM pg_stat_user_tables WHERE schemaname = 'public'")
rows=$(psql_q -c "SELECT coalesce(sum(n_live_tup),0) FROM pg_stat_user_tables WHERE schemaname = 'public'")
ok "Tables restored: ${tables}. Rows restored: ${rows}."

psql_q -F' ' -c "
  SELECT '  ✔ Tables stored as ' || a.amname || ': ' || count(*)
    FROM pg_class c
    JOIN pg_am a ON a.oid = c.relam
    JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname = 'public' AND c.relkind = 'r'
   GROUP BY a.amname"

if [[ "${ENABLE_ENCRYPTION:-true}" == true ]]; then
  plain=$(psql_q -c "
    SELECT count(*) FROM pg_class c
      JOIN pg_am a ON a.oid = c.relam
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname <> 'tde_heap'")
  if [[ "$plain" != "0" ]]; then
    note "Tables not encrypted yet: ${plain}. The next chronicle up encrypts these tables."
  fi
fi

ok "The study's data is restored."
if [[ "$application_schema_exists" == t ]]; then
  advise "Chronicle's server applies the saved record of withdrawals before Chronicle accepts uploads again."
fi
