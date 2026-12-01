#!/usr/bin/env bash
# Maintainer enrollment. OpenSSL prompts for the encryption passphrase or reads the supplied FD.
set -euo pipefail
umask 077
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
key_dir="$HOME/.config/chronicle"
public="$root/selfhost/release-signing-slh-dsa.pub"
while (($#)); do
  case "$1" in
    --key-dir) key_dir=${2:?--key-dir needs a directory}; shift 2 ;;
    --public-key) public=${2:?--public-key needs a path}; shift 2 ;;
    *) echo 'usage: scripts/create-slh-signing-key.sh [--key-dir DIR] [--public-key PATH]' >&2; exit 2 ;;
  esac
done
mkdir -p "$key_dir"
private="$key_dir/release-signing-slh-dsa.key"
if [[ -e "$private" || -L "$private" || -e "$public" || -L "$public" ]]; then
  echo 'error: an enrollment output already exists; refusing to replace a release key' >&2
  exit 1
fi
staging=$(mktemp -d "$key_dir/.slh-enroll.XXXXXXXX")
trap 'rm -f -- "${staging:?}/private" "${staging:?}/public"; rmdir -- "${staging:?}"' EXIT
passout=()
if [[ -n ${CHRONICLE_RELEASE_SLH_PASSPHRASE_FD:-} ]]; then
  passout=(-pass "fd:$CHRONICLE_RELEASE_SLH_PASSPHRASE_FD")
fi
openssl genpkey -algorithm SLH-DSA-SHAKE-256s -aes-256-cbc "${passout[@]}" \
  -out "$staging/private" -outpubkey "$staging/public"
# Publish the encrypted key first. A crash here leaves the public key recoverable from it.
ln "$staging/private" "$private"
(set -C; cat "$staging/public" > "$public")
chmod 0644 "$public"
printf 'Created the encrypted signing key. Commit the public trust anchor before cutting the release.\n'
