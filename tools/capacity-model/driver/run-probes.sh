#!/bin/bash
# Rust codec and DEFLATE probes under the shared timing lock. Output: calib/probe-codec.jsonl, calib/probe-deflate.jsonl
# Spec "decim n": the 50 Hz HAPT arrays decimated by `decim` (50/decim Hz), bursts of n readings.
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
B=${CAP_BENCH:-$MW/../bench}
P="${CAP_PROBE:-${CARGO_TARGET_DIR:-$MW/../target}/release/capacity-probe}"
df -h ~ | tail -1
"$B/.venv/bin/python" -I "$B/bench_lock.py" acquire capacity-model:probes 10
trap '"$B/.venv/bin/python" -I "$B/bench_lock.py" release capacity-model:probes' EXIT
: > "$MW/calib/probe-codec.jsonl"
for prof in hapt_acc hapt_gyro; do
  for spec in "1 150" "1 750" "1 1500" "1 3000" "2 750" "5 300" "10 150"; do
    set -- $spec
    hz=$(awk -v d="$1" 'BEGIN{print 50/d}')
    "$P" codec --raw "$MW/raw/$prof.f32" --decim "$1" --n "$2" --values 3 --hz "$hz" --reps 5 | sed "s/^{/{\"profile\":\"$prof\",/" >> "$MW/calib/probe-codec.jsonl"
  done
done
"$P" deflate --raw "$MW/raw/hapt_acc.f32" --mb 64 > "$MW/calib/probe-deflate.jsonl"
cat "$MW/calib/probe-codec.jsonl" "$MW/calib/probe-deflate.jsonl"
