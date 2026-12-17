#!/bin/bash
# The pg_dump calibration runs (C1, C2, C6, C7) again with the load and the backup phase only, so pg_restore's time is
# taken from restores with matching source and target inventories, matching table hashes and explicitly encrypted
# storage. Output in calib/restore-verified/<run>/result.json; capdrive.py removes its container and
# volumes at the end of each run. bash cap-restore-runs.sh [RUN ..]
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
DRIVER_DIR="$(dirname "$0")"
mkdir -p "$MW/calib/restore-verified" "$MW/logs/restore-verified"
runs=("$@")
[ ${#runs[@]} -gt 0 ] || runs=(C1 C2 C6 C7)
failed=0
for r in "${runs[@]}"; do
  free=$(df -g ~ | awk 'NR==2{print $4}')
  if [ "$free" -lt 40 ]; then echo "STOP: $free GiB free, below 40"; exit 1; fi
  if [ -f "$MW/calib/restore-verified/$r/result.json" ]; then echo "skip $r (done)"; continue; fi
  echo "=== $r $(date +%H:%M:%S) ($free GiB free)"
  if cap "${CAP_BENCH:-$MW/../bench}/.venv/bin/python" -u -I "$DRIVER_DIR/capdrive.py" run "$MW/configs/$r.toml" "$MW/calib/restore-verified/$r" --phases load,backup,timing > "$MW/logs/restore-verified/$r.log" 2>&1 &&
     [ -f "$MW/calib/restore-verified/$r/result.json" ]; then
    echo "    done $(date +%H:%M:%S)"
  else
    failed=1
    echo "    FAILED: see logs/restore-verified/$r.log"
    tail -5 "$MW/logs/restore-verified/$r.log"
  fi
done
df -h ~ | tail -1
exit "$failed"
