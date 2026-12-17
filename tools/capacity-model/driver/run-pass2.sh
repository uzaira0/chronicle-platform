#!/bin/bash
# Pass 2 with the final driver: every calibration and validation run again, timed under the shared lock where the
# run is timed (C5 and V9 force checkpoints, so they are untimed). Pass 1's results stay in calib/pass1/.
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
T=load,sizes,latency,maint,backup,move,mem,timing
U=load,sizes,maint,backup,move,mem
mkdir -p "$MW/calib/pass1"
for d in "$MW"/calib/runs/*; do
  [ -d "$d" ] || continue
  [ -f "$d/.pass2" ] && continue
  mv "$d" "$MW/calib/pass1/"
done
for spec in "C1 $T" "C2 $T" "C3 $T" "C4-1 $T" "C4-2 $T" "C4-4 $T" "C4-8 $T" "C5-zstd load,sizes,mem" "C5-lz4 load,sizes,mem" "C5-pglz load,sizes,mem" "C6 $T" \
            "V1 $T" "V2 $T" "V3 $T" "V4 $T" "V5 $T" "V6 $T" "V7 $T" "V8 $T" "V9 $U" "SOAK $T"; do
  set -- $spec
  free=$(df -g ~ | awk 'NR==2{print $4}')
  if [ "$free" -lt 30 ]; then echo "STOP: $free GiB free, below the 30 GiB floor"; exit 1; fi
  if [ -f "$MW/calib/runs/$1/.pass2" ]; then echo "skip $1 (done)"; continue; fi
  echo "=== $1 $(date +%H:%M:%S) ($free GiB free)"
  bash "$MW/run-one.sh" "$1" "$2" > /dev/null 2>&1
  [ -f "$MW/calib/runs/$1/result.json" ] && : > "$MW/calib/runs/$1/.pass2"
  grep -v "^\s" "$MW/logs/$1.log" | grep -E "load:|sizes:|memory:|maintenance:|backup|move:|latency|Error|error" | cut -c1-230
done
echo "pass 2 done $(date +%H:%M:%S)"
