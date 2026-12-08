#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=docker/backup-format.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../docker/backup-format.sh"
# shellcheck source=docker/restore-privileges.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../docker/restore-privileges.sh"
# shellcheck source=docker/drill-privileges.sh
source "$(dirname "${BASH_SOURCE[0]}")/../../docker/drill-privileges.sh"

# ---------------------------------------------------------------------------
# Backup & Disaster Recovery Tests for Chronicle
# ---------------------------------------------------------------------------
# Validates backup creation, integrity verification, tamper detection,
# encryption strength, TDE keyring backup, and optionally full restore.
#
# Usage:
#   ./backup-dr-test.sh [--full-dr]
#
# Options:
#   --full-dr   Run Test 4 (restore to temporary container). Requires extra
#               resources and a running PostgreSQL source container.
#
# Prerequisites:
#   - docker accessible
#   - /opt/chronicle/docker/backup-chronicle.sh present
#   - chronicle-postgres container running (for full tests)
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
BACKUP_SCRIPT="${PROJECT_ROOT}/docker/backup-chronicle.sh"
BACKUP_ROOT="/opt/chronicle/backups"
KEY_FILE="${CHRONICLE_BACKUP_KEY:-/etc/chronicle/backup-encryption-key}"
CONTAINER="chronicle-postgres"
DB_USER="chronicle"
DB_NAME="chronicle"
FULL_DR=false

# Parse arguments
for arg in "$@"; do
    case "$arg" in
        --full-dr) FULL_DR=true ;;
        -h|--help)
            echo "Usage: $0 [--full-dr]"
            echo "  --full-dr  Include restore-to-temporary-container test"
            exit 0
            ;;
        *) echo "Unknown option: $arg"; exit 1 ;;
    esac
done

# -- Counters ---------------------------------------------------------------
PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0
WARN_COUNT=0

# -- Colors -----------------------------------------------------------------
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

# -- Helpers ----------------------------------------------------------------
log()  { printf "${CYAN}[INFO]${RESET}  %s\n" "$*"; }
pass() { ((PASS_COUNT++)) || true; printf "${GREEN}[PASS]${RESET}  %s\n" "$*"; }
fail() { ((FAIL_COUNT++)) || true; printf "${RED}[FAIL]${RESET}  %s\n" "$*"; }
skip() { ((SKIP_COUNT++)) || true; printf "${YELLOW}[SKIP]${RESET}  %s\n" "$*"; }

# docker/restore-privileges.sh and docker/drill-privileges.sh run in test 4's throwaway container
# (DR_CONTAINER) over its local socket as DB_USER, and read the dump copied there.
log_ok() { log "$*"; }
log_err() { printf "${RED}[ERROR]${RESET} %s\n" "$*" >&2; }
privilege_exec() {
    local stdin=()
    if [ "${1:-}" = -i ]; then
        stdin=(-i)
        shift
    fi
    docker exec ${stdin[@]+"${stdin[@]}"} -e PGUSER="$DB_USER" "$DR_CONTAINER" "$@"
}
backup_privilege_sql() {
    privilege_exec pg_restore --create --schema-only -f - /tmp/restore.dump
}
# psql on the source database as DB_USER over TCP with the container's password, as
# docker/backup-chronicle.sh connects (pg_hba-ssl.conf asks every connection for it).
source_psql() { # <psql option...>
    docker exec -i "$CONTAINER" sh -euc \
        'export PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is unavailable}"; exec "$@"' \
        chronicle-postgres-command psql -X -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" "$@"
}
warn() { ((WARN_COUNT++)) || true; printf "${YELLOW}[WARN]${RESET}  %s\n" "$*"; }

section() {
    echo ""
    printf "${BOLD}=== %s ===${RESET}\n" "$*"
}

decrypt_backup_file() {
    local src="$1"
    local dst="$2"
    local key="$3"
    openssl enc -aes-256-cbc -d -salt -pbkdf2 -iter "$BACKUP_PBKDF2_ITERATIONS" \
        -in "$src" -out "$dst" -pass "file:${key}" 2>/dev/null
}

# -- Temp cleanup -----------------------------------------------------------
TEMP_RESOURCES=()
cleanup() {
    for res in "${TEMP_RESOURCES[@]}"; do
        if [[ "$res" == container:* ]]; then
            local cname="${res#container:}"
            docker rm -fv "$cname" >/dev/null 2>&1 || true
        else
            rm -rf "$res"
        fi
    done
}
trap cleanup EXIT

# -- Pre-flight checks -----------------------------------------------------
section "Pre-flight Checks"

if [ ! -f "$BACKUP_SCRIPT" ]; then
    fail "Backup script not found: $BACKUP_SCRIPT"
    echo "Cannot proceed without backup script."
    exit 1
fi
log "Backup script found: $BACKUP_SCRIPT"

if ! command -v docker &>/dev/null; then
    fail "docker command not available"
    echo "Cannot proceed without docker."
    exit 1
fi
log "docker is available"

POSTGRES_RUNNING=false
if docker inspect "$CONTAINER" --format='{{.State.Running}}' 2>/dev/null | grep true >/dev/null; then
    POSTGRES_RUNNING=true
    log "PostgreSQL container '$CONTAINER' is running"
else
    warn "PostgreSQL container '$CONTAINER' is not running -- some tests will be skipped"
fi

KEY_AVAILABLE=false
if [ -f "$KEY_FILE" ]; then
    KEY_AVAILABLE=true
    log "Encryption key found: $KEY_FILE"
else
    warn "Encryption key not found at $KEY_FILE -- some tests will be skipped"
fi

# ===========================================================================
# Test 1: Full Backup + Verify Cycle
# ===========================================================================
section "Test 1: Full Backup + Verify Cycle"

if [ "$POSTGRES_RUNNING" = false ] || [ "$KEY_AVAILABLE" = false ]; then
    skip "Test 1: prerequisites not met (container or key missing)"
else
    log "Running full backup..."
    if bash "$BACKUP_SCRIPT" --full >/dev/null 2>&1; then
        pass "Test 1a: Full backup completed successfully"
    else
        fail "Test 1a: Full backup failed (exit code $?)"
    fi

    log "Running verify on latest backup..."
    if bash "$BACKUP_SCRIPT" --verify >/dev/null 2>&1; then
        pass "Test 1b: Backup verification passed"
    else
        fail "Test 1b: Backup verification failed (exit code $?)"
    fi
fi

# ===========================================================================
# Test 2: Tampered Backup Detection
# ===========================================================================
section "Test 2: Tampered Backup Detection"

if [ "$POSTGRES_RUNNING" = false ] || [ "$KEY_AVAILABLE" = false ]; then
    skip "Test 2: prerequisites not met (container or key missing)"
else
    LATEST_BACKUP=$(backup_bundles "$BACKUP_ROOT" | sed -n 1p)
    if [ -z "$LATEST_BACKUP" ]; then
        skip "Test 2: no backup found to tamper with"
    else
        TAMPER_DIR=$(mktemp -d)
        TEMP_RESOURCES+=("$TAMPER_DIR")

        # Copy the entire backup directory
        cp -r "$LATEST_BACKUP" "$TAMPER_DIR/tampered_backup"
        TAMPERED_BACKUP="$TAMPER_DIR/tampered_backup"

        # Tamper with the database dump: flip a byte near the middle
        TAMPER_TARGET="$TAMPERED_BACKUP/database.dump.enc"
        if [ -f "$TAMPER_TARGET" ]; then
            FILE_SIZE=$(stat -c%s "$TAMPER_TARGET")
            MIDPOINT=$((FILE_SIZE / 2))

            # Read the byte at midpoint, XOR with 0xFF to flip it
            python3 -c "
import sys
with open('$TAMPER_TARGET', 'r+b') as f:
    f.seek($MIDPOINT)
    b = f.read(1)
    f.seek($MIDPOINT)
    f.write(bytes([b[0] ^ 0xFF]))
" 2>/dev/null

            # Now try to verify the tampered backup.
            # The verify function checks the latest backup by directory sort,
            # so we need to test manually: checksum should mismatch.
            ACTUAL_HASH=$(sha256sum "$TAMPER_TARGET" | awk '{print $1}')
            EXPECTED_HASH=$(grep -o '"database.dump.enc":"[a-f0-9]*"' "$TAMPERED_BACKUP/manifest.json" 2>/dev/null | cut -d'"' -f4 || echo "")

            if [ -n "$EXPECTED_HASH" ] && [ "$ACTUAL_HASH" != "$EXPECTED_HASH" ]; then
                pass "Test 2: Tampered file checksum differs from manifest (tamper detected)"
            elif [ -z "$EXPECTED_HASH" ]; then
                # Try decryption -- tampered data should fail to decrypt properly
                DECRYPT_TMP=$(mktemp)
                TEMP_RESOURCES+=("$DECRYPT_TMP")
                if decrypt_backup_file "$TAMPER_TARGET" "$DECRYPT_TMP" "$KEY_FILE"; then
                    # Decryption might succeed but produce garbage -- check with pg_restore
                    if docker cp "$DECRYPT_TMP" "${CONTAINER}:/tmp/tamper_verify.dump" 2>/dev/null && \
                       docker exec "$CONTAINER" pg_restore --list /tmp/tamper_verify.dump >/dev/null 2>&1; then
                        fail "Test 2: Tampered backup still passes validation (unlikely but possible)"
                    else
                        pass "Test 2: Tampered backup fails content validation"
                    fi
                    docker exec -u root "$CONTAINER" rm -f /tmp/tamper_verify.dump 2>/dev/null || true
                else
                    pass "Test 2: Tampered backup fails decryption"
                fi
            else
                fail "Test 2: Tampered file checksum still matches manifest"
            fi
        else
            skip "Test 2: database.dump.enc not found in backup"
        fi
    fi
fi

# ===========================================================================
# Test 3: Wrong Encryption Key
# ===========================================================================
section "Test 3: Wrong Encryption Key"

LATEST_BACKUP=$(backup_bundles "$BACKUP_ROOT" | sed -n 1p)
if [ -z "$LATEST_BACKUP" ]; then
    skip "Test 3: no backup found"
elif [ ! -f "$LATEST_BACKUP/database.dump.enc" ]; then
    skip "Test 3: no database.dump.enc in latest backup"
else
    WRONG_KEY_FILE=$(mktemp)
    TEMP_RESOURCES+=("$WRONG_KEY_FILE")
    echo "this-is-a-completely-wrong-encryption-key-for-testing-purposes" > "$WRONG_KEY_FILE"

    DECRYPT_TMP=$(mktemp)
    TEMP_RESOURCES+=("$DECRYPT_TMP")

    if decrypt_backup_file "$LATEST_BACKUP/database.dump.enc" "$DECRYPT_TMP" "$WRONG_KEY_FILE"; then
        # OpenSSL may exit 0 but produce garbage -- validate content
        if [ -s "$DECRYPT_TMP" ] && file "$DECRYPT_TMP" 2>/dev/null | grep -i "postgresql\|data\|archive" >/dev/null; then
            fail "Test 3: Decryption with wrong key produced valid-looking output"
        else
            pass "Test 3: Wrong key produces unreadable output (garbage data)"
        fi
    else
        pass "Test 3: Decryption with wrong key failed as expected"
    fi
fi

# ===========================================================================
# Test 4: Restore to Temporary Container (optional, --full-dr)
# ===========================================================================
section "Test 4: Restore to Temporary Container"

if [ "$FULL_DR" = false ]; then
    skip "Test 4: skipped (run with --full-dr to enable)"
elif [ "$POSTGRES_RUNNING" = false ]; then
    skip "Test 4: source PostgreSQL container not running"
elif [ "$KEY_AVAILABLE" = false ]; then
    skip "Test 4: encryption key not available"
else
    LATEST_BACKUP=$(backup_bundles "$BACKUP_ROOT" | sed -n 1p)
    if [ -z "$LATEST_BACKUP" ] || [ ! -f "$LATEST_BACKUP/database.dump.enc" ]; then
        skip "Test 4: no valid backup found"
    else
        DR_CONTAINER="chronicle-dr-test-$$"
        TEMP_RESOURCES+=("container:$DR_CONTAINER")

        log "Starting temporary PostgreSQL container: $DR_CONTAINER"

        # Detect the postgres image used by the source container
        PG_IMAGE=$(docker inspect "$CONTAINER" --format='{{.Config.Image}}' 2>/dev/null || echo "postgres:18")

        # A cluster initialized as the deployment's postgres service initializes one
        # (docker-compose.traefik.yml): its roles are the ones init-db-roles.sql creates, not the
        # backup's, so a backup granting to any other role is refused here as a restore onto a
        # rebuilt host refuses it; pg_tde, pgaudit and pg_stat_statements preloaded, tde_heap the
        # default access method, the file key provider's principal key on the database and pgaudit
        # created (init-audit-immutability.sh).
        DR_APP_PASSWORD=$(openssl rand -hex 24)
        docker run -d \
            --name "$DR_CONTAINER" \
            --network none \
            -e POSTGRES_USER="$DB_USER" \
            -e POSTGRES_PASSWORD="dr-test-password" \
            -e POSTGRES_APP_PASSWORD="$DR_APP_PASSWORD" \
            -e POSTGRES_DB="$DB_NAME" \
            -e POSTGRES_INITDB_ARGS=--encoding=UTF8 \
            -e ENABLE_PG_TDE=1 \
            -e PG_TDE_KEY_PROVIDER=file \
            -v "$PROJECT_ROOT/docker/init-db-roles.sql:/docker-entrypoint-initdb.d/10-init-db-roles.sql:ro" \
            -v "$PROJECT_ROOT/docker/hetzner/postgres/set-app-role-password.sh:/docker-entrypoint-initdb.d/15-set-app-role-password.sh:ro" \
            -v "$PROJECT_ROOT/selfhost/database-app-role.sql:/etc/chronicle/database-app-role.sql:ro" \
            -v "$PROJECT_ROOT/docker/init-db-encryption.sh:/docker-entrypoint-initdb.d/20-init-db-encryption.sh:ro" \
            -v "$PROJECT_ROOT/docker/init-audit-immutability.sh:/docker-entrypoint-initdb.d/30-init-audit-immutability.sh:ro" \
            "$PG_IMAGE" postgres -c password_encryption=scram-sha-256 \
            -c shared_preload_libraries=pg_tde,pgaudit,pg_stat_statements \
            -c default_table_access_method=tde_heap >/dev/null 2>&1

        # Wait for the temporary container to be ready: over TCP, which the entrypoint's
        # temporary server running the initialization scripts does not listen on.
        log "Waiting for temporary container to accept connections..."
        READY=false
        for _ in {1..90}; do
            if docker exec "$DR_CONTAINER" pg_isready -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
                READY=true
                break
            fi
            sleep 1
        done

        if [ "$READY" = false ]; then
            fail "Test 4a: Temporary PostgreSQL container did not become ready"
        else
            log "Temporary container ready. Decrypting and restoring backup..."

            # Decrypt the backup
            RESTORE_TMP=$(mktemp)
            TEMP_RESOURCES+=("$RESTORE_TMP")

            if decrypt_backup_file "$LATEST_BACKUP/database.dump.enc" "$RESTORE_TMP" "$KEY_FILE"; then

                # Copy dump into the DR container and restore
                docker cp "$RESTORE_TMP" "${DR_CONTAINER}:/tmp/restore.dump" 2>/dev/null
                docker exec -u root "$DR_CONTAINER" chmod 644 /tmp/restore.dump 2>/dev/null

                # The dump is restored with its privileges, as restore-chronicle.sh restores it
                # (docker/restore-privileges.sh): every role they name must be one this cluster
                # has, checked before anything is loaded, and no role is created for the backup;
                # the privileges init-db-roles.sql left are reset, the backup's extensions created
                # under its default privileges, the dump loaded, its database privileges applied.
                # The result must be the backup's privilege statements, each relevant role's
                # effective privileges must be what the restored ACLs grant it
                # (docker/drill-privileges.sh) and what it holds on the source database, and the
                # runtime role's needs and denials (docker/restore-privileges.sh) must hold.
                DR_LOADED=false
                if ! load_backup_privilege_statements; then
                    fail "Test 4a: the backup's privileges could not be read"
                elif ! verify_backup_privilege_roles; then
                    fail "Test 4a: the backup grants to a role a rebuilt deployment (init-db-roles.sql) does not have: a restore refuses it, and nothing was loaded"
                elif ! reset_target_privileges "$DB_NAME" || ! apply_backup_default_privileges "$DB_NAME" \
                    || ! create_backup_extensions "$DB_NAME" || ! reset_target_privileges "$DB_NAME"; then
                    fail "Test 4a: the temporary database could not be prepared as a restore prepares its target"
                elif DR_RESTORE_OUTPUT=$(docker exec "$DR_CONTAINER" pg_restore -U "$DB_USER" -d "$DB_NAME" \
                    --no-owner --exit-on-error \
                    /tmp/restore.dump 2>&1); then
                    DR_LOADED=true
                    pass "Test 4a: Backup restored successfully to temporary container"
                else
                    fail "Test 4a: Backup restore failed: $(printf '%s' "$DR_RESTORE_OUTPUT" | tail -n 3 | tr '\n' ' ')"
                fi
                if [ "$DR_LOADED" = true ]; then
                    if apply_backup_database_privileges "$DB_NAME" && verify_restored_privileges_equal_backup "$DB_NAME"; then
                        pass "Test 4a: the restored database has the backup's privileges"
                    else
                        fail "Test 4a: the restored database's privileges are not the backup's"
                    fi
                    if verify_effective_privileges "$DB_NAME"; then
                        pass "Test 4a: each role's effective privileges on the restored database are what the backup's ACLs grant"
                    else
                        fail "Test 4a: a role's effective privileges on the restored database are not what the backup's ACLs grant"
                    fi
                    if DR_ROLES=$(drill_relevant_roles) \
                        && DR_SOURCE_HELD=$(source_psql -v ON_ERROR_STOP=1 -qAt -v roles="$DR_ROLES" \
                            <<<"$DRILL_EFFECTIVE_PRIVILEGES_SQL" | grep '^held|') \
                        && DR_RESTORED_HELD=$(privilege_sql "$DB_NAME" -v roles="$DR_ROLES" <<<"$DRILL_EFFECTIVE_PRIVILEGES_SQL" | grep '^held|'); then
                        if [ "$DR_SOURCE_HELD" = "$DR_RESTORED_HELD" ]; then
                            DR_RESET=$(grep 'pg_stat_statements_reset(' <<<"$DR_SOURCE_HELD" | cut -d'|' -f2 | tr '\n' ' ' | sed 's/ $//' || true)
                            pass "Test 4a: each role's effective privileges on the restored database are the source's ($(wc -l <<<"$DR_SOURCE_HELD" | tr -d ' ') privileges held; EXECUTE on pg_stat_statements_reset: ${DR_RESET:-none of them})"
                        else
                            fail "Test 4a: effective privileges differ from the source's: $(diff <(printf '%s\n' "$DR_SOURCE_HELD") <(printf '%s\n' "$DR_RESTORED_HELD") | sed -n 's/^</source only:/p; s/^>/restored only:/p' | sed -n '1,20p' | tr '\n' ' ')"
                        fi
                    else
                        fail "Test 4a: the effective privileges of the source and restored databases could not be read"
                    fi
                    if verify_runtime_role_privileges "Test 4a" "$DB_NAME"; then
                        pass "Test 4a: the runtime roles' needs and denials hold on the restored database"
                    else
                        fail "Test 4a: the runtime roles' needs or denials do not hold on the restored database"
                    fi
                fi

                # Compare row counts between source and restored databases
                log "Comparing row counts between source and restored databases..."

                # Get table names from the restored database
                TABLES=$(docker exec "$DR_CONTAINER" psql -U "$DB_USER" -d "$DB_NAME" -t -A \
                    -c "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename;" 2>/dev/null || echo "")

                if [ "$DR_LOADED" != true ]; then
                    skip "Test 4b: nothing was restored to compare"
                elif [ -z "$TABLES" ]; then
                    fail "Test 4b: No tables found in restored database"
                else
                    MISMATCH=0
                    COMPARED=0
                    while IFS= read -r table; do
                        [ -z "$table" ] && continue

                        SOURCE_COUNT=$(source_psql -t -A \
                            -c "SELECT COUNT(*) FROM \"$table\";" </dev/null 2>/dev/null || echo "error")
                        RESTORED_COUNT=$(docker exec "$DR_CONTAINER" psql -U "$DB_USER" -d "$DB_NAME" -t -A \
                            -c "SELECT COUNT(*) FROM \"$table\";" 2>/dev/null || echo "error")

                        if [ "$SOURCE_COUNT" = "error" ] || [ "$RESTORED_COUNT" = "error" ]; then
                            continue
                        fi

                        ((COMPARED++)) || true
                        if [ "$SOURCE_COUNT" != "$RESTORED_COUNT" ]; then
                            log "  Row count mismatch: $table (source=$SOURCE_COUNT, restored=$RESTORED_COUNT)"
                            ((MISMATCH++)) || true
                        fi
                    done <<< "$TABLES"

                    if [ "$COMPARED" -eq 0 ]; then
                        fail "Test 4b: Could not compare any tables"
                    elif [ "$MISMATCH" -eq 0 ]; then
                        pass "Test 4b: Row counts match across $COMPARED tables"
                    else
                        fail "Test 4b: Row count mismatches in $MISMATCH of $COMPARED tables"
                    fi
                fi

                docker exec -u root "$DR_CONTAINER" rm -f /tmp/restore.dump 2>/dev/null || true
            else
                fail "Test 4a: Could not decrypt backup for restore"
            fi
        fi

        # Cleanup happens via trap, but remove container early to free port
        docker rm -fv "$DR_CONTAINER" >/dev/null 2>&1 || true
    fi
fi

# ===========================================================================
# Test 5: TDE Keyring Backup Check
# ===========================================================================
section "Test 5: TDE Keyring Backup Check"

LATEST_BACKUP=$(backup_bundles "$BACKUP_ROOT" | sed -n 1p)
if [ -z "$LATEST_BACKUP" ]; then
    skip "Test 5: no backup found"
else
    if [ -f "$LATEST_BACKUP/tde-keyring.tar.gz.enc" ]; then
        # Verify the keyring archive is non-trivial (not empty)
        KEYRING_SIZE=$(stat -c%s "$LATEST_BACKUP/tde-keyring.tar.gz.enc" 2>/dev/null || echo "0")
        if [ "$KEYRING_SIZE" -gt 100 ]; then
            pass "Test 5a: TDE keyring backup present (${KEYRING_SIZE} bytes)"
        else
            warn "Test 5a: TDE keyring backup file is suspiciously small (${KEYRING_SIZE} bytes)"
        fi

        # If we have the key, validate the archive contents
        if [ "$KEY_AVAILABLE" = true ]; then
            KEYRING_TMP=$(mktemp)
            TEMP_RESOURCES+=("$KEYRING_TMP")
            if decrypt_backup_file "$LATEST_BACKUP/tde-keyring.tar.gz.enc" "$KEYRING_TMP" "$KEY_FILE"; then
                ENTRY_COUNT=$(tar -tzf "$KEYRING_TMP" 2>/dev/null | wc -l)
                if [ "$ENTRY_COUNT" -gt 0 ]; then
                    pass "Test 5b: TDE keyring archive valid ($ENTRY_COUNT entries)"
                else
                    fail "Test 5b: TDE keyring archive is empty"
                fi
            else
                fail "Test 5b: TDE keyring archive failed to decrypt"
            fi
        else
            skip "Test 5b: cannot validate keyring contents without encryption key"
        fi
    else
        fail "Test 5a: TDE keyring backup NOT found in latest backup"
        warn "Test 5: Without TDE keyring, encrypted database data is UNRECOVERABLE"
    fi
fi

# ===========================================================================
# Test 6: Backup Recency
# ===========================================================================
section "Test 6: Backup Recency"

LATEST_BACKUP=$(backup_bundles "$BACKUP_ROOT" | sed -n 1p)
if [ -z "$LATEST_BACKUP" ]; then
    skip "Test 6: no backups found"
else
    # The manifest records an offset, including during a repeated local hour.
    BACKUP_TS=""
    if STAMP=$(jq -er '.timestamp | select(type == "string" and length > 0)' "$LATEST_BACKUP/manifest.json"); then
        BACKUP_TS=$(date -d "$STAMP" +%s) || BACKUP_TS=""
    fi
    NOW_TS=$(date +%s)
    if [[ -z "$BACKUP_TS" || "$BACKUP_TS" -gt "$NOW_TS" ]]; then
        fail "Test 6: Most recent backup timestamp is unreadable or in the future"
    elif AGE_HOURS=$(( (NOW_TS - BACKUP_TS) / 3600 )) && (( NOW_TS - BACKUP_TS <= 48*3600 )); then
        pass "Test 6: Most recent backup is ${AGE_HOURS} hours old (within 48h threshold)"
    else
        AGE_DAYS=$(( AGE_HOURS / 24 ))
        warn "Test 6: Most recent backup is ${AGE_DAYS} days old (${AGE_HOURS}h) -- exceeds 48h threshold"
    fi
fi

# ===========================================================================
# Test 7: Backup Encryption Strength
# ===========================================================================
section "Test 7: Backup Encryption Strength"

if [ "$KEY_AVAILABLE" = false ]; then
    skip "Test 7: encryption key file not found"
else
    # Check file permissions
    KEY_PERMS=$(stat -c%a "$KEY_FILE" 2>/dev/null || echo "unknown")
    if [ "$KEY_PERMS" = "600" ] || [ "$KEY_PERMS" = "400" ]; then
        pass "Test 7a: Encryption key file permissions are restrictive ($KEY_PERMS)"
    else
        fail "Test 7a: Encryption key file permissions too open ($KEY_PERMS) -- should be 600 or 400"
    fi

    # Check key length
    KEY_LENGTH=$(wc -c < "$KEY_FILE" 2>/dev/null | tr -d ' ')
    if [ "$KEY_LENGTH" -ge 32 ]; then
        pass "Test 7b: Encryption key length is sufficient (${KEY_LENGTH} chars)"
    else
        fail "Test 7b: Encryption key too short (${KEY_LENGTH} chars) -- minimum 32 recommended"
    fi

    # Check key is not stored inside the backup directory
    KEY_REALPATH=$(realpath "$KEY_FILE" 2>/dev/null || echo "$KEY_FILE")
    BACKUP_REALPATH=$(realpath "$BACKUP_ROOT" 2>/dev/null || echo "$BACKUP_ROOT")
    if [[ "$KEY_REALPATH" == "$BACKUP_REALPATH"* ]]; then
        warn "Test 7c: Encryption key is stored inside backup directory -- should be stored separately"
    else
        pass "Test 7c: Encryption key stored outside backup directory"
    fi
fi

# ===========================================================================
# Test 8: Production Recoverability Artifact Set
# ===========================================================================
section "Test 8: Production Recoverability Artifact Set"

LATEST_BACKUP=$(backup_bundles "$BACKUP_ROOT" | sed -n 1p)
if [ -z "$LATEST_BACKUP" ]; then
    skip "Test 8: no backups found"
elif [ ! -f "$LATEST_BACKUP/manifest.json" ]; then
    fail "Test 8a: manifest.json missing"
else
    REQUIRED_ARTIFACTS=(
        "database.dump.enc"
        "tde-keyring.tar.gz.enc"
        "config-secrets.tar.gz.enc"
        "deployment-manifest.tar.gz.enc"
        "audit-logs.tar.gz.enc"
    )

    MISSING=0
    for artifact in "${REQUIRED_ARTIFACTS[@]}"; do
        if [ ! -f "$LATEST_BACKUP/$artifact" ]; then
            fail "Test 8a: required artifact missing: $artifact"
            MISSING=$((MISSING + 1))
            continue
        fi
        if ! grep -q "\"$artifact\"" "$LATEST_BACKUP/manifest.json"; then
            fail "Test 8a: required artifact not declared in manifest: $artifact"
            MISSING=$((MISSING + 1))
        fi
    done
    if [ "$MISSING" -eq 0 ]; then
        pass "Test 8a: required production recovery artifacts are present and declared"
    fi

    if [ "$KEY_AVAILABLE" = false ]; then
        skip "Test 8b: cannot decrypt artifact bundles without encryption key"
    else
        CONFIG_TMP=$(mktemp); TEMP_RESOURCES+=("$CONFIG_TMP")
        if [ -f "$LATEST_BACKUP/config-secrets.tar.gz.enc" ] && \
           decrypt_backup_file "$LATEST_BACKUP/config-secrets.tar.gz.enc" "$CONFIG_TMP" "$KEY_FILE" && \
           tar -tzf "$CONFIG_TMP" 2>/dev/null | grep -E '(^|/)\.env.production.local$|(^|/)\.env$' >/dev/null; then
            pass "Test 8b: config/secrets bundle decrypts and includes env config"
        else
            fail "Test 8b: config/secrets bundle missing, invalid, or lacks env config"
        fi

        DEPLOY_TMP=$(mktemp); TEMP_RESOURCES+=("$DEPLOY_TMP")
        if [ -f "$LATEST_BACKUP/deployment-manifest.tar.gz.enc" ] && \
           decrypt_backup_file "$LATEST_BACKUP/deployment-manifest.tar.gz.enc" "$DEPLOY_TMP" "$KEY_FILE" && \
           tar -tzf "$DEPLOY_TMP" 2>/dev/null | grep 'deployment/deployment-manifest.json' >/dev/null; then
            pass "Test 8c: deployment manifest bundle decrypts and includes deployment manifest"
        else
            fail "Test 8c: deployment manifest bundle missing or invalid"
        fi

        AUDIT_TMP=$(mktemp); TEMP_RESOURCES+=("$AUDIT_TMP")
        if [ -f "$LATEST_BACKUP/audit-logs.tar.gz.enc" ] && \
           decrypt_backup_file "$LATEST_BACKUP/audit-logs.tar.gz.enc" "$AUDIT_TMP" "$KEY_FILE" && \
           tar -tzf "$AUDIT_TMP" 2>/dev/null | grep '^chronicle' >/dev/null; then
            pass "Test 8d: audit log bundle decrypts and includes chronicle log tree"
        else
            fail "Test 8d: audit log bundle missing or invalid"
        fi
    fi
fi

# ===========================================================================
# Summary
# ===========================================================================
echo ""
printf "${BOLD}=============================${RESET}\n"
printf "${BOLD}  Backup DR Test Summary${RESET}\n"
printf "${BOLD}=============================${RESET}\n"
printf "${GREEN}  PASS: %d${RESET}\n" "$PASS_COUNT"
printf "${RED}  FAIL: %d${RESET}\n" "$FAIL_COUNT"
printf "${YELLOW}  WARN: %d${RESET}\n" "$WARN_COUNT"
printf "${YELLOW}  SKIP: %d${RESET}\n" "$SKIP_COUNT"
TOTAL=$((PASS_COUNT + FAIL_COUNT + WARN_COUNT + SKIP_COUNT))
printf "  TOTAL: %d\n" "$TOTAL"
printf "${BOLD}=============================${RESET}\n"

if [ "$FAIL_COUNT" -gt 0 ]; then
    printf "${RED}RESULT: FAILED${RESET}\n"
    exit 1
elif [ "$WARN_COUNT" -gt 0 ]; then
    printf "${YELLOW}RESULT: PASSED WITH WARNINGS${RESET}\n"
    exit 0
else
    printf "${GREEN}RESULT: PASSED${RESET}\n"
    exit 0
fi
