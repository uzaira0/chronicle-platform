#!/usr/bin/env bash
# Format emitted by the current backup and key-ceremony writers.
# shellcheck disable=SC2034 # Sourced contract values consumed by backup, restore and key-ceremony callers.
BACKUP_MANIFEST_VERSION=2
# shellcheck disable=SC2034 # Sourced by the encryption and decryption callers.
BACKUP_PBKDF2_ITERATIONS=600000
# shellcheck disable=SC2034 # Sourced by key-ceremony and key-recovery.
BACKUP_KEY_REPRESENTATION=passphrase-file-bytes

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
