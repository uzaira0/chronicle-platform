#!/bin/bash
# Rerun timed runs once, keeping the replaced result: bash run-again.sh TAG RUN [RUN ..]
# The replaced result goes to calib/contended/RUN-TAG (8 Dec: the process-per-session runs of 18:13-18:24 ran at a
# load of 400-880 from other tasks; each contended run is rerun once and then kept with its load).
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
T=load,sizes,latency,maint,backup,move,mem,timing
tag=$1; shift
mkdir -p "$MW/calib/contended"
for r in "$@"; do
  free=$(df -g ~ | awk 'NR==2{print $4}')
  if [ "$free" -lt 30 ]; then echo "STOP: $free GiB free, below the 30 GiB floor"; exit 1; fi
  if [ -f "$MW/calib/runs/$r/.$tag" ]; then echo "skip $r (done)"; continue; fi
  dest="$MW/calib/contended/$r-$tag"
  if [ -d "$MW/calib/runs/$r" ]; then
    [ -e "$dest" ] && dest="$dest-$(date +%H%M%S)"
    mv "$MW/calib/runs/$r" "$dest"
    [ -f "$MW/logs/$r.log" ] && cp -p "$MW/logs/$r.log" "$dest.log"
  fi
  echo "=== $tag $r $(date +%H:%M:%S) ($free GiB free)"
  bash "$MW/run-one.sh" "$r" "$T" > /dev/null 2>&1
  [ -f "$MW/calib/runs/$r/result.json" ] && : > "$MW/calib/runs/$r/.pass2" && : > "$MW/calib/runs/$r/.mp" && : > "$MW/calib/runs/$r/.$tag"
  grep -v "^\s" "$MW/logs/$r.log" | grep -E "load:|Error|error" | cut -c1-200
done
echo "reruns ($tag) done $(date +%H:%M:%S)"
