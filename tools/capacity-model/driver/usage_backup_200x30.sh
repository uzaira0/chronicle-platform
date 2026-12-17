#!/usr/bin/env bash
# Keep the SQL, sampling and backup verification from the 80-device check. Allow the larger DB and WAL to coexist.
set -euo pipefail
model=$(cd "$(dirname "$0")/.." && pwd -P)
driver="$model/driver/usage_backup.sh"
[[ $(shasum -a 256 "$driver" | cut -d' ' -f1) == e9c545fa1fa85e4432361fa48e5110e48455cbd40f2c64d1ecc7a76df4819e57 ]]
[[ $(shasum -a 256 "$model/studies/usage-200x30.json" | cut -d' ' -f1) == 8242e4c914af2e532a974d6253894c6fbd561e823a4b3ff0008cacd21aaae44b ]]
# shellcheck source=tools/capacity-model/driver/usage_backup.sh
source <(sed -e 's/usage-10x30\.json/usage-200x30.json/' \
    -e 's/^assert \(.*\)$/if not (\1): raise SystemExit("Invalid backup samples")/' \
    -e 's/size=1536m/size=4096m/' \
    -e "/^source </s@sed -e @sed -e 's|--memory=2g --memory-swap=2g|--memory=5g --memory-swap=5g|' -e @" "$driver")
