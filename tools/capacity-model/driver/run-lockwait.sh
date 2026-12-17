#!/bin/bash
# Reruns of runs whose load counters (PostgreSQL CPU, WAL, checkpoints) included a wait for the timing lock (driver
# fixed 8 Dec 16:0x: counters now start once the lock is held): bash run-lockwait.sh WAIT_PID RUN [RUN ..]
# The affected result goes to calib/invalid/RUN-lock-wait-counted.
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
T=load,sizes,latency,maint,backup,move,mem,timing
pid=$1; shift
while kill -0 "$pid" 2>/dev/null; do sleep 20; done
mkdir -p "$MW/calib/invalid"
for r in "$@"; do
  free=$(df -g ~ | awk 'NR==2{print $4}')
  if [ "$free" -lt 30 ]; then echo "STOP: $free GiB free, below the 30 GiB floor"; exit 1; fi
  if [ -f "$MW/calib/runs/$r/.lockfix" ]; then echo "skip $r (done)"; continue; fi
  dest="$MW/calib/invalid/$r-lock-wait-counted"
  if [ -d "$MW/calib/runs/$r" ]; then
    [ -e "$dest" ] && dest="$dest-$(date +%H%M%S)"
    mv "$MW/calib/runs/$r" "$dest"
    [ -f "$MW/logs/$r.log" ] && cp -p "$MW/logs/$r.log" "$dest.log"
  fi
  echo "=== lockfix $r $(date +%H:%M:%S) ($free GiB free)"
  bash "$MW/run-one.sh" "$r" "$T" > /dev/null 2>&1
  [ -f "$MW/calib/runs/$r/result.json" ] && : > "$MW/calib/runs/$r/.pass2" && : > "$MW/calib/runs/$r/.lockfix"
  grep -v "^\s" "$MW/logs/$r.log" | grep -E "lock|load:|latency|Error|error" | cut -c1-200
done
echo "lock-wait reruns done $(date +%H:%M:%S)"
