#!/usr/bin/env bash
set -euo pipefail

work=${1:?Usage: prepare_android_replay.sh WORK_DIR}
fixtures=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(cd -- "$fixtures/../.." && pwd)
downloader_pin=22f4c06e6237add1473fc2aaba0f947b62d1e220
downloader_base=f1b99712f75849e670d9e689666c558524042272
reader_pin=15a8a8174bc3cecda05b666e81495048289c0d74
rust_version=1.97.1

export GIT_NO_REPLACE_OBJECTS=1 GIT_NO_LAZY_FETCH=1
unset CHRONICLE_REPOSITORY_ROOT CHRONICLE_SEMANTIC_ROOT CHRONICLE_DEPENDENCY_CERTIFICATE CHRONICLE_DIGEST_ONLY_BOOTSTRAP

verify_checkout() {
  local variable=$1 pin=$2 path=${!1:-} head
  if [[ ! -d "$path" ]] || ! head=$(git -C "$path" rev-parse --verify HEAD 2>/dev/null) || [[ "$head" != "$pin" && "$head" != "${3:-}" ]]; then
    printf 'android-replay: %s must name a Git checkout at %s%s\n' "$variable" "$pin" "${3:+ or $3}" >&2
    return 2
  fi
  printf '%s\n' "$head"
}

downloader=$(verify_checkout CHRONICLE_ANDROID_REPLAY_DOWNLOADER_REPO "$downloader_pin" "$downloader_base")
verify_checkout CHRONICLE_ANDROID_REPLAY_READER_REPO "$reader_pin" >/dev/null

mkdir "$work/downloader" "$work/reader"
git -C "$CHRONICLE_ANDROID_REPLAY_DOWNLOADER_REPO" archive "$downloader" chronicle_bulk_data_downloader |
  tar -xf - -C "$work/downloader"
# The new downloader is local until publication. Only the earlier public tree needs the patch.
if [[ "$downloader" == "$downloader_base" ]]; then
  GIT_CEILING_DIRECTORIES=$(cd -- "$work" && pwd -P) git -C "$work/downloader" apply \
    "$fixtures/android-replay-downloader.patch"
fi

python3 -I - "$root/generated/domain-contracts/chronicle-domain-contracts.json" \
  "$work/downloader/chronicle_bulk_data_downloader" "$downloader" "$downloader_base" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

source, package = map(Path, sys.argv[1:3])
code = (package / "core/downloader.py").read_bytes()
if hashlib.sha256(code).hexdigest() != "0e4f3a3e127e255bed9827ae2acc465109ae9ae50848bf1f93a042d77ee38e8e":
    sys.exit("android-replay: unexpected downloader implementation")
bundled = package / "chronicle-domain-contracts.json"
data = source.read_bytes()
platform = json.loads(data)["contracts"]
research = json.dumps(platform["researchExports"], sort_keys=True, separators=(",", ":")).encode("utf-8")
if hashlib.sha256(research).hexdigest() != "ffacfe9fb2f3d51086aea4b5e3688dbc3960f02ee079ae59c52b85dbbf044c89":
    sys.exit("android-replay: researchExports differs from the reviewed downloader schema")
if platform["timeUseDiaryExports"] != json.loads(bundled.read_bytes())["contracts"]["timeUseDiaryExports"]:
    sys.exit("android-replay: timeUseDiaryExports differs from the downloader's bundled contract")
if sys.argv[3] == sys.argv[4]:
    bundled.write_bytes(data)
elif bundled.read_bytes() != data:
    sys.exit("android-replay: the candidate downloader must ship the current platform contract")
PY

git -C "$CHRONICLE_ANDROID_REPLAY_READER_REPO" archive "$reader_pin" |
  tar -xf - -C "$work/reader"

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
