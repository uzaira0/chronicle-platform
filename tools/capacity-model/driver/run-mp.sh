#!/bin/bash
# Reruns with one process per load session (8 Dec 15:55; before, the sessions were threads of one Python process and
# the GIL capped the scaling: bench RESULTS.md "Item 14 breakdown"): bash run-mp.sh WAIT_PID RUN [RUN ..]
# The thread-based result goes to calib/invalid/RUN-threads-gil.
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
T=load,sizes,latency,maint,backup,move,mem,timing
pid=$1; shift
while kill -0 "$pid" 2>/dev/null; do sleep 20; done
mkdir -p "$MW/calib/invalid"
for r in "$@"; do
  free=$(df -g ~ | awk 'NR==2{print $4}')
  if [ "$free" -lt 30 ]; then echo "STOP: $free GiB free, below the 30 GiB floor"; exit 1; fi
  if [ -f "$MW/calib/runs/$r/.mp" ]; then echo "skip $r (done)"; continue; fi
  dest="$MW/calib/invalid/$r-threads-gil"
  if [ -d "$MW/calib/runs/$r" ]; then
    [ -e "$dest" ] && dest="$dest-$(date +%H%M%S)"
    mv "$MW/calib/runs/$r" "$dest"
    [ -f "$MW/logs/$r.log" ] && cp -p "$MW/logs/$r.log" "$dest.log"
  fi
  echo "=== mp $r $(date +%H:%M:%S) ($free GiB free)"
  bash "$MW/run-one.sh" "$r" "$T" > /dev/null 2>&1
  [ -f "$MW/calib/runs/$r/result.json" ] && : > "$MW/calib/runs/$r/.pass2" && : > "$MW/calib/runs/$r/.mp"
  grep -v "^\s" "$MW/logs/$r.log" | grep -E "lock|load:|latency|Error|error" | cut -c1-200
done
echo "process-per-session reruns done $(date +%H:%M:%S)"
