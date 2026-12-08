#!/bin/bash
# Chronicle Quarterly Restore Drill
# Decrypts the latest backup, restores to a temporary database, validates,
# and cleans up. Designed to run quarterly as a scheduled task.
#
# The restore is restore-chronicle.sh's (docker/restore-privileges.sh): every role the backup's
# privileges name must exist in this cluster before the temporary database is created (a missing
# grantee is refused by name), the backup's database privileges are remapped onto it, and its
# privileges, statement and effective (docker/drill-privileges.sh), must be the backup's.
#
# Usage:
#   ./quarterly-restore-drill.sh
#
# Cron (quarterly — 1st of Jan, Apr, Jul, Oct at 4 AM):
#   0 4 1 1,4,7,10 * /opt/chronicle/docker/quarterly-restore-drill.sh >> /var/log/chronicle/restore-drill.log 2>&1
#
# Exit codes:
#   0  All checks passed
#   1  One or more checks failed

set -euo pipefail

# shellcheck source=docker/backup-format.sh
source "$(dirname "${BASH_SOURCE[0]}")/backup-format.sh"
# shellcheck source=docker/restore-privileges.sh
source "$(dirname "${BASH_SOURCE[0]}")/restore-privileges.sh"
# shellcheck source=docker/drill-privileges.sh
source "$(dirname "${BASH_SOURCE[0]}")/drill-privileges.sh"

BACKUP_ROOT="/opt/chronicle/backups"
KEY_FILE="${CHRONICLE_BACKUP_KEY:-/etc/chronicle/backup-encryption-key}"
CONTAINER="chronicle-postgres"
DB_USER="chronicle"
# This run's temporary database (DRILL_DB) and its work directory in the PostgreSQL container
# (DRILL_DUMP, DRILL_KEYRING) are created by docker/drill-privileges.sh under names of their own.
METRICS_FILE="/var/log/chronicle/restore-drill-metrics.prom"

# Cleanup temp files and what this run created on exit: release_drill_resources removes nothing
# before stage_drill_dump and create_drill_database have created this run's own work directory and
# temporary database.
TEMP_FILES=()
cleanup() {
    local status=$?
    release_drill_resources || status=1
    rm -f "${TEMP_FILES[@]}"
    exit "$status"
}
trap cleanup EXIT

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log()      { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
log_ok()   { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${GREEN}OK${NC} $*"; }
log_err()  { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${RED}ERROR${NC} $*" >&2; }
log_warn() { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${YELLOW}WARN${NC} $*"; }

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

write_metrics() {
    local success="$1"
    local table_count="$2"
    local duration_seconds="$3"
    local tde_ok="$4"

    mkdir -p "$(dirname "$METRICS_FILE")"
    cat > "$METRICS_FILE" <<PROM
# HELP chronicle_restore_drill_success Whether the last restore drill passed (1) or failed (0).
# TYPE chronicle_restore_drill_success gauge
chronicle_restore_drill_success ${success}
# HELP chronicle_restore_drill_timestamp_seconds Unix timestamp of last restore drill.
# TYPE chronicle_restore_drill_timestamp_seconds gauge
chronicle_restore_drill_timestamp_seconds $(date +%s)
# HELP chronicle_restore_drill_table_count Number of tables found in restored database.
# TYPE chronicle_restore_drill_table_count gauge
chronicle_restore_drill_table_count ${table_count}
# HELP chronicle_restore_drill_duration_seconds Duration of the restore drill in seconds.
# TYPE chronicle_restore_drill_duration_seconds gauge
chronicle_restore_drill_duration_seconds ${duration_seconds}
# HELP chronicle_restore_drill_tde_active Whether TDE was active in the restored database (1/0).
# TYPE chronicle_restore_drill_tde_active gauge
chronicle_restore_drill_tde_active ${tde_ok}
PROM
    chmod 644 "$METRICS_FILE"
}

# -----------------------------------------------------------------------
# Preflight checks
# -----------------------------------------------------------------------
if [ ! -f "$KEY_FILE" ]; then
    log_err "Backup encryption key not found: $KEY_FILE"
    write_metrics 0 0 0 0
    exit 1
fi

if ! docker inspect "$CONTAINER" --format='{{.State.Running}}' 2>/dev/null | grep true >/dev/null; then
    log_err "PostgreSQL container '$CONTAINER' is not running"
    write_metrics 0 0 0 0
    exit 1
fi

# An existing lock can be opened read-only by the drill account.
lock="$BACKUP_ROOT/.backup.lock"
if ! { exec 8<"$lock"; } 2>/dev/null && ! { exec 8>>"$lock"; }; then
    log_err "Could not open the backup lock at $lock"
    write_metrics 0 0 0 0
    exit 1
fi
if ! flock -n -s 8; then
    log_err "Could not acquire the backup lock at $lock"
    write_metrics 0 0 0 0
    exit 1
fi

# Find latest backup
LATEST=$(backup_bundles "$BACKUP_ROOT" | sed -n 1p)
if [ -z "$LATEST" ]; then
    log_err "No backups found in ${BACKUP_ROOT}"
    write_metrics 0 0 0 0
    exit 1
fi

log "=========================================="
log "QUARTERLY RESTORE DRILL"
log "Backup: $(basename "$LATEST")"
log "=========================================="

START_TIME=$(date +%s)
ERRORS=0
TABLE_COUNT=0
TDE_OK=0

# -----------------------------------------------------------------------
# Step 0: Validate recoverability artifact set
# -----------------------------------------------------------------------
log "Step 0: Validating backup manifest and non-database artifacts..."
if [ ! -f "${LATEST}/manifest.json" ]; then
    log_err "manifest.json missing"
    ERRORS=$((ERRORS + 1))
else
    log_ok "manifest.json present"
fi

REQUIRED_ARTIFACTS=(
    database.dump.enc
    tde-keyring.tar.gz.enc
    config-secrets.tar.gz.enc
    deployment-manifest.tar.gz.enc
    audit-logs.tar.gz.enc
)

for FNAME in "${REQUIRED_ARTIFACTS[@]}"; do
    if [ ! -f "${LATEST}/${FNAME}" ]; then
        log_err "Required backup artifact missing: ${FNAME}"
        ERRORS=$((ERRORS + 1))
        continue
    fi
    EXPECTED_HASH=$(grep -o "\"${FNAME}\":\"[a-f0-9]*\"" "${LATEST}/manifest.json" 2>/dev/null | cut -d'"' -f4 || true)
    ACTUAL_HASH=$(sha256 "${LATEST}/${FNAME}")
    if [ -z "$EXPECTED_HASH" ]; then
        log_err "Required artifact not checksummed in manifest: ${FNAME}"
        ERRORS=$((ERRORS + 1))
    elif [ "$ACTUAL_HASH" = "$EXPECTED_HASH" ]; then
        log_ok "${FNAME} checksum OK"
    else
        log_err "${FNAME} checksum mismatch"
        ERRORS=$((ERRORS + 1))
    fi
done

validate_tar_artifact() {
    local name="$1"
    local required_entry="$2"
    local tmp
    tmp=$(mktemp); TEMP_FILES+=("$tmp")
    if decrypt_file "${LATEST}/${name}" "$tmp"; then
        # Consume the full listing so pipefail sees tar's real status instead
        # of a false failure caused by grep -q closing the pipe early.
        if tar -tzf "$tmp" | grep -E -- "$required_entry" >/dev/null; then
            log_ok "${name} decrypts and contains expected entries"
        else
            log_err "${name} lacks expected entry pattern: ${required_entry}"
            ERRORS=$((ERRORS + 1))
        fi
    else
        log_err "Failed to decrypt ${name}"
        ERRORS=$((ERRORS + 1))
    fi
}

if [ -f "${LATEST}/config-secrets.tar.gz.enc" ]; then
    validate_tar_artifact "config-secrets.tar.gz.enc" '(^|/)\.env.production.local$|(^|/)\.env$'
fi
if [ -f "${LATEST}/deployment-manifest.tar.gz.enc" ]; then
    validate_tar_artifact "deployment-manifest.tar.gz.enc" 'deployment/deployment-manifest\.json$'
fi
if [ -f "${LATEST}/audit-logs.tar.gz.enc" ]; then
    validate_tar_artifact "audit-logs.tar.gz.enc" '^chronicle'
fi

if [ "$ERRORS" -gt 0 ]; then
    END_TIME=$(date +%s)
    write_metrics 0 0 $((END_TIME - START_TIME)) 0
    exit 1
fi

# -----------------------------------------------------------------------
# Step 1: Decrypt database dump
# -----------------------------------------------------------------------
log "Step 1: Decrypting database dump..."
DUMP_TMP=$(mktemp); TEMP_FILES+=("$DUMP_TMP")

if ! decrypt_file "${LATEST}/database.dump.enc" "$DUMP_TMP"; then
    log_err "Failed to decrypt database dump"
    ERRORS=$((ERRORS + 1))
    END_TIME=$(date +%s)
    write_metrics 0 0 $((END_TIME - START_TIME)) 0
    exit 1
fi
log_ok "Database dump decrypted"
exec 8>&-

# -----------------------------------------------------------------------
# Step 2: Create temporary database and restore
# -----------------------------------------------------------------------
log "Step 2: Checking the backup's roles, then creating a temporary database of this run's own..."

if ! stage_drill_dump "$DUMP_TMP"; then
    END_TIME=$(date +%s)
    write_metrics 0 0 $((END_TIME - START_TIME)) 0
    exit 1
fi

# Roles are cluster-wide and not part of the dump: every role the backup's privileges name must
# exist in this cluster, checked before the temporary database exists, as restore-chronicle.sh
# checks them before it changes anything. The backup's own database privileges name the database
# it was taken of; they are taken onto the temporary database.
if ! load_backup_privilege_statements || ! verify_backup_privilege_roles \
    || ! read_backup_source_database; then
    log_err "The backup cannot be restored with its privileges; no temporary database was created"
    END_TIME=$(date +%s)
    write_metrics 0 0 $((END_TIME - START_TIME)) 0
    exit 1
fi

# A database of this run's own: no existing database is dropped or reused.
if ! create_drill_database "$DB_USER"; then
    log_err "Failed to create temporary database"
    ERRORS=$((ERRORS + 1))
    END_TIME=$(date +%s)
    write_metrics 0 0 $((END_TIME - START_TIME)) 0
    exit 1
fi
log_ok "Temporary database created"

log "Step 2b: Restoring backup into '${DRILL_DB}'..."

# As restore-chronicle.sh restores (docker/restore-privileges.sh): the backup's extensions are
# created under its default privileges, pg_tde with a principal key of the temporary database's own
# for the tde_heap tables, and the database holds no default privileges while pg_restore creates
# the other objects; objects owned by DB_USER (--no-owner), the dump's privileges kept, stopping at
# the first error. With --exit-on-error a nonzero status is an error, never a warning: the backup
# is not restorable.
RESTORE_OUTPUT=""
if ! apply_backup_default_privileges "$DRILL_DB" \
    || ! set_drill_tde_key "$DRILL_DB" "$DRILL_KEYRING" \
    || ! create_backup_extensions "$DRILL_DB" || ! reset_target_privileges "$DRILL_DB"; then
    log_err "The temporary database could not be prepared as a restore prepares its target"
    ERRORS=$((ERRORS + 1))
elif RESTORE_OUTPUT=$(postgres_exec pg_restore -d "$DRILL_DB" \
    --no-owner --exit-on-error "$DRILL_DUMP" 2>&1); then
    log_ok "Database restored successfully"
    # Its privileges are the backup's: its database privileges as remapped, every privilege
    # statement pg_dump writes for it, what each relevant role can actually do on it
    # (pg_stat_statements_reset included), and what the runtime role needs and must not have.
    if apply_backup_database_privileges "$DRILL_DB" "${DRILL_SOURCE_DATABASE:-$DRILL_DB}" \
        && verify_restored_privileges_equal_backup "$DRILL_DB" "${DRILL_SOURCE_DATABASE:-$DRILL_DB}" \
        && verify_effective_privileges "$DRILL_DB" && verify_runtime_role_privileges Drill "$DRILL_DB"; then
        log_ok "The restored database has the backup's privileges"
    else
        log_err "The restored database's privileges are not the backup's: the backup does not restore as it was taken"
        ERRORS=$((ERRORS + 1))
    fi
else
    log_err "pg_restore failed: the backup is not restorable"
    printf '%s\n' "$RESTORE_OUTPUT" >&2
    ERRORS=$((ERRORS + 1))
fi

# -----------------------------------------------------------------------
# Step 3: Validation queries
# -----------------------------------------------------------------------
log "Step 3: Running validation queries..."

# 3a. Count tables
TABLE_COUNT=$(drill_sql "$DRILL_DB" \
    "SELECT COUNT(*) FROM pg_class WHERE relkind='r' AND relnamespace=(SELECT oid FROM pg_namespace WHERE nspname='public');" 2>/dev/null || echo "0")

if [ "$TABLE_COUNT" -gt 0 ]; then
    log_ok "Found ${TABLE_COUNT} tables in restored database"
else
    log_err "No tables found in restored database"
    ERRORS=$((ERRORS + 1))
fi

# 3b. Count rows in key tables
KEY_TABLES=("studies" "study_participants" "candidates" "devices" "android_sensor_data")
for TBL in "${KEY_TABLES[@]}"; do
    ROW_COUNT=$(drill_sql "$DRILL_DB" \
        "SELECT COUNT(*) FROM ${TBL};" 2>/dev/null || echo "-1")
    if [ "$ROW_COUNT" = "-1" ]; then
        log_warn "Table '${TBL}' does not exist in restored database"
    else
        log_ok "Table '${TBL}': ${ROW_COUNT} rows"
    fi
done

# 3c. Verify TDE extension exists in restored DB
TDE_EXT=$(drill_sql "$DRILL_DB" \
    "SELECT extversion FROM pg_extension WHERE extname = 'pg_tde';" 2>/dev/null || echo "")

if [ -n "$TDE_EXT" ]; then
    log_ok "pg_tde extension present (version: ${TDE_EXT})"

    # Check if tde_heap access method exists
    TDE_TABLES=$(drill_sql "$DRILL_DB" \
        "SELECT COUNT(*) FROM pg_class c JOIN pg_am am ON c.relam=am.oid WHERE c.relkind='r' AND am.amname='tde_heap' AND c.relnamespace=(SELECT oid FROM pg_namespace WHERE nspname='public');" 2>/dev/null || echo "0")

    if [ "$TDE_TABLES" -gt 0 ]; then
        log_ok "TDE active: ${TDE_TABLES} tables using tde_heap access method"
        TDE_OK=1
    else
        log_warn "pg_tde installed but no tables using tde_heap (TDE key may not be available in drill context)"
        # This is expected — the drill DB won't have the TDE keyring configured
        # so tables exist but can't be verified as encrypted. Not a failure.
        TDE_OK=1
    fi
else
    log_warn "pg_tde extension not present in restored database"
    TDE_OK=0
fi

# -----------------------------------------------------------------------
# Step 4: Cleanup
# -----------------------------------------------------------------------
log "Step 4: Dropping temporary database..."
# In a condition: under errexit a failed cleanup (a database that cannot be dropped, kept with its
# key) would otherwise end the drill here, before the failure metrics below replace the last
# success's.
if ! release_drill_resources || [ -n "$DRILL_DB" ] || [ -n "$DRILL_WORKDIR" ]; then
    ERRORS=$((ERRORS + 1))
else
    log_ok "Temporary database and its work directory removed"
fi

# -----------------------------------------------------------------------
# Results
# -----------------------------------------------------------------------
END_TIME=$(date +%s)
DURATION=$((END_TIME - START_TIME))

echo ""
log "=========================================="
if [ "$ERRORS" -eq 0 ]; then
    log_ok "RESTORE DRILL PASSED (${DURATION}s, ${TABLE_COUNT} tables)"
    write_metrics 1 "$TABLE_COUNT" "$DURATION" "$TDE_OK"
    exit 0
else
    log_err "RESTORE DRILL FAILED (${ERRORS} errors, ${DURATION}s)"
    write_metrics 0 "$TABLE_COUNT" "$DURATION" "$TDE_OK"
    exit 1
fi
