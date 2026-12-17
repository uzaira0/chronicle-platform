#!/bin/bash
# Reruns of timed validation runs whose timed load ran while the Mac's 1-minute load average was above 64 (two per
# logical core; 8 Dec 15:2x-15:3x it was 430-590): bash run-contended.sh WAIT_PID RUN [RUN ..]
# The contended result goes to calib/contended/RUN; the rerun's own load average is recorded either way, once.
# Waits for pass 2 (PASS2_PID) to finish, then reruns each RUN with timings. The result it replaces is kept:
#   C4-4: calib/pre-restart/ (the before/after comparison, diag/compare_restart.py)
#   C4-8: calib/invalid/C4-8-startup-window (12:30-12:33 fell in the containers' start-up pause, 12:34-12:39)
#   C1:   calib/invalid/C1-bench-overlap (overlapped a benchmark run at 10:14 outside the timing lock)
#   other pre-restart points: calib/pre-restart/
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
T=load,sizes,latency,maint,backup,move,mem,timing
pid=$1; shift
while kill -0 "$pid" 2>/dev/null; do sleep 20; done
mkdir -p "$MW/calib/pre-restart" "$MW/calib/invalid" "$MW/calib/contended"
for r in "$@"; do
  free=$(df -g ~ | awk 'NR==2{print $4}')
  if [ "$free" -lt 30 ]; then echo "STOP: $free GiB free, below the 30 GiB floor"; exit 1; fi
  if [ -f "$MW/calib/runs/$r/.post" ]; then echo "skip $r (done)"; continue; fi
  case $r in
    C4-8) dest="$MW/calib/invalid/C4-8-startup-window" ;;
    C1) dest="$MW/calib/invalid/C1-bench-overlap" ;;
    V*|SOAK*) dest="$MW/calib/contended/$r" ;;
    *) dest="$MW/calib/pre-restart/$r" ;;
  esac
  if [ -d "$MW/calib/runs/$r" ]; then
    [ -e "$dest" ] && dest="$dest-$(date +%H%M%S)"
    mv "$MW/calib/runs/$r" "$dest"
    [ -f "$MW/logs/$r.log" ] && cp -p "$MW/logs/$r.log" "$dest.log"
  fi
  echo "=== post $r $(date +%H:%M:%S) ($free GiB free)"
  bash "$MW/run-one.sh" "$r" "$T" > /dev/null 2>&1
  [ -f "$MW/calib/runs/$r/result.json" ] && : > "$MW/calib/runs/$r/.pass2" && : > "$MW/calib/runs/$r/.post"
  grep -v "^\s" "$MW/logs/$r.log" | grep -E "load:|latency|backup|move:|Error|error" | cut -c1-200
done
echo "contended reruns done $(date +%H:%M:%S)"
