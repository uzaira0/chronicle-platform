#!/bin/bash
# Chronicle Restore Drill Script
# Validates disaster recovery by performing a full restore to a temporary database.
#
# Usage:
#   ./restore-drill.sh <backup-directory> [encryption-key-file]
#
# This script:
#   1. Decrypts the backup using the backup encryption key
#   2. Checks every role the backup's privileges name exists in this cluster, before anything is
#      created: a missing grantee is refused by name, as restore-chronicle.sh refuses it
#   3. Restores to a temporary test database of its own (chronicle_drill_<random>, created
#      exclusively, as its staged dump and keyring are) as restore-chronicle.sh
#      restores (docker/restore-privileges.sh), with the backup's database privileges remapped onto
#      it, and checks its privileges, statement and effective, are the backup's
#      (docker/drill-privileges.sh)
#   4. Runs validation (table count, row counts on key tables)
#   5. Drops the test database and its work directory, and nothing it did not create
#   6. Reports pass/fail
#
# Schedule quarterly: 0 4 1 */3 * /opt/chronicle/docker/restore-drill.sh <latest-backup>

set -euo pipefail

# shellcheck source=docker/backup-format.sh
source "$(dirname "${BASH_SOURCE[0]}")/backup-format.sh"
# shellcheck source=docker/restore-privileges.sh
source "$(dirname "${BASH_SOURCE[0]}")/restore-privileges.sh"
# shellcheck source=docker/drill-privileges.sh
source "$(dirname "${BASH_SOURCE[0]}")/drill-privileges.sh"

DEFAULT_KEY="/etc/chronicle/backup-encryption-key"
CONTAINER="chronicle-postgres"
DB_USER="chronicle"
# This run's drill database (DRILL_DB) and its work directory in the PostgreSQL container
# (DRILL_DUMP, DRILL_KEYRING) are created by docker/drill-privileges.sh under names of their own.

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BOLD='\033[1m'
NC='\033[0m'

log()      { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
log_ok()   { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${GREEN}PASS${NC} $*"; }
log_err()  { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${RED}FAIL${NC} $*" >&2; }
log_warn() { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${YELLOW}WARN${NC} $*"; }
log_step() { echo -e "\n${BOLD}=== Step $1: $2 ===${NC}"; }

decrypt_file() {
    local src="$1"
    local dst="$2"
    openssl enc -aes-256-cbc -d -salt -pbkdf2 -iter "$BACKUP_PBKDF2_ITERATIONS" \
        -in "$src" -out "$dst" -pass "file:${KEY_FILE}" 2>/dev/null
}

sha256() {
    sha256sum "$1" | awk '{print $1}'
}

# Commands in the PostgreSQL container go through docker/drill-privileges.sh's postgres_exec (as
# DB_USER, with the container's password); docker/restore-privileges.sh and
# docker/drill-privileges.sh run there too, and read the dump staged at DRILL_DUMP.
privilege_exec() { postgres_exec "$@"; }
backup_privilege_sql() {
    postgres_exec pg_restore --create --schema-only -f - "$DRILL_DUMP"
}
drill_sql() { # <database> <sql>
    postgres_exec psql -X -v ON_ERROR_STOP=1 -d "$1" -t -A -c "$2"
}

# ── Cleanup on exit ──────────────────────────────────────────────────────────
# Only what this run created: release_drill_resources removes nothing before stage_drill_dump and
# create_drill_database have created this run's own work directory and database.
TEMP_FILES=()
cleanup() {
    local status=$?
    log "Cleaning up..."
    release_drill_resources || status=1
    # Remove temp files
    rm -f "${TEMP_FILES[@]}" 2>/dev/null || true
    exit "$status"
}
trap cleanup EXIT

# ── Parse arguments ───────────────────────────────────────────────────────────
BACKUP_DIR="${1:-}"
KEY_FILE="${2:-$DEFAULT_KEY}"

if [ -z "$BACKUP_DIR" ]; then
    echo "Usage: $0 <backup-directory> [encryption-key-file]"
    echo ""
    echo "Available backups:"
    backup_bundles /opt/chronicle/backups | while read -r d; do
        echo "  $d"
    done
    exit 1
fi

if [ ! -d "$BACKUP_DIR" ]; then
    log_err "Backup directory not found: $BACKUP_DIR"
    exit 1
fi

if [ ! -f "$KEY_FILE" ]; then
    log_err "Encryption key not found: $KEY_FILE"
    exit 1
fi

if ! docker inspect "$CONTAINER" --format='{{.State.Running}}' 2>/dev/null | grep true >/dev/null; then
    log_err "PostgreSQL container '$CONTAINER' is not running"
    exit 1
fi

# ── Drill begins ──────────────────────────────────────────────────────────────
DRILL_START=$(date +%s)
ERRORS=0

echo ""
echo -e "${BOLD}=========================================="
echo "Chronicle Restore Drill"
echo -e "==========================================${NC}"
echo ""
echo "  Backup:    $(basename "$BACKUP_DIR")"
echo "  Key:       $KEY_FILE"
echo "  Drill DB:  chronicle_drill_<random>, this run's own"
echo "  Date:      $(date -Iseconds)"
echo ""

# ── Step 1: Verify backup integrity ──────────────────────────────────────────
log_step 1 "Verify backup integrity"

if [ ! -f "${BACKUP_DIR}/manifest.json" ]; then
    log_err "manifest.json missing from backup"
    ERRORS=$((ERRORS + 1))
else
    log_ok "manifest.json present"
fi

if [ ! -f "${BACKUP_DIR}/database.dump.enc" ]; then
    log_err "database.dump.enc missing — cannot proceed"
    exit 1
fi

for F in "${BACKUP_DIR}"/*.enc; do
    [ -f "$F" ] || continue
    FNAME=$(basename "$F")
    ACTUAL=$(sha256 "$F")
    EXPECTED=$(grep -o "\"${FNAME}\":\"[a-f0-9]*\"" "${BACKUP_DIR}/manifest.json" 2>/dev/null | cut -d'"' -f4)
    if [ -n "$EXPECTED" ] && [ "$ACTUAL" = "$EXPECTED" ]; then
        log_ok "${FNAME} checksum OK"
    elif [ -z "$EXPECTED" ]; then
        log_warn "${FNAME} not in manifest"
    else
        log_err "${FNAME} checksum MISMATCH"
        ERRORS=$((ERRORS + 1))
    fi
done

# ── Step 2: Decrypt database dump ────────────────────────────────────────────
log_step 2 "Decrypt database dump"

DUMP_TMP=$(mktemp)
TEMP_FILES+=("$DUMP_TMP")

if decrypt_file "${BACKUP_DIR}/database.dump.enc" "$DUMP_TMP"; then
    DUMP_SIZE=$(du -h "$DUMP_TMP" | cut -f1)
    log_ok "Decryption successful (${DUMP_SIZE})"
else
    log_err "Failed to decrypt database.dump.enc"
    exit 1
fi

# ── Step 3: Roles, then restore to temporary database ────────────────────────
log_step 3 "Restore to a temporary database of this run's own"

if ! stage_drill_dump "$DUMP_TMP"; then
    exit 1
fi
rm -f "$DUMP_TMP"

# Roles are cluster-wide and not part of the dump: every role the backup's privileges name must
# exist in this cluster, checked before the drill database exists, as restore-chronicle.sh checks
# them before it changes anything. The backup's own database privileges name the database it was
# taken of; they are taken onto the drill database.
if ! load_backup_privilege_statements || ! verify_backup_privilege_roles \
    || ! read_backup_source_database; then
    log_err "The backup cannot be restored with its privileges; no drill database was created"
    exit 1
fi

# A database of this run's own: no existing database is dropped or reused.
if ! create_drill_database "$DB_USER"; then
    exit 1
fi

# As restore-chronicle.sh restores (docker/restore-privileges.sh): the backup's extensions are
# created under its default privileges, pg_tde with a principal key of the drill database's own
# for the tde_heap tables, and the database holds no default privileges while pg_restore creates
# the other objects. --exit-on-error: without it pg_restore reports errors and still exits 0, so a
# half-restored archive used to reach the PASS report. Its status is the drill's primary signal.
if ! apply_backup_default_privileges "$DRILL_DB" \
    || ! set_drill_tde_key "$DRILL_DB" "$DRILL_KEYRING" \
    || ! create_backup_extensions "$DRILL_DB" || ! reset_target_privileges "$DRILL_DB"; then
    log_err "The drill database could not be prepared as a restore prepares its target"
    exit 1
fi
RESTORE_STATUS=0
RESTORE_OUTPUT=$(postgres_exec pg_restore \
    --exit-on-error \
    -d "$DRILL_DB" --no-owner \
    "$DRILL_DUMP" 2>&1) || RESTORE_STATUS=$?

if [ "$RESTORE_STATUS" -ne 0 ]; then
    log_err "pg_restore failed (exit ${RESTORE_STATUS}; it stops at the first error) — the backup is not restorable"
    printf '%s\n' "$RESTORE_OUTPUT" >&2
    exit 1
fi
log_ok "Database restore completed"

# The drill database's privileges are the backup's: its database privileges as remapped, every
# privilege statement pg_dump writes for it, what each relevant role can actually do on it
# (pg_stat_statements_reset included), and what the runtime role needs and must not have.
if ! apply_backup_database_privileges "$DRILL_DB" "${DRILL_SOURCE_DATABASE:-$DRILL_DB}" \
    || ! verify_restored_privileges_equal_backup "$DRILL_DB" "${DRILL_SOURCE_DATABASE:-$DRILL_DB}" \
    || ! verify_effective_privileges "$DRILL_DB" || ! verify_runtime_role_privileges Drill "$DRILL_DB"; then
    log_err "The restored database's privileges are not the backup's — the backup does not restore as it was taken"
    exit 1
fi

# ── Step 4: Validate restored data ──────────────────────────────────────────
log_step 4 "Validate restored data"

# Table count
TABLE_COUNT=$(drill_sql "$DRILL_DB" \
    "SELECT COUNT(*) FROM pg_class WHERE relkind='r' AND relnamespace=(SELECT oid FROM pg_namespace WHERE nspname='public');")

if [ "$TABLE_COUNT" -gt 0 ]; then
    log_ok "Table count: ${TABLE_COUNT}"
else
    log_err "No tables found in restored database"
    ERRORS=$((ERRORS + 1))
fi

# Check key tables and row counts
KEY_TABLES=(
    "studies"
    "candidates"
    "study_participants"
    "devices"
    "chronicle_usage_events"
    "audit"
    "organizations"
)

echo ""
printf "  %-35s %s\n" "TABLE" "ROW COUNT"
printf "  %-35s %s\n" "-----" "---------"

for TABLE in "${KEY_TABLES[@]}"; do
    EXISTS=$(drill_sql "$DRILL_DB" \
        "SELECT EXISTS(SELECT 1 FROM pg_class WHERE relname='${TABLE}' AND relnamespace=(SELECT oid FROM pg_namespace WHERE nspname='public'));")
    if [ "$EXISTS" = "t" ]; then
        ROW_COUNT=$(drill_sql "$DRILL_DB" \
            "SELECT COUNT(*) FROM ${TABLE};" 2>/dev/null || echo "ERROR")
        printf "  %-35s %s\n" "$TABLE" "$ROW_COUNT"
        if [ "$ROW_COUNT" = "ERROR" ]; then
            log_err "${TABLE} exists but is not readable after restore"
            ERRORS=$((ERRORS + 1))
        fi
    else
        # A key table absent from the restore means the archive did not carry the schema
        # this drill is supposed to prove; that is a failure, not an informational line.
        printf "  %-35s %s\n" "$TABLE" "(MISSING)"
        log_err "${TABLE} missing from the restored database"
        ERRORS=$((ERRORS + 1))
    fi
done

echo ""

# Compare table count against manifest if available
if [ -f "${BACKUP_DIR}/manifest.json" ]; then
    MANIFEST_TABLE_COUNT=$(grep -o '"table_count"[[:space:]]*:[[:space:]]*[0-9]*' "${BACKUP_DIR}/manifest.json" | grep -o '[0-9]*$')
    if [ -n "$MANIFEST_TABLE_COUNT" ]; then
        if [ "$TABLE_COUNT" -eq "$MANIFEST_TABLE_COUNT" ]; then
            log_ok "Table count matches manifest (${TABLE_COUNT})"
        else
            # A skipped object is exactly the data loss this drill exists to catch.
            log_err "Table count mismatch: restored=${TABLE_COUNT}, manifest=${MANIFEST_TABLE_COUNT}"
            ERRORS=$((ERRORS + 1))
        fi
    fi
fi

# ── Step 5: Validate TDE keyring backup ──────────────────────────────────────
log_step 5 "Validate TDE keyring backup"

if [ -f "${BACKUP_DIR}/tde-keyring.tar.gz.enc" ]; then
    KEYRING_TMP=$(mktemp)
    TEMP_FILES+=("$KEYRING_TMP")
    if decrypt_file "${BACKUP_DIR}/tde-keyring.tar.gz.enc" "$KEYRING_TMP"; then
        if tar -tzf "$KEYRING_TMP" >/dev/null 2>&1; then
            FILE_COUNT=$(tar -tzf "$KEYRING_TMP" 2>/dev/null | wc -l)
            log_ok "TDE keyring decrypts and extracts OK (${FILE_COUNT} entries)"
        else
            log_err "TDE keyring decrypted but tar archive is invalid"
            ERRORS=$((ERRORS + 1))
        fi
    else
        log_err "Failed to decrypt TDE keyring"
        ERRORS=$((ERRORS + 1))
    fi
    rm -f "$KEYRING_TMP"
else
    log_warn "No TDE keyring backup in this backup set"
fi

# ── Step 6: Drop drill database (cleanup runs via trap, but be explicit) ─────
log_step 6 "Cleanup"

# In a condition: under errexit a failed cleanup (a database that cannot be dropped, kept with its
# key) would otherwise end the drill here, before the result below records it as failed.
DROPPED_DB=$DRILL_DB
if ! release_drill_resources || [ -n "$DRILL_DB" ] || [ -n "$DRILL_WORKDIR" ]; then
    ERRORS=$((ERRORS + 1))
else
    log_ok "Drill database '${DROPPED_DB}' and its work directory removed"
fi

# ── Report ────────────────────────────────────────────────────────────────────
DRILL_END=$(date +%s)
DURATION=$((DRILL_END - DRILL_START))

echo ""
echo -e "${BOLD}=========================================="
echo "Restore Drill Results"
echo -e "==========================================${NC}"
echo ""
echo "  Backup:     $(basename "$BACKUP_DIR")"
echo "  Duration:   ${DURATION}s"
echo "  Tables:     ${TABLE_COUNT}"
echo "  Errors:     ${ERRORS}"
echo ""

# Write the drill result to the audit trail BEFORE exiting, so a failed drill is recorded
# as well as a passing one.
DRILL_LOG="/opt/chronicle/backups/drill-results.log"
mkdir -p "$(dirname "$DRILL_LOG")"
echo "$(date -Iseconds) | backup=$(basename "$BACKUP_DIR") | tables=${TABLE_COUNT} | errors=${ERRORS} | duration=${DURATION}s | result=$([ "$ERRORS" -eq 0 ] && echo PASS || echo FAIL)" >> "$DRILL_LOG"
log "Drill result appended to ${DRILL_LOG}"

if [ "$ERRORS" -ne 0 ]; then
    echo -e "  Result:     ${RED}${BOLD}FAIL${NC} (${ERRORS} errors)"
    echo ""
    echo "  Review the errors above and take corrective action."
    exit 1
fi
echo -e "  Result:     ${GREEN}${BOLD}PASS${NC}"
echo ""
echo "  The backup can be successfully decrypted, restored, and contains valid data."
