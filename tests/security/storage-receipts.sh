#!/usr/bin/env bash
# Only disposable PG19 and encrypted repositories. Never use the operator's authority.
set -euo pipefail
cd "$(dirname "$0")/../.."
umask 077
mkdir -p .work
proof=$(mktemp -d "$PWD/.work/receipt-proof.XXXXXXXX")
trap 'rm -rf -- "$proof"' EXIT
export STORAGE_RECEIPT_PROOF="$proof"
bash chronicle-server/src/test/docker/storage/run-fresh.sh python3 -IB "$PWD/tests/security/storage-receipts.py" "$@"
