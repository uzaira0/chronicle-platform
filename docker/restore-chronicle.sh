#!/bin/bash
# Chronicle Disaster Recovery Script
# Guided restoration from encrypted backups.
#
# Usage:
#   ./restore-chronicle.sh <backup-directory> [encryption-key-file]
#
# Examples:
#   ./restore-chronicle.sh /opt/chronicle/backups/20260225_020000
#   ./restore-chronicle.sh /opt/chronicle/backups/20260225_020000 /path/to/backup-key
#
# This script will:
#   1. Verify backup integrity: checksums, every archive, the database dump and the backup's
#      record of the manifest's TDE principal key
#      Then the live cluster, before any config file is replaced or any service stops: the target
#      database by its exact name, every role the backup's privileges name, and how the backup's
#      principal key joins the live keyring. A missing grantee or a key another database uses is
#      refused with everything as it was. When the project's postgres does not run, it alone is
#      started for these checks (and stopped again on a refusal); only a fresh host, with no
#      postgres container or data volume, has no cluster to check before step 3
#   2. Decrypt and restore config/secrets
#   3. Start postgres only
#   4. Check the dump in that PostgreSQL, and again the target database and the keyring; then add
#      the backup's key when the keyring lacks it (every other key and keyring file stays)
#   5. Drop the database; only then, when the live key of that name differs and only the target
#      used it, put the backup's key in that record's place; create the database and restore the
#      dump
#   6. Apply schema migrations with a one-shot runner
#   7. Re-enable TDE encryption
#   8. Restore audit logs when required by the manifest
#   9. Start all services
#  10. Run health checks and quiesce application writers on failure
#
# The deployment restored is the one Compose resolves for these files and the env file
# (CHRONICLE_RESTORE_ENV_FILE, else .env.production.local, else .env, beside this script): its
# project is the shell's COMPOSE_PROJECT_NAME, else the env file's, else the Compose file's name;
# its database and role are the shell's POSTGRES_DB and POSTGRES_USER, else the env file's, else
# chronicle. scripts/deploy.sh prints this command with all of them set for the failed deployment.
# The database is replaced only in a postgres container of that project that runs that database.
# Database and role are taken by their exact names (Study_A is not study_a): SQL quotes them as
# identifiers, and the database is checked through a connection made to that name before it is
# dropped.
#
# A bundle names the deployment it was taken of (manifest schema_version 3: deployment.compose_project,
# .database, .role), and the restore refuses one of another deployment. The published release
# (2026.12.x) wrote schema_version 2, whose manifest names no deployment. Such a bundle is restored
# only when the live deployment shows it was taken of it, before anything changes
# (identify_legacy_v2_bundle), and the operator confirms it (confirm_legacy_v2_provenance: a clone
# of this deployment would match all of the following, so CHRONICLE_RESTORE_V2_CONFIRM must name
# the bundle's sha256): the live database exists under this name and is encrypted under the
# manifest's principal key; with the file provider the bundle's record of that key is the live
# keyring's, byte for byte (the key material is random per deployment); the dump's own header names
# this database and its tables are owned by this role; and the dump's Flyway history is the live
# database's, installed_on of every migration included (the times this deployment ran them). The
# log says LEGACY_V2_RESTORE with what matched. Without a running target database there is nothing
# to identify a v2 bundle by, and the restore refuses; it never falls back to the default names.
#
# The database comes back with the backup's privileges (docker/restore-privileges.sh, which the
# Hetzner restores share). pg_restore runs every GRANT, REVOKE and ALTER DEFAULT PRIVILEGES of the
# dump (only ownership is not taken from it: DB_USER restores and owns every object, as it did in
# the backup); the backup's extensions are created first under the backup's default privileges,
# as the source created them; the database's own privileges are applied from the dump too; and
# step 5 checks that what the restored database holds is the backup's, statement for statement.
# The roles they name are cluster-wide and not in the dump; step 1 refuses, before anything
# changes, when one is missing (and step 4 checks again on the postgres step 3 starts). Step 1 also
# rehearses every privilege step on the dump's schema in a scratch database of the live cluster
# (rehearse_backup_privileges): a database ACL in a quoted name ("Study_A"), a database-wide
# default privilege and a default scoped to a schema the dump creates all restore there before
# the old database is dropped, and a backup whose privileges would not is refused then. Steps 7 and 10 check the runtime role chronicle_app reads the
# application's tables and still lacks what docker/init-db-roles.sql revokes.
#
# Before it first changes anything (the config files, the services, the keyring or the database:
# right after the live checks of step 1), the restore writes restore-in-progress in the project's record folder (docker/deployment-state.sh,
# beside the deploy lock it holds), and it removes that record only when a restore has passed the
# final health and database checks of step 10. A restore that stops in between (interrupted, a
# failed step, or the application not healthy) leaves the record: scripts/deploy.sh then refuses
# to deploy, roll back or adopt records for the project, because the database may hold part of a
# backup whatever schema it reports. Running the restore again is how to finish: it proceeds while
# the record is there and removes it once it passes, keeping the record's target (a run for another
# database or role is refused), its STARTED and the database's PHASE until it moves on. A refusal in
# the live checks changes nothing and writes no record. The record names the bundle by the SHA-256 of its verified files, how it
# was shown to be this deployment's, and the phase reached (dropping, dropped, creating, created,
# loading, loaded, migrating, starting). A v2 bundle's proof needs the old live database, which an
# interrupted restore may have dropped: a retry of the same bundle into the same target takes the
# proof from the record (LEGACY_V2_RESTORE resumed) and runs the database steps again from the DROP.

set -euo pipefail

# shellcheck source=docker/backup-format.sh
source "$(dirname "${BASH_SOURCE[0]}")/backup-format.sh"
# shellcheck source=docker/deployment-state.sh
source "$(dirname "${BASH_SOURCE[0]}")/deployment-state.sh"
# shellcheck source=docker/restore-privileges.sh
source "$(dirname "${BASH_SOURCE[0]}")/restore-privileges.sh"
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_KEY="/etc/chronicle/backup-encryption-key"
COMPOSE_FILE="${SCRIPT_DIR}/docker-compose.traefik.yml"
COMPOSE_PROD_FILE="${SCRIPT_DIR}/docker-compose.production.yml"
COMPOSE_PROJECT=""           # resolve_restore_target
CONTAINER="chronicle-postgres"
DB_USER=""
DB_NAME=""
DB_HOST="127.0.0.1"
AUDIT_VOLUME=""              # the project's audit_logs volume
RESTORE_STATE_PARENT="${CHRONICLE_RESTORE_STATE_DIR:-/var/lib/chronicle/restore}"
AUDIT_HELPER_IMAGE="docker.io/library/alpine:3.20.10@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc"
JQ_COMMAND="${CHRONICLE_RESTORE_JQ:-jq}"
TEMP_FILES=()
TEMP_DIRS=()
CONTAINER_DUMP_PATH="/tmp/chronicle-restore-$$-${RANDOM}.dump"
CONTAINER_DUMP_STAGED=false
# The keyring directory is the whole cluster's: other databases keep their file-provider keys in
# it, in chronicle-keyring.per or files of their own. The restore adds the one key the target
# needs and leaves every other key and file as it is.
TDE_KEYRING_DIR="/var/lib/postgresql/tde-keyring"
# The file the chronicle-file-vault provider reads (migrate-tde.sh KEYRING_FILE, init-db-encryption.sh).
TDE_KEYRING_FILE_NAME="chronicle-keyring.per"
TDE_KEYRING_PATH="${TDE_KEYRING_DIR}/${TDE_KEYRING_FILE_NAME}"
# Every Chronicle writer of chronicle-keyring.per takes an exclusive flock on this file, in the
# tde-keyring volume beside it and in the postgres container, from its checks of the names and
# digests of the records through its write and the read that confirms it; a reader takes it
# shared. Two writers of the same key therefore never both pass their checks before either
# writes. pg_tde's own SQL key functions do not take it.
TDE_KEYRING_LOCK="${TDE_KEYRING_DIR}/.chronicle-keyring.lock"
TDE_KEYRING_LOCK_SECONDS=120
# pg_tde 2.x file provider: the file is one fixed-size record per key, the key name NUL-padded to
# 256 bytes, then the key bytes (32) and their length (4); pg_tde reads the first record with a
# name. tests/security/restore-identifiers-keyring.sh exercises it on the pinned Percona image.
TDE_KEYRING_RECORD_SIZE=292
TDE_KEYRING_NAME_SIZE=256
BACKUP_TDE_KEY_RECORD=""     # the backup's record of the manifest's principal key
TDE_KEYRING_ACTION=none      # none | create | append | replace
TDE_KEYRING_INDEX=""         # replace: the index of the live record of that name
TDE_KEYRING_LIVE_RECORD=""   # replace: the SHA-256 of that live record when it was checked
CONFIG_INSTALLED=false       # step 2 replaced the config files with the backup's
SERVICES_STOPPED=false       # step 3 stopped the project's services
# The backup's key record, copied into the container for install_tde_keyring.
CONTAINER_KEYRING_STAGE="${TDE_KEYRING_DIR}/.${TDE_KEYRING_FILE_NAME}.restore-$$-${RANDOM}"
CONTAINER_KEYRING_STAGED=false
CONFIG_TRANSACTION_ACTIVE=false
CONFIG_TRANSACTION_ROOT=""
CONFIG_TRANSACTION_ROLLBACK=""
CONFIG_TRANSACTION_TARGETS=()
CONFIG_TRANSACTION_BACKED_UP=()
CONFIG_TRANSACTION_INSTALLED=()
APPLICATION_START_ATTEMPTED=false
MIGRATION_CONTAINER="chronicle-restore-migrate-$$"
MIGRATION_RUN_ACTIVE=false
RESTORE_LOCK_DIR=""
RESTORE_LOCK_HELD=false
RESTORE_RECORD=""            # <project record folder>/restore-in-progress
BUNDLE_FORMAT=""             # the manifest's schema_version: BACKUP_MANIFEST_VERSION, or 2
BUNDLE_SHA256=""             # the bundle's identity: SHA-256 of its verified files (step 1)
BUNDLE_IDENTITY=""           # how the bundle was shown to be this deployment's (restore-in-progress IDENTITY)
LEGACY_V2=false              # a v2 bundle of the published release (see the header)
RESTORE_START_DIR="$PWD"     # the caller's directory, against which relative arguments resolve
RESTORE_RERUN=""             # the command that runs this restore again (build_restore_rerun)
RESTORE_RERUN_HINT=""        # set by a refusal whose remedy is running that command (refuse_in_preflight)
# The caller's environment settings the restore (or Compose and Docker under it) reads and that
# change what it does; the rerun command repeats each one the caller set.
RESTORE_RERUN_SETTINGS=(
    DOCKER_HOST DOCKER_CONTEXT COMPOSE_PROJECT_NAME POSTGRES_DB POSTGRES_USER
    CHRONICLE_RESTORE_ENV_FILE CHRONICLE_RESTORE_STATE_DIR CHRONICLE_DEPLOY_STATE_ROOT
    CHRONICLE_RESTORE_JQ CHRONICLE_AUDIT_VOLUME
)
LEGACY_V2_LEFT_OUT=()        # files a v2 config archive carries that the restore does not install
RESTORE_RUN_DIR=""

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BOLD='\033[1m'
NC='\033[0m'

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
log_ok() { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${GREEN}OK${NC} $*"; }
log_err() { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${RED}ERROR${NC} $*" >&2; }
log_warn() { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] ${YELLOW}WARN${NC} $*"; }
log_step() { echo -e "\n${BOLD}=== Step $1: $2 ===${NC}"; }

prepare_restore_workspace() {
    if [[ "$RESTORE_STATE_PARENT" != /* ]] \
        || [ "$RESTORE_STATE_PARENT" = / ] \
        || [ "$RESTORE_STATE_PARENT" = /tmp ] \
        || [ "$RESTORE_STATE_PARENT" = /var/tmp ] \
        || [ -L "$RESTORE_STATE_PARENT" ]; then
        log_err "Restore state directory must be an absolute, dedicated, non-temporary path"
        return 1
    fi
    if ! mkdir -p "$RESTORE_STATE_PARENT" \
        || ! chmod 700 "$RESTORE_STATE_PARENT" \
        || [ ! -d "$RESTORE_STATE_PARENT" ] \
        || [ -L "$RESTORE_STATE_PARENT" ] \
        || [ ! -O "$RESTORE_STATE_PARENT" ]; then
        log_err "Restore state directory is not a private operator-owned directory: ${RESTORE_STATE_PARENT}"
        return 1
    fi

    RESTORE_LOCK_DIR="${RESTORE_STATE_PARENT}/active.lock"
    if ! mkdir "$RESTORE_LOCK_DIR" 2>/dev/null; then
        log_err "Another restore may already be active; lock is held at ${RESTORE_LOCK_DIR}"
        return 1
    fi
    RESTORE_LOCK_HELD=true
    if ! chmod 700 "$RESTORE_LOCK_DIR"; then
        log_err "Unable to secure the restore ownership lock"
        return 1
    fi

    if ! RESTORE_RUN_DIR=$(mktemp -d "${RESTORE_STATE_PARENT}/run.XXXXXX"); then
        log_err "Unable to create a private restore workspace"
        return 1
    fi
    if [ -z "$RESTORE_RUN_DIR" ] \
        || [[ "$RESTORE_RUN_DIR" != "${RESTORE_STATE_PARENT}/run."* ]] \
        || [ ! -d "$RESTORE_RUN_DIR" ] \
        || [ -L "$RESTORE_RUN_DIR" ] \
        || [ ! -O "$RESTORE_RUN_DIR" ] \
        || ! chmod 700 "$RESTORE_RUN_DIR"; then
        log_err "Restore workspace is not a validated private directory"
        return 1
    fi
    TEMP_DIRS+=("$RESTORE_RUN_DIR")
    export TMPDIR="$RESTORE_RUN_DIR" TMP="$RESTORE_RUN_DIR" TEMP="$RESTORE_RUN_DIR"
}

resolve_jq() {
    if [[ "$JQ_COMMAND" == */* ]]; then
        if [ ! -x "$JQ_COMMAND" ]; then
            log_err "Required jq executable is unavailable: ${JQ_COMMAND}"
            return 1
        fi
        JQ_BIN="$JQ_COMMAND"
        return 0
    fi

    if ! JQ_BIN=$(command -v "$JQ_COMMAND" 2>/dev/null); then
        log_err "jq is required to validate the recovery manifest"
        return 1
    fi
}

decrypt_file() {
    local src="$1"
    local dst="$2"
    openssl enc -aes-256-cbc -d -salt -pbkdf2 -iter "$BACKUP_PBKDF2_ITERATIONS" \
        -in "$src" -out "$dst" -pass "file:${KEY_FILE}" 2>/dev/null
}

sha256() {
    sha256sum "$1" | awk '{print $1}'
}

ARCHIVE_LISTING=""
validate_archive_member_paths() {
    local archive="$1"
    local label="$2"
    local member
    local normalized_member
    local seen_member
    local verbose_listing
    local verbose_entry
    local -a seen_members=()

    ARCHIVE_LISTING=$(mktemp)
    TEMP_FILES+=("$ARCHIVE_LISTING")
    if ! tar -tzf "$archive" > "$ARCHIVE_LISTING" 2>/dev/null || [ ! -s "$ARCHIVE_LISTING" ]; then
        log_err "${label} archive is unreadable or empty"
        return 1
    fi

    verbose_listing=$(mktemp)
    TEMP_FILES+=("$verbose_listing")
    if ! tar -tvzf "$archive" > "$verbose_listing" 2>/dev/null || [ ! -s "$verbose_listing" ]; then
        log_err "${label} archive metadata is unreadable"
        return 1
    fi
    while IFS= read -r verbose_entry || [ -n "$verbose_entry" ]; do
        case "${verbose_entry:0:1}" in
            -|d) ;;
            *)
                log_err "${label} archive contains a link or unsupported member type"
                return 1
                ;;
        esac
    done < "$verbose_listing"

    while IFS= read -r member || [ -n "$member" ]; do
        [ -n "$member" ] || continue
        if [[ "$member" == /* \
            || "$member" == ".." \
            || "$member" == ../* \
            || "$member" == */../* \
            || "$member" == */.. ]]; then
            log_err "${label} archive contains an unsafe member path: ${member}"
            return 1
        fi
        if printf '%s' "$member" | LC_ALL=C grep '[[:cntrl:]]' >/dev/null; then
            log_err "${label} archive contains a control character in a member path"
            return 1
        fi
        normalized_member="${member#./}"
        normalized_member="${normalized_member%/}"
        [ -n "$normalized_member" ] || continue
        for seen_member in ${seen_members[@]+"${seen_members[@]}"}; do
            if [ "$seen_member" = "$normalized_member" ]; then
                log_err "${label} archive contains a duplicate member path: ${normalized_member}"
                return 1
            fi
        done
        seen_members+=("$normalized_member")
    done < "$ARCHIVE_LISTING"
}

extract_validated_archive() {
    local archive="$1"
    local stage="$2"
    local label="$3"
    local unsupported_entry

    if ! validate_archive_member_paths "$archive" "$label"; then
        return 1
    fi
    if ! tar -xzf "$archive" -C "$stage" --no-same-owner --no-same-permissions; then
        log_err "${label} archive extraction failed during preflight"
        return 1
    fi
    unsupported_entry=$(find "$stage" -mindepth 1 ! -type d ! -type f -print -quit)
    if [ -n "$unsupported_entry" ]; then
        log_err "${label} archive contains a link or unsupported entry: ${unsupported_entry#"$stage"/}"
        return 1
    fi
}

validate_config_stage() {
    local stage="$1"
    local env_name="$2"
    local entry
    local relative

    for required_config in \
        "$env_name" \
        rhizome-docker.yaml \
        chronicle-auth.yaml \
        postgres-ssl/server/server.crt \
        postgres-ssl/server/server.key \
        postgres-ssl/ca/ca.crt \
        postgres-ssl/pg_hba-ssl.conf; do
        if [ ! -s "${stage}/${required_config}" ] || [ ! -f "${stage}/${required_config}" ]; then
            log_err "Config archive is missing required regular file: ${required_config}"
            return 1
        fi
    done

    while IFS= read -r -d '' entry; do
        relative="${entry#"$stage"/}"
        # The allowed entries are config_archive_entry_allowed's (backup-format.sh), which
        # backup-chronicle.sh archives and checks by.
        if [ -d "$entry" ]; then
            if ! config_archive_entry_allowed "$relative" "$env_name" dir; then
                log_err "Config archive contains an unexpected directory: ${relative}"
                return 1
            fi
        elif ! config_archive_entry_allowed "$relative" "$env_name" file; then
            # The release's writer archived postgres-ssl/ whole but server.key (the CA private key
            # init-postgres-ssl.sh leaves in ca/ among it). In a v2 archive such a regular file
            # there is left out of the install.
            if [ "$LEGACY_V2" = true ] && [ -f "$entry" ] && [ ! -L "$entry" ] \
                && [[ "$relative" =~ ^postgres-ssl/((ca|server|client)/)?[^/]+$ ]]; then
                LEGACY_V2_LEFT_OUT+=("$relative")
                continue
            fi
            log_err "Config archive contains an unexpected file: ${relative}"
            return 1
        fi
    done < <(find "$stage" -mindepth 1 -print0)
    for relative in ${LEGACY_V2_LEFT_OUT[@]+"${LEGACY_V2_LEFT_OUT[@]}"}; do
        rm -f -- "${stage:?}/${relative}" || return 1
        log_warn "The v2 config archive's ${relative} is not part of the restore contract; it is not installed"
    done
}

# The config archive never carries the CA private key (BACKUP_CONFIG_SSL_FILES in backup-format.sh),
# so the config install would drop the one init-postgres-ssl.sh left on this host with the rest of the
# replaced postgres-ssl/. Every CA private key of the replaced folder (<old ca folder>, the rollback
# copy) is therefore kept: the host's ca.key is moved into the installed <ca folder> as ca.key when
# it is the private key of the restored ca.crt; any other is moved, with a warning, to
# CA_KEY_ARCHIVE, a folder beside postgres-ssl/ that no config install replaces, so a later restore
# keeps it too (keys an earlier release kept as ca/ca.key.before-restore move there as well). When
# the restored ca.crt then has no key, one kept there by an earlier restore that is its key is
# installed. With none, the restored CA has no key here, and init-postgres-ssl.sh --renew issues a
# new CA and certificates. Moving needs no read access to a key; comparing does, and an unreadable
# key is archived unread. Every move is recorded (CONFIG_TRANSACTION_CA_MOVES) and undone by a
# rollback.
CA_KEY_ARCHIVE="${SCRIPT_DIR}/postgres-ssl-kept-keys"
CONFIG_TRANSACTION_CA_MOVES=()   # "<from>|<to>", in the order made
ARCHIVED_CA_KEY=""               # where archive_ca_key put the last key

ca_key_move() { # <from> <to>
    mv -- "$1" "$2" || return 1
    CONFIG_TRANSACTION_CA_MOVES+=("${1}|${2}")
    chmod 600 "$2"
}

# The private key <key> is that of the certificate <certificate>.
ca_key_matches() { # <key> <certificate>
    local certificate_public key_public
    [ -r "$1" ] && [ -f "$2" ] \
        && certificate_public=$(openssl x509 -in "$2" -noout -pubkey 2>/dev/null) \
        && key_public=$(openssl pkey -in "$1" -pubout 2>/dev/null) \
        && [ -n "$certificate_public" ] && [ "$certificate_public" = "$key_public" ]
}

# <key> moved into CA_KEY_ARCHIVE under a name of its own (ARCHIVED_CA_KEY).
archive_ca_key() { # <key>
    local destination suffix=0
    if ! mkdir -p -- "$CA_KEY_ARCHIVE" || ! chmod 700 -- "$CA_KEY_ARCHIVE"; then
        return 1
    fi
    destination="${CA_KEY_ARCHIVE}/ca.key.$(date -u +%Y%m%dT%H%M%SZ).$$"
    while [ -e "${destination}.${suffix}" ] || [ -L "${destination}.${suffix}" ]; do
        suffix=$((suffix + 1))
    done
    ARCHIVED_CA_KEY="${destination}.${suffix}"
    ca_key_move "$1" "$ARCHIVED_CA_KEY"
}

keep_host_ca_key() { # <old ca folder> <ca folder>
    local old_dir=$1 ca_dir=$2 old_key="${1}/ca.key" file
    for file in "$old_dir"/ca.key.before-restore*; do
        [ -f "$file" ] && [ ! -L "$file" ] || continue
        archive_ca_key "$file" || return 1
        log_warn "A CA private key an earlier restore kept as postgres-ssl/ca/$(basename -- "$file") is kept as ${ARCHIVED_CA_KEY}"
    done
    if [ -f "$old_key" ] && [ ! -L "$old_key" ]; then
        if [ -e "${ca_dir}/ca.key" ] || [ -L "${ca_dir}/ca.key" ]; then
            archive_ca_key "$old_key" || return 1
            log_warn "The restored postgres-ssl/ca carries its own ca.key; the host's earlier one is kept as ${ARCHIVED_CA_KEY}"
        elif ca_key_matches "$old_key" "${ca_dir}/ca.crt"; then
            ca_key_move "$old_key" "${ca_dir}/ca.key" || return 1
            log_ok "The host's CA private key belongs to the restored ca.crt and is kept (postgres-ssl/ca/ca.key)"
        else
            archive_ca_key "$old_key" || return 1
            log_warn "The host's CA private key is not the restored ca.crt's; it is kept as ${ARCHIVED_CA_KEY}"
        fi
    fi
    if [ ! -e "${ca_dir}/ca.key" ] && [ ! -L "${ca_dir}/ca.key" ]; then
        for file in "$CA_KEY_ARCHIVE"/ca.key.*; do
            [ -f "$file" ] && [ ! -L "$file" ] || continue
            if ca_key_matches "$file" "${ca_dir}/ca.crt"; then
                ca_key_move "$file" "${ca_dir}/ca.key" || return 1
                log_ok "A CA private key an earlier restore kept (${file}) belongs to the restored ca.crt and is installed as postgres-ssl/ca/ca.key"
                return 0
            fi
        done
        log_warn "The restored CA has no private key on this host: init-postgres-ssl.sh --renew issues a new CA and certificates"
    fi
}

rollback_config_transaction() {
    local rollback_failed=false
    local target
    local index

    [ "$CONFIG_TRANSACTION_ACTIVE" = true ] || return 0

    index=0
    [ -z "${CONFIG_TRANSACTION_INSTALLED+x}" ] || index=${#CONFIG_TRANSACTION_INSTALLED[@]}
    while [ "$index" -gt 0 ]; do
        index=$((index - 1))
        target="${CONFIG_TRANSACTION_INSTALLED[$index]}"
        case "$target" in
            .env.production.local|rhizome-docker.yaml|chronicle-auth.yaml)
                rm -f -- "${SCRIPT_DIR}/${target}" || rollback_failed=true
                ;;
            postgres-ssl)
                # The CA keys keep_host_ca_key moved go back first, last move first.
                local move moves_left=true
                while [ "${#CONFIG_TRANSACTION_CA_MOVES[@]}" -gt 0 ]; do
                    move=${CONFIG_TRANSACTION_CA_MOVES[${#CONFIG_TRANSACTION_CA_MOVES[@]}-1]}
                    if ! mv -- "${move#*|}" "${move%%|*}"; then
                        moves_left=false
                        break
                    fi
                    unset 'CONFIG_TRANSACTION_CA_MOVES[${#CONFIG_TRANSACTION_CA_MOVES[@]}-1]'
                done
                if [ "$moves_left" != true ]; then
                    rollback_failed=true
                else
                    rm -rf -- "${SCRIPT_DIR}/postgres-ssl" || rollback_failed=true
                fi
                ;;
            *)
                log_err "Refusing rollback of unexpected config target: ${target}"
                rollback_failed=true
                ;;
        esac
    done

    index=0
    [ -z "${CONFIG_TRANSACTION_BACKED_UP+x}" ] || index=${#CONFIG_TRANSACTION_BACKED_UP[@]}
    while [ "$index" -gt 0 ]; do
        index=$((index - 1))
        target="${CONFIG_TRANSACTION_BACKED_UP[$index]}"
        if ! mv "${CONFIG_TRANSACTION_ROLLBACK}/${target}" "${SCRIPT_DIR}/${target}"; then
            log_err "Unable to roll back config target: ${target}"
            rollback_failed=true
        fi
    done

    if [ "$rollback_failed" = true ]; then
        log_err "Config rollback is incomplete; preserving rollback material at ${CONFIG_TRANSACTION_ROLLBACK}"
        return 1
    fi
    CONFIG_TRANSACTION_ACTIVE=false
    CONFIG_TRANSACTION_BACKED_UP=()
    CONFIG_TRANSACTION_INSTALLED=()
    return 0
}

restore_validated_config() {
    local source_stage="$1"
    local env_name="$2"
    local install_stage
    local target
    local existing_target

    if ! install_stage=$(mktemp -d "${SCRIPT_DIR}/.chronicle-config-install.XXXXXX"); then
        log_err "Unable to create a config installation stage"
        return 1
    fi
    if [ -z "$install_stage" ] \
        || [[ "$install_stage" != "${SCRIPT_DIR}/.chronicle-config-install."* ]] \
        || [ ! -d "$install_stage" ] \
        || [ -L "$install_stage" ]; then
        log_err "Config installation stage is not a validated private directory"
        return 1
    fi
    TEMP_DIRS+=("$install_stage")
    CONFIG_TRANSACTION_ROOT="$install_stage"
    CONFIG_TRANSACTION_ROLLBACK="${install_stage}/rollback"
    CONFIG_TRANSACTION_TARGETS=(.env.production.local rhizome-docker.yaml chronicle-auth.yaml postgres-ssl)
    CONFIG_TRANSACTION_BACKED_UP=()
    CONFIG_TRANSACTION_INSTALLED=()

    if ! mkdir -p "$CONFIG_TRANSACTION_ROLLBACK" \
        || ! cp "${source_stage}/${env_name}" "${install_stage}/.env.production.local" \
        || ! cp "${source_stage}/rhizome-docker.yaml" "${install_stage}/rhizome-docker.yaml" \
        || ! cp "${source_stage}/chronicle-auth.yaml" "${install_stage}/chronicle-auth.yaml" \
        || ! cp -a "${source_stage}/postgres-ssl" "${install_stage}/postgres-ssl" \
        || ! chmod 600 "${install_stage}/.env.production.local" \
            "${install_stage}/rhizome-docker.yaml" \
            "${install_stage}/chronicle-auth.yaml" \
        || ! find "${install_stage}/postgres-ssl" -type d -exec chmod 700 {} + \
        || ! find "${install_stage}/postgres-ssl" -type f -exec chmod 600 {} +; then
        log_err "Unable to prepare the validated config installation stage"
        return 1
    fi
    # The HBA policy and TLS settings are the checkout's (BACKUP_CONFIG_REPOSITORY_FILES), whatever
    # copies the archive carries.
    for target in "${BACKUP_CONFIG_REPOSITORY_FILES[@]}"; do
        if [ ! -f "${SCRIPT_DIR}/postgres-ssl/${target}" ] || [ -L "${SCRIPT_DIR}/postgres-ssl/${target}" ]; then
            log_err "The checkout has no regular file postgres-ssl/${target} to install; nothing was installed"
            return 1
        fi
        if [ -f "${install_stage}/postgres-ssl/${target}" ] \
            && ! cmp -s "${install_stage}/postgres-ssl/${target}" "${SCRIPT_DIR}/postgres-ssl/${target}"; then
            log_warn "The backup's postgres-ssl/${target} differs from the checkout's; the checkout's is installed"
        fi
        if ! cp "${SCRIPT_DIR}/postgres-ssl/${target}" "${install_stage}/postgres-ssl/${target}" \
            || ! chmod 600 "${install_stage}/postgres-ssl/${target}"; then
            log_err "Unable to stage the checkout's postgres-ssl/${target}"
            return 1
        fi
    done

    CONFIG_TRANSACTION_ACTIVE=true
    for target in ${CONFIG_TRANSACTION_TARGETS[@]+"${CONFIG_TRANSACTION_TARGETS[@]}"}; do
        existing_target="${SCRIPT_DIR}/${target}"
        if [ -e "$existing_target" ] || [ -L "$existing_target" ]; then
            if ! mv "$existing_target" "${CONFIG_TRANSACTION_ROLLBACK}/${target}"; then
                log_err "Unable to stage existing config for replacement: ${target}"
                if ! rollback_config_transaction; then
                    log_err "Immediate config rollback failed"
                fi
                return 1
            fi
            CONFIG_TRANSACTION_BACKED_UP+=("$target")
        fi
    done

    for target in ${CONFIG_TRANSACTION_TARGETS[@]+"${CONFIG_TRANSACTION_TARGETS[@]}"}; do
        if ! mv "${install_stage}/${target}" "${SCRIPT_DIR}/${target}"; then
            log_err "Unable to install restored config atomically: ${target}"
            if ! rollback_config_transaction; then
                log_err "Immediate config rollback failed"
            fi
            return 1
        fi
        CONFIG_TRANSACTION_INSTALLED+=("$target")
    done

    if ! keep_host_ca_key "${CONFIG_TRANSACTION_ROLLBACK}/postgres-ssl/ca" "${SCRIPT_DIR}/postgres-ssl/ca"; then
        log_err "Unable to keep the host's CA private keys (postgres-ssl/ca)"
        if ! rollback_config_transaction; then
            log_err "Immediate config rollback failed"
        fi
        return 1
    fi

    if ! rm -rf -- "$CONFIG_TRANSACTION_ROLLBACK"; then
        log_err "Unable to remove config rollback material"
        if ! rollback_config_transaction; then
            log_err "Immediate config rollback failed"
        fi
        return 1
    fi
    CONFIG_TRANSACTION_ACTIVE=false
    CONFIG_TRANSACTION_BACKED_UP=()
    CONFIG_TRANSACTION_INSTALLED=()
    CONFIG_TRANSACTION_CA_MOVES=()
}

# The env file Compose is given, or nothing.
restore_env_file() {
    if [ -n "${CHRONICLE_RESTORE_ENV_FILE:-}" ]; then
        printf '%s\n' "${CHRONICLE_RESTORE_ENV_FILE}"
    elif [ -f "${SCRIPT_DIR}/.env.production.local" ]; then
        printf '%s\n' "${SCRIPT_DIR}/.env.production.local"
    elif [ -f "${SCRIPT_DIR}/.env" ]; then
        printf '%s\n' "${SCRIPT_DIR}/.env"
    fi
}

env_file_setting() { # <key>: the last value the env file sets, unquoted
    local env_file
    env_file="$(restore_env_file)"
    [ -n "$env_file" ] && [ -f "$env_file" ] || return 0
    awk -v key="$1" 'index($0, key "=") == 1 { value = substr($0, length(key) + 2) } END {
        gsub(/^["\047]|["\047]$/, "", value); print value }' "$env_file"
}

# The deployment this restore replaces. The project is the one Compose resolves for the same files
# while compose_cmd passes no -p yet (--no-interpolate: the name needs no other variable); the
# database and role are what Compose interpolates into the postgres service.
resolve_restore_target() {
    local listed
    if ! listed="$(compose_cmd config --no-interpolate 2>/dev/null)"; then
        log_err "Compose could not load the project for $(restore_env_file)"
        return 1
    fi
    COMPOSE_PROJECT="$(awk '/^name:/ { sub(/^name:[[:space:]]*/, ""); gsub(/["\047]/, ""); print; exit }' <<<"$listed")"
    DB_NAME="${POSTGRES_DB:-$(env_file_setting POSTGRES_DB)}"
    DB_USER="${POSTGRES_USER:-$(env_file_setting POSTGRES_USER)}"
    DB_NAME="${DB_NAME:-chronicle}"
    DB_USER="${DB_USER:-chronicle}"
    if [[ ! "$COMPOSE_PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
        log_err "Compose resolved no valid project name: '${COMPOSE_PROJECT}'"
        return 1
    fi
    if [[ ! "$DB_NAME" =~ ^[A-Za-z_][A-Za-z0-9_]*$ || ! "$DB_USER" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
        log_err "Database '${DB_NAME}' and role '${DB_USER}' must be plain identifiers"
        return 1
    fi
    AUDIT_VOLUME="${COMPOSE_PROJECT}_audit_logs"
}

# The id of Compose project COMPOSE_PROJECT's postgres service container, running or not, found by
# its Compose labels (never by the daemon-global container name chronicle-postgres, which another
# project's container can hold); nothing when the project has none. Fails when Docker cannot be
# asked or the project has more than one.
project_postgres_container() {
    local ids
    if ! ids=$(docker ps --all --no-trunc --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" \
            --filter "label=com.docker.compose.service=postgres" --format '{{.ID}}'); then
        log_err "Unable to ask Docker for the postgres container of Compose project ${COMPOSE_PROJECT}"
        return 1
    fi
    if [[ "$ids" == *$'\n'* ]]; then
        log_err "Compose project ${COMPOSE_PROJECT} has more than one postgres container ($(tr '\n' ' ' <<<"$ids")); refusing to choose"
        return 1
    fi
    printf '%s\n' "$ids"
}

# CONTAINER becomes the id of the project's postgres container (project_postgres_container), which
# every later docker exec, the TDE key setup included, then names.
bind_project_postgres() {
    local id
    id=$(project_postgres_container) || return 1
    if [ -z "$id" ]; then
        log_err "Compose project ${COMPOSE_PROJECT} has no postgres container"
        return 1
    fi
    CONTAINER=$id
}

# The project's postgres data volume (<project>_postgres_data) when it exists, nothing when it does
# not; fails when Docker cannot be asked (that is not a fresh host).
project_postgres_volume() {
    local volumes
    if ! volumes=$(docker volume ls --quiet --filter "name=${COMPOSE_PROJECT}_postgres_data"); then
        log_err "Unable to ask Docker for the postgres data volume of Compose project ${COMPOSE_PROJECT}"
        return 1
    fi
    grep -x -- "${COMPOSE_PROJECT}_postgres_data" <<<"$volumes" || true
}

# Before the preflight looks at or starts anything: CONTAINER becomes the id of the project's own
# postgres service container, found by its Compose labels (project_postgres_container), or nothing
# when the project has none. The daemon-global name chronicle-postgres is never used to find it:
# another project's container can hold that name. When the project has no postgres container and
# that name is held, Compose could not create the project's (step 3 would fail after stopping the
# services), so the restore is refused now, naming the holder, which is left as it is. Fails when
# Docker cannot be asked.
bind_preflight_postgres() {
    local id holder
    id=$(project_postgres_container) || return 1
    if [ -n "$id" ]; then
        CONTAINER=$id
        return 0
    fi
    CONTAINER=""
    if ! holder=$(docker container ls --all --no-trunc --filter "name=^/chronicle-postgres$" \
            --format '{{.ID}} {{.Label "com.docker.compose.project"}}'); then
        log_err "Unable to ask Docker whether the container name chronicle-postgres is in use"
        return 1
    fi
    if [ -n "$holder" ]; then
        log_err "Compose project ${COMPOSE_PROJECT} has no postgres container, and the name chronicle-postgres its postgres service needs is held by container ${holder%% *} of Compose project '${holder#* }': Compose could not create the project's postgres; that container is left as it is"
        return 1
    fi
}

# The postgres container is the target deployment's: it is the postgres service of the Compose
# project and runs the database and role this restore replaces. Checked before the database is
# dropped.
verify_restore_target_container() {
    local labels service
    if ! labels=$(docker inspect "$CONTAINER" --format \
        '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null); then
        log_err "Unable to inspect ${CONTAINER}"
        return 1
    fi
    service=${labels#*|}
    service=${service%%|*}
    if [ "${labels%%|*}" != "$COMPOSE_PROJECT" ] || [ "$service" != postgres ]; then
        log_err "${CONTAINER} is service '${service}' of Compose project '${labels%%|*}', not postgres of '${COMPOSE_PROJECT}'; refusing database replacement"
        return 1
    fi
    labels=${labels#*|}
    if ! grep -qx "POSTGRES_DB=${DB_NAME}" <<<"${labels#*|}" || ! grep -qx "POSTGRES_USER=${DB_USER}" <<<"${labels#*|}"; then
        log_err "${CONTAINER} does not run database ${DB_NAME} as role ${DB_USER}; refusing database replacement"
        return 1
    fi
}

compose_cmd() {
    local args=() anonymous="" env_file
    if [ -n "$COMPOSE_PROJECT" ]; then
        args+=(-p "$COMPOSE_PROJECT")
    fi
    env_file="$(restore_env_file)"
    if [ -n "$env_file" ]; then
        args+=(--env-file "$env_file")
    fi
    args+=(-f "$COMPOSE_FILE")
    if [ -f "$COMPOSE_PROD_FILE" ]; then
        args+=(-f "$COMPOSE_PROD_FILE")
    fi
    # `down` and an orphan removed by `up` leave the removed containers' anonymous volumes: five
    # per container of the Percona image (one per VOLUME path the Compose file mounts nothing
    # over). chronicle_ops lists them before such a command and removes them after it; named
    # volumes are never in the list (selfhost/chronicle_ops/common.py anonymous_volumes_before,
    # after_compose). Without python3 or the selfhost directory beside this one the command runs
    # as it did before.
    if command -v python3 >/dev/null 2>&1 && [ -d "${SCRIPT_DIR}/../selfhost/chronicle_ops" ]; then
        anonymous="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${SCRIPT_DIR}/../selfhost" python3 -c \
            'import sys; from chronicle_ops.common import anonymous_volumes_before; print(*anonymous_volumes_before(sys.argv[1], sys.argv[2:]))' \
            "$COMPOSE_PROJECT" "$@" </dev/null)" || anonymous=""
    fi
    if [ -z "$anonymous" ]; then
        docker compose "${args[@]}" "$@"
        return $?
    fi
    # The subshell has its own signal handlers: an interrupt during Compose still stops Compose,
    # and the removal runs before this script's handlers do.
    (
        trap : HUP INT TERM
        status=0
        docker compose "${args[@]}" "$@" || status=$?
        # From here a signal ends this at once (after_compose_status stops the Docker call it waits
        # for), and the Docker calls together are limited to AFTER_COMPOSE_SECONDS.
        trap - HUP INT TERM
        after=0
        # shellcheck disable=SC2086 # one volume name per word
        PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${SCRIPT_DIR}/../selfhost" python3 -c \
            'import sys; from chronicle_ops.common import after_compose_status; sys.exit(after_compose_status(sys.argv[1], sys.argv[2:]))' "$COMPOSE_PROJECT" $anonymous || after=$?
        if (( after > 128 )); then exit "$after"; fi
        exit "$status"
    )
}

postgres_exec() {
    docker exec "$CONTAINER" sh -euc \
        'export PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is unavailable}"; exec "$@"' \
        chronicle-postgres-command "$@"
}

# psql as DB_USER connected to <database> (taken literally, as every -d here is), running the SQL
# on stdin. The other arguments are psql options, normally -v name=value: SQL names the database
# and role only as :"name" (a quoted identifier) and compares them only as :'name' (a literal),
# because an unquoted Study_A is study_a to PostgreSQL. psql interpolates variables in stdin, not
# in -c.
postgres_sql() { # <database> [psql option...] < sql
    local database="$1"
    shift
    docker exec -i "$CONTAINER" sh -euc \
        'export PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is unavailable}"; exec "$@"' \
        chronicle-postgres-command psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off \
        -h "$DB_HOST" -U "$DB_USER" -d "$database" "$@"
}

# The database to replace, by its exact name: present at most once and, when present, the
# database a connection made with -d DB_NAME reaches; the role that will own its replacement
# exists by its exact name. Run before anything in the cluster changes.
verify_target_database_identity() {
    local named_databases
    local connected_database
    local named_roles

    if ! named_databases=$(postgres_sql postgres -v target="$DB_NAME" <<'SQL'
SELECT count(*) FROM pg_database WHERE datname = :'target';
SQL
    ); then
        log_err "Unable to look up database ${DB_NAME}"
        return 1
    fi
    case "$named_databases" in
        0)
            log_warn "Database ${DB_NAME} does not exist; it will be created"
            ;;
        1)
            if ! connected_database=$(postgres_sql "$DB_NAME" <<<'SELECT current_database();'); then
                log_err "Unable to connect to database ${DB_NAME}"
                return 1
            fi
            if [ "$connected_database" != "$DB_NAME" ]; then
                log_err "A connection to database ${DB_NAME} reached '${connected_database}'; refusing database replacement"
                return 1
            fi
            ;;
        *)
            log_err "Database lookup for ${DB_NAME} returned '${named_databases}'"
            return 1
            ;;
    esac
    if ! named_roles=$(postgres_sql postgres -v owner="$DB_USER" <<'SQL'
SELECT count(*) FROM pg_roles WHERE rolname = :'owner';
SQL
    ) || [ "$named_roles" != 1 ]; then
        log_err "Role ${DB_USER} does not exist by that exact name; refusing database replacement"
        return 1
    fi
}

# DROP of exactly DB_NAME. WITH (FORCE) ends the sessions on that database (and only that one) in
# the same statement; PostgreSQL still refuses while, for one, a prepared transaction holds it, and
# the database is then unchanged.
drop_target_database() {
    if ! postgres_sql postgres -v target="$DB_NAME" <<'SQL'
DROP DATABASE IF EXISTS :"target" WITH (FORCE);
SQL
    then
        log_err "Unable to drop database ${DB_NAME}; it is unchanged, and so is its key in the TDE keyring"
        return 1
    fi
}

# CREATE of exactly DB_NAME, owned by exactly DB_USER, then the same check through a connection to
# the new database.
create_target_database() {
    local owner
    local connected_database

    if ! postgres_sql postgres -v target="$DB_NAME" -v owner="$DB_USER" <<'SQL'
CREATE DATABASE :"target" OWNER :"owner";
SQL
    then
        log_err "Unable to create the replacement database ${DB_NAME}; refusing to restore"
        return 1
    fi
    if ! owner=$(postgres_sql postgres -v target="$DB_NAME" <<'SQL'
SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :'target';
SQL
    ) || [ "$owner" != "$DB_USER" ]; then
        log_err "Replacement database ${DB_NAME} is not owned by ${DB_USER} (owner '${owner:-none}')"
        return 1
    fi
    if ! connected_database=$(postgres_sql "$DB_NAME" <<<'SELECT current_database();') \
        || [ "$connected_database" != "$DB_NAME" ]; then
        log_err "A connection to the replacement database ${DB_NAME} reached '${connected_database:-nothing}'"
        return 1
    fi
}

# The privilege functions of docker/restore-privileges.sh run here in the postgres container, as
# DB_USER over TCP, and read the backup's archive staged at CONTAINER_DUMP_PATH.
privilege_exec() { # [-i] <command...>
    local stdin=()
    if [ "${1:-}" = -i ]; then
        stdin=(-i)
        shift
    fi
    docker exec ${stdin[@]+"${stdin[@]}"} "$CONTAINER" sh -euc \
        'export PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is unavailable}" PGHOST="$1" PGUSER="$2"; shift 2; exec "$@"' \
        chronicle-postgres-command "$DB_HOST" "$DB_USER" "$@"
}
backup_privilege_sql() {
    privilege_exec pg_restore --create --schema-only -f - "$CONTAINER_DUMP_PATH"
}
# The bundle's record of its extension members' privileges, from its deployment evidence archive
# (extracted in step 1); status 3 for a bundle written before backups recorded them.
backup_extension_member_acls() {
    local record="${DEPLOYMENT_PREFLIGHT_DIR:?}/deployment/${EXTENSION_MEMBER_ACLS_FILE}"
    [ -f "$record" ] || return 3
    cat -- "$record"
}

# Every privilege step of step 5, rehearsed before anything changes on the dump's schema in a
# scratch database of the live cluster: the backup's default privileges and extensions, the reset,
# pg_restore --schema-only (every CREATE, GRANT, REVOKE and ALTER DEFAULT PRIVILEGES of the dump,
# each in the dump's dependency order), the database's own privileges taken in the scratch
# database's name, and the comparison with the backup's. A backup whose privileges cannot be
# restored (a statement that fails, or a result that is not the backup's) is refused while the old
# database still exists. The scratch database stores its tables as heap
# (--no-table-access-method under a database default of heap): it holds no rows, needs no TDE key
# and never touches the keyring. It is dropped afterwards, and by cleanup_restore_artifacts when
# the restore stops in between.
# The scratch database is this run's alone: create_rehearsal_database creates it under a new random
# name, never dropping anything first, and takes another name when that one exists; only a database
# this run created (REHEARSAL_DATABASE, set once CREATE DATABASE has succeeded) is ever dropped.
REHEARSAL_DATABASE=""
REHEARSAL_CANDIDATE=""   # the name of a CREATE DATABASE in flight, for the report of an interruption
create_rehearsal_database() {
    local attempt output
    for attempt in 1 2 3 4 5; do
        REHEARSAL_CANDIDATE="chronicle_restore_rehearsal_$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
        if output=$(postgres_sql postgres -v VERBOSITY=verbose -v rehearsal="$REHEARSAL_CANDIDATE" -v owner="$DB_USER" 2>&1 <<'SQL'
CREATE DATABASE :"rehearsal" OWNER :"owner";
SQL
        ); then
            REHEARSAL_DATABASE=$REHEARSAL_CANDIDATE
            REHEARSAL_CANDIDATE=""
            log "Scratch database ${REHEARSAL_DATABASE} created"
            return 0
        fi
        REHEARSAL_CANDIDATE=""
        # 42P04 duplicate_database: the name is another's; that database is left as it is.
        if ! grep -q '42P04' <<<"$output"; then
            log_err "Unable to create a scratch database: $(tr '\n' ' ' <<<"$output")"
            return 1
        fi
        log_warn "A database named like this run's scratch database exists already (attempt ${attempt}); it is left as it is, and another name is taken"
    done
    log_err "Unable to create a scratch database under a name of its own"
    return 1
}

rehearse_backup_privileges() {
    local status=0
    log "Rehearsing the backup's privileges on its schema in a scratch database of its own..."
    if ! create_rehearsal_database; then
        status=1
    elif ! postgres_sql postgres -v rehearsal="$REHEARSAL_DATABASE" >/dev/null <<'SQL'
ALTER DATABASE :"rehearsal" SET default_table_access_method = heap;
SQL
    then
        log_err "Unable to set up the scratch database ${REHEARSAL_DATABASE}"
        status=1
    elif ! apply_backup_default_privileges "$REHEARSAL_DATABASE" \
        || ! create_backup_extensions "$REHEARSAL_DATABASE" \
        || ! reset_target_privileges "$REHEARSAL_DATABASE" \
        || ! privilege_exec pg_restore --schema-only --no-table-access-method --exit-on-error --no-owner \
            -d "$REHEARSAL_DATABASE" "$CONTAINER_DUMP_PATH" \
        || ! apply_backup_database_privileges "$REHEARSAL_DATABASE" "$DB_NAME" \
        || ! verify_restored_privileges_equal_backup "$REHEARSAL_DATABASE" "$DB_NAME" \
        || ! verify_runtime_roles_cannot_reset_statistics Rehearsal "$REHEARSAL_DATABASE"; then
        log_err "The backup's privileges could not be restored on its schema in a scratch database; refusing before ${DB_NAME} is replaced"
        status=1
    fi
    if ! drop_rehearsal_database; then
        status=1
    fi
    [ "$status" = 0 ] || return 1
    log_ok "The backup's privileges restore on its schema (rehearsed in a scratch database, since dropped)"
}

# Drops the scratch database this run created (REHEARSAL_DATABASE), and only that one.
drop_rehearsal_database() {
    [ -n "$REHEARSAL_DATABASE" ] || return 0
    if ! postgres_sql postgres -v rehearsal="$REHEARSAL_DATABASE" >/dev/null <<'SQL'
DROP DATABASE :"rehearsal" WITH (FORCE);
SQL
    then
        log_err "Unable to drop the scratch database ${REHEARSAL_DATABASE}"
        return 1
    fi
    REHEARSAL_DATABASE=""
}

# Prints the index of the first record named <name> in the pg_tde file keyring <file>, nothing when
# no record has that name; fails when the file is not a whole, nonzero number of records. Called in
# a command substitution, so it removes its own scratch file.
keyring_find_record() { # <file> <name>
    local size count index record name status=0
    size=$(wc -c <"$1" | tr -d '[:space:]') || return 1
    if [[ ! "$size" =~ ^[1-9][0-9]*$ ]] || [ $((size % TDE_KEYRING_RECORD_SIZE)) -ne 0 ]; then
        return 1
    fi
    count=$((size / TDE_KEYRING_RECORD_SIZE))
    record=$(mktemp) || return 1
    for ((index = 0; index < count; index++)); do
        if ! keyring_extract_record "$1" "$index" "$record"; then
            status=1
            break
        fi
        name=$(head -c "$TDE_KEYRING_NAME_SIZE" "$record" | tr '\000' '\n' | sed -n 1p)
        if [ "$name" = "$2" ]; then
            printf '%s\n' "$index"
            break
        fi
    done
    rm -f -- "$record"
    return "$status"
}

keyring_extract_record() { # <file> <index> <output file>
    dd if="$1" of="$3" bs="$TDE_KEYRING_RECORD_SIZE" skip="$2" count=1 2>/dev/null \
        && [ "$(wc -c <"$3" | tr -d '[:space:]')" = "$TDE_KEYRING_RECORD_SIZE" ]
}

# Copies the live chronicle-keyring.per to <host file> and prints its state: absent, or the
# SHA-256 of what was copied.
read_live_keyring() { # <host file>
    local state
    # shellcheck disable=SC2016 # expanded by the container's shell
    if ! state=$(docker exec "$CONTAINER" sh -euc '
        if [ ! -d "$1" ] || [ -L "$1" ]; then echo nodir
        elif [ -L "$2" ] || { [ -e "$2" ] && [ ! -f "$2" ]; }; then echo other
        elif [ -f "$2" ]; then echo file
        else echo absent
        fi' chronicle-keyring-state "$TDE_KEYRING_DIR" "$TDE_KEYRING_PATH"); then
        log_err "Unable to inspect the live TDE keyring"
        return 1
    fi
    case "$state" in
        absent)
            : >"$1"
            printf 'absent\n'
            ;;
        file)
            if ! docker exec -u postgres "$CONTAINER" flock -s -w "$TDE_KEYRING_LOCK_SECONDS" "$TDE_KEYRING_LOCK" \
                cat -- "$TDE_KEYRING_PATH" >"$1"; then
                log_err "Unable to read the live TDE keyring ${TDE_KEYRING_PATH}"
                return 1
            fi
            sha256 "$1"
            ;;
        nodir)
            log_err "The live TDE keyring directory ${TDE_KEYRING_DIR} is missing or a link"
            return 1
            ;;
        *)
            log_err "The live TDE keyring ${TDE_KEYRING_PATH} is not a regular file"
            return 1
            ;;
    esac
}

# Databases other than DB_NAME that may use the principal key EXPECTED_TDE_KEY_NAME read from
# TDE_KEYRING_PATH, one per line: every database pg_tde keeps keys for (a pg_tde/<oid>_keys file)
# whose principal key is that one, or whose key cannot be read; and the cluster itself when its
# server (WAL) or default key is that one.
tde_key_users_other_than_target() {
    local key_databases database allow_connections uses query_database=""
    if ! key_databases=$(postgres_sql postgres -v target="$DB_NAME" <<'SQL'
SELECT d.datname || '|' || CASE WHEN d.datallowconn THEN 't' ELSE 'f' END
  FROM pg_database d
  JOIN pg_ls_dir('pg_tde', true, false) AS f(name) ON f.name = d.oid::text || '_keys'
 WHERE d.datname <> :'target'
 ORDER BY d.datname;
SQL
    ); then
        printf '(the databases holding pg_tde keys could not be listed)\n'
        return 0
    fi
    while IFS='|' read -r database allow_connections; do
        [ -n "$database" ] || continue
        if [ "$allow_connections" != t ]; then
            printf '%s (accepts no connections; its key cannot be read)\n' "$database"
            continue
        fi
        if ! uses=$(postgres_sql "$database" -v key="$EXPECTED_TDE_KEY_NAME" -v path="$TDE_KEYRING_PATH" <<'SQL'
SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_tde') AS has_pg_tde \gset
\if :has_pg_tde
SELECT count(*)
  FROM pg_tde_key_info() AS k
  JOIN (SELECT id, options FROM pg_tde_list_all_database_key_providers()
        UNION ALL
        SELECT id, options FROM pg_tde_list_all_global_key_providers()) AS p
    ON p.id = k.provider_id
 WHERE k.key_name = :'key' AND p.options->>'path' = :'path';
\else
SELECT 'no-pg_tde';
\endif
SQL
        ); then
            printf '%s (its key could not be read)\n' "$database"
        elif [ "$uses" = no-pg_tde ]; then
            printf '%s (has pg_tde keys but no pg_tde extension; its key cannot be read)\n' "$database"
        elif [ "$uses" != 0 ]; then
            printf '%s\n' "$database"
        elif [ -z "$query_database" ]; then
            query_database="$database"
        fi
    done <<<"$key_databases"

    # The server and default keys are the cluster's, readable from any database with pg_tde.
    if uses=$(postgres_sql "$DB_NAME" <<<"SELECT count(*) FROM pg_extension WHERE extname = 'pg_tde';" 2>/dev/null) \
        && [ "$uses" = 1 ]; then
        query_database="$DB_NAME"
    fi
    if [ -z "$query_database" ]; then
        if ! uses=$(postgres_sql postgres <<'SQL'
SELECT count(*) FROM pg_ls_dir('pg_tde', true, false) AS f(name) WHERE f.name LIKE '1664\_%';
SQL
        ) || [ "$uses" != 0 ]; then
            printf '(the cluster: it holds global pg_tde keys that no database here can read)\n'
        fi
        return 0
    fi
    if ! uses=$(postgres_sql "$query_database" -v key="$EXPECTED_TDE_KEY_NAME" -v path="$TDE_KEYRING_PATH" <<'SQL'
SELECT count(*)
  FROM (SELECT key_name, provider_id FROM pg_tde_server_key_info()
        UNION ALL
        SELECT key_name, provider_id FROM pg_tde_default_key_info()) AS k
  JOIN pg_tde_list_all_global_key_providers() AS p ON p.id = k.provider_id
 WHERE k.key_name = :'key' AND p.options->>'path' = :'path';
SQL
    ); then
        printf '(the cluster: its server and default keys could not be read)\n'
    elif [ "$uses" != 0 ]; then
        printf '(the cluster: its server or default key)\n'
    fi
}

# A v2 bundle names no deployment (see the header): proves, from the live target and changing
# nothing, that it was taken of this one. Refuses, saying what did not match, otherwise.
identify_legacy_v2_bundle() {
    local named key_state key_name provider_name provider_path live live_state index live_record
    local key_evidence toc dump_db tables owners history_dump history_live history_evidence
    if ! named=$(postgres_sql postgres -v target="$DB_NAME" <<<"SELECT count(*) FROM pg_database WHERE datname = :'target';") \
        || [ "$named" != 1 ]; then
        log_err "Database ${DB_NAME} does not exist here: a v2 bundle names no deployment, so it can be identified only against the live database it was taken of"
        return 1
    fi
    if ! key_state=$(postgres_sql "$DB_NAME" <<'SQL'
SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_tde') AS has_pg_tde \gset
\if :has_pg_tde
SELECT k.key_name || '|' || k.provider_name || '|' || coalesce(p.options->>'path', '')
  FROM pg_tde_key_info() AS k
  LEFT JOIN (SELECT id, options FROM pg_tde_list_all_database_key_providers()
             UNION ALL
             SELECT id, options FROM pg_tde_list_all_global_key_providers()) AS p
    ON p.id = k.provider_id
 WHERE k.key_name IS NOT NULL;
\endif
SQL
    ) || [ -z "$key_state" ] || [[ "$key_state" == *$'\n'* ]]; then
        log_err "Database ${DB_NAME} has no TDE principal key to identify a v2 bundle by"
        return 1
    fi
    IFS='|' read -r key_name provider_name provider_path <<<"$key_state"
    if [ "$key_name" != "$EXPECTED_TDE_KEY_NAME" ] || [ "$provider_name" != "$EXPECTED_TDE_PROVIDER_NAME" ]; then
        log_err "Database ${DB_NAME} is encrypted under ${key_name} (${provider_name}), not the bundle's ${EXPECTED_TDE_KEY_NAME} (${EXPECTED_TDE_PROVIDER_NAME}): the v2 bundle was not taken of it"
        return 1
    fi
    if [ "$EXPECTED_TDE_PROVIDER" = file ]; then
        live=$(mktemp)
        live_record=$(mktemp)
        TEMP_FILES+=("$live" "$live_record")
        if [ "$provider_path" != "$TDE_KEYRING_PATH" ] \
            || ! live_state=$(read_live_keyring "$live") || [ "$live_state" = absent ] \
            || ! index=$(keyring_find_record "$live" "$EXPECTED_TDE_KEY_NAME") || [ -z "$index" ] \
            || ! keyring_extract_record "$live" "$index" "$live_record"; then
            log_err "The live keyring ${TDE_KEYRING_PATH} holds no ${EXPECTED_TDE_KEY_NAME} that ${DB_NAME} reads; a v2 bundle cannot be identified"
            return 1
        fi
        if [ "$(sha256 "$live_record")" != "$(sha256 "$BACKUP_TDE_KEY_RECORD")" ]; then
            log_err "The bundle's ${EXPECTED_TDE_KEY_NAME} is not the key ${DB_NAME} is encrypted under: the v2 bundle is of another deployment"
            return 1
        fi
        key_evidence="keyring_record_sha256=$(sha256 "$live_record" | cut -c1-16)"
    else
        key_evidence="key_custody=${EXPECTED_TDE_PROVIDER}"
    fi

    if ! stage_backup_dump || ! toc=$(docker exec "$CONTAINER" pg_restore --list "$CONTAINER_DUMP_PATH"); then
        log_err "The v2 bundle's dump could not be read in ${CONTAINER}"
        return 1
    fi
    dump_db=$(sed -n 's/^;[[:space:]]*dbname: //p' <<<"$toc" | sed -n 1p)
    tables=$(awk '$0 !~ /^;/ && $4 == "TABLE" && $5 != "DATA" { n++ } END { print n + 0 }' <<<"$toc")
    owners=$(awk '$0 !~ /^;/ && $4 == "TABLE" && $5 != "DATA" { print $NF }' <<<"$toc" | LC_ALL=C sort -u | tr '\n' ' ')
    if [ "$dump_db" != "$DB_NAME" ]; then
        log_err "The v2 bundle's dump is of database '${dump_db}', not ${DB_NAME}"
        return 1
    fi
    if [ "$tables" -eq 0 ] || [ "$owners" != "${DB_USER} " ]; then
        log_err "The v2 bundle's tables are owned by '${owners% }', not by role ${DB_USER} alone"
        return 1
    fi

    history_dump=$(mktemp)
    history_live=$(mktemp)
    TEMP_FILES+=("$history_dump" "$history_live")
    if ! docker exec "$CONTAINER" pg_restore --data-only --table=flyway_schema_history --file=- \
            "$CONTAINER_DUMP_PATH" >"$history_dump" \
        || ! postgres_sql "$DB_NAME" >"$history_live" <<'SQL'
SELECT installed_rank || '|' || coalesce(version, '') || '|' || coalesce(checksum::text, '') || '|'
       || to_char(installed_on, 'YYYY-MM-DD HH24:MI:SS.US') || '|' || CASE WHEN success THEN 't' ELSE 'f' END
  FROM public.flyway_schema_history ORDER BY installed_rank;
SQL
    then
        log_err "The Flyway history of the v2 bundle's dump or of ${DB_NAME} could not be read"
        return 1
    fi
    # The dump's rows (COPY text) against the live ones, for every rank both hold: installed_rank,
    # version, checksum, installed_on and success.
    if ! history_evidence=$(python3 -I - "$history_dump" "$history_live" <<'PY'
import sys
def stamp(text):
    date, _, time = text.partition(" ")
    whole, _, fraction = time.partition(".")
    return f"{date} {whole}.{(fraction + '000000')[:6]}"
rows, columns = {}, None
for line in open(sys.argv[1], encoding="utf-8"):
    line = line.rstrip("\n")
    if columns is None:
        if line.startswith("COPY ") and "flyway_schema_history (" in line:
            columns = [c.strip() for c in line.split("(", 1)[1].split(")", 1)[0].split(",")]
        continue
    if line == "\\.":
        break
    cell = dict(zip(columns, line.split("\t")))
    value = lambda name: "" if cell[name] == "\\N" else cell[name]
    rows[int(cell["installed_rank"])] = "|".join([cell["installed_rank"], value("version"), value("checksum"),
                                                  stamp(value("installed_on")), value("success")])
live = {}
for line in open(sys.argv[2], encoding="utf-8"):
    if line.strip():
        live[int(line.split("|", 1)[0])] = line.strip()
common = min(max(rows, default=0), max(live, default=0))
if common < 1:
    sys.exit("no Flyway history in both")
for rank in range(1, common + 1):
    if rows.get(rank) is None or rows.get(rank) != live.get(rank):
        sys.exit(f"migration rank {rank} differs")
print(f"flyway_ranks=1..{common}")
PY
    ); then
        log_err "The v2 bundle's Flyway history is not ${DB_NAME}'s (${history_evidence:-see above}): the bundle is of another deployment"
        return 1
    fi
    BUNDLE_IDENTITY="LEGACY_V2_RESTORE project=${COMPOSE_PROJECT} database=${DB_NAME} role=${DB_USER} key=${EXPECTED_TDE_KEY_NAME} ${key_evidence} dump_dbname=${dump_db} table_owner=${DB_USER} tables=${tables} ${history_evidence} (installed_on matched)"
    log_ok "$BUNDLE_IDENTITY"
}

# A field of the restore-in-progress record (KEY=value lines), nothing when absent.
record_field() { # <key>
    [ -f "$RESTORE_RECORD" ] || return 0
    awk -v key="$1" 'index($0, key "=") == 1 { value = substr($0, length(key) + 2) } END { if (value != "") print value }' "$RESTORE_RECORD"
}

# The v2 identity this same bundle was given before an unfinished restore changed anything. The
# proof identify_legacy_v2_bundle takes needs the old live database, its key and its Flyway
# history; once a restore has dropped or recreated the database it can no longer be taken. So the
# record binds it, before the DROP, to the project, database, role and the bundle's digest (the
# SHA-256 of its verified files), and a retry of the same verified bundle into the same target
# takes the recorded proof and runs the database steps again from the DROP. Any other bundle is
# identified against the live database or refused.
# A record written before CHRONICLE_RESTORE_V2_CONFIRM existed has the proof but no operator's
# confirmation that the bundle is this deployment's and not a clone's (confirm_legacy_v2_provenance):
# it is resumed only once the operator confirms the bundle's digest, and the recorded proof is kept,
# since the database it was taken against may already be dropped; the record then holds the
# confirmation. Status 1: no record of this bundle; 2: refused for want of that confirmation.
recorded_legacy_v2_identity() {
    local identity
    [ -f "$RESTORE_RECORD" ] || return 1
    [ "$(record_field PROJECT)" = "$COMPOSE_PROJECT" ] && [ "$(record_field DATABASE)" = "$DB_NAME" ] \
        && [ "$(record_field ROLE)" = "$DB_USER" ] && [ "$(record_field FORMAT)" = 2 ] \
        && [ "$(record_field BUNDLE_SHA256)" = "$BUNDLE_SHA256" ] || return 1
    identity="$(record_field IDENTITY)"
    [[ "$identity" == "LEGACY_V2_RESTORE "* ]] || return 1
    if [[ "$identity" != *" operator_confirmed=CHRONICLE_RESTORE_V2_CONFIRM" ]]; then
        if [ "${CHRONICLE_RESTORE_V2_CONFIRM:-}" != "$BUNDLE_SHA256" ]; then
            if [ -n "${CHRONICLE_RESTORE_V2_CONFIRM:-}" ]; then
                log_err "CHRONICLE_RESTORE_V2_CONFIRM names bundle sha256 ${CHRONICLE_RESTORE_V2_CONFIRM}, not this one (${BUNDLE_SHA256})"
            fi
            log_err "The unfinished restore of this v2 bundle (sha256 ${BUNDLE_SHA256}, phase $(record_field PHASE)) recorded its proof against the live ${DB_NAME} before the operator's confirmation existed: nothing in it says the bundle was taken of this deployment and of no clone of it"
            RESTORE_RERUN_HINT="If this bundle was taken of this deployment and of no clone of it, complete its restore with this command (CHRONICLE_RESTORE_V2_CONFIRM names its sha256 ${BUNDLE_SHA256}; the recorded proof is kept)"
            return 2
        fi
        identity="${identity} operator_confirmed=CHRONICLE_RESTORE_V2_CONFIRM"
        log_warn "LEGACY_V2_RESTORE confirmed by the operator for the unfinished restore of bundle sha256 ${BUNDLE_SHA256} (CHRONICLE_RESTORE_V2_CONFIRM), its recorded proof kept"
    fi
    BUNDLE_IDENTITY="$identity"
    log_ok "LEGACY_V2_RESTORE resumed: the unfinished restore of this same bundle (sha256 ${BUNDLE_SHA256}) identified it against the live ${DB_NAME} before changing anything, and stopped at phase $(record_field PHASE); the database steps run again from the DROP. Recorded proof: ${identity}"
}

# A v2 bundle that matches the live database is still not proven to be this deployment's: a clone
# of it (a copy of its volumes, or a restore of one of its backups elsewhere) has the same database
# and role names, the same TDE key (with Vault custody there is no key material to compare at all)
# and the same Flyway history, installed_on included, and a v2 manifest names no deployment and
# carries no record of one. Nothing the bundle holds tells two such descendants apart, so the
# operator resolves it explicitly: CHRONICLE_RESTORE_V2_CONFIRM set to the bundle's sha256 (printed
# here) says this bundle was taken of this deployment and of no clone of it. The confirmation is
# bound to that digest and recorded with the proof (restore-in-progress IDENTITY).
confirm_legacy_v2_provenance() {
    if [ "${CHRONICLE_RESTORE_V2_CONFIRM:-}" = "$BUNDLE_SHA256" ]; then
        BUNDLE_IDENTITY="${BUNDLE_IDENTITY} operator_confirmed=CHRONICLE_RESTORE_V2_CONFIRM"
        log_warn "LEGACY_V2_RESTORE confirmed by the operator for bundle sha256 ${BUNDLE_SHA256} (CHRONICLE_RESTORE_V2_CONFIRM): a clone of this deployment could not have been told apart"
        return 0
    fi
    if [ -n "${CHRONICLE_RESTORE_V2_CONFIRM:-}" ]; then
        log_err "CHRONICLE_RESTORE_V2_CONFIRM names bundle sha256 ${CHRONICLE_RESTORE_V2_CONFIRM}, not this one (${BUNDLE_SHA256})"
    fi
    log_err "The v2 bundle matches the live ${DB_NAME} of ${COMPOSE_PROJECT}, but a v2 manifest names no deployment and a clone of this deployment (a copy of its volumes, or a restore of one of its backups) has the same names, ${EXPECTED_TDE_PROVIDER} key and Flyway history: nothing in the bundle tells them apart"
    RESTORE_RERUN_HINT="If this bundle was taken of this deployment and of no clone of it, restore it with this command (CHRONICLE_RESTORE_V2_CONFIRM names its sha256 ${BUNDLE_SHA256})"
    return 1
}

# The v2 bundle is this deployment's: by the record of an unfinished restore of the same bundle
# (whose proof included the operator's confirmation), or against the live database and confirmed
# by the operator.
identify_legacy_v2() {
    local recorded=0
    recorded_legacy_v2_identity || recorded=$?
    case "$recorded" in
        0) return 0 ;;
        1) identify_legacy_v2_bundle && confirm_legacy_v2_provenance ;;
        *) return 1 ;;
    esac
}

# Decides how the backup's principal key reaches the live keyring, changing nothing:
#   none     the live file already holds that exact record
#   create   there is no live file: it is created with that record alone
#   append   the live file has no record of that name: the record is added after the others
#   replace  the live file has a different record of that name and no database but the target uses
#            it (a freshly initialized volume creates its own key of the same name): that one
#            record is overwritten in place, and only once the target database has been dropped
# A different record that another database (or the cluster) uses is refused: overwriting it would
# make that database unreadable. Every other record and every other file is left as it is. A vault
# provider keeps its keys outside this directory, which the restore then leaves untouched. Run once
# against the live cluster before any service stops (when its postgres runs) and again after step 3
# starts postgres alone.
plan_tde_keyring_install() {
    local live live_state live_record index
    TDE_KEYRING_ACTION=none
    TDE_KEYRING_INDEX=""
    TDE_KEYRING_LIVE_RECORD=""
    if [ "$EXPECTED_TDE_PROVIDER" != file ]; then
        log_ok "TDE keys are in ${EXPECTED_TDE_PROVIDER} custody; the live keyring directory is left as it is"
        return 0
    fi
    live=$(mktemp)
    TEMP_FILES+=("$live")
    if ! live_state=$(read_live_keyring "$live"); then
        return 1
    fi
    if [ "$live_state" = absent ]; then
        TDE_KEYRING_ACTION=create
        log_ok "The live keyring has no ${TDE_KEYRING_FILE_NAME}; it will hold the backup's ${EXPECTED_TDE_KEY_NAME}"
        return 0
    fi
    if ! index=$(keyring_find_record "$live" "$EXPECTED_TDE_KEY_NAME"); then
        log_err "The live keyring ${TDE_KEYRING_PATH} is not a whole number of pg_tde key records; refusing to change it"
        return 1
    fi
    if [ -z "$index" ]; then
        TDE_KEYRING_ACTION=append
        log_ok "The backup's ${EXPECTED_TDE_KEY_NAME} will be added to the live keyring; its other keys stay"
        return 0
    fi
    live_record=$(mktemp)
    TEMP_FILES+=("$live_record")
    keyring_extract_record "$live" "$index" "$live_record" || return 1
    if [ "$(sha256 "$live_record")" = "$(sha256 "$BACKUP_TDE_KEY_RECORD")" ]; then
        log_ok "The live keyring already holds the backup's ${EXPECTED_TDE_KEY_NAME}; it is left as it is"
        return 0
    fi
    if ! refuse_other_key_users; then
        return 1
    fi
    TDE_KEYRING_ACTION=replace
    TDE_KEYRING_INDEX="$index"
    TDE_KEYRING_LIVE_RECORD="$(sha256 "$live_record")"
    log_warn "The live keyring's ${EXPECTED_TDE_KEY_NAME} differs from the backup's and only ${DB_NAME} uses it; that record will be replaced by the backup's once ${DB_NAME} has been dropped"
}

# The replacement of a live key record needs more than the keyring lock: pg_tde's SQL functions
# (pg_tde_set_key_using_database_key_provider, the server key's) assign a key without it, so a
# database could take the live key of that name after the last check of who uses it and before its
# bytes are replaced, and become unreadable. So the check and the replacement run with the cluster
# under this run's exclusive control: every database but a control database of this run's own
# refuses connections (ALLOW_CONNECTIONS false), no other session remains, and the pg_tde key
# files (pg_tde/: each database's principal key and providers, the server's) are the ones the
# check read. No SQL writer can then assign a key until the replacement is done and connections
# are back on (release_exclusive_tde_control, also on an exit in between).
TDE_CONTROL_DATABASE=""       # this run's control database, connectable while the others are not
TDE_BLOCKED_DATABASES=()      # the databases this run turned connections off for, to turn back on
TDE_CONTROL_WAIT_SECONDS=15   # how long other sessions have to end once connections are off

# The pg_tde key files through which a key can be in use, each name with the MD5 of its bytes, one
# per line: the cluster's (a name that is not <oid>_..., and the global ones, 1664_...) and those of
# every existing database but this run's control database (whose files CREATE DATABASE copies from
# its template, and which no one else can connect to). A dropped database's files, which PostgreSQL
# may remove later, are not counted: no one can assign it a key.
tde_key_files_digest() { # [database to connect to]
    postgres_sql "${1:-postgres}" -v control="${TDE_CONTROL_DATABASE:-}" <<'SQL'
SELECT f.name || '=' || md5(pg_read_binary_file('pg_tde/' || f.name))
  FROM pg_ls_dir('pg_tde', true, false) AS f(name)
 WHERE NOT (pg_stat_file('pg_tde/' || f.name, true)).isdir
   AND (split_part(f.name, '_', 1) !~ '^[0-9]+$'
        OR split_part(f.name, '_', 1)::oid = 1664
        OR split_part(f.name, '_', 1)::oid IN (SELECT oid FROM pg_database WHERE datname <> :'control'))
 ORDER BY f.name;
SQL
}

take_exclusive_tde_control() {
    local attempt name output databases database round sessions waited
    for attempt in 1 2 3 4 5; do
        name="chronicle_restore_control_$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
        if output=$(postgres_sql postgres -v VERBOSITY=verbose -v control="$name" 2>&1 <<'SQL'
CREATE DATABASE :"control";
SQL
        ); then
            TDE_CONTROL_DATABASE=$name
            break
        fi
        if ! grep -q '42P04' <<<"$output"; then
            log_err "Unable to create the control database for the key replacement: $(tr '\n' ' ' <<<"$output")"
            return 1
        fi
        [ "$attempt" -lt 5 ] || { log_err "Unable to create a control database under a name of its own"; return 1; }
    done
    log_warn "Every database but ${TDE_CONTROL_DATABASE} refuses connections while the TDE key is replaced. Should this restore stop before it turns them back on, connect to ${TDE_CONTROL_DATABASE} and run ALTER DATABASE <name> ALLOW_CONNECTIONS true for each database it lists"
    # Each database that accepts connections, recorded before its connections are turned off; again
    # until none is left (one created meanwhile included).
    for round in 1 2 3 4 5; do
        if ! databases=$(postgres_sql "$TDE_CONTROL_DATABASE" -v control="$TDE_CONTROL_DATABASE" <<'SQL'
SELECT datname FROM pg_database WHERE datallowconn AND datname <> :'control' ORDER BY 1;
SQL
        ); then
            log_err "Unable to list the databases of the cluster"
            return 1
        fi
        [ -n "$databases" ] || break
        while IFS= read -r database; do
            [ -n "$database" ] || continue
            TDE_BLOCKED_DATABASES+=("$database")
            if ! postgres_sql "$TDE_CONTROL_DATABASE" -v database="$database" >/dev/null <<'SQL'
ALTER DATABASE :"database" ALLOW_CONNECTIONS false;
SQL
            then
                log_err "Unable to turn off connections to ${database}"
                return 1
            fi
        done <<<"$databases"
        [ "$round" -lt 5 ] || { log_err "Databases kept appearing while connections were being turned off"; return 1; }
    done
    waited=0
    while :; do
        if ! sessions=$(postgres_sql "$TDE_CONTROL_DATABASE" <<'SQL'
SELECT string_agg(format('pid %s (%s on %s, %s)', pid, usename, datname, coalesce(nullif(application_name, ''), '-')), '; ' ORDER BY pid)
  FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid();
SQL
        ); then
            log_err "Unable to list the sessions of the cluster"
            return 1
        fi
        [ -n "$sessions" ] || break
        if [ "$waited" -ge "$TDE_CONTROL_WAIT_SECONDS" ]; then
            log_err "Other sessions remain while the TDE key would be replaced, and one could assign a key: ${sessions}"
            return 1
        fi
        sleep 1
        waited=$((waited + 1))
    done
    log_ok "The cluster is under this restore's exclusive control: no other session, no database but ${TDE_CONTROL_DATABASE} accepts connections"
}

# Turns connections back on for every database take_exclusive_tde_control turned them off for, then
# drops the control database. Fails, keeping the control database and naming what is left, when it
# cannot.
release_exclusive_tde_control() {
    local database left=()
    [ -n "$TDE_CONTROL_DATABASE" ] || return 0
    for database in "${TDE_BLOCKED_DATABASES[@]+"${TDE_BLOCKED_DATABASES[@]}"}"; do
        if ! postgres_sql "$TDE_CONTROL_DATABASE" -v database="$database" >/dev/null <<'SQL'
ALTER DATABASE :"database" ALLOW_CONNECTIONS true;
SQL
        then
            left+=("$database")
        fi
    done
    TDE_BLOCKED_DATABASES=("${left[@]+"${left[@]}"}")
    if [ "${#left[@]}" -gt 0 ]; then
        log_err "Connections to ${left[*]} could not be turned back on; connect to ${TDE_CONTROL_DATABASE} and run ALTER DATABASE <name> ALLOW_CONNECTIONS true for each"
        return 1
    fi
    if ! postgres_sql postgres -v control="$TDE_CONTROL_DATABASE" >/dev/null <<'SQL'
DROP DATABASE :"control";
SQL
    then
        log_err "Unable to drop the control database ${TDE_CONTROL_DATABASE}"
        return 1
    fi
    TDE_CONTROL_DATABASE=""
}

# Fails, naming them, when a database other than DB_NAME (or the cluster) uses the live key of the
# backup's key name.
refuse_other_key_users() {
    local users user
    if ! users=$(tde_key_users_other_than_target); then
        return 1
    fi
    if [ -n "$users" ]; then
        log_err "The live keyring's ${EXPECTED_TDE_KEY_NAME} differs from the backup's and is used by:"
        while IFS= read -r user; do log_err "  ${user}"; done <<<"$users"
        log_err "Replacing it would make them unreadable; the keyring is not changed"
        return 1
    fi
}

# Puts the backup's key record into the live keyring as planned, in the container as the postgres
# user, without rewriting or renaming the file: pg_tde's file provider adds a key by writing one
# record at the end of the file, and a whole-file rename would drop a record it added after the
# file was read. So:
#   create   the file is created exclusively (O_EXCL; a file that appeared since the check is
#            refused) and the record appended
#   append   refused when a record of that name has appeared since the check, else the record is
#            appended (O_APPEND: it never overwrites a record written meanwhile)
#   replace  the one record at the planned index is overwritten in place, refused unless it is
#            still the first record of that name and still the exact record that was checked
# The check and the write are one shell in the container, one after the other, holding the
# keyring's exclusive lock (TDE_KEYRING_LOCK) from the checks through the synced write and the read
# that confirms the first record of that name is the backup's. A writer that holds the lock longer
# than TDE_KEYRING_LOCK_SECONDS makes the install refuse, the keyring unchanged.
install_tde_keyring() {
    local status=0
    if [ "$TDE_KEYRING_ACTION" = none ]; then
        return 0
    fi
    CONTAINER_KEYRING_STAGED=true
    if ! copy_into_container "$CONTAINER" "$BACKUP_TDE_KEY_RECORD" "$CONTAINER_KEYRING_STAGE" postgres; then
        log_err "Unable to stage the backup's ${EXPECTED_TDE_KEY_NAME} in the PostgreSQL container"
        return 1
    fi
    # shellcheck disable=SC2016 # expanded by the container's shell
    docker exec -u postgres "$CONTAINER" flock -x -w "$TDE_KEYRING_LOCK_SECONDS" -E 6 "$TDE_KEYRING_LOCK" sh -euc '
        umask 077
        action=$1 file=$2 record=$3 index=$4 checked=$5 name=$6 size=$7
        digest() { sha256sum | cut -d" " -f1; }
        record_at() { dd if="$file" bs="$size" skip="$1" count=1 2>/dev/null; }
        first_named() {
            bytes=$(stat -c %s "$file") || return 1
            [ $((bytes % size)) -eq 0 ] || return 1
            i=0
            while [ $((i * size)) -lt "$bytes" ]; do
                # The name field alone, read whole by dd (iflag=skip_bytes: skip is in bytes).
                if [ "$(dd if="$file" bs=256 count=1 iflag=skip_bytes skip=$((i * size)) 2>/dev/null \
                        | tr "\000" "\n" | sed -n 1p)" = "$name" ]; then
                    echo "$i"
                    return 0
                fi
                i=$((i + 1))
            done
        }
        wanted=$(digest <"$record")
        case "$action" in
            create)
                if [ -e "$file" ] || [ -L "$file" ]; then exit 3; fi
                (set -C; : >"$file") 2>/dev/null || exit 3
                dd if="$record" of="$file" bs="$size" oflag=append conv=notrunc,fsync 2>/dev/null || exit 5
                ;;
            append)
                if [ ! -f "$file" ] || [ -L "$file" ]; then exit 3; fi
                found=$(first_named) || exit 3
                [ -z "$found" ] || exit 3
                dd if="$record" of="$file" bs="$size" oflag=append conv=notrunc,fsync 2>/dev/null || exit 5
                ;;
            replace)
                if [ ! -f "$file" ] || [ -L "$file" ]; then exit 3; fi
                found=$(first_named) || exit 3
                [ "$found" = "$index" ] || exit 3
                [ "$(record_at "$index" | digest)" = "$checked" ] || exit 3
                dd if="$record" of="$file" bs="$size" seek="$index" count=1 conv=notrunc,fsync 2>/dev/null || exit 5
                ;;
            *) exit 2 ;;
        esac
        found=$(first_named) || exit 4
        [ -n "$found" ] && [ "$(record_at "$found" | digest)" = "$wanted" ] || exit 4
        rm -f -- "$record"
    ' chronicle-keyring-install "$TDE_KEYRING_ACTION" "$TDE_KEYRING_PATH" "$CONTAINER_KEYRING_STAGE" \
        "$TDE_KEYRING_INDEX" "$TDE_KEYRING_LIVE_RECORD" "$EXPECTED_TDE_KEY_NAME" "$TDE_KEYRING_RECORD_SIZE" \
        || status=$?
    case "$status" in
        0)
            CONTAINER_KEYRING_STAGED=false
            log_ok "TDE keyring: the backup's ${EXPECTED_TDE_KEY_NAME} installed (${TDE_KEYRING_ACTION}); other keys and files kept"
            ;;
        3) log_err "The live keyring changed after it was checked; it was not changed" ;;
        6) log_err "Another writer held the TDE keyring lock ${TDE_KEYRING_LOCK} for ${TDE_KEYRING_LOCK_SECONDS} seconds; the keyring was not changed" ;;
        4) log_err "After the write, the live keyring's first ${EXPECTED_TDE_KEY_NAME} is not the backup's" ;;
        *) log_err "Unable to write the backup's ${EXPECTED_TDE_KEY_NAME} to the live keyring (${TDE_KEYRING_ACTION})" ;;
    esac
    return "$status"
}

preflight_migration_runner() {
    # migrate reads the superuser password from the copy backend-secrets-init stages from the
    # (now restored) secret files; --no-deps would otherwise skip that step.
    compose_cmd run --rm --no-deps backend-secrets-init >/dev/null || return 1
    compose_cmd run --rm --no-deps --entrypoint /bin/sh migrate -euc '
        test -x /opt/java/openjdk/bin/java
        test -r /app/ssl/ca.crt
        test -r "${POSTGRES_MIGRATION_PASSWORD_FILE:-/run/secrets/postgres_password}" || test -n "${POSTGRES_PASSWORD:-}"
        found=false
        for archive in /server/lib/*; do
            case "$archive" in
                *chronicle-server*) found=true; break ;;
            esac
        done
        test "$found" = true
    ' chronicle-migration-preflight >/dev/null
}

run_flyway_migrations() {
    MIGRATION_RUN_ACTIVE=true
    if ! compose_cmd run --rm --no-deps --name "$MIGRATION_CONTAINER" \
        migrate; then
        if docker rm -fv "$MIGRATION_CONTAINER" >/dev/null 2>&1; then
            MIGRATION_RUN_ACTIVE=false
        fi
        return 1
    fi
    MIGRATION_RUN_ACTIVE=false
}

application_containers=(
    edge-traefik
    chronicle-backend
    chronicle-frontend
    chronicle-preprocessing-frontend
)

application_container_state() {
    local container_name="$1"
    local state filter="name=^/${container_name}$"

    # The postgres container is named by its id once bound (bind_project_postgres).
    [[ ! "$container_name" =~ ^[0-9a-f]{64}$ ]] || filter="id=${container_name}"
    if ! state=$(docker container ls --all \
        --filter "$filter" \
        --format '{{.State}}' 2>/dev/null); then
        log_err "Unable to query application container state: ${container_name}"
        return 1
    fi
    if [[ "$state" == *$'\n'* ]]; then
        log_err "Container state query was ambiguous: ${container_name}"
        return 1
    fi
    printf '%s\n' "$state"
}

verify_application_writers_stopped() {
    local container_name
    local running_state
    for container_name in "${application_containers[@]}"; do
        if ! running_state=$(application_container_state "$container_name"); then
            return 1
        fi
        case "$running_state" in
            ""|created|exited|dead) ;;
            *)
                log_err "Application container is not safely stopped: ${container_name} (${running_state})"
                return 1
                ;;
        esac
    done
}

quiesce_application_services() {
    local compose_stop_ok=true
    local container_name
    local running_state

    if ! compose_cmd stop traefik chronicle-backend chronicle-frontend chronicle-preprocessing-frontend; then
        compose_stop_ok=false
    fi
    for container_name in "${application_containers[@]}"; do
        if ! running_state=$(application_container_state "$container_name"); then
            compose_stop_ok=false
            continue
        fi
        case "$running_state" in
          running|restarting|paused)
            docker stop "$container_name" >/dev/null 2>&1 || compose_stop_ok=false
            ;;
        esac
    done
    if verify_application_writers_stopped && [ "$compose_stop_ok" = true ]; then
        APPLICATION_START_ATTEMPTED=false
        return 0
    fi
    return 1
}

# The project's postgres runs now, is the target's (verify_restore_target_container) and accepts
# connections. Returns 1 when it does not run or does not answer (it can be checked only once step 3
# has started it), 2 when it is not the target's.
live_postgres_ready() {
    local state
    [ -n "$CONTAINER" ] || return 1
    state=$(application_container_state "$CONTAINER") || return 1
    [ "$state" = running ] || return 1
    verify_restore_target_container || return 2
    docker exec "$CONTAINER" pg_isready -h "$DB_HOST" -U "$DB_USER" -d postgres >/dev/null 2>&1 || return 1
}

# PostgreSQL does not run, or does not answer, as the restore starts. The live checks need it, and
# only it: an existing postgres container of the project is started as it is (docker start); when
# the container is gone but its data volume is there (after `docker compose down`), the postgres
# service alone is started under the configuration the host has now. A refusal stops it again
# (refuse_in_preflight). Returns 0 once it runs, answers and is the target's; 1 when the project
# has neither a postgres container nor its data volume (a fresh host: no cluster to check, and
# starting one now would initialize it from this host's configuration instead of the backup's);
# 2 when it does not become ready or is not the target's.
PREFLIGHT_POSTGRES=running   # running (as found) | started (by start_postgres_for_preflight) | absent
start_postgres_for_preflight() {
    local state="" attempt status=1 volume
    if [ -n "$CONTAINER" ] && ! state=$(application_container_state "$CONTAINER"); then
        return 2
    fi
    if [ "$state" = running ]; then
        log_warn "${CONTAINER} runs but does not answer; waiting for it before the checks"
    elif [ -n "$state" ]; then
        # The project's own postgres service container (bind_preflight_postgres found it by its
        # labels), checked as the target's before it is started; PREFLIGHT_POSTGRES records that
        # this run starts it, so a refusal stops exactly it.
        verify_restore_target_container || return 2
        log_warn "${CONTAINER} does not run (${state}); starting it alone for the checks before anything else changes. A refusal stops it again"
        PREFLIGHT_POSTGRES=started
        docker start "$CONTAINER" >/dev/null || return 2
    else
        if ! volume=$(project_postgres_volume); then
            return 2
        fi
        if [ -z "$volume" ] || [ -z "$(restore_env_file)" ]; then
            PREFLIGHT_POSTGRES=absent
            return 1
        fi
        log_warn "Compose project ${COMPOSE_PROJECT} has no postgres container but has its data volume; starting the postgres service alone, with the configuration this host has now, for the checks before anything else changes. A refusal stops it again"
        PREFLIGHT_POSTGRES=started
        if ! compose_cmd up -d postgres || ! bind_project_postgres; then
            return 2
        fi
    fi
    for attempt in $(seq 1 30); do
        status=0
        live_postgres_ready || status=$?
        [ "$status" = 1 ] || break
        [ "$attempt" -eq 30 ] || sleep 2
    done
    if [ "$status" = 0 ]; then
        log_ok "${CONTAINER} runs and answers"
        return 0
    fi
    return 2
}

# A refusal before step 2: what changed (postgres started for the checks, then stopped again) and
# that nothing else did.
refuse_in_preflight() {
    if [ "$PREFLIGHT_POSTGRES" = started ]; then
        # The staged dump goes while the container runs (cleanup_restore_artifacts removes it with
        # docker exec, which a stopped container refuses).
        if [ "$CONTAINER_DUMP_STAGED" = true ] && docker exec "$CONTAINER" rm -f "$CONTAINER_DUMP_PATH" >/dev/null 2>&1; then
            CONTAINER_DUMP_STAGED=false
        fi
        if docker stop "$CONTAINER" >/dev/null 2>&1; then
            log_err "Refused before anything else changed: ${CONTAINER} did not run when the restore started; it was started alone for these checks and is stopped again. Every other service, the config files, the TDE keyring and the databases are as they were"
        else
            log_err "Refused before anything else changed: ${CONTAINER} did not run when the restore started; it was started alone for these checks and could not be stopped again. Every other service, the config files, the TDE keyring and the databases are as they were"
        fi
        log_err "Docker reports now: ${CONTAINER}=$(application_container_state "$CONTAINER" 2>/dev/null || echo unknown)"
    else
        log_err "Refused before anything changed: every service, config file, the TDE keyring and the databases are as they were"
    fi
    [ -z "$RESTORE_RERUN_HINT" ] || print_rerun "$RESTORE_RERUN_HINT"
    exit 1
}

# The backup's dump in the postgres container (CONTAINER_DUMP_PATH), readable there as an archive.
# Staged once per container start (its /tmp is a tmpfs): step 3 restarts or replaces the
# container, and step 4 stages it again.
DUMP_STAGED_CONTAINER=""
stage_backup_dump() {
    local id
    if ! id=$(docker inspect --format '{{.Id}} {{.State.StartedAt}}' "$CONTAINER" 2>/dev/null) || [ -z "$id" ]; then
        log_err "Unable to inspect ${CONTAINER}"
        return 1
    fi
    [ "$id" != "$DUMP_STAGED_CONTAINER" ] || return 0
    CONTAINER_DUMP_STAGED=true
    if ! copy_into_container "$CONTAINER" "$DUMP_TMP" "$CONTAINER_DUMP_PATH" \
        || ! docker exec "$CONTAINER" pg_restore --list "$CONTAINER_DUMP_PATH" >/dev/null; then
        log_err "The backup's dump could not be staged and read as an archive in ${CONTAINER}"
        return 1
    fi
    DUMP_STAGED_CONTAINER="$id"
}

# What a refusal leaves once services may have changed: the databases and keyring as they are, the
# config files, and each container as Docker reports it now.
report_state_after_refusal() {
    local name state now=""
    log_err "The databases and the TDE keyring are unchanged."
    if [ "$CONFIG_INSTALLED" = true ]; then
        log_err "Step 2 replaced the config files in ${SCRIPT_DIR} with the backup's."
    else
        log_err "The config files in ${SCRIPT_DIR} are unchanged."
    fi
    if [ "$SERVICES_STOPPED" = true ]; then
        log_err "Step 3 stopped every service of Compose project ${COMPOSE_PROJECT} and started postgres alone."
    fi
    for name in "$CONTAINER" "${application_containers[@]}"; do
        state=$(application_container_state "$name" 2>/dev/null) || state=unknown
        now+=" ${name}=${state:-absent}"
    done
    log_err "Docker reports now:${now}"
}

wait_for_container_health() {
    local container_name="$1"
    local health_label="$2"
    local health_state="missing"
    local attempt

    for attempt in $(seq 1 30); do
        health_state=$(docker inspect "$container_name" \
            --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' \
            2>/dev/null || echo "missing")
        if [ "$health_state" = "healthy" ]; then
            log_ok "${health_label} healthcheck passed"
            return 0
        fi
        [ "$attempt" -eq 30 ] || sleep 5
    done
    log_err "${health_label} healthcheck failed: ${health_state}"
    return 1
}

verify_current_encryption() {
    local phase="$1"
    local encryption_counts
    local current_table_count
    local tde_table_count
    local plain_table_count

    if ! encryption_counts=$(postgres_exec \
        psql -v ON_ERROR_STOP=1 -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -t -A -F '|' -c "
        SELECT COUNT(*) AS total_tables,
               COUNT(*) FILTER (WHERE am.amname = 'tde_heap') AS tde_tables,
               COUNT(*) FILTER (WHERE am.amname <> 'tde_heap') AS plain_tables
          FROM pg_class c
          JOIN pg_am am ON c.relam = am.oid
         WHERE c.relkind = 'r'
           AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = 'public');
    " 2>/dev/null); then
        log_err "${phase} encryption inventory query failed"
        return 1
    fi
    IFS='|' read -r current_table_count tde_table_count plain_table_count <<< "$encryption_counts"
    if [[ ! "$current_table_count" =~ ^[1-9][0-9]*$ ]] \
        || [[ ! "$tde_table_count" =~ ^[0-9]+$ ]] \
        || [[ ! "$plain_table_count" =~ ^[0-9]+$ ]] \
        || [ "$tde_table_count" -ne "$current_table_count" ] \
        || [ "$plain_table_count" -ne 0 ]; then
        log_err "${phase} TDE postcondition failed: total='${current_table_count:-no result}', encrypted='${tde_table_count:-no result}', plain='${plain_table_count:-no result}'"
        return 1
    fi
    log_ok "${phase} encryption inventory: ${tde_table_count}/${current_table_count} public tables use tde_heap"
}

verify_tde_key_contract() {
    local phase="$1"
    local configured_provider
    local key_state
    local key_name
    local provider_name
    local provider_type
    local expected_provider_type

    if ! configured_provider=$(docker exec "$CONTAINER" sh -euc \
        'printf "%s\n" "${PG_TDE_KEY_PROVIDER:?PG_TDE_KEY_PROVIDER is unavailable}"' 2>/dev/null); then
        log_err "${phase} TDE provider environment is unavailable"
        return 1
    fi
    if [ "$configured_provider" != "$EXPECTED_TDE_PROVIDER" ]; then
        log_err "${phase} TDE provider mismatch: configured '${configured_provider}', expected '${EXPECTED_TDE_PROVIDER}'"
        return 1
    fi
    case "$EXPECTED_TDE_PROVIDER" in
        file) expected_provider_type="file" ;;
        vault) expected_provider_type="vault-v2" ;;
        *)
            log_err "${phase} TDE provider contract is unsupported: ${EXPECTED_TDE_PROVIDER}"
            return 1
            ;;
    esac
    if ! key_state=$(postgres_exec psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off \
        -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -F '|' -c "
        SELECT key_info.key_name, key_info.provider_name, provider.type
          FROM pg_tde_key_info() AS key_info
          JOIN pg_tde_list_all_database_key_providers() AS provider
            ON provider.name = key_info.provider_name;
    " 2>/dev/null); then
        log_err "${phase} TDE principal-key query failed"
        return 1
    fi
    IFS='|' read -r key_name provider_name provider_type <<< "$key_state"
    if [ "$key_name" != "$EXPECTED_TDE_KEY_NAME" ] \
        || [ "$provider_name" != "$EXPECTED_TDE_PROVIDER_NAME" ] \
        || [ "$provider_type" != "$expected_provider_type" ]; then
        log_err "${phase} TDE principal-key contract mismatch"
        return 1
    fi
    if ! postgres_exec psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off \
        -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" \
        -c "SELECT pg_tde_verify_key();" >/dev/null; then
        log_err "${phase} TDE principal key could not be retrieved and verified"
        return 1
    fi
    log_ok "${phase} TDE key contract verified (${EXPECTED_TDE_PROVIDER}/${EXPECTED_TDE_PROVIDER_NAME}/${EXPECTED_TDE_KEY_NAME})"
}

verify_restored_data_readable() {
    if ! postgres_exec \
        psql -v ON_ERROR_STOP=1 -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -t -A -c "
        SELECT (SELECT COUNT(*) FROM studies)
             + (SELECT COUNT(*) FROM study_participants)
             + (SELECT COUNT(*) FROM candidates)
             + (SELECT COUNT(*) FROM devices) AS restore_data_read_proof;
    " >/dev/null; then
        log_err "Restored-data read proof failed"
        return 1
    fi
    log_ok "Restored-data read proof passed"
}

verify_replica_streaming() {
    local primary_streams
    local replica_recovery

    if ! primary_streams=$(postgres_exec psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off \
        -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" \
        -c "SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming';" 2>/dev/null); then
        log_err "Primary replication-state query failed"
        return 1
    fi
    if [[ ! "$primary_streams" =~ ^[1-9][0-9]*$ ]]; then
        log_err "No streaming PostgreSQL replica is attached to the restored primary"
        return 1
    fi
    # In the replica container itself, as that container authenticates: the postgres-replica
    # service (docker-compose.traefik.yml) is given its password as PGPASSWORD, and has no
    # POSTGRES_PASSWORD.
    if ! replica_recovery=$(docker exec chronicle-postgres-replica sh -euc '
        : "${PGPASSWORD:?PGPASSWORD is unavailable}"
        exec psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off \
          -h 127.0.0.1 -U "${POSTGRES_USER:-chronicle}" -d "${POSTGRES_DB:-chronicle}" \
          -c "SELECT pg_is_in_recovery() AND pg_last_wal_replay_lsn() IS NOT NULL;"
    ' 2>/dev/null); then
        log_err "Replica recovery-state query failed"
        return 1
    fi
    if [ "$replica_recovery" != t ]; then
        log_err "PostgreSQL replica is not replaying WAL as a standby"
        return 1
    fi
    log_ok "PostgreSQL replica is attached and replaying WAL"
}

capture_flyway_contract() {
    local phase="$1"
    local summary
    local history_file

    if ! summary=$(postgres_exec psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off \
        -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -F '|' -c "
        SELECT
          COALESCE(max(version::int)
            FILTER (WHERE success AND version ~ '^[0-9]+$'), 0),
          max(version::int)
            FILTER (WHERE success AND type = 'BASELINE' AND version ~ '^[0-9]+$'),
          count(*) FILTER (WHERE success),
          count(*) FILTER (WHERE NOT success),
          count(*) FILTER (WHERE version IS NOT NULL AND version !~ '^[0-9]+$')
        FROM public.flyway_schema_history;
    " 2>/dev/null); then
        log_err "${phase} Flyway summary query failed"
        return 1
    fi
    IFS='|' read -r ACTUAL_FLYWAY_MAX ACTUAL_FLYWAY_BASELINE \
        ACTUAL_FLYWAY_SUCCESSFUL ACTUAL_FLYWAY_FAILED ACTUAL_FLYWAY_INVALID <<< "$summary"
    if [[ ! "$ACTUAL_FLYWAY_MAX" =~ ^[1-9][0-9]*$ ]] \
        || [[ ! "$ACTUAL_FLYWAY_SUCCESSFUL" =~ ^[1-9][0-9]*$ ]] \
        || [[ ! "$ACTUAL_FLYWAY_FAILED" =~ ^[0-9]+$ ]] \
        || [[ ! "$ACTUAL_FLYWAY_INVALID" =~ ^[0-9]+$ ]] \
        || { [ -n "$ACTUAL_FLYWAY_BASELINE" ] && [[ ! "$ACTUAL_FLYWAY_BASELINE" =~ ^[0-9]+$ ]]; } \
        || [ "$ACTUAL_FLYWAY_FAILED" -ne 0 ] \
        || [ "$ACTUAL_FLYWAY_INVALID" -ne 0 ]; then
        log_err "${phase} Flyway summary is invalid: '${summary:-no result}'"
        return 1
    fi
    [ -n "$ACTUAL_FLYWAY_BASELINE" ] || ACTUAL_FLYWAY_BASELINE=null

    history_file=$(mktemp)
    TEMP_FILES+=("$history_file")
    if ! postgres_exec psql -X -v ON_ERROR_STOP=1 -qAt -P pager=off \
        -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -c "
        SELECT jsonb_build_array(
            installed_rank,
            version,
            description,
            type,
            script,
            checksum,
            success
        )::text
        FROM public.flyway_schema_history
        ORDER BY installed_rank;
    " > "$history_file"; then
        log_err "${phase} Flyway history query failed"
        return 1
    fi
    if [ ! -s "$history_file" ]; then
        log_err "${phase} Flyway history is empty"
        return 1
    fi
    if ! ACTUAL_FLYWAY_SHA256=$(sha256 "$history_file"); then
        log_err "${phase} Flyway history fingerprint failed"
        return 1
    fi
}

verify_restored_flyway_contract() {
    if ! capture_flyway_contract "Restored"; then
        return 1
    fi
    if { [ "$ACTUAL_FLYWAY_MAX" != "$EXPECTED_FLYWAY_MAX" ] \
            || [ "$ACTUAL_FLYWAY_BASELINE" != "$EXPECTED_FLYWAY_BASELINE" ] \
            || [ "$ACTUAL_FLYWAY_SUCCESSFUL" != "$EXPECTED_FLYWAY_SUCCESSFUL" ] \
            || [ "$ACTUAL_FLYWAY_FAILED" != "$EXPECTED_FLYWAY_FAILED" ] \
            || [ "$ACTUAL_FLYWAY_SHA256" != "$EXPECTED_FLYWAY_SHA256" ]; }; then
        log_err "Restored Flyway history does not match the backup manifest"
        return 1
    fi
    log_ok "Restored Flyway history contract verified (max V${ACTUAL_FLYWAY_MAX}, ${ACTUAL_FLYWAY_SUCCESSFUL} successful entries)"
}

cleanup_restore_artifacts() {
    local cleanup_failed=false
    local temp_file
    local temp_dir

    if ! rollback_config_transaction; then
        cleanup_failed=true
    fi

    if [ "$MIGRATION_RUN_ACTIVE" = true ]; then
        if docker rm -fv "$MIGRATION_CONTAINER" >/dev/null 2>&1; then
            MIGRATION_RUN_ACTIVE=false
        else
            cleanup_failed=true
        fi
    fi

    if [ "$CONTAINER_DUMP_STAGED" = true ]; then
        if docker exec "$CONTAINER" rm -f "$CONTAINER_DUMP_PATH" >/dev/null 2>&1; then
            CONTAINER_DUMP_STAGED=false
        else
            cleanup_failed=true
        fi
    fi

    if [ -n "$REHEARSAL_DATABASE" ] && ! drop_rehearsal_database; then
        cleanup_failed=true
    fi
    if [ -n "$TDE_CONTROL_DATABASE" ] && ! release_exclusive_tde_control; then
        cleanup_failed=true
    fi
    if [ -n "$REHEARSAL_CANDIDATE" ]; then
        log_warn "The restore stopped while creating scratch database ${REHEARSAL_CANDIDATE}, which it may or may not have created; it is left as it is. A database of that name that holds nothing is this run's to drop"
    fi

    if [ "$CONTAINER_KEYRING_STAGED" = true ]; then
        if docker exec -u postgres "$CONTAINER" rm -f -- "$CONTAINER_KEYRING_STAGE" >/dev/null 2>&1; then
            CONTAINER_KEYRING_STAGED=false
        else
            cleanup_failed=true
        fi
    fi

    for temp_file in ${TEMP_FILES[@]+"${TEMP_FILES[@]}"}; do
        if [ -n "$temp_file" ] && [ -e "$temp_file" ] && ! rm -f -- "$temp_file"; then
            cleanup_failed=true
        fi
    done

    for temp_dir in ${TEMP_DIRS[@]+"${TEMP_DIRS[@]}"}; do
        if [ "$CONFIG_TRANSACTION_ACTIVE" = true ] && [ "$temp_dir" = "$CONFIG_TRANSACTION_ROOT" ]; then
            cleanup_failed=true
            continue
        fi
        if [ -n "$temp_dir" ] && [ -e "$temp_dir" ] && ! rm -rf -- "$temp_dir"; then
            cleanup_failed=true
        fi
    done

    if [ "$RESTORE_LOCK_HELD" = true ]; then
        if [ "$cleanup_failed" = false ] && rmdir "$RESTORE_LOCK_DIR"; then
            RESTORE_LOCK_HELD=false
        else
            cleanup_failed=true
            log_err "Preserving restore lock for operator inspection: ${RESTORE_LOCK_DIR}"
        fi
    fi

    [ "$cleanup_failed" = false ]
}

# Writes the restore-in-progress record (see the header) in one rename: the target (PROJECT,
# DATABASE, ROLE), the bundle (BACKUP, its digest BUNDLE_SHA256, FORMAT) and how it was shown to be
# this deployment's (IDENTITY: the v2 proof, see recorded_legacy_v2_identity), the PHASE the
# restore has reached (set_restore_phase), and when and where it started (STARTED is the first
# run's when the record continues an unfinished restore).
RESTORE_PHASE=""   # the database's: none, or the last of dropping .. starting any run reached
RESTORE_STEP=""    # this run's: checked, replacing-config, stopping-services, then the phases
write_restore_record() {
    local field fields backup started
    if ! backup="$(cd "$BACKUP_DIR" && pwd -P)"; then
        log_err "Unable to resolve the backup directory ${BACKUP_DIR}"
        return 1
    fi
    started="$(record_field STARTED)"
    fields=(
        "PROJECT=${COMPOSE_PROJECT}"
        "DATABASE=${DB_NAME}"
        "ROLE=${DB_USER}"
        "BACKUP=${backup}"
        "BUNDLE_SHA256=${BUNDLE_SHA256}"
        "FORMAT=${BUNDLE_FORMAT}"
        "IDENTITY=${BUNDLE_IDENTITY}"
        "PHASE=${RESTORE_PHASE}"
        "STEP=${RESTORE_STEP}"
        "STARTED=${started:-$(date -u +"%Y-%m-%dT%H:%M:%SZ")}"
        "UPDATED=$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
        "HOST=$(hostname 2>/dev/null || echo unknown)"
        "PID=$$"
        "RERUN=${RESTORE_RERUN}"
    )
    for field in "${fields[@]}"; do
        if [[ "$field" == *$'\n'* ]]; then
            log_err "Refusing to record a value with a line break (${field%%=*})"
            return 1
        fi
    done
    if ! printf '%s\n' "${fields[@]}" >"${RESTORE_RECORD}.new" \
        || ! mv -f -- "${RESTORE_RECORD}.new" "$RESTORE_RECORD"; then
        log_err "Unable to write ${RESTORE_RECORD}"
        return 1
    fi
}

mark_restore_in_progress() {
    RESTORE_PHASE="$(record_field PHASE)"
    RESTORE_PHASE="${RESTORE_PHASE:-none}"
    RESTORE_STEP=checked
    write_restore_record || return 1
    log_ok "Recorded the restore in ${RESTORE_RECORD} (bundle sha256 ${BUNDLE_SHA256}): deploy.sh refuses Compose project ${COMPOSE_PROJECT} until a restore has passed its final checks"
}

# The step the restore has reached, in the record, before the step's change is made (dropping,
# creating, loading, ...) and after (dropped, created, loaded, ...).
set_restore_phase() { # <phase>
    RESTORE_PHASE="$1"
    RESTORE_STEP="$1"
    write_restore_record
}

set_restore_step() { # <step>
    RESTORE_STEP="$1"
    write_restore_record
}

# <path> as an absolute path, its directory's symlinks resolved (the file itself need not exist): a
# relative path is the caller's (RESTORE_START_DIR).
absolute_path() { # <path>
    local path="$1" dir
    [[ "$path" == /* ]] || path="${RESTORE_START_DIR}/${path}"
    if dir=$(cd -- "$(dirname -- "$path")" 2>/dev/null && pwd -P); then
        printf '%s/%s\n' "$dir" "$(basename -- "$path")"
    else
        printf '%s\n' "$path"
    fi
}

# RESTORE_RERUN: the command that runs this restore again as this run was started, one line to
# paste as it is: each RESTORE_RERUN_SETTINGS variable the caller set (a path made absolute), for a
# v2 bundle CHRONICLE_RESTORE_V2_CONFIRM with its sha256 filled in (once step 1 has it), then the
# bash running this restore (BASH: the script's #!/bin/bash is bash 3.2 on macOS), this script, the
# backup directory and the key file by their absolute paths; every word shell-quoted
# (printf %q). The restore-in-progress record keeps it (RERUN) for deploy.sh to print.
build_restore_rerun() {
    local words=() name value
    for name in "${RESTORE_RERUN_SETTINGS[@]}"; do
        [ -n "${!name+set}" ] || continue
        value=${!name}
        case "$name" in
            CHRONICLE_RESTORE_ENV_FILE|CHRONICLE_RESTORE_STATE_DIR|CHRONICLE_DEPLOY_STATE_ROOT)
                [ -z "$value" ] || value=$(absolute_path "$value") ;;
            CHRONICLE_RESTORE_JQ)
                [[ "$value" != */* ]] || value=$(absolute_path "$value") ;;
        esac
        words+=("${name}=${value}")
    done
    if [ "$LEGACY_V2" = true ] && [ -n "$BUNDLE_SHA256" ]; then
        words+=("CHRONICLE_RESTORE_V2_CONFIRM=${BUNDLE_SHA256}")
    fi
    words+=("$BASH" "$(absolute_path "${BASH_SOURCE[0]}")")
    if ! value=$(cd -- "$(absolute_path "$BACKUP_DIR")" 2>/dev/null && pwd -P); then
        value=$(absolute_path "$BACKUP_DIR")
    fi
    words+=("$value" "$(absolute_path "$KEY_FILE")")
    RESTORE_RERUN=$(printf '%q ' "${words[@]}")
    RESTORE_RERUN=${RESTORE_RERUN% }
}

# The command that starts the project's postgres service alone, as this script starts it
# (compose_cmd's Compose invocation), shell-quoted.
postgres_start_command() {
    local words=(docker compose) env_file
    [ -z "$COMPOSE_PROJECT" ] || words+=(-p "$COMPOSE_PROJECT")
    env_file="$(restore_env_file)"
    [ -z "$env_file" ] || words+=(--env-file "$(absolute_path "$env_file")")
    words+=(-f "$(absolute_path "$COMPOSE_FILE")")
    [ ! -f "$COMPOSE_PROD_FILE" ] || words+=(-f "$(absolute_path "$COMPOSE_PROD_FILE")")
    words+=(up -d postgres)
    printf '%q ' "${words[@]}" | sed 's/ $//'
}

# <lead> as an error line ending in a colon, then the rerun command alone on the next line, the last
# one printed, to be pasted as it is.
# <command> defaults to RESTORE_RERUN. A run that leaves the restore-in-progress record ends with
# finish_restore's report of it, so the lead and command are printed after that report, still last.
RERUN_LEAD=""
RERUN_COMMAND=""
print_rerun() { # <lead> [<command>]
    [ -n "$RESTORE_RERUN" ] || build_restore_rerun
    RERUN_LEAD=$1
    RERUN_COMMAND=${2:-$RESTORE_RERUN}
    if [ -n "$RESTORE_RECORD" ] && [ -e "$RESTORE_RECORD" ]; then
        return 0
    fi
    show_rerun
}
show_rerun() {
    log_err "${RERUN_LEAD}:"
    printf '%s\n' "$RERUN_COMMAND" >&2
    RERUN_LEAD=""
}

finish_restore() {
    local result_code=$?
    local record_left=false
    trap - EXIT HUP INT TERM
    if [ "$result_code" -ne 0 ] && [ -n "$RESTORE_RECORD" ] && [ -e "$RESTORE_RECORD" ]; then
        record_left=true
        log_err "The restore has not completed: ${RESTORE_RECORD} stays, and deploy.sh refuses to deploy, roll back or adopt records for Compose project ${COMPOSE_PROJECT} until a run of this restore passes its final checks"
    fi
    if [ "$result_code" -ne 0 ] && [ "$APPLICATION_START_ATTEMPTED" = true ]; then
        if ! quiesce_application_services; then
            log_err "Failed to quiesce application services during abnormal restore exit"
        fi
    fi
    if ! cleanup_restore_artifacts; then
        log_err "Failed to clean one or more restore staging artifacts"
        if [ "$result_code" -eq 0 ]; then
            result_code=1
        fi
    fi
    if [ "$record_left" = true ]; then
        if [ -z "$RERUN_LEAD" ]; then
            [ -n "$RESTORE_RERUN" ] || build_restore_rerun
            RERUN_LEAD="To complete it, run the restore again"
            RERUN_COMMAND=$RESTORE_RERUN
        fi
        show_rerun
    elif [ -n "$RERUN_LEAD" ]; then
        show_rerun
    fi
    exit "$result_code"
}

trap finish_restore EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

confirm() {
    local msg="$1"
    echo -e "\n${YELLOW}${msg}${NC}"
    read -rp "Continue? [y/N] " response
    case "$response" in
        [yY][eE][sS]|[yY]) return 0 ;;
        *) return 1 ;;
    esac
}

# Parse arguments
BACKUP_DIR="${1:-}"
KEY_FILE="${2:-$DEFAULT_KEY}"

if [ -z "$BACKUP_DIR" ]; then
    echo "Usage: $0 <backup-directory> [encryption-key-file]"
    echo ""
    echo "Available backups:"
    backup_bundles /opt/chronicle/backups | while read -r d; do
        echo "  $(basename "$d")"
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

if ! resolve_restore_target; then
    exit 1
fi
# Deploy, rollback and restore of one Compose project on one Docker daemon run one at a time
# (docker/deployment-state.sh): the lock scripts/deploy.sh holds from its first schema read until
# it exits. Held until this restore exits.
if ! RESTORE_STATE_DIR="$(deployment_state_dir "$COMPOSE_PROJECT")"; then
    log_err "The deploy state root could not be bound for Compose project ${COMPOSE_PROJECT} on this Docker daemon (the reason is above); nothing was changed"
    exit 1
fi
lock_status=0
acquire_deployment_lock "$RESTORE_STATE_DIR" || lock_status=$?
case "$lock_status" in
    0) ;;
    1)
        log_err "Another deploy.sh or restore-chronicle.sh run holds the deploy lock for Compose project ${COMPOSE_PROJECT} (${RESTORE_STATE_DIR}.lock); deploy, rollback and restore of a project run one at a time"
        exit 1
        ;;
    *)
        log_err "Could not take the deploy lock ${RESTORE_STATE_DIR}.lock (flock and a writable ${DEPLOYMENT_STATE_ROOT} are required)"
        exit 1
        ;;
esac
RESTORE_RECORD="${RESTORE_STATE_DIR}/restore-in-progress"
if [ -e "$RESTORE_RECORD" ] || [ -L "$RESTORE_RECORD" ]; then
    log_warn "A restore of Compose project ${COMPOSE_PROJECT} has not completed (${RESTORE_RECORD}: $(tr '\n' ' ' <"$RESTORE_RECORD" 2>/dev/null)); this run continues it, and the record stays until a restore passes its final checks"
    # The unfinished restore's target is the one that may hold part of a backup: a run for another
    # database or role would remove the record without completing it.
    for record_target in "DATABASE=${DB_NAME}" "ROLE=${DB_USER}"; do
        recorded="$(record_field "${record_target%%=*}")"
        if [ -n "$recorded" ] && [ "$recorded" != "${record_target#*=}" ]; then
            log_err "The unfinished restore of Compose project ${COMPOSE_PROJECT} was of ${record_target%%=*} ${recorded}, not ${record_target#*=}; nothing was changed"
            if [ -n "$(record_field RERUN)" ]; then
                print_rerun "To complete it, run that restore again" "$(record_field RERUN)"
            else
                # A record written before it kept its command: this run's, for the recorded target.
                build_restore_rerun
                print_rerun "To complete it, run that restore again" \
                    "$(printf '%q ' "POSTGRES_DB=$(record_field DATABASE)" "POSTGRES_USER=$(record_field ROLE)")$(sed -E 's/(^| )POSTGRES_(DB|USER)=[^ ]*//g; s/^ //' <<<"$RESTORE_RERUN")"
            fi
            exit 1
        fi
    done
fi
REQUESTED_AUDIT_VOLUME="${CHRONICLE_AUDIT_VOLUME:-$AUDIT_VOLUME}"

if ! prepare_restore_workspace; then
    exit 1
fi

echo ""
echo -e "${BOLD}=========================================="
echo "Chronicle Disaster Recovery"
echo -e "==========================================${NC}"
echo ""
echo "  Backup:   $(basename "$BACKUP_DIR")"
echo "  Key:      $KEY_FILE"
echo "  Project:  $COMPOSE_PROJECT"
echo "  Database: $DB_NAME (role $DB_USER)"
echo ""

# ================================================================
log_step 1 "Verify backup integrity"
# ================================================================

MANIFEST_FILE="${BACKUP_DIR}/manifest.json"
if [ ! -f "$MANIFEST_FILE" ] || [ -L "$MANIFEST_FILE" ]; then
    log_err "manifest.json is required for a production restore"
    exit 1
fi
if [ "$REQUESTED_AUDIT_VOLUME" != "$AUDIT_VOLUME" ]; then
    log_err "Audit restore volume must match the Compose-owned volume exactly: ${AUDIT_VOLUME}"
    exit 1
fi

if ! resolve_jq; then
    exit 1
fi

if ! "$JQ_BIN" -e -s 'length == 1' "$MANIFEST_FILE" >/dev/null 2>&1; then
    log_err "Manifest must contain exactly one valid JSON document"
    exit 1
fi
if DUPLICATE_MANIFEST_PATHS=$("$JQ_BIN" --stream -r \
    'select(length == 2) | .[0] | @json' "$MANIFEST_FILE" \
    | LC_ALL=C sort | uniq -d) \
    && [ -n "$DUPLICATE_MANIFEST_PATHS" ]; then
    log_err "Manifest contains duplicate JSON paths"
    exit 1
fi

# The bundle's format: the current one, or 2, the published release's (see the header).
BUNDLE_FORMAT=$("$JQ_BIN" -r 'if (.schema_version | type) == "number" then .schema_version | tostring else "" end' \
    "$MANIFEST_FILE" 2>/dev/null || true)
case "$BUNDLE_FORMAT" in
    "$BACKUP_MANIFEST_VERSION") ;;
    2) LEGACY_V2=true ;;
    *)
        log_err "Manifest schema_version '${BUNDLE_FORMAT}' is neither ${BACKUP_MANIFEST_VERSION} nor the published release's 2"
        exit 1
        ;;
esac

if ! "$JQ_BIN" --argjson format_version "$BUNDLE_FORMAT" -e -s \
    --arg project "$COMPOSE_PROJECT" --arg database "$DB_NAME" --arg role "$DB_USER" '
    def integer: (type == "number") and (. == floor);
    def common_contract:
      . as $manifest
      | ((.schema_version | integer))
      and (.schema_version == (.schema_version | floor))
      and (.schema_version == $format_version)
      and ((.audit_logs_required | type) == "boolean")
      and ((.table_count | type) == "number")
      and (.table_count == (.table_count | floor))
      and (.table_count > 0)
      and ((.tde_encrypted_tables | type) == "number")
      and (.tde_encrypted_tables == (.tde_encrypted_tables | floor))
      and (.tde_encrypted_tables == .table_count)
      and ((.env_config_file | type) == "string")
      and (.env_config_file | test("^\\.env[A-Za-z0-9._-]*$"))
      and (.env_config_file != "." and .env_config_file != "..")
      and ((.required_artifacts | type) == "array")
      and ((.required_artifacts | length) >= 4 and (.required_artifacts | length) <= 5)
      and ((.required_artifacts | unique | length) == (.required_artifacts | length))
      and all(.required_artifacts[];
          . == "database.dump.enc"
          or . == "tde-keyring.tar.gz.enc"
          or . == "config-secrets.tar.gz.enc"
          or . == "deployment-manifest.tar.gz.enc"
          or . == "audit-logs.tar.gz.enc")
      and all([
          "database.dump.enc",
          "tde-keyring.tar.gz.enc",
          "config-secrets.tar.gz.enc",
          "deployment-manifest.tar.gz.enc"
      ][]; . as $required | ($manifest.required_artifacts | index($required)) != null)
      and ($manifest.audit_logs_required == false
          or ($manifest.required_artifacts | index("audit-logs.tar.gz.enc")) != null)
      and ((.checksums | type) == "object")
      and ((.checksums | keys | sort) == (.required_artifacts | sort))
      and all(.checksums[]; (type == "string") and test("^[a-f0-9]{64}$"))
      and ((.timestamp | type) == "string" and (.timestamp | length > 0))
      and ((.backup_dir | type) == "string" and (.backup_dir | length > 0))
      and ((.database_size | type) == "string")
      and ((.retention_tags | type) == "array")
      and all(.retention_tags[]; type == "string");
    def manifest_keys: [
      "audit_logs_required", "backup_dir", "checksums", "database_size", "env_config_file",
      "required_artifacts", "retention_tags", "schema_version", "table_count", "tde_encrypted_tables",
      "timestamp", "flyway", "tde"
    ] + (if $format_version == 2 then [] else ["deployment"] end);
    length == 1
    and (.[0]
      | common_contract
      and ((keys | sort) == (manifest_keys | sort))
          and ((.flyway | type) == "object")
          and ((.flyway | keys | sort) == ([
              "baseline_version", "failed_entry_count", "history_format",
              "history_sha256", "max_version", "successful_entry_count"
          ] | sort))
          and (.flyway.history_format == "jsonb-array-lines/v1")
          and (.flyway.max_version | integer)
          and (.flyway.max_version > 0)
          and ((.flyway.baseline_version == null)
              or ((.flyway.baseline_version | integer)
                  and (.flyway.baseline_version >= 0)
                  and (.flyway.baseline_version <= .flyway.max_version)))
          and (.flyway.successful_entry_count | integer)
          and (.flyway.successful_entry_count > 0)
          and (.flyway.failed_entry_count | integer)
          and (.flyway.failed_entry_count == 0)
          and ((.flyway.history_sha256 | type) == "string")
          and (.flyway.history_sha256 | test("^[a-f0-9]{64}$"))
          and ((.tde | type) == "object")
          and ((.tde | keys | sort) == ([
              "principal_key_name", "provider", "provider_name"
          ] | sort))
          and (.tde.provider == "file" or .tde.provider == "vault")
          and ((.tde.provider == "file" and .tde.provider_name == "chronicle-file-vault")
              or (.tde.provider == "vault" and .tde.provider_name == "chronicle-vault"))
          and ((.tde.principal_key_name | type) == "string")
          and (.tde.principal_key_name | test("^[A-Za-z0-9._-]+$"))
          and ($format_version == 2
              or (((.deployment | type) == "object")
                  and ((.deployment | keys | sort) == (["compose_project", "database", "role"] | sort))))
        )
' "$MANIFEST_FILE" >/dev/null 2>&1; then
    log_err "Manifest JSON or recovery contract is invalid"
    exit 1
fi
# The bundle is of the deployment this restore replaces: the Compose project, database and role
# its manifest names are this restore's.
BUNDLE_DEPLOYMENT=$(manifest_deployment "$MANIFEST_FILE" || true)
if [ "$LEGACY_V2" = true ]; then
    log_warn "A v2 bundle of the published release: its manifest names no deployment, so it is restored only after the live database ${DB_NAME} of ${COMPOSE_PROJECT} shows it was taken of it, before anything changes"
elif [ "$BUNDLE_DEPLOYMENT" != "${COMPOSE_PROJECT}|${DB_NAME}|${DB_USER}" ]; then
    log_err "The backup was taken of '${BUNDLE_DEPLOYMENT:-an unnamed deployment}' (project|database|role), not ${COMPOSE_PROJECT}|${DB_NAME}|${DB_USER}; refusing to restore it here"
    exit 1
fi
log_ok "The backup is of ${BUNDLE_DEPLOYMENT} (project|database|role)"

echo "  Validated manifest:"
"$JQ_BIN" . "$MANIFEST_FILE" | sed 's/^/    /'
echo ""

EXPECTED_TABLE_COUNT=$("$JQ_BIN" -er '.table_count' "$MANIFEST_FILE")
CONFIG_ENV_NAME=$("$JQ_BIN" -er '.env_config_file' "$MANIFEST_FILE")
AUDIT_LOGS_REQUIRED=$("$JQ_BIN" -r '.audit_logs_required' "$MANIFEST_FILE")
EXPECTED_FLYWAY_SUCCESSFUL=$("$JQ_BIN" -er '.flyway.successful_entry_count' "$MANIFEST_FILE")
EXPECTED_FLYWAY_FAILED=$("$JQ_BIN" -er '.flyway.failed_entry_count' "$MANIFEST_FILE")
EXPECTED_FLYWAY_BASELINE=$("$JQ_BIN" -r '.flyway.baseline_version' "$MANIFEST_FILE")
EXPECTED_FLYWAY_MAX=$("$JQ_BIN" -er '.flyway.max_version' "$MANIFEST_FILE")
EXPECTED_FLYWAY_SHA256=$("$JQ_BIN" -er '.flyway.history_sha256' "$MANIFEST_FILE")
EXPECTED_TDE_PROVIDER=$("$JQ_BIN" -er '.tde.provider' "$MANIFEST_FILE")
EXPECTED_TDE_PROVIDER_NAME=$("$JQ_BIN" -er '.tde.provider_name' "$MANIFEST_FILE")
EXPECTED_TDE_KEY_NAME=$("$JQ_BIN" -er '.tde.principal_key_name' "$MANIFEST_FILE")

BUNDLE_FILE_DIGESTS=""
REQUIRED_ARTIFACTS=()
while IFS= read -r artifact_name; do
    [ -n "$artifact_name" ] && REQUIRED_ARTIFACTS+=("$artifact_name")
done < <("$JQ_BIN" -er '.required_artifacts[]' "$MANIFEST_FILE")

artifact_is_declared() {
    local expected_artifact="$1"
    local declared_artifact
    for declared_artifact in "${REQUIRED_ARTIFACTS[@]}"; do
        [ "$declared_artifact" = "$expected_artifact" ] && return 0
    done
    return 1
}

for required_base_artifact in \
    database.dump.enc \
    tde-keyring.tar.gz.enc \
    config-secrets.tar.gz.enc \
    deployment-manifest.tar.gz.enc; do
    if ! artifact_is_declared "$required_base_artifact"; then
        log_err "Manifest does not declare required recovery artifact: ${required_base_artifact}"
        exit 1
    fi
done
if [ "$AUDIT_LOGS_REQUIRED" = true ] && ! artifact_is_declared audit-logs.tar.gz.enc; then
    log_err "Manifest requires audit logs but does not declare audit-logs.tar.gz.enc"
    exit 1
fi

for FNAME in "${REQUIRED_ARTIFACTS[@]}"; do
    F="${BACKUP_DIR}/${FNAME}"
    if [ ! -s "$F" ]; then
        log_err "Required recovery artifact is missing or empty: ${FNAME}"
        exit 1
    fi
    EXPECTED=$("$JQ_BIN" -er --arg artifact "$FNAME" '.checksums[$artifact]' "$MANIFEST_FILE")
    if [[ ! "$EXPECTED" =~ ^[a-f0-9]{64}$ ]]; then
        log_err "Required recovery artifact has no valid manifest checksum: ${FNAME}"
        exit 1
    fi
    ACTUAL=$(sha256 "$F")
    if [ "$ACTUAL" != "$EXPECTED" ]; then
        log_err "${FNAME} checksum MISMATCH"
        exit 1
    fi
    log_ok "${FNAME} checksum OK"
    BUNDLE_FILE_DIGESTS+="${ACTUAL}  ${FNAME}"$'\n'
done
# The bundle by its verified files: the manifest and every artifact its checksums cover.
BUNDLE_SHA256=$({ printf '%s  manifest.json\n' "$(sha256 "$MANIFEST_FILE")"; printf '%s' "$BUNDLE_FILE_DIGESTS" | LC_ALL=C sort; } \
    | sha256sum | awk '{print $1}')
[ "$LEGACY_V2" = true ] || BUNDLE_IDENTITY="manifest deployment ${BUNDLE_DEPLOYMENT}"
log_ok "Bundle sha256 ${BUNDLE_SHA256} (manifest.json and the files its checksums cover)"
build_restore_rerun

KEYRING_TMP=$(mktemp)
TEMP_FILES+=("$KEYRING_TMP")
KEYRING_PREFLIGHT_DIR=$(mktemp -d)
TEMP_DIRS+=("$KEYRING_PREFLIGHT_DIR")
if ! decrypt_file "${BACKUP_DIR}/tde-keyring.tar.gz.enc" "$KEYRING_TMP" \
    || ! extract_validated_archive "$KEYRING_TMP" "$KEYRING_PREFLIGHT_DIR" "TDE keyring" \
    || [ ! -d "${KEYRING_PREFLIGHT_DIR}/tde-keyring" ]; then
    log_err "TDE keyring archive validation failed before database replacement"
    exit 1
fi
if [ "$EXPECTED_TDE_PROVIDER" = file ]; then
    # The one record the restored database needs: the manifest's principal key in the file the
    # chronicle-file-vault provider reads.
    BACKUP_KEYRING_FILE="${KEYRING_PREFLIGHT_DIR}/tde-keyring/${TDE_KEYRING_FILE_NAME}"
    BACKUP_TDE_KEY_RECORD=$(mktemp)
    TEMP_FILES+=("$BACKUP_TDE_KEY_RECORD")
    if [ ! -f "$BACKUP_KEYRING_FILE" ] \
        || ! BACKUP_KEY_INDEX=$(keyring_find_record "$BACKUP_KEYRING_FILE" "$EXPECTED_TDE_KEY_NAME") \
        || [ -z "$BACKUP_KEY_INDEX" ] \
        || ! keyring_extract_record "$BACKUP_KEYRING_FILE" "$BACKUP_KEY_INDEX" "$BACKUP_TDE_KEY_RECORD"; then
        log_err "File-provider TDE backup has no ${EXPECTED_TDE_KEY_NAME} record in ${TDE_KEYRING_FILE_NAME}"
        exit 1
    fi
fi
rm -f -- "$KEYRING_TMP"
log_ok "TDE keyring archive matches ${EXPECTED_TDE_PROVIDER} provider requirements"

DUMP_TMP=$(mktemp)
TEMP_FILES+=("$DUMP_TMP")
if ! decrypt_file "${BACKUP_DIR}/database.dump.enc" "$DUMP_TMP" \
    || [ "$(head -c 5 "$DUMP_TMP")" != PGDMP ]; then
    log_err "Database dump does not decrypt to a pg_dump custom-format archive"
    exit 1
fi
log_ok "Database dump decrypts to a pg_dump archive"

CONFIG_TMP=$(mktemp)
TEMP_FILES+=("$CONFIG_TMP")
CONFIG_PREFLIGHT_DIR=$(mktemp -d)
TEMP_DIRS+=("$CONFIG_PREFLIGHT_DIR")
if ! decrypt_file "${BACKUP_DIR}/config-secrets.tar.gz.enc" "$CONFIG_TMP" \
    || ! extract_validated_archive "$CONFIG_TMP" "$CONFIG_PREFLIGHT_DIR" "Config" \
    || ! validate_config_stage "$CONFIG_PREFLIGHT_DIR" "$CONFIG_ENV_NAME"; then
    log_err "Config archive validation failed before database replacement"
    exit 1
fi
log_ok "Config archive decrypts and matches the allowlisted restore shape"

DEPLOYMENT_TMP=$(mktemp)
TEMP_FILES+=("$DEPLOYMENT_TMP")
DEPLOYMENT_PREFLIGHT_DIR=$(mktemp -d)
TEMP_DIRS+=("$DEPLOYMENT_PREFLIGHT_DIR")
if ! decrypt_file "${BACKUP_DIR}/deployment-manifest.tar.gz.enc" "$DEPLOYMENT_TMP" \
    || ! extract_validated_archive "$DEPLOYMENT_TMP" "$DEPLOYMENT_PREFLIGHT_DIR" "Deployment evidence" \
    || [ ! -s "${DEPLOYMENT_PREFLIGHT_DIR}/deployment/deployment-manifest.json" ] \
    || [ ! -f "${DEPLOYMENT_PREFLIGHT_DIR}/deployment/git-status.txt" ] \
    || [ ! -f "${DEPLOYMENT_PREFLIGHT_DIR}/deployment/git-submodules.txt" ] \
    || [ ! -s "${DEPLOYMENT_PREFLIGHT_DIR}/docker/docker-compose.traefik.yml" ] \
    || [ ! -s "${DEPLOYMENT_PREFLIGHT_DIR}/docker/docker-compose.production.yml" ] \
    || [ ! -s "${DEPLOYMENT_PREFLIGHT_DIR}/deploy/cue/profiles.cue" ]; then
    log_err "Deployment evidence validation failed before database replacement"
    exit 1
fi
DEPLOYMENT_MANIFEST_FILE="${DEPLOYMENT_PREFLIGHT_DIR}/deployment/deployment-manifest.json"
if ! "$JQ_BIN" -e -s 'length == 1' "$DEPLOYMENT_MANIFEST_FILE" >/dev/null 2>&1; then
    log_err "Deployment evidence manifest must contain exactly one JSON document"
    exit 1
fi
if DUPLICATE_DEPLOYMENT_PATHS=$("$JQ_BIN" --stream -r \
    'select(length == 2) | .[0] | @json' "$DEPLOYMENT_MANIFEST_FILE" \
    | LC_ALL=C sort | uniq -d) \
    && [ -n "$DUPLICATE_DEPLOYMENT_PATHS" ]; then
    log_err "Deployment evidence manifest contains duplicate JSON paths"
    exit 1
fi
if ! "$JQ_BIN" --argjson format_version "$BUNDLE_FORMAT" -e -s --arg env_name "$CONFIG_ENV_NAME" '
        length == 1 and (.[0]
        | ((keys | sort) == ([
            "compose_files", "env_config_file", "git_branch", "git_commit",
            "git_dirty", "kubernetes_profile_source", "schema_version", "timestamp"
        ] | sort))
        and (.schema_version == $format_version)
        and ((.timestamp | type) == "string" and (.timestamp | length > 0))
        and ((.git_commit | type) == "string")
        and (.git_commit == "unknown" or (.git_commit | test("^[a-f0-9]{40}([a-f0-9]{24})?$")))
        and ((.git_branch | type) == "string" and (.git_branch | length > 0))
        and ((.git_dirty | type) == "boolean")
        and (.env_config_file == $env_name)
        and ((.compose_files | type) == "array")
        and ((.compose_files | unique | sort) == ([
            "docker/docker-compose.production.yml",
            "docker/docker-compose.traefik.yml"
        ] | sort))
        and all(.compose_files[]; type == "string")
        and (.kubernetes_profile_source == "deploy/cue/profiles.cue"))
    ' "$DEPLOYMENT_MANIFEST_FILE" >/dev/null 2>&1; then
    log_err "Deployment evidence validation failed before database replacement"
    exit 1
fi
log_ok "Deployment evidence decrypts and contains a valid deployment manifest"

AUDIT_TMP=""
if artifact_is_declared audit-logs.tar.gz.enc; then
    AUDIT_TMP=$(mktemp)
    TEMP_FILES+=("$AUDIT_TMP")
    if ! decrypt_file "${BACKUP_DIR}/audit-logs.tar.gz.enc" "$AUDIT_TMP" \
        || ! validate_archive_member_paths "$AUDIT_TMP" "Audit log" \
        || ! grep -Eq '^(\./)?chronicle(/|$)' "$ARCHIVE_LISTING"; then
        log_err "Audit log archive validation failed before database replacement"
        exit 1
    fi
    if ! docker image inspect "$AUDIT_HELPER_IMAGE" >/dev/null 2>&1; then
        log_err "Pinned audit restore helper image is unavailable locally: ${AUDIT_HELPER_IMAGE}"
        exit 1
    fi
    if ! docker run --rm --pull=never --network=none --read-only \
        --security-opt=no-new-privileges \
        "$AUDIT_HELPER_IMAGE" \
        sh -euc 'command -v tar >/dev/null; command -v find >/dev/null; command -v mv >/dev/null; command -v chmod >/dev/null' \
        chronicle-audit-helper-preflight >/dev/null; then
        log_err "Pinned audit restore helper image failed its executable preflight"
        exit 1
    fi
    log_ok "Audit log archive decrypts and is readable"
    log_ok "Pinned audit restore helper image is available"
fi

if [ ! -x "${SCRIPT_DIR}/migrate-tde.sh" ]; then
    log_err "migrate-tde.sh is missing or not executable; refusing recovery before database replacement"
    exit 1
fi

log_ok "All required artifacts and manifest postconditions verified"

# The live cluster before anything changes: the target database, the roles the backup's privileges
# name and the way the backup's key joins the live keyring are checked now, so a missing grantee or
# a key another database uses is refused while every service, config file, key and database is as
# it was. When the project's postgres does not run, it is started alone for these checks
# (start_postgres_for_preflight) and stopped again on a refusal. Step 4 checks all of them again on
# the postgres step 3 starts (the only check on a fresh host, where there is no cluster yet).
bind_preflight_postgres || refuse_in_preflight
live_status=0
live_postgres_ready || live_status=$?
if [ "$live_status" = 1 ]; then
    v2_recorded=0
    [ "$LEGACY_V2" != true ] || recorded_legacy_v2_identity || v2_recorded=$?
    if [ "$v2_recorded" = 2 ]; then
        log_err "Refused before anything changed"
        print_rerun "$RESTORE_RERUN_HINT"
        exit 1
    fi
    if [ "$LEGACY_V2" = true ] && [ "$v2_recorded" != 0 ]; then
        log_err "A v2 bundle names no deployment and is identified only against the live database it was taken of, and ${CONTAINER:-the postgres of Compose project ${COMPOSE_PROJECT}} does not run or does not answer; nothing was changed. Start the project's postgres alone:"
        postgres_start_command >&2
        print_rerun "then run the restore again"
        exit 1
    fi
    live_status=0
    start_postgres_for_preflight || live_status=$?
fi
case "$live_status" in
    0)
        log "Checking database ${DB_NAME}, the roles the backup's privileges name and the live TDE keyring before any service stops..."
        if ! verify_target_database_identity \
            || { [ "$LEGACY_V2" = true ] && ! identify_legacy_v2; } \
            || ! stage_backup_dump \
            || ! load_backup_privilege_statements \
            || ! verify_backup_privilege_roles \
            || ! rehearse_backup_privileges \
            || ! plan_tde_keyring_install; then
            refuse_in_preflight
        fi
        log_ok "Database ${DB_NAME}, the backup's grantees and the live TDE keyring allow the restore"
        ;;
    1)
        log_warn "Compose project ${COMPOSE_PROJECT} has no postgres container and no postgres data volume (a fresh host): there is no cluster to check yet; database ${DB_NAME}, the backup's grantees and the TDE keyring are checked once step 3 has started postgres from the restored configuration"
        ;;
    *)
        log_err "${CONTAINER:-The postgres of Compose project ${COMPOSE_PROJECT}} is not the target's PostgreSQL, or did not become ready"
        refuse_in_preflight
        ;;
esac

# Every live check has passed. The record goes down before the first change this restore makes (the
# config files, the services, the keyring or the database), so an interruption from here on leaves
# deploy.sh fenced; on a retry the record keeps its target, its STARTED and the PHASE the database
# reached until this run moves on.
if ! mark_restore_in_progress; then
    refuse_in_preflight
fi

# ================================================================
log_step 2 "Restore config and secrets"
# ================================================================

if confirm "This will replace the active env/config files and validated postgres-ssl/ content in ${SCRIPT_DIR}"; then
    set_restore_step replacing-config || exit 1
    if ! restore_validated_config "$CONFIG_PREFLIGHT_DIR" "$CONFIG_ENV_NAME"; then
        log_err "Validated config could not be installed; existing files were rolled back"
        exit 1
    fi
    CONFIG_INSTALLED=true
    log_ok "Config and secrets restored to ${SCRIPT_DIR}"
    log_ok "Production env restored as .env.production.local"
else
    log_warn "Skipped config restore (using existing config files)"
fi

if ! preflight_migration_runner; then
    log_err "One-shot Flyway migration runner preflight failed before database replacement"
    exit 1
fi
log_ok "One-shot Flyway migration runner is available"

# ================================================================
log_step 3 "Stop all services and start postgres only"
# ================================================================

if confirm "This will stop all Chronicle services and drop/recreate the database"; then
    log "Stopping all services..."
    set_restore_step stopping-services || exit 1
    SERVICES_STOPPED=true
    if ! compose_cmd down; then
        log_err "Unable to stop all Chronicle services; refusing database replacement"
        report_state_after_refusal
        exit 1
    fi
    if ! verify_application_writers_stopped; then
        log_err "Service shutdown could not be verified; refusing database replacement"
        report_state_after_refusal
        exit 1
    fi

    log "Starting postgres only..."
    # From here on every operation on postgres, the TDE key setup included, names the container
    # Compose started for this project, by its id.
    if ! compose_cmd up -d postgres || ! bind_project_postgres; then
        log_err "The postgres service of Compose project ${COMPOSE_PROJECT} could not be started"
        report_state_after_refusal
        exit 1
    fi
    log "Waiting for postgres to be healthy..."
    for i in $(seq 1 30); do
        if docker exec "$CONTAINER" pg_isready -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
            log_ok "PostgreSQL is ready"
            break
        fi
        if [ "$i" -eq 30 ]; then
            log_err "PostgreSQL did not become ready in time"
            report_state_after_refusal
            exit 1
        fi
        sleep 2
    done
    if ! verify_restore_target_container; then
        report_state_after_refusal
        exit 1
    fi
    log_ok "${CONTAINER} runs database ${DB_NAME} of Compose project ${COMPOSE_PROJECT}"
else
    log_err "Recovery cancelled"
    exit 1
fi

# ================================================================
log_step 4 "Validate the replacement and install the TDE key"
# ================================================================

# Everything the replacement needs is checked before the keyring or any database changes: the dump
# reads as an archive in this PostgreSQL, the target is the database of that exact name, and the
# backup's principal key can join the live keyring without taking a key another database uses.
log "Staging and validating database dump..."
if ! stage_backup_dump; then
    log_err "Database archive validation failed before database replacement"
    report_state_after_refusal
    exit 1
fi
log_ok "Database archive is readable"
if ! verify_target_database_identity; then
    report_state_after_refusal
    exit 1
fi
log_ok "Database ${DB_NAME} and role ${DB_USER} identified by their exact names"
if ! load_backup_privilege_statements || ! verify_backup_privilege_roles \
    || { [ "$PREFLIGHT_POSTGRES" = absent ] && ! rehearse_backup_privileges; }; then
    report_state_after_refusal
    exit 1
fi
if ! plan_tde_keyring_install; then
    log_err "TDE keyring check failed; refusing database replacement"
    report_state_after_refusal
    exit 1
fi

# The dump is logical, so the recreated database encrypts its tables
# (default_table_access_method=tde_heap) under the principal key named in the manifest, which is
# then the backup's key material in the keyring the restored deployment keeps. A key the keyring
# lacks is added now: no database uses a key the file does not hold, so the old database stays
# readable whatever happens next. A live key the target uses is replaced only in step 5, after
# the target has been dropped.
if [ "$TDE_KEYRING_ACTION" != replace ] && ! install_tde_keyring; then
    log_err "TDE keyring installation failed before database replacement"
    report_state_after_refusal
    exit 1
fi

# ================================================================
log_step 5 "Restore database"
# ================================================================

# The old database is dropped with its own key in place, so an interrupted or refused DROP leaves
# it readable. Only after the DROP has committed is that key's record replaced by the backup's, and
# only when still no other database uses it.
log "Dropping and recreating database..."
if ! set_restore_phase dropping || ! drop_target_database || ! set_restore_phase dropped; then
    exit 1
fi
log_ok "Database ${DB_NAME} dropped"
if [ "$TDE_KEYRING_ACTION" = replace ]; then
    # The key files before the last check of who uses the key; under exclusive control they must
    # be the same, or a key was assigned after the check.
    if ! tde_key_files_before=$(tde_key_files_digest); then
        log_err "Database ${DB_NAME} was dropped; the pg_tde key files could not be read, and the TDE keyring is unchanged"
        exit 1
    fi
    if ! refuse_other_key_users; then
        log_err "Database ${DB_NAME} was dropped and the TDE keyring is unchanged"
        log_err "Once no other database uses ${EXPECTED_TDE_KEY_NAME}, run the restore again (the command is the last line below)"
        exit 1
    fi
    replaced=false
    if take_exclusive_tde_control; then
        if ! tde_key_files_after=$(tde_key_files_digest "$TDE_CONTROL_DATABASE"); then
            log_err "The pg_tde key files could not be read again under exclusive control"
        elif [ "$tde_key_files_after" != "$tde_key_files_before" ]; then
            log_err "A pg_tde key was assigned or changed after the check of who uses ${EXPECTED_TDE_KEY_NAME}; it may be that key. pg_tde key files that changed: $(diff <(printf '%s\n' "$tde_key_files_before") <(printf '%s\n' "$tde_key_files_after") | sed -n 's/^[<>] \([^=]*\)=.*/\1/p' | sort -u | tr '\n' ' ')"
        elif install_tde_keyring; then
            replaced=true
        fi
    fi
    if ! release_exclusive_tde_control; then
        replaced=false
    fi
    if [ "$replaced" != true ]; then
        log_err "Database ${DB_NAME} was dropped; the backup's ${EXPECTED_TDE_KEY_NAME} did not replace the live record"
        log_err "Run the restore again once the cluster is quiet (the command is the last line below)"
        exit 1
    fi
fi
if ! set_restore_phase creating || ! create_target_database || ! set_restore_phase created; then
    exit 1
fi
log_ok "Database ${DB_NAME} recreated, owned by ${DB_USER}"
# The backup's extensions are created as the source created them, with its default privileges in
# force (pg_tde by migrate-tde.sh below, the others after it), and the database then holds no
# default privileges while pg_restore creates the other objects (docker/restore-privileges.sh).
if ! apply_backup_default_privileges "$DB_NAME"; then
    exit 1
fi
# The new database has no pg_tde principal key, and every table pg_restore creates is tde_heap
# (the server's default_table_access_method), which pg_tde refuses without one ("principal key not
# configured"). migrate-tde.sh sets the manifest's provider and key on it from the keyring above,
# in the container step 3 started and verified (by id: a CHRONICLE_TDE_CONTAINER or
# CHRONICLE_TDE_KEY_ONLY in the caller's environment is never what it acts on).
log "Setting the TDE principal key on the replacement database..."
if [ ! -x "${SCRIPT_DIR}/migrate-tde.sh" ] || ! verify_restore_target_container || ! env \
    CHRONICLE_TDE_CONTAINER="$CONTAINER" \
    CHRONICLE_TDE_KEY_ONLY=true \
    CHRONICLE_TDE_EXPECTED_PROVIDER="$EXPECTED_TDE_PROVIDER" \
    CHRONICLE_TDE_EXPECTED_PROVIDER_NAME="$EXPECTED_TDE_PROVIDER_NAME" \
    CHRONICLE_TDE_EXPECTED_KEY_NAME="$EXPECTED_TDE_KEY_NAME" \
    "${SCRIPT_DIR}/migrate-tde.sh"; then
    log_err "Unable to set the TDE principal key on the replacement database; refusing to restore"
    exit 1
fi
if ! create_backup_extensions "$DB_NAME" || ! reset_target_privileges "$DB_NAME"; then
    exit 1
fi

# With the dump's privileges: every GRANT, REVOKE and ALTER DEFAULT PRIVILEGES it holds (the
# runtime roles' table, sequence, function and schema privileges, and the revokes of
# init-db-roles.sql). Objects are owned by DB_USER, the role that restores them (--no-owner), as
# they were in the backup. A role a GRANT names that the cluster lacks stops pg_restore
# (--exit-on-error); step 4 checked that each exists.
log "Restoring database from dump..."
if ! set_restore_phase loading || ! postgres_exec \
    pg_restore -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" \
    --exit-on-error --no-owner "$CONTAINER_DUMP_PATH" 2>&1; then
    log_err "Database restore failed (pg_restore stops at the first error, a GRANT to a role this cluster does not have included); refusing to start application services"
    exit 1
fi
if ! apply_backup_database_privileges "$DB_NAME" || ! verify_restored_privileges_equal_backup "$DB_NAME"; then
    log_err "Refusing to start application services on a database whose privileges are not the backup's"
    exit 1
fi
if ! docker exec "$CONTAINER" rm -f "$CONTAINER_DUMP_PATH" >/dev/null 2>&1; then
    log_err "Failed to remove staged database dump from the PostgreSQL container"
    exit 1
fi
CONTAINER_DUMP_STAGED=false
if ! rm -f -- "$DUMP_TMP"; then
    log_err "Failed to remove decrypted database dump from the host"
    exit 1
fi

if ! TABLE_COUNT=$(postgres_exec \
    psql -v ON_ERROR_STOP=1 -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -t -A \
    -c "SELECT COUNT(*) FROM pg_class WHERE relkind='r' AND relnamespace=(SELECT oid FROM pg_namespace WHERE nspname='public');" 2>/dev/null); then
    log_err "Restore table-count query failed"
    exit 1
fi
if [[ ! "$TABLE_COUNT" =~ ^[0-9]+$ ]]; then
    log_err "Restore postcondition failed: table count is not numeric: '${TABLE_COUNT:-no result}'"
    exit 1
fi
if [ "$TABLE_COUNT" -eq 0 ]; then
    log_err "Restore postcondition failed: expected at least one public table"
    exit 1
fi
if [ "$TABLE_COUNT" -ne "$EXPECTED_TABLE_COUNT" ]; then
    log_err "Restore postcondition failed: restored table count ${TABLE_COUNT} does not match manifest ${EXPECTED_TABLE_COUNT}"
    exit 1
fi

if ! SCHEMA_ANCHOR_COUNT=$(postgres_exec \
    psql -v ON_ERROR_STOP=1 -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -t -A -c "
    SELECT COUNT(*)
      FROM (VALUES ('studies'), ('study_participants'), ('candidates'), ('devices'), ('android_sensor_data'))
           AS required_table(name)
      JOIN pg_namespace n ON n.nspname = 'public'
      JOIN pg_class c ON c.relnamespace = n.oid
                     AND c.relname = required_table.name
                     AND c.relkind = 'r';
" 2>/dev/null); then
    log_err "Schema postcondition query failed"
    exit 1
fi
if [ "$SCHEMA_ANCHOR_COUNT" != "5" ]; then
    log_err "Schema postcondition failed: required Chronicle tables are missing (${SCHEMA_ANCHOR_COUNT:-no result}/5 present)"
    exit 1
fi

if ! verify_restored_flyway_contract; then
    log_err "Migration history postcondition failed"
    exit 1
fi
if ! set_restore_phase loaded; then
    exit 1
fi
log_ok "Database restored (${TABLE_COUNT} tables)"

# ================================================================
log_step 6 "Apply schema migrations with a one-shot runner"
# ================================================================

log "Running the isolated Flyway migration command without starting application workers..."
if ! set_restore_phase migrating || ! run_flyway_migrations; then
    log_err "One-shot Flyway migration failed"
    exit 1
fi
if ! verify_application_writers_stopped; then
    log_err "Application writers were observed after the one-shot migration"
    exit 1
fi
if ! capture_flyway_contract "Post-migration"; then
    exit 1
fi
if [ "$ACTUAL_FLYWAY_MAX" -lt "$EXPECTED_FLYWAY_MAX" ]; then
    log_err "Post-migration Flyway version V${ACTUAL_FLYWAY_MAX} is behind backup manifest V${EXPECTED_FLYWAY_MAX}"
    exit 1
fi
log_ok "One-shot Flyway migration completed at V${ACTUAL_FLYWAY_MAX}"

# ================================================================
log_step 7 "Re-enable TDE encryption"
# ================================================================

log "Running TDE migration..."
if [ ! -x "${SCRIPT_DIR}/migrate-tde.sh" ]; then
    log_err "migrate-tde.sh is missing or not executable; refusing to start application services"
    exit 1
fi
# The full migration (CHRONICLE_TDE_KEY_ONLY=false: every public table converted), in the same
# verified container, by id.
if ! verify_restore_target_container || ! env \
    CHRONICLE_TDE_CONTAINER="$CONTAINER" \
    CHRONICLE_TDE_KEY_ONLY=false \
    CHRONICLE_TDE_EXPECTED_PROVIDER="$EXPECTED_TDE_PROVIDER" \
    CHRONICLE_TDE_EXPECTED_PROVIDER_NAME="$EXPECTED_TDE_PROVIDER_NAME" \
    CHRONICLE_TDE_EXPECTED_KEY_NAME="$EXPECTED_TDE_KEY_NAME" \
    "${SCRIPT_DIR}/migrate-tde.sh"; then
    log_err "TDE migration failed; refusing to start application services"
    exit 1
fi
log_ok "TDE migration complete"
if ! verify_tde_key_contract "Pre-ingress"; then
    exit 1
fi
if ! verify_current_encryption "Pre-ingress"; then
    exit 1
fi
if ! verify_restored_data_readable; then
    exit 1
fi
if ! verify_runtime_role_privileges "Pre-ingress" "$DB_NAME"; then
    exit 1
fi

# ================================================================
log_step 8 "Restore audit logs"
# ================================================================

if artifact_is_declared audit-logs.tar.gz.enc; then
    if confirm "Restore audit logs into Docker volume ${AUDIT_VOLUME}?"; then
        if ! docker volume create "$AUDIT_VOLUME" >/dev/null; then
            log_err "Unable to create or resolve the Compose audit-log volume"
            exit 1
        fi
        if ! docker run --rm --pull=never --network=none --read-only \
            --security-opt=no-new-privileges \
            -v "${AUDIT_VOLUME}:/restore" \
            -v "${AUDIT_TMP}:/tmp/audit-logs.tar.gz:ro,Z" \
            "$AUDIT_HELPER_IMAGE" \
            sh -euc '
                stage="/restore/.chronicle-restore-stage-$$"
                prior="/restore/.chronicle-restore-prior-$$"
                committed=false
                rollback() {
                    result=$?
                    if [ "$committed" != true ] && [ -d "$prior" ]; then
                        find /restore -mindepth 1 -maxdepth 1 ! -path "$stage" ! -path "$prior" -exec rm -rf -- {} +
                        find "$prior" -mindepth 1 -maxdepth 1 -exec mv -- {} /restore/ \;
                    fi
                    rm -rf -- "$stage" "$prior"
                    exit "$result"
                }
                trap rollback EXIT
                trap '\''exit 129'\'' HUP
                trap '\''exit 130'\'' INT
                trap '\''exit 143'\'' TERM
                mkdir -p "$stage" "$prior"
                tar -xzf /tmp/audit-logs.tar.gz -C "$stage" --strip-components=1
                test -n "$(find "$stage" -mindepth 1 -print -quit)"
                test -z "$(find "$stage" -mindepth 1 ! -type d ! -type f -print -quit)"
                find /restore -mindepth 1 -maxdepth 1 ! -path "$stage" ! -path "$prior" -exec mv -- {} "$prior"/ \;
                find "$stage" -mindepth 1 -maxdepth 1 -exec mv -- {} /restore/ \;
                chmod -R go-rwx /restore
                committed=true
                rm -rf -- "$stage" "$prior"
                trap - EXIT HUP INT TERM
            ' chronicle-audit-restore >/dev/null; then
            log_err "Audit log volume replacement failed; prior logs were rolled back"
            exit 1
        fi
        rm -f -- "$AUDIT_TMP"
        log_ok "Audit logs restored to volume ${AUDIT_VOLUME}"
    else
        log_err "Audit logs are required by the manifest; refusing to start application services"
        exit 1
    fi
else
    log_warn "Audit logs were not declared in this backup manifest"
fi

# ================================================================
log_step 9 "Start all services"
# ================================================================

log "Starting all Chronicle services..."
if ! set_restore_phase starting; then
    exit 1
fi
APPLICATION_START_ATTEMPTED=true
if ! compose_cmd up -d; then
    log_err "Full application startup failed; quiescing any partially started services"
    quiesce_application_services || log_err "Application quiesce verification failed after startup failure"
    exit 1
fi
log "Waiting for dependency-aware service health..."

# ================================================================
log_step 10 "Health checks"
# ================================================================

HEALTH_OK=true

# Check postgres
if docker exec "$CONTAINER" pg_isready -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
    log_ok "PostgreSQL is healthy"
else
    log_err "PostgreSQL is not healthy"
    HEALTH_OK=false
fi

critical_health_checks=(
    "chronicle-docker-proxy|Docker API proxy"
    "edge-traefik|Traefik ingress"
    "chronicle-crowdsec|CrowdSec WAF"
    "chronicle-postgres-replica|PostgreSQL replica"
    "chronicle-backend|Backend"
    "chronicle-frontend|Frontend"
    "chronicle-preprocessing-frontend|Preprocessing frontend"
    "chronicle-apk-download|APK download"
    "chronicle-victoria-metrics|VictoriaMetrics"
    "chronicle-victoria-metrics-credential-reloader|Metrics credential reloader"
    "chronicle-victoria-logs|VictoriaLogs"
    "chronicle-fluent-bit|Fluent Bit"
    "chronicle-grafana|Grafana"
)
for health_check in "${critical_health_checks[@]}"; do
    IFS='|' read -r health_container health_label <<< "$health_check"
    wait_for_container_health "$health_container" "${health_label} readiness" || HEALTH_OK=false
done
optional_profile_health_checks=(
    "chronicle-keycloak-postgres|Keycloak PostgreSQL"
    "chronicle-keycloak|Keycloak"
    "chronicle-vault|Development Vault"
)
for health_check in "${optional_profile_health_checks[@]}"; do
    IFS='|' read -r health_container health_label <<< "$health_check"
    if ! optional_state=$(application_container_state "$health_container"); then
        HEALTH_OK=false
    elif [ -n "$optional_state" ]; then
        wait_for_container_health "$health_container" "${health_label} readiness" || HEALTH_OK=false
    fi
done
verify_replica_streaming || HEALTH_OK=false
verify_current_encryption "Post-start" || HEALTH_OK=false
verify_tde_key_contract "Post-start" || HEALTH_OK=false
verify_restored_data_readable || HEALTH_OK=false
verify_runtime_role_privileges "Post-start" "$DB_NAME" || HEALTH_OK=false

if [ "$HEALTH_OK" != true ]; then
    log "Quiescing application services while PostgreSQL remains available for diagnosis..."
    if ! quiesce_application_services; then
        log_err "Failed to quiesce or verify one or more application services after health failure"
    fi
fi

# Every health and database check of the restored deployment passed: the restore is complete.
if [ "$HEALTH_OK" = true ] && ! rm -f -- "$RESTORE_RECORD"; then
    log_err "Unable to remove ${RESTORE_RECORD}; deploy.sh keeps refusing Compose project ${COMPOSE_PROJECT}"
    exit 1
fi

echo ""
echo -e "${BOLD}=========================================="
if [ "$HEALTH_OK" = true ]; then
    echo -e "${GREEN}Recovery Complete${NC}"
else
    echo -e "${RED}Recovery completed with issues — check logs above${NC}"
fi
echo -e "${BOLD}==========================================${NC}"
echo ""

if [ "$HEALTH_OK" != true ]; then
    exit 1
fi
