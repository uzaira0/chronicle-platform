#!/bin/bash
# Codec probes for the WISDM (20 Hz, RESULTS.md's dataset) and synthetic profiles, under the shared timing lock.
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
B=${CAP_BENCH:-$MW/../bench}
P="${CAP_PROBE:-${CARGO_TARGET_DIR:-$MW/../target}/release/capacity-probe}"
"$B/.venv/bin/python" -I "$B/bench_lock.py" acquire capacity-model:probes-extra 10
trap '"$B/.venv/bin/python" -I "$B/bench_lock.py" release capacity-model:probes-extra' EXIT
: > "$MW/calib/probe-codec-extra.jsonl"
for n in 150 300 1500; do
  "$P" codec --raw "$MW/raw/wisdm.f32" --decim 1 --n $n --values 3 --hz 20 --reps 5 | sed 's/^{/{"profile":"wisdm",/' >> "$MW/calib/probe-codec-extra.jsonl"
done
for spec in "1 150" "1 1500" "5 300"; do
  set -- $spec
  hz=$(awk -v d="$1" 'BEGIN{print 50/d}')
  "$P" codec --raw "$MW/raw/synthetic.f32" --decim "$1" --n "$2" --values 3 --hz "$hz" --reps 5 | sed 's/^{/{"profile":"synthetic",/' >> "$MW/calib/probe-codec-extra.jsonl"
done
cat "$MW/calib/probe-codec-extra.jsonl"
