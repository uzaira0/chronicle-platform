#!/usr/bin/env bash
# Rebuild the 2026.12.12 research serializers without touching either working tree.
set -euo pipefail
source_root=${1:?Pass the platform clone with all five JVM submodules}
out=${2:?Pass a new absolute output directory}
pairs=${3:?Pass the candidate export directory}
here=$(cd "$(dirname "$0")" && pwd)
revision=95b9632e259cc0d95e206112a034d8031a78f23c
[[ "$out" == /* && -d "$pairs/v17" ]]
mkdir -m 700 "$out"
mkdir "$out/src"
git -C "$source_root" archive "$revision" | tar -xf - -C "$out/src"
for module in chronicle-server chronicle-models chronicle-api rhizome rhizome-client; do
    pin=$(git -C "$source_root" rev-parse "$revision:$module")
    git -C "$source_root/$module" archive "$pin" | tar -xf - -C "$out/src/$module"
done
tests=chronicle-server/src/test/kotlin/com/openlattice/chronicle
cp "$here/../../$tests/upgrades/StorageTransitionTest.kt" "$out/src/$tests/upgrades/"
cp "$here/fixtures/StorageExportTransitionTest.kt" "$out/src/$tests/services/download/"
export STORAGE_EXPORT_DIR="$out/downloads"
export POSTGRES_PASSWORD STORAGE_V17_PORT
POSTGRES_PASSWORD=$(openssl rand -hex 24)
database=chronicle_migration_test
old=$(docker run --pull=never -d -p 127.0.0.1::5432 --memory=2g --memory-swap=2g --cpus=3 \
    -e POSTGRES_USER=testuser -e POSTGRES_DB="$database" -e POSTGRES_PASSWORD \
    -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' \
    percona/percona-distribution-postgresql@sha256:f4749a863c836416261ad31f5b2af77a4841c39314dff92310f8a8dd08e86638)
trap 'docker rm -fv "$old" >/dev/null' EXIT
for attempt in {1..75}; do
    if docker exec "$old" pg_isready -qh 127.0.0.1 -U testuser -d "$database"; then break; fi
    if [[ $attempt == 75 ]]; then echo 'PostgreSQL startup timed out' >&2; exit 1; fi
    sleep 1
done
STORAGE_V17_PORT=$(docker port "$old" 5432/tcp | cut -d: -f2)
run_test() {
    (cd "$out/src" && ./gradlew -PdevelopmentMode=true --offline --max-workers 3 :chronicle-server:test --tests "$1")
}
run_test com.openlattice.chronicle.upgrades.StorageTransitionTest
docker exec -i "$old" psql -Xq -U testuser -d "$database" -v ON_ERROR_STOP=1 -1 -f - \
    < "$here/../../chronicle-server/src/test/docker/storage/seed-v17.sql"
run_test com.openlattice.chronicle.services.download.StorageExportTransitionTest
python3 -IB - "$STORAGE_EXPORT_DIR" "$pairs/v17" <<'PY'
from pathlib import Path
import sys
old, reader = map(Path, sys.argv[1:])
files = {f.name for f in old.iterdir()}
assert len(files) == 79 and files == {f.name for f in reader.iterdir()}
changed = {f for f in files if (old/f).read_bytes() != (reader/f).read_bytes()}
assert changed == {"QuestionnaireResponses.yaml"}, changed
assert (old/"QuestionnaireResponses.yaml").read_text().startswith("---\ncolumnAdvice:")
assert (old/"QuestionnaireResponses.json").read_bytes() == (reader/"QuestionnaireResponses.yaml").read_bytes()
print("78 files matched. Questionnaire YAML now contains the published JSON responses.")
PY
