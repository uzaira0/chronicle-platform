#!/usr/bin/env bash
# Format emitted by the current backup and key-ceremony writers.
# shellcheck disable=SC2034 # Sourced contract values consumed by backup, restore and key-ceremony callers.
# 3: the manifest names the deployment the bundle is of (deployment.compose_project, .database,
# .role); every reader checks it against the deployment it acts for.
BACKUP_MANIFEST_VERSION=3
# shellcheck disable=SC2034 # Sourced by the encryption and decryption callers.
BACKUP_PBKDF2_ITERATIONS=600000
# shellcheck disable=SC2034 # Sourced by key-ceremony and key-recovery.
BACKUP_KEY_REPRESENTATION=passphrase-file-bytes

# "<compose project>|<database>|<role>" a bundle's manifest says it was taken of, or nothing (and
# status 1) when the manifest cannot be read or names no complete deployment.
manifest_deployment() { # <manifest.json>
    python3 -I -c '
import json, sys
try:
    deployment = json.load(open(sys.argv[1]))["deployment"]
    fields = [deployment[key] for key in ("compose_project", "database", "role")]
except (OSError, ValueError, KeyError, TypeError):
    sys.exit(1)
if not all(isinstance(field, str) and field and "|" not in field for field in fields):
    sys.exit(1)
print("|".join(fields))
' "$1" 2>/dev/null
}

# Publication order is independent of wall time. Bundles from older versions
# have no sequence suffix and retain their historical timestamp order.
backup_bundles() {
    local root=$1 dir name
    for dir in "$root"/[0-9]*_[0-9]*; do
        [[ -d "$dir" && ! -L "$dir" && -f "$dir/manifest.json" ]] || continue
        name=${dir##*/}
        [[ "$name" =~ ^[0-9]{8}_[0-9]{6}(\.[1-9][0-9]*)?$ ]] || continue
        printf '%s\n' "$name"
    done | LC_ALL=C sort -t. -k2,2nr -k1,1r | while IFS= read -r name; do
        printf '%s/%s\n' "$root" "$name"
    done
}

# Writes a host file into a container. `docker cp` into a container is refused when the container's
# root filesystem is read-only ("container rootfs is marked read-only"), and the production
# postgres service is read_only even where the destination is one of its tmpfs mounts; the file
# is streamed through `docker exec -i` instead. The file is created mode 0600 by the exec user.
copy_into_container() { # <container> <host file> <container path> [exec user]
    local user_args=()
    [[ -z "${4:-}" ]] || user_args=(-u "$4")
    # shellcheck disable=SC2016 # expanded by the container's shell
    docker exec -i "${user_args[@]}" "$1" sh -euc 'umask 077; cat >"$1"' copy-into-container "$3" <"$2"
}

# What a config-secrets archive may hold: the env file it was taken with, the two rendered server
# config files, and these files under postgres-ssl/. restore-chronicle.sh refuses an archive that
# holds anything else, so backup-chronicle.sh archives only these and --verify applies the same
# rule. The CA private key that init-postgres-ssl.sh leaves in postgres-ssl/ca/ is not one of them.
BACKUP_CONFIG_SSL_FILES=(
    server/server.crt server/server.key ca/ca.crt ca/ca.srl
    client/client.crt client/client.key pg_hba-ssl.conf postgresql-ssl.conf
)

# Of those, the files the repository ships (docker/postgres-ssl, checked in; init-postgres-ssl.sh
# only checks they are there): the server's one HBA policy and its TLS settings. They are the
# checkout's, not the deployment's state. An archive may carry the copies the host had when it was
# taken (an older init-postgres-ssl.sh overwrote pg_hba-ssl.conf with rules lacking the local and
# replication entries), so restore-chronicle.sh never installs the archived copies: it installs the
# checkout's own beside the restored certificates and keys.
BACKUP_CONFIG_REPOSITORY_FILES=(pg_hba-ssl.conf postgresql-ssl.conf)

config_archive_entry_allowed() { # <path relative to the archive root> <env file name> <dir|file>
    local relative=$1 env_name=$2 kind=$3 file
    if [[ "$kind" == dir ]]; then
        case "$relative" in
            postgres-ssl|postgres-ssl/server|postgres-ssl/ca|postgres-ssl/client) return 0 ;;
        esac
        return 1
    fi
    case "$relative" in
        "$env_name"|rhizome-docker.yaml|chronicle-auth.yaml) return 0 ;;
    esac
    for file in "${BACKUP_CONFIG_SSL_FILES[@]}"; do
        [[ "$relative" == "postgres-ssl/$file" ]] && return 0
    done
    return 1
}
