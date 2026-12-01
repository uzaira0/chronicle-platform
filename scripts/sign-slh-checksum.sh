#!/usr/bin/env bash
# Sign exactly one release checksum. Keychain only supplies the passphrase for this process.
set -euo pipefail
[[ $# == 3 ]] || { echo 'usage: sign-slh-checksum.sh <key> <checksum> <signature>' >&2; exit 2; }
key=$1 checksum=$2 signature=$3
[[ ! -e "$signature" && ! -L "$signature" ]] || { echo 'error: release signature already exists' >&2; exit 1; }
pending=$(mktemp "${signature}.partial.XXXXXXXX")
trap 'rm -- "${pending:?}"' EXIT

sign() {
  openssl pkeyutl -sign -rawin -inkey "$key" "$@" -in "$checksum" -out "$pending"
}

if [[ ${CHRONICLE_RELEASE_SLH_PASSPHRASE_FD+set} ]]; then
  [[ "$CHRONICLE_RELEASE_SLH_PASSPHRASE_FD" =~ ^[0-9]+$ ]] || {
    echo 'error: CHRONICLE_RELEASE_SLH_PASSPHRASE_FD must be an open numeric descriptor' >&2
    exit 1
  }
  sign -passin "fd:$CHRONICLE_RELEASE_SLH_PASSPHRASE_FD"
else
  lookup=()
  if [[ $(uname -s) == Darwin ]] && command -v security >/dev/null; then
    lookup=(security find-generic-password -a "${CHRONICLE_RELEASE_SLH_KEYCHAIN_ACCOUNT:-$(id -un)}"
            -s "${CHRONICLE_RELEASE_SLH_KEYCHAIN_SERVICE:-chronicle-release-slh-dsa-passphrase}")
  fi
  if (( ${#lookup[@]} )) && "${lookup[@]}" >/dev/null 2>&1; then
    # Stream only into OpenSSL. pipefail covers a failing Keychain read even if it emitted data.
    if ! "${lookup[@]}" -w 2>/dev/null | sign -passin fd:0; then
      echo 'error: could not sign with the SLH-DSA Keychain credential' >&2
      exit 1
    fi
  elif [[ -t 0 ]]; then
    sign
  elif ! sign -passin pass:; then
    # An unencrypted key works without a credential. Encrypted keys must never prompt unattended.
    echo 'error: unattended SLH-DSA signing needs an accessible Keychain item or CHRONICLE_RELEASE_SLH_PASSPHRASE_FD' >&2
    exit 1
  fi
fi

# A failed credential read or OpenSSL operation leaves no sidecar and a retry can proceed.
ln "$pending" "$signature"
