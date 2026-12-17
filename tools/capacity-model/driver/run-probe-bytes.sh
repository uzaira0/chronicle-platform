#!/bin/bash
# Burst payload sizes and their spread only (no lock; the encode/decode times in this file are not used).
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
P="${CAP_PROBE:-${CARGO_TARGET_DIR:-$MW/../target}/release/capacity-probe}"
: > "$MW/calib/bytes-codec.jsonl"
for prof in hapt_acc hapt_gyro synthetic; do
  for spec in "1 150" "1 750" "1 1500" "1 3000" "2 750" "5 300" "10 150" "5 30" "10 15"; do
    set -- $spec
    hz=$(awk -v d="$1" 'BEGIN{print 50/d}')
    "$P" codec --raw "$MW/raw/$prof.f32" --decim "$1" --n "$2" --values 3 --hz "$hz" --reps 1 | sed "s/^{/{\"profile\":\"$prof\",/" >> "$MW/calib/bytes-codec.jsonl"
  done
done
for n in 30 150 300 1500; do
  "$P" codec --raw "$MW/raw/wisdm.f32" --decim 1 --n $n --values 3 --hz 20 --reps 1 | sed 's/^{/{"profile":"wisdm",/' >> "$MW/calib/bytes-codec.jsonl"
done
python3 -I -c "
import json
for l in open('$MW/calib/bytes-codec.jsonl'):
    r=json.loads(l); print(r['profile'], r['hz'], r['n'], round(r['bytes_per_burst']), round(r['bytes_sd'],1), round(r['bytes_sd']/r['bytes_per_burst'],4))"
