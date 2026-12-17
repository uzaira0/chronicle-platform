#!/usr/bin/env bash
# Synthetic published files are the only historical inputs. The JUnit runner creates the output directory.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${APP_ROOT:?}" "${PUBLISHED_CSV:?}" "${LEGACY_PYTHON:?}" "${LEGACY_ROOT:?}"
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
for file in AndroidUsageEvents.csv AppUsageSurvey.csv; do
    cmp "$pairs/pg19/$file" "$pairs/research/pg19/$file"
done
cp -p "$pairs/pg19/AndroidUsageEvents.session.csv" "$pairs/research/pg19/"
python3 -IB - "$PUBLISHED_CSV" "$pairs/research/pg19" <<'PYTHON'
import hashlib
import json
from pathlib import Path
import sys

published, fresh = map(Path, sys.argv[1:])
# Recheck the files after both writers and the session copy. JUnit compares in-memory responses.
manifest = hashlib.sha256()
for path in sorted(fresh.iterdir()):
    if path.is_symlink() or not path.is_file():
        raise SystemExit(f"Unexpected research output: {path.name}")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.update(f"{digest}  {path.name}\n".encode())
if manifest.hexdigest() != "891ee2708da0bdcac7b154383719310427e8a4bd78db36c9ee1a7d13cdafa98d":
    raise SystemExit(f"Fresh research file set changed ({manifest.hexdigest()}). Review storage-preprocessing.md.")

for name in ("IosScreenTime.csv", "IosScreenTime.json"):
    assert (fresh / name).read_bytes() == (published / name).read_bytes(), name
screen, = json.loads((fresh / "IosScreenTime.v2.json").read_bytes())
assert (screen["timezone"], screen["timezone_provenance"]) == ("Etc/UTC", "reported_at_read")
for suffix, count in ((".csv", 29), (".json", 49), (".yaml", 1)):
    expected, actual = ({p.name for p in d.glob("*" + suffix) if p.is_file()} for d in (published, fresh))
    assert len(expected) == count and actual == expected, (suffix, len(expected), actual ^ expected)
    identical = sum((fresh / name).read_bytes() == (published / name).read_bytes() for name in expected)
    print(f"{suffix}: {count} fresh files, {identical} byte-identical to published inputs")
PYTHON
ln -s "$PUBLISHED_CSV" "$pairs/v17"
node tests/deployment/storage-preprocessing.mjs "$APP_ROOT" "$pairs" \
    tests/deployment/storage-preprocessing-options.json --fresh > "$pairs/results.jsonl"
diff -u <(tail -14 tests/deployment/storage-preprocessing.expected.jsonl) <(tail -14 "$pairs/results.jsonl")
"$LEGACY_PYTHON" -B tests/deployment/storage-preprocessing.py "$LEGACY_ROOT" "$pairs"
python3 -IB tests/deployment/storage-preprocessing-browser.py "$APP_ROOT/web/dist" "$pairs"
