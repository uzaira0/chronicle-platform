#!/bin/bash
# Run one capdrive configuration: bash run-one.sh NAME PHASES [OUTNAME]
# PHASES containing "timing" takes the shared timing lock for the load and the timed phases.
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
OUT=${3:-$1}
df -h ~ | tail -1
mkdir -p "$MW/calib/runs" "$MW/logs"
"${CAP_BENCH:-$MW/../bench}/.venv/bin/python" -u -I "$(dirname "$0")/capdrive.py" run "$MW/configs/$1.toml" "$MW/calib/runs/$OUT" --phases "$2" 2>&1 | tee "$MW/logs/$OUT.log"
