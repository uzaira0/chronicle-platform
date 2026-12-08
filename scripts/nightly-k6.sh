#!/usr/bin/env bash
# The orchestrator owns timer installation; this entry point retains each nightly run's log.
set -Eeuo pipefail
if (( BASH_VERSINFO[0] < 4 )); then
  echo 'nightly k6 requires Bash 4 or newer from PATH (macOS: brew install bash)' >&2
  exit 1
fi
umask 077
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
archive="${1:-}"
if [[ -z "$archive" ]]; then
  : "${SELFHOST_K6_RELEASE_DIR:?set SELFHOST_K6_RELEASE_DIR to downloaded published release assets}"
  archive="$(python3 - "$SELFHOST_K6_RELEASE_DIR" <<'PY'
from pathlib import Path
import sys
assets = list(Path(sys.argv[1]).glob('chronicle-selfhost-*.tar.gz'))
if not assets:
    sys.exit('no downloaded published release archive')
print(max(assets, key=lambda path: path.stat().st_mtime).resolve())
PY
)"
fi
[[ -f "$archive" ]] || { echo "release archive not found: $archive" >&2; exit 1; }
archive="$(realpath "$archive")"
export SELFHOST_SMOKE_NIGHTLY_ACTIVE=true
export SELFHOST_SMOKE_RELEASE_ARCHIVE="$archive" SELFHOST_SMOKE_DRILLS=k6 SELFHOST_SMOKE_MONITORING=true
export SELFHOST_SMOKE_ROOT="${SELFHOST_SMOKE_ROOT:-$ROOT_DIR/build/operator-test-runs/nightly-k6}"
export CAP_MEM="${CAP_MEM:-16G}"
mkdir -p "$SELFHOST_SMOKE_ROOT/nightly-logs"
log="$SELFHOST_SMOKE_ROOT/nightly-logs/$(date -u +%Y%m%dT%H%M%SZ)-$$.log"
# Read the existing archive file directly. bsdtar can close a producer's pipe early.
bundle="${archive##*/}"
manifest="$(tar -xzOf "$archive" "${bundle%.tar.gz}/release-manifest.json")"
components="$(python3 -I - "$ROOT_DIR/selfhost" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
from chronicle_ops.images import SOURCE_IMAGES

print(*(image.component for image in SOURCE_IMAGES), sep='\n')
PY
)"
while IFS= read -r component; do
  if ! pin="$(jq -er --arg component "$component" '.images[$component] | strings | select(length > 0)' <<<"$manifest")"; then
    printf 'missing or invalid %s image pin in %s\n' "$component" "$archive" >&2
    exit 1
  fi
  export "SELFHOST_SMOKE_${component^^}_IMAGE=$pin"
done <<<"$components"
printf 'Nightly k6 log: %s\n' "$log"
cap bash "$ROOT_DIR/tests/smoke/selfhost-release-smoke.sh" 2>&1 | tee "$log"
