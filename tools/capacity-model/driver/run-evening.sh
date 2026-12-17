#!/bin/bash
# 8 Dec evening (Neon audit of 18628b3d): C8 rerun (light on change), C9 (sensor uploads only), C10-zstd and C10-lz4
# (full-page images of inline and TOAST payload pages), then the holdouts V10 and V11 (nothing is fitted on them).
# Every run measures the storage move with the polling readiness wait. bash run-evening.sh RUN [RUN ..]
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
T=load,sizes,latency,maint,backup,move,mem,timing
mkdir -p "$MW/calib/invalid"
for r in "$@"; do
  free=$(df -g ~ | awk 'NR==2{print $4}')
  if [ "$free" -lt 30 ]; then echo "STOP: $free GiB free, below the 30 GiB floor"; exit 1; fi
  if [ -f "$MW/calib/runs/$r/.evening" ]; then echo "skip $r (done)"; continue; fi
  if [ "$r" = C8 ] && [ -d "$MW/calib/runs/C8" ] && [ ! -e "$MW/calib/invalid/C8-light-scheduled" ]; then
    mv "$MW/calib/runs/C8" "$MW/calib/invalid/C8-light-scheduled"
  fi
  if [ -d "$MW/calib/runs/$r" ]; then mv "$MW/calib/runs/$r" "$MW/calib/invalid/$r-failed-$(date +%H%M%S)"; fi
  echo "=== $r $(date +%H:%M:%S) ($free GiB free, load $(sysctl -n vm.loadavg))"
  bash "$MW/run-one.sh" "$r" "$T" > /dev/null 2>&1
  if [ -f "$MW/calib/runs/$r/result.json" ]; then : > "$MW/calib/runs/$r/.evening"; echo "    done $(date +%H:%M:%S)"; else echo "    FAILED: see logs/$r.log"; tail -5 "$MW/logs/$r.log"; fi
done
