#!/usr/bin/env bash
# Run from this checkout through cap. Only the pinned local fixture image is used.
set -euo pipefail
cd "$(dirname "$0")"
server=../../../chronicle-server
fixture=src/test/docker/storage
schema=src/main/resources/db/storage
# Read every SQL input from one commit, even when other rehearsals edit the checkout.
revision=$(git -C "$server" rev-parse --verify "${USAGE_SERVER_REVISION:-HEAD}^{commit}")
source_file() { git -C "$server" show "$revision:$1"; }
image=sha256:f660b32803a3006bf31cd3569e22661dfba4f6b5957e64821addafa14287db70
case ${1:-} in
    "") set -- ;;
    usage-forward|usage-toast|usage-sparse)
        profile=$(cat "../studies/$1.json")
        set -- -v "profile=$profile"$'\n' ;;
    *) echo "Choose usage-forward, usage-toast or usage-sparse, or omit for the calibration replay" >&2; exit 2 ;;
esac
cid=$(POSTGRES_PASSWORD="$(openssl rand -hex 24)" docker run --pull=never --rm -d --network none --memory=2g --memory-swap=2g --cpus=2 \
    --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700 \
    -e POSTGRES_USER=chronicle -e POSTGRES_PASSWORD \
    -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' \
    "$image" postgres -c wal_compression=zstd -c shared_preload_libraries=pg_tde,pg_stat_statements \
    -c pg_tde.cipher=aes_256 -c autovacuum=off)
trap 'docker stop "$cid" >/dev/null' EXIT
for attempt in {1..60}; do
    if docker exec "$cid" pg_isready -qh 127.0.0.1 -U chronicle; then break; fi
    if [[ $attempt == 60 ]]; then echo "PostgreSQL startup timed out" >&2; exit 1; fi
    sleep 1
done
sql() { docker exec -i "$cid" psql -XqAt -U chronicle -v ON_ERROR_STOP=1 "$@" -f -; }
# Use the server fixture's own TDE setup, V17 columns and six indexes.
source_file "$fixture/run.sh" | sed -n '/^CREATE EXTENSION pg_tde;/,/^ALTER DATABASE chronicle SET default_table_access_method/p' | sql >&2
source_file "$fixture/control.sql" | sql >&2
for prefix in V R; do
    git -C "$server" ls-tree --name-only "$revision:$schema" | grep "^$prefix.*\.sql$" | while read -r file; do
        source_file "$schema/$file" | sql >&2
    done
done
source_file "$fixture/usage_size.sql" | sed '/^SET plpgsql.check_asserts/,$d' | sql
sql -v "revision=$revision" "$@" < usage_holdout.sql
