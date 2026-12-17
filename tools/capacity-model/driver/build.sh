#!/bin/bash
# Build the capacity-model crate (CLI + probe) in release, run its tests. Usage: bash build.sh [test|clippy]
set -euo pipefail
if command -v sccache >/dev/null; then export RUSTC_WRAPPER=${RUSTC_WRAPPER:-sccache}; fi
export PATH="$HOME/.cargo/bin:$PATH"
cd "$(dirname "$0")/.." || exit 1
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target}"
df -h ~ | tail -1
case "${1:-build}" in
  build) cargo build --release --features probe --bins 2>&1 ;;
  test) cargo test --release 2>&1 ;;
  clippy) cargo clippy --release --features probe --all-targets 2>&1 ;;
esac
