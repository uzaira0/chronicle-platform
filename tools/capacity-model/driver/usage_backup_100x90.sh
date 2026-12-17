#!/usr/bin/env bash
# Keep the SQL, sampling and backup verification from the 80-device check. Allow the larger DB and WAL to coexist.
set -euo pipefail
model=$(cd "$(dirname "$0")/.." && pwd -P)
driver="$model/driver/usage_backup.sh"
[[ $(shasum -a 256 "$driver" | cut -d' ' -f1) == e9c545fa1fa85e4432361fa48e5110e48455cbd40f2c64d1ecc7a76df4819e57 ]]
[[ $(shasum -a 256 "$model/studies/usage-100x90.json" | cut -d' ' -f1) == 3800f42b02ccbcc5e60bad381666608c7e3e78a3c9a8ec5b4512fcaf69e40723 ]]
# shellcheck source=tools/capacity-model/driver/usage_backup.sh
source <(sed -e 's/usage-10x30\.json/usage-100x90.json/' \
    -e 's/^assert \(.*\)$/if not (\1): raise SystemExit("Invalid backup samples")/' \
    -e 's/size=1536m/size=6144m/' \
    -e "/^source </s@sed -e @sed -e 's|--memory=2g --memory-swap=2g|--memory=7g --memory-swap=7g|' -e @" "$driver")
