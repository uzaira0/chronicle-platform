#!/bin/bash
# Generate trial coefficients from the runs so far and compare in-sample (C) and out-of-sample (V, SOAK).
# Usage: bash gen-trial.sh
set -uo pipefail
MW="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
BIN="${CAP_CLI:-${CARGO_TARGET_DIR:-$MW/../target}/release/capacity-model}"
cd "$(dirname "$0")/.." || exit 1
"$BIN" gen-coefficients --bench "${CAP_BENCH:-$MW/../bench}" --calib "$MW/calib" --out "$MW/trial/coefficients.toml" --allow-incomplete 2>&1 | grep -v "^$" | tail -40
"$BIN" validate --runs "$MW/calib/runs" --prefix C --coef "$MW/trial/coefficients.toml" --out-md "$MW/trial/C-in-sample.md" --out-status "$MW/trial/C-status.toml" 2>&1 | tail -3
"$BIN" validate --runs "$MW/calib/runs" --coef "$MW/trial/coefficients.toml" --out-md "$MW/trial/V-out.md" --out-status "$MW/trial/V-status.toml" 2>&1 | tail -3
