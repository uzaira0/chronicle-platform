#!/usr/bin/env bash
# Keep the measured 10×30 driver and its archived hash intact.
set -euo pipefail
model=$(cd "$(dirname "$0")/.." && pwd -P)
driver="$model/driver/usage_backup.sh"
[[ $(shasum -a 256 "$driver" | cut -d' ' -f1) == e9c545fa1fa85e4432361fa48e5110e48455cbd40f2c64d1ecc7a76df4819e57 ]]
[[ $(shasum -a 256 "$model/studies/usage-40x30.json" | cut -d' ' -f1) == 3f25f6f689ac329714ed694a419a45799b2b27df989c6a3e26b092edbdafd298 ]]
# shellcheck source=tools/capacity-model/driver/usage_backup.sh
source <(sed 's/usage-10x30\.json/usage-40x30.json/; s/^assert \(.*\)$/if not (\1): raise SystemExit("Invalid backup samples")/' "$driver")
