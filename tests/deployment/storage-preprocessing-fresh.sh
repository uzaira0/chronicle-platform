#!/usr/bin/env bash
# Synthetic published files are the only historical inputs. The JUnit runner creates the output directory.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${APP_ROOT:?}" "${BASELINE_APP_ROOT:?}" "${PUBLISHED_CSV:?}" "${LEGACY_PYTHON:?}" "${LEGACY_ROOT:?}"
pairs=${STORAGE_EXPORT_DIR:?set STORAGE_EXPORT_DIR to an unused absolute path}
[[ $# -gt 0 && $pairs == /* && ! -e $pairs && ! -L $pairs && $PUBLISHED_CSV == /* && -d $PUBLISHED_CSV ]] ||
    { echo 'Supply a JUnit runner, absolute baseline directory and unused absolute output path.' >&2; exit 2; }
bash chronicle-server/src/test/docker/storage/run-fresh.sh "$@" \
    com.openlattice.chronicle.services.download.FreshStorageExportTest
python3 -IB - "$pairs/zone-evidence.json" <<'PYTHON'
import json
from pathlib import Path
import sys

proof = Path(sys.argv[1])
if not proof.is_file() or proof.is_symlink():
    raise SystemExit("Missing typed zone evidence. Rebuild the fresh export tests.")
rows = json.loads(proof.read_bytes())
assert [(r["timezone"], r["timezone_provenance"]) for r in rows] == [
    ("Etc/UTC", "reported_at_read"), ("", "unknown")
]
PYTHON
# Each suite starts with its own empty database and independently writes usage and survey data.
STORAGE_EXPORT_DIR="$pairs/research" STORAGE_PUBLISHED_DIR="$PUBLISHED_CSV" \
    bash chronicle-server/src/test/docker/storage/run-fresh.sh "$@" \
    com.openlattice.chronicle.services.download.FreshResearchExportTest \
    com.openlattice.chronicle.controllers.FreshStudyDevicesContractTest
# Prove raw diary availability without the research fixture's precomputed summary.
bash chronicle-server/src/test/docker/storage/run-fresh.sh "$@" \
    com.openlattice.chronicle.services.timeusediary.FreshTimeUseDiaryExportTest
for file in AndroidAppUsage.csv AppUsageSurvey.csv; do
    cmp "$pairs/pg19/$file" "$pairs/research/pg19/$file"
done
python3 -IB tests/deployment/storage-preprocessing-separated.py "$PUBLISHED_CSV" "$pairs"
options=tests/deployment/storage-preprocessing-options.json
# Keep the pinned, pre-separation runtime as an independent control.
node tests/deployment/storage-preprocessing.mjs "$BASELINE_APP_ROOT" "$pairs/historical" "$options" --fresh > "$pairs/results.jsonl"
diff -u <(tail -14 tests/deployment/storage-preprocessing.expected.jsonl) <(tail -14 "$pairs/results.jsonl")
"$LEGACY_PYTHON" -B tests/deployment/storage-preprocessing.py "$LEGACY_ROOT" "$pairs/historical"
python3 -IB tests/deployment/storage-preprocessing-browser.py "$BASELINE_APP_ROOT/web/dist" "$pairs/historical"
# The current Rust runtime consumes both layouts straight from the server.
node tests/deployment/storage-preprocessing.mjs "$APP_ROOT" "$pairs/layouts" "$options" --separated > "$pairs/layouts.jsonl"
python3 -IB - "$pairs/layouts.jsonl" <<'PYTHON'
from hashlib import sha256
from pathlib import Path
import sys

digest = sha256(Path(sys.argv[1]).read_bytes()).hexdigest()
assert digest == "1917f5b4e3ebba22a3ec209a6f1f54601cb3a958203149c59e664ea8dba4d6cf", digest
PYTHON
"$LEGACY_PYTHON" -B tests/deployment/storage-preprocessing.py "$LEGACY_ROOT" "$pairs/legacy"
python3 -IB tests/deployment/storage-preprocessing-browser.py "$APP_ROOT/web/dist" "$pairs/layouts"
