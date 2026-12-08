#!/usr/bin/env bash
set -euo pipefail

work=${1:?Usage: prepare_android_replay.sh WORK_DIR}
fixtures=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(cd -- "$fixtures/../.." && pwd)
downloader_pin=f1b99712f75849e670d9e689666c558524042272
reader_pin=a2d9b5da07ec7db4536c970079b737eb6f5ca5f6
rust_version=1.97.1

export GIT_NO_REPLACE_OBJECTS=1 GIT_NO_LAZY_FETCH=1
unset CHRONICLE_REPOSITORY_ROOT CHRONICLE_SEMANTIC_ROOT CHRONICLE_DEPENDENCY_CERTIFICATE CHRONICLE_DIGEST_ONLY_BOOTSTRAP

verify_checkout() {
  local variable=$1 pin=$2 path=${!1:-} head
  if [[ ! -d "$path" ]] || ! head=$(git -C "$path" rev-parse --verify HEAD 2>/dev/null) || [[ "$head" != "$pin" ]]; then
    printf 'android-replay: %s must name a Git checkout at %s\n' "$variable" "$pin" >&2
    return 2
  fi
}

verify_checkout CHRONICLE_ANDROID_REPLAY_DOWNLOADER_REPO "$downloader_pin"
verify_checkout CHRONICLE_ANDROID_REPLAY_READER_REPO "$reader_pin"

mkdir "$work/downloader" "$work/reader"
git -C "$CHRONICLE_ANDROID_REPLAY_DOWNLOADER_REPO" archive "$downloader_pin" chronicle_bulk_data_downloader |
  tar -xf - -C "$work/downloader"
git -C "$CHRONICLE_ANDROID_REPLAY_READER_REPO" archive "$reader_pin" |
  tar -xf - -C "$work/reader"

# The downloader types DataFrame columns from its bundled copy of this repository's generated contract; the sections
# it reads must match the contract here.
python3 -I - "$root/generated/domain-contracts/chronicle-domain-contracts.json" \
  "$work/downloader/chronicle_bulk_data_downloader/chronicle-domain-contracts.json" <<'PY'
import json, sys
platform, bundled = (json.load(open(path, encoding="utf-8"))["contracts"] for path in sys.argv[1:])
stale = [key for key in ("researchExports", "timeUseDiaryExports") if platform.get(key) != bundled.get(key)]
if stale:
    sys.exit(f"android-replay: the downloader's bundled contract differs from generated/domain-contracts in {', '.join(stale)}")
PY

uv --offline --no-config venv --python 3.12 --no-python-downloads "$work/downloader-env"
uv --offline --no-config pip sync --require-hashes --only-binary :all: \
  --python "$work/downloader-env/bin/python" "$fixtures/android-replay-requirements.txt"

target_dir=${CARGO_TARGET_DIR:-$root/.local/target/android-research-replay}
host=$(rustup run "$rust_version" rustc -vV | sed -n 's/^host: //p')
build=(rustup run "$rust_version" cargo build --locked --offline --target "$host" --target-dir "$target_dir"
  --manifest-path "$work/reader/rust/chronicle_preprocessing_runtime_wasm/Cargo.toml"
  --example profile_execute_workspace_native)
if command -v cap >/dev/null 2>&1; then
  build=(cap "${build[@]}")
fi
"${build[@]}"
cp "$target_dir/$host/debug/examples/profile_execute_workspace_native" "$work/preprocess"
