#!/usr/bin/env bash
# The shipped postgres service initializes a fresh postgres_data volume, and its first-start
# scripts leave nothing in place that the server's V1__fresh_schema.sql creates with a plain
# CREATE (which would fail V1 when the migrate service runs it on a first install). The shipped
# postgres-replica service then builds a standby from that primary with pg_basebackup and streams
# from it.
#
# V1 itself cannot run here: it completes tables the backend framework (Rhizome) creates before
# Flyway. So the test reads the objects V1 creates without OR REPLACE / IF NOT EXISTS (functions,
# types, sequences, schemas, extensions) from V1's text and asks the freshly started database
# whether any of them already exists.
#
# Runs the postgres and postgres-replica services of docker/docker-compose.traefik.yml +
# docker-compose.production.yml on real Docker (the pinned Percona image), in its own Compose
# project, network and volumes, with synthetic TLS material and passwords, then removes all of it
# with remove_compose_project. The only change from the shipped services is that the container, network and
# volume names carry the run's project; every bind mount and command is the shipped one, pointed
# at this run's copy of docker/, the pg_hba-ssl.conf bind included. The test then checks the
# primary and the replica both enforce that file, after first start, after both containers
# restart and on a replica built fresh against the existing primary: its rules are the ones in
# force, and a login from the Compose network without TLS is refused.
#
# `postgres-fresh-init.sh migrations` instead runs the shipped migrate service (with its
# backend-secrets-init step) against that postgres service: the real Flyway migrations of a backend
# image, as Chronicle_Owner on database Study_A (quoted identifiers, mixed case) with a decoy
# database study_a in the same cluster. On each volume, after the update to the backend image under
# test, every public foreign key has a usable leading-column index, pg_stat_statements is installed
# in Study_A's public schema and not in the decoy, the runtime roles cannot reset it, and
# scripts/verify-schema-postconditions.sh passes as deploy.sh runs it after a deploy. The volumes:
#   fresh    a fresh volume migrated by the image under test (CHRONICLE_MIGRATE_IMAGE);
#   <label>  for each <label>=<image> in CHRONICLE_UPGRADE_FROM_IMAGES: a fresh volume migrated by
#            that earlier image first, on which the verifier passes as deploy.sh runs it before a
#            recovery start or a rollback (CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND=1) and reports the
#            checks a later migration establishes as not applicable yet; then the same volume
#            updated by the image under test.
# The images must be local (nothing is pulled). The verifier reads the corpus of this checkout's
# chronicle-server, which must be the one the image under test ships.
#
# Needs Docker and the server checkout's migrations: CHRONICLE_SERVER_DIR (default
# ./chronicle-server). Exits 2 when a prerequisite is missing.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
SERVER_DIR="${CHRONICLE_SERVER_DIR:-${ROOT_DIR}/chronicle-server}"
V1="${SERVER_DIR}/src/main/resources/db/migration/V1__fresh_schema.sql"
RUN_PARENT="${POSTGRES_FRESH_INIT_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/postgres-fresh-init}"
HEALTH_TIMEOUT="${POSTGRES_FRESH_INIT_TIMEOUT:-300}"
STREAM_TIMEOUT="${POSTGRES_FRESH_INIT_STREAM_TIMEOUT:-60}"

[[ "$RUN_PARENT" == /* ]] || { printf 'test run parent must be absolute\n' >&2; exit 2; }
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    printf 'test run parent must not use a system temporary directory\n' >&2
    exit 2
    ;;
esac
command -v docker >/dev/null || { printf 'missing tool: docker\n' >&2; exit 2; }
[[ -f "$V1" ]] || { printf 'missing %s (set CHRONICLE_SERVER_DIR)\n' "$V1" >&2; exit 2; }
MODE="${1:-init}"
UPGRADE_FROM=()
case "$MODE" in
  init) ;;
  migrations)
    MIGRATE_IMAGE="${CHRONICLE_MIGRATE_IMAGE:-}"
    [[ -n "$MIGRATE_IMAGE" ]] || { printf 'migrations: set CHRONICLE_MIGRATE_IMAGE to the backend image under test\n' >&2; exit 2; }
    read -r -a UPGRADE_FROM <<<"${CHRONICLE_UPGRADE_FROM_IMAGES:-}"
    for image in "$MIGRATE_IMAGE" ${UPGRADE_FROM[@]+"${UPGRADE_FROM[@]#*=}"}; do
      docker image inspect "$image" >/dev/null 2>&1 || { printf 'migrations: image %s is not local (nothing is pulled)\n' "$image" >&2; exit 2; }
    done
    ;;
  *) printf 'usage: postgres-fresh-init.sh [init|migrations]\n' >&2; exit 2 ;;
esac

umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
BASE_PROJECT="pgfresh-$(basename "$RUN_DIR" | tr -cd 'a-z0-9')"
PROJECTS=()
# shellcheck source=tests/security/lib/selfhost-python.sh
source "${ROOT_DIR}/tests/security/lib/selfhost-python.sh"
# remove_project <project>: removes the project's containers, networks, named and anonymous
# volumes; on failure prints what Compose said and returns non-zero.
remove_project() {
  remove_compose_project "$1" --env-file "$RUN_DIR/$1.env" -f "$RUN_DIR/$1.json" >"$RUN_DIR/$1-down.log" 2>&1 && return 0
  /bin/cat "$RUN_DIR/$1-down.log" >&2
  return 1
}
# Pass or fail, nothing of the run stays on the daemon; a removal that fails fails the run.
cleanup() {
  local status=$? project leftover=false
  for project in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
    if ! remove_project "$project"; then
      leftover=true
      printf 'postgres fresh-init test failed: removing Compose project %s failed\n' "$project" >&2
    fi
  done
  /bin/rm -rf -- "$RUN_DIR"
  if [[ "$leftover" == true && "$status" -eq 0 ]]; then
    exit 1
  fi
}
trap cleanup EXIT

failures=0
fail() { printf 'postgres fresh-init test failed: %s\n' "$*" >&2; failures=$((failures + 1)); }
pass() { printf 'PASS: %s\n' "$*"; }

# Synthetic TLS material in a copy of docker/: a CA and a server certificate for the name postgres.
synthetic_tls() { # <postgres-ssl dir>
  local ssl="$1"
  /bin/mkdir -p "$ssl/ca" "$ssl/server"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=${BASE_PROJECT}-ca" \
    -keyout "$ssl/ca/ca.key" -out "$ssl/ca/ca.crt" \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
    -addext subjectKeyIdentifier=hash 2>/dev/null
  openssl req -newkey rsa:2048 -nodes -subj "/CN=postgres" \
    -keyout "$ssl/server/server.key" -out "$RUN_DIR/server.csr" 2>/dev/null
  # Key identifiers as tests/security/lib/fixture-pki.sh writes them: a strict verifier refuses a
  # CA-signed leaf without an Authority Key Identifier.
  printf '%s\n' 'subjectAltName=DNS:postgres,DNS:localhost,IP:127.0.0.1' \
    'subjectKeyIdentifier=hash' 'authorityKeyIdentifier=keyid,issuer' >"$RUN_DIR/server.ext"
  openssl x509 -req -in "$RUN_DIR/server.csr" -CA "$ssl/ca/ca.crt" -CAkey "$ssl/ca/ca.key" \
    -CAcreateserial -days 2 -extfile "$RUN_DIR/server.ext" -out "$ssl/server/server.crt" 2>/dev/null
  /bin/chmod 0644 "$ssl/server/server.key" "$ssl/server/server.crt" "$ssl/ca/ca.crt"
}

# -p keeps the tracked modes (0644/0755, as the release bundle ships them): under umask 077 a plain
# copy is 0600, which the container's postgres user cannot read on Linux (Docker Desktop hides it).
/bin/cp -pR "$ROOT_DIR/docker" "$RUN_DIR/docker"
synthetic_tls "$RUN_DIR/docker/postgres-ssl"

docker compose -f "$ROOT_DIR/docker/docker-compose.traefik.yml" -f "$ROOT_DIR/docker/docker-compose.production.yml" \
  config --no-interpolate --format json >"$RUN_DIR/merged.json"

# Writes the run's Compose model for one project: the shipped postgres and postgres-replica
# services with only their container, network and volume names changed, and their bind mounts
# pointed at the given copy of docker/. Its network takes a subnet from selfhost/network-subnet.py
# (this host's Docker address pools are exhausted). Given a backend image and a secrets folder, the
# model has the shipped backend-secrets-init and migrate services instead of the replica, migrate
# running that image and the Compose secrets read from that folder.
write_model() { # <docker copy> <project> [<backend image> <secrets dir>]
  local subnet
  # One subnet per project: a rewritten model for a running project keeps its network.
  if [[ ! -s "$RUN_DIR/$2.subnet" ]]; then
    python3 -I "$ROOT_DIR/selfhost/network-subnet.py" select 10.251.40.0/24 "$2" >"$RUN_DIR/$2.subnet" ||
      { fail "no free subnet for $2"; return 1; }
  fi
  subnet="$(<"$RUN_DIR/$2.subnet")"
  python3 -I - "$RUN_DIR/merged.json" "$ROOT_DIR/docker" "$1" "$2" "$RUN_DIR/$2.json" "$subnet" "${3:-}" "${4:-}" <<'PY'
import json, sys
merged, source, copy, project, out, subnet, image, secrets = sys.argv[1:9]
config = json.load(open(merged))
services, volumes = {}, set()
names = ("postgres", "backend-secrets-init", "migrate") if image else ("postgres", "postgres-replica")
for name in names:
    service = config["services"][name]
    if name in ("postgres", "postgres-replica"):
        service["container_name"] = f"{project}-{name}"
    if name == "postgres":
        service.pop("depends_on", None)
    elif name == "postgres-replica":
        service["depends_on"] = {"postgres": service["depends_on"]["postgres"]}
    if name == "migrate":
        service["image"] = image
    for volume in service.get("volumes", []):
        if volume.get("type") == "bind" and volume["source"].startswith(source + "/"):
            volume["source"] = copy + volume["source"][len(source):]
        elif volume.get("type") == "volume":
            volumes.add(volume["source"])
    if "network_mode" not in service:
        service["networks"] = {"internal": None}
    services[name] = service
model = {
    "name": project,
    "services": services,
    "networks": {"internal": {"name": f"{project}-internal", "ipam": {"config": [{"subnet": subnet}]}}},
    "volumes": {name: {} for name in sorted(volumes)},
}
if image:
    used = {secret["source"] for service in services.values() for secret in service.get("secrets", [])}
    model["secrets"] = {name: {"file": f"{secrets}/{name}"} for name in sorted(used)}
json.dump(model, open(out, "w"), indent=1)
PY
}

# Waits until the container is healthy, has stopped, or has restarted (a failed start under
# restart: unless-stopped); sets STATUS.
wait_healthy() { # <container>
  local state restarts
  STATUS=missing
  for _ in $(seq 1 "$((HEALTH_TIMEOUT / 3))"); do
    state="$(docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}' "$1" 2>/dev/null || echo 'missing|0')"
    STATUS="${state%|*}"
    restarts="${state##*|}"
    case "$STATUS" in
      "running healthy"|exited*|dead*|restarting*|missing) break ;;
    esac
    [[ "$restarts" == 0 ]] || { STATUS="restarted ${restarts}x"; break; }
    sleep 3
  done
}

show_log() { # <container> <label>
  docker logs "$1" >"$RUN_DIR/$1.log" 2>&1 || true
  tail -n 15 "$RUN_DIR/$1.log" | sed "s/^/  $2: /" >&2 || true
}

# psql as the configured role over 127.0.0.1 inside a container; SQL on stdin.
node_sql() { # <container> [psql args...]
  local container="$1"
  shift
  docker exec -i -e PGPASSWORD="$PG_PASSWORD" "$container" psql -X -qtA -h 127.0.0.1 -U "$ROLE" -d chronicle \
    -v role="$ROLE" "$@" -f - 2>&1 || true
}

# The standby streams from the primary over TLS on the slot init-replication.sh created, and has
# replayed the primary's WAL up to a point taken after it attached.
streaming_checks() { # <when>
  local when="$1" state="" lsn replayed=""
  for _ in $(seq 1 "$STREAM_TIMEOUT"); do
    state="$(node_sql "$PRIMARY" <<'SQL'
SELECT (SELECT count(*) FROM pg_stat_replication r JOIN pg_stat_ssl s USING (pid)
         WHERE r.state = 'streaming' AND s.ssl)::text || '|' ||
       COALESCE((SELECT active::text FROM pg_replication_slots WHERE slot_name = 'chronicle_replica_1'), 'none');
SQL
)"
    [[ "$state" == '1|true' ]] && break
    sleep 1
  done
  if [[ "$state" != '1|true' ]]; then
    fail "role ${ROLE} ${when}: primary TLS-streaming standbys|slot active = '${state}', not 1|true"
    return $?
  fi
  lsn="$(node_sql "$PRIMARY" <<<'SELECT pg_current_wal_flush_lsn();')"
  for _ in $(seq 1 "$STREAM_TIMEOUT"); do
    replayed="$(node_sql "$REPLICA" -v lsn="$lsn" <<<"SELECT pg_is_in_recovery()::text || '|' || (pg_last_wal_replay_lsn() >= :'lsn'::pg_lsn)::text;")"
    [[ "$replayed" == 'true|true' ]] && break
    sleep 1
  done
  if [[ "$replayed" == 'true|true' ]]; then
    pass "role ${ROLE} ${when}: the replica streams from the primary over TLS on slot chronicle_replica_1 and has replayed its WAL"
  else
    fail "role ${ROLE} ${when}: replica in recovery|replayed ${lsn} = '${replayed}', not true|true"
  fi
}

# The node enforces the deployment's docker/postgres-ssl/pg_hba-ssl.conf: the rules in force are
# that file's (same number of rules and of hostssl rules, none trust, none in error), and from the
# Compose network a login without TLS is refused while the same login over TLS is accepted.
hba_checks() { # <container> <when>
  local container="$1" when="$2" expected rules plain tls image
  expected="$(grep -cE '^[[:space:]]*(local|host|hostssl|hostnossl|hostgssenc|hostnogssenc)[[:space:]]' "$HBA_FILE")|$(grep -cE '^[[:space:]]*hostssl[[:space:]]' "$HBA_FILE")|0|0"
  rules="$(node_sql "$container" <<'SQL'
SELECT count(*)::text || '|' ||
       count(*) FILTER (WHERE type = 'hostssl')::text || '|' ||
       count(*) FILTER (WHERE auth_method = 'trust')::text || '|' ||
       count(*) FILTER (WHERE error IS NOT NULL)::text
FROM pg_hba_file_rules;
SQL
)"
  if [[ "$rules" == "$expected" ]]; then
    pass "role ${ROLE} ${when}: the rules in force are pg_hba-ssl.conf's (rules|hostssl|trust|errors ${rules})"
  else
    fail "role ${ROLE} ${when}: rules in force rules|hostssl|trust|errors = '${rules}', not ${expected} from pg_hba-ssl.conf"
  fi
  image="$(docker inspect --format '{{.Config.Image}}' "$container")"
  plain="$(docker run --rm --network "${PROJECT}-internal" -e PGPASSWORD="$PG_PASSWORD" --entrypoint psql "$image" \
    -X -qtA -c 'SELECT 1' "host=${container} dbname=chronicle user=${ROLE} sslmode=disable" 2>&1 || true)"
  tls="$(docker run --rm --network "${PROJECT}-internal" -e PGPASSWORD="$PG_PASSWORD" --entrypoint psql "$image" \
    -X -qtA -c 'SELECT 1' "host=${container} dbname=chronicle user=${ROLE} sslmode=require" 2>&1 || true)"
  if [[ "$plain" == *'no pg_hba.conf entry'* && "$tls" == 1 ]]; then
    pass "role ${ROLE} ${when}: from the Compose network a login is refused without TLS and accepted with it"
  else
    fail "role ${ROLE} ${when}: from the Compose network without TLS '${plain}', with TLS '${tls}' (want refused, then 1)"
  fi
}

# Starts the replica service and waits for it; prints its log tail on failure.
start_replica() { # <when>
  "${COMPOSE[@]}" up -d postgres-replica >"$RUN_DIR/${PROJECT}-replica-up.log" 2>&1 \
    || { /bin/cat "$RUN_DIR/${PROJECT}-replica-up.log" >&2; fail "role ${ROLE} $1: docker compose up postgres-replica failed"; }
  wait_healthy "$REPLICA"
  if [[ "$STATUS" != "running healthy" ]]; then
    show_log "$REPLICA" replica
    fail "role ${ROLE} $1: the replica did not start (container: ${STATUS})"
    return 1
  fi
  pass "role ${ROLE} $1: the shipped postgres-replica service starts"
}

# One first start of a fresh postgres_data volume per role: the default (chronicle) and a mixed-case
# role, which every first-start script must name as a quoted identifier (Chronicle_Owner is not
# chronicle_owner to PostgreSQL). Each run has its own Compose project, network and volumes.
# <replica> is yes when the case also builds the shipped replica from that primary.
fresh_init_case() { # <role> <docker copy> <project suffix> <replica>
ROLE="$1"
local docker_copy="$2" replica="$4"
HBA_FILE="$2/postgres-ssl/pg_hba-ssl.conf"
PROJECT="${BASE_PROJECT}-$3"
PRIMARY="${PROJECT}-postgres"
REPLICA="${PROJECT}-postgres-replica"
COMPOSE=(docker compose -p "$PROJECT" --env-file "$RUN_DIR/${PROJECT}.env" -f "$RUN_DIR/${PROJECT}.json")
PROJECTS+=("$PROJECT")
PG_PASSWORD="$(openssl rand -hex 24)"
{
  printf 'POSTGRES_USER=%s\nPOSTGRES_DB=chronicle\nPOSTGRES_PASSWORD=%s\n' "$ROLE" "$PG_PASSWORD"
  printf 'POSTGRES_APP_PASSWORD=%s\nPG_TDE_KEY_PROVIDER=file\n' "$(openssl rand -hex 24)"
} >"$RUN_DIR/${PROJECT}.env"
write_model "$docker_copy" "$PROJECT"

"${COMPOSE[@]}" up -d postgres >"$RUN_DIR/${PROJECT}-up.log" 2>&1 || { /bin/cat "$RUN_DIR/${PROJECT}-up.log" >&2; fail 'docker compose up postgres failed'; }
wait_healthy "$PRIMARY"
if [[ "$STATUS" != "running healthy" ]]; then
  show_log "$PRIMARY" postgres
  fail "a fresh postgres_data volume did not initialize for role ${ROLE} (container: ${STATUS})"
  remove_project "$PROJECT" || fail "removing Compose project ${PROJECT} failed"
  return $?
fi
pass "a fresh postgres_data volume initializes with the shipped postgres service (role ${ROLE})"
# init-replication.sh grants REPLICATION to the configured role itself (by its exact name) and
# creates the replica's slot.
replication="$(node_sql "$PRIMARY" <<'SQL'
SELECT (SELECT rolreplication FROM pg_roles WHERE rolname = :'role')::text || '|' ||
       (SELECT count(*) FROM pg_replication_slots WHERE slot_name = 'chronicle_replica_1')::text;
SQL
)"
if [[ "$replication" == 'true|1' ]]; then
  pass "role ${ROLE} has REPLICATION and the replica slot exists after first start"
else
  fail "role ${ROLE} after first start: REPLICATION|slots = '${replication}' (init-replication.sh), not true|1"
fi
hba_checks "$PRIMARY" 'primary after first start'

# One catalog query per object V1 creates with a plain CREATE; each prints the object when it
# already exists.
python3 -I - "$V1" >"$RUN_DIR/${PROJECT}-v1-objects.sql" <<'PY'
import re, sys
text = open(sys.argv[1]).read()
checks = {
    "FUNCTION": "SELECT 'function {0}' FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = '{1}' AND p.proname = '{2}';",
    "TYPE": "SELECT 'type {0}' FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = '{1}' AND t.typname = '{2}';",
    "SEQUENCE": "SELECT 'sequence {0}' FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind = 'S' AND n.nspname = '{1}' AND c.relname = '{2}';",
    "SCHEMA": "SELECT 'schema {0}' FROM pg_namespace WHERE nspname = '{2}';",
    "EXTENSION": "SELECT 'extension {0}' FROM pg_extension WHERE extname = '{2}';",
}
seen = set()
for kind, name in re.findall(r"^CREATE (FUNCTION|TYPE|SEQUENCE|SCHEMA|EXTENSION) (?!IF NOT EXISTS)([\w.\"]+)", text, re.M):
    name = name.replace('"', "")
    schema, _, bare = name.rpartition(".")
    key = (kind, name)
    if key in seen:
        continue
    seen.add(key)
    print(checks[kind].format(name, schema or "public", bare))
print(f"SELECT 'checked {len(seen)} objects' WHERE false;")
PY
if ! [[ -s "$RUN_DIR/${PROJECT}-v1-objects.sql" ]] || ! grep -q '^SELECT' "$RUN_DIR/${PROJECT}-v1-objects.sql"; then
  fail 'no plainly created object was read from V1__fresh_schema.sql'
elif ! docker exec -i -e PGPASSWORD="$PG_PASSWORD" "$PRIMARY" \
       psql -v ON_ERROR_STOP=1 -qtA -h 127.0.0.1 -U "$ROLE" -d chronicle -f - \
       <"$RUN_DIR/${PROJECT}-v1-objects.sql" >"$RUN_DIR/${PROJECT}-v1-objects.out" 2>&1; then
  head -n 3 "$RUN_DIR/${PROJECT}-v1-objects.out" >&2
  fail 'the catalog query for V1 objects failed'
elif [[ -s "$RUN_DIR/${PROJECT}-v1-objects.out" ]]; then
  sed 's/^/  already exists before V1: /' "$RUN_DIR/${PROJECT}-v1-objects.out" >&2
  fail 'the first-start scripts create objects V1__fresh_schema.sql creates with a plain CREATE'
else
  pass "none of the $(grep -c '^SELECT .*FROM' "$RUN_DIR/${PROJECT}-v1-objects.sql") objects V1 creates with a plain CREATE exists after first start"
fi

if [[ "$replica" == yes ]]; then
  if start_replica 'first start of a fresh replica'; then
    streaming_checks 'first start of a fresh replica'
    hba_checks "$REPLICA" 'replica after first start'

    # Recovery: both containers stop and start again on their volumes; each still enforces the
    # policy file, and the replica resumes streaming.
    when='after both containers restart'
    "${COMPOSE[@]}" stop postgres-replica postgres >/dev/null 2>&1 || fail "role ${ROLE}: stopping both containers failed"
    "${COMPOSE[@]}" start postgres postgres-replica >"$RUN_DIR/${PROJECT}-restart.log" 2>&1 \
      || { /bin/cat "$RUN_DIR/${PROJECT}-restart.log" >&2; fail "role ${ROLE} ${when}: docker compose start failed"; }
    wait_healthy "$PRIMARY"
    primary_status="$STATUS"
    wait_healthy "$REPLICA"
    if [[ "$primary_status" != "running healthy" || "$STATUS" != "running healthy" ]]; then
      show_log "$PRIMARY" postgres
      show_log "$REPLICA" replica
      fail "role ${ROLE} ${when}: primary ${primary_status}, replica ${STATUS}"
    else
      streaming_checks "$when"
      hba_checks "$PRIMARY" "primary ${when}"
      hba_checks "$REPLICA" "replica ${when}"
    fi
  fi

  # A replica built fresh against the existing primary (its volume removed, the slot kept). For a
  # mixed-case role a lower-case namesake is present on the primary first: the replica's bootstrap
  # must not give that decoy REPLICATION (an unquoted Chronicle_Owner is chronicle_owner).
  decoy="$(tr 'A-Z' 'a-z' <<<"$ROLE")"
  if [[ "$decoy" != "$ROLE" ]]; then
    created="$(node_sql "$PRIMARY" -v ON_ERROR_STOP=1 -v decoy="$decoy" <<<'CREATE ROLE :"decoy" LOGIN NOREPLICATION;')"
    [[ "$created" == 'CREATE ROLE' || -z "$created" ]] || fail "creating the decoy role ${decoy}: ${created}"
  fi
  when='replica built fresh against an existing primary'
  "${COMPOSE[@]}" rm -s -f postgres-replica >/dev/null 2>&1 || true
  docker volume rm "${PROJECT}_postgres_replica_data" >/dev/null 2>&1 \
    || fail "role ${ROLE}: could not remove the replica volume ${PROJECT}_postgres_replica_data"
  if start_replica "$when"; then
    streaming_checks "$when"
    hba_checks "$REPLICA" "$when"
  fi
  if [[ "$decoy" != "$ROLE" ]]; then
    grants="$(node_sql "$PRIMARY" -v decoy="$decoy" <<'SQL'
SELECT (SELECT rolreplication FROM pg_roles WHERE rolname = :'role')::text || '|' ||
       (SELECT rolreplication FROM pg_roles WHERE rolname = :'decoy')::text;
SQL
)"
    if [[ "$grants" == 'true|false' ]]; then
      pass "role ${ROLE} ${when}: ${ROLE} keeps REPLICATION and the lower-case decoy ${decoy} did not gain it"
    else
      fail "role ${ROLE} ${when}: REPLICATION of ${ROLE}|${decoy} = '${grants}', not true|false"
    fi
  fi
fi

remove_project "$PROJECT" || fail "removing Compose project ${PROJECT} failed"
}

# psql inside the postgres container as the configured role on the named database; SQL on stdin.
# A failure prints psql's message, which the caller compares.
db_sql() { # <container> <database> [psql args...]
  local container="$1" database="$2"
  shift 2
  docker exec -i -e PGPASSWORD="$PG_PASSWORD" "$container" psql -X -qtA -v ON_ERROR_STOP=1 -h 127.0.0.1 \
    -U "$ROLE" -d "$database" "$@" -f - 2>&1 || true
}

# Runs the shipped migrate service with <image>, its output in <log name>; sets MIGRATED to the
# database's highest successful Flyway version afterwards.
run_migrate() { # <image> <when> <log name>
  local image="$1" when="$2" status=0
  write_model "$RUN_DIR/docker" "$PROJECT" "$image" "$SECRETS" || return 1
  "${COMPOSE[@]}" run --rm -T migrate >"$RUN_DIR/${PROJECT}-migrate-$3.log" 2>&1 || status=$?
  MIGRATED="$(db_sql "$PRIMARY" "$DATABASE" <<<"SELECT COALESCE(max(version::int), 0) FROM flyway_schema_history WHERE success AND version ~ '^[0-9]+$';")"
  if [[ "$status" -ne 0 ]]; then
    tail -n 15 "$RUN_DIR/${PROJECT}-migrate-$3.log" | sed 's/^/  migrate: /' >&2
    fail "${when}: the migrate service with ${image} exited ${status} (ledger at V${MIGRATED})"
    return 1
  fi
  pass "${when}: the migrate service with ${image} migrated ${DATABASE} to V${MIGRATED}"
}

# The deploy verifier, as deploy.sh runs it, against this project's postgres container.
run_verifier() { # <name> [NAME=value]...
  local name="$1"
  shift
  VERIFIER_STATUS=0
  env -u CHRONICLE_SKIP_TDE_CHECK -u CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND CHRONICLE_PG_CONTAINER="$PRIMARY" \
    CHRONICLE_EXPECTED_DATABASE="$DATABASE" CHRONICLE_SCHEMA_EVIDENCE_DIR="$RUN_DIR/${PROJECT}-evidence-${name}" "$@" \
    bash "$ROOT_DIR/scripts/verify-schema-postconditions.sh" >"$RUN_DIR/${PROJECT}-verify-${name}.log" 2>&1 ||
    VERIFIER_STATUS=$?
  sed "s/^/  verifier ${name}: /" "$RUN_DIR/${PROJECT}-verify-${name}.log"
}

# What V17 establishes, read directly from the migrated database: every public foreign key has a
# valid, ready, non-partial, non-expression index leading with its columns; pg_stat_statements is
# installed in the public schema of DATABASE (and not in the decoy) and records statements; no
# runtime role may reset it.
v17_checks() { # <when>
  local when="$1" missing statistics decoy reset
  missing="$(db_sql "$PRIMARY" "$DATABASE" <<'SQL'
SELECT COALESCE(string_agg(c.conrelid::regclass::text || '.' || c.conname, ', ' ORDER BY 1), '')
FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
WHERE c.contype = 'f' AND n.nspname = 'public' AND NOT EXISTS (
  SELECT 1 FROM pg_index i
  WHERE i.indrelid = c.conrelid AND i.indisvalid AND i.indisready AND i.indpred IS NULL AND i.indexprs IS NULL
    AND i.indnkeyatts >= cardinality(c.conkey) AND (i.indkey::smallint[])[0:cardinality(c.conkey) - 1] @> c.conkey);
SQL
)"
  if [[ -z "$missing" ]]; then
    pass "${when}: every public foreign key of ${DATABASE} has a usable leading-column index"
  else
    fail "${when}: foreign keys of ${DATABASE} without a usable index: ${missing}"
  fi
  statistics="$(db_sql "$PRIMARY" "$DATABASE" <<'SQL'
SELECT COALESCE((SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
                 WHERE e.extname = 'pg_stat_statements'), 'none') || '|' ||
       (to_regclass('public.pg_stat_statements') IS NOT NULL)::text;
SQL
)"
  if [[ "$statistics" == 'public|true' ]]; then
    statistics="$(db_sql "$PRIMARY" "$DATABASE" <<<'SELECT (count(*) > 0)::text FROM public.pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database());')"
    [[ "$statistics" == true ]] && pass "${when}: pg_stat_statements is in ${DATABASE}'s public schema and records its statements" ||
      fail "${when}: pg_stat_statements in ${DATABASE} records nothing for it: '${statistics}'"
  else
    fail "${when}: pg_stat_statements in ${DATABASE}: schema|public view = '${statistics}', not public|true"
  fi
  decoy="$(db_sql "$PRIMARY" study_a <<<"SELECT count(*) FROM pg_extension WHERE extname = 'pg_stat_statements';")"
  [[ "$decoy" == 0 ]] && pass "${when}: the decoy database study_a did not get pg_stat_statements" ||
    fail "${when}: the decoy database study_a has pg_stat_statements: '${decoy}'"
  reset="$(db_sql "$PRIMARY" "$DATABASE" <<'SQL'
SELECT string_agg(r.rolname || '=' || has_function_privilege(r.rolname, p.oid, 'EXECUTE')::text, ',' ORDER BY r.rolname)
FROM pg_proc p CROSS JOIN pg_roles r
WHERE p.proname = 'pg_stat_statements_reset' AND r.rolname IN ('chronicle', 'chronicle_admin', 'chronicle_app');
SQL
)"
  [[ "$reset" == 'chronicle=false,chronicle_admin=false,chronicle_app=false' ]] &&
    pass "${when}: no runtime role may reset the statement statistics" ||
    fail "${when}: runtime roles that may run pg_stat_statements_reset: '${reset}'"
}

# One volume: Chronicle_Owner on database Study_A, a decoy database study_a in the cluster. With an
# earlier image, that image migrates the fresh volume first and the verifier passes in the mode
# deploy.sh uses on an earlier deployment's schema; then the image under test updates it and the
# verifier passes as deploy.sh runs it after a deploy.
migration_case() { # <label> [<earlier image>]
  local label="$1" earlier="${2:-}" when superuser secret
  ROLE=Chronicle_Owner
  DATABASE=Study_A
  PROJECT="${BASE_PROJECT}-mig-$(tr 'A-Z' 'a-z' <<<"$label" | tr -cd 'a-z0-9')"
  PRIMARY="${PROJECT}-postgres"
  COMPOSE=(docker compose -p "$PROJECT" --env-file "$RUN_DIR/${PROJECT}.env" -f "$RUN_DIR/${PROJECT}.json")
  PROJECTS+=("$PROJECT")
  PG_PASSWORD="$(openssl rand -hex 24)"
  SECRETS="$RUN_DIR/${PROJECT}-secrets"
  /bin/mkdir -p "$SECRETS"
  printf '%s' "$PG_PASSWORD" >"$SECRETS/postgres_password"
  for secret in jwt_secret hazelcast_server_password hazelcast_client_password; do
    openssl rand -hex 32 | tr -d '\n' >"$SECRETS/$secret"
  done
  # Compose bind-mounts file secrets with their host mode; backend-secrets-init reads them as root.
  /bin/chmod 0644 "$SECRETS"/*
  {
    printf 'POSTGRES_USER=%s\nPOSTGRES_DB=%s\nPOSTGRES_PASSWORD=%s\n' "$ROLE" "$DATABASE" "$PG_PASSWORD"
    printf 'POSTGRES_APP_PASSWORD=%s\nPG_TDE_KEY_PROVIDER=file\n' "$(openssl rand -hex 24)"
  } >"$RUN_DIR/${PROJECT}.env"
  write_model "$RUN_DIR/docker" "$PROJECT" "${earlier:-$MIGRATE_IMAGE}" "$SECRETS" || return $?
  "${COMPOSE[@]}" up -d postgres >"$RUN_DIR/${PROJECT}-up.log" 2>&1 || { /bin/cat "$RUN_DIR/${PROJECT}-up.log" >&2; fail "${label}: docker compose up postgres failed"; return $?; }
  wait_healthy "$PRIMARY"
  if [[ "$STATUS" != "running healthy" ]]; then
    show_log "$PRIMARY" postgres
    fail "${label}: a fresh postgres_data volume did not initialize (container: ${STATUS})"
    return $?
  fi
  db_sql "$PRIMARY" postgres <<<'CREATE DATABASE study_a;' >/dev/null
  superuser="$(db_sql "$PRIMARY" "$DATABASE" <<<'SELECT rolsuper::text FROM pg_roles WHERE rolname = current_user;')"
  [[ "$superuser" == true ]] && pass "${label}: the migration role ${ROLE} (POSTGRES_USER) is a superuser" ||
    fail "${label}: the migration role ${ROLE} superuser = '${superuser}'"
  if [[ -n "$earlier" ]]; then
    when="${label} volume, before the update"
    run_migrate "$earlier" "$when" "$label-before" || return $?
    run_verifier "${label}-before" CHRONICLE_POSTCONDITIONS_FOR_DEPLOY=1 CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND=1
    if [[ "$VERIFIER_STATUS" -eq 0 ]] &&
       grep -q 'not applicable yet (not a pass): V17 indexes every foreign key' "$RUN_DIR/${PROJECT}-verify-${label}-before.log" &&
       grep -q 'not applicable yet (not a pass): V17 installs pg_stat_statements' "$RUN_DIR/${PROJECT}-verify-${label}-before.log"; then
      pass "${when}: the verifier passes on V${MIGRATED} as before a recovery start, with checks 6 and 7 not applicable yet"
    else
      fail "${when}: the verifier on V${MIGRATED} (behind mode) exited ${VERIFIER_STATUS} or did not report checks 6 and 7 as not applicable yet"
    fi
    when="${label} volume, updated"
  else
    when="${label} volume"
  fi
  run_migrate "$MIGRATE_IMAGE" "$when" "$label-after" || return $?
  v17_checks "$when"
  run_verifier "$label-after" CHRONICLE_POSTCONDITIONS_FOR_DEPLOY=1
  if [[ "$VERIFIER_STATUS" -eq 0 ]] && grep -q 'SCHEMA POSTCONDITIONS: all green' "$RUN_DIR/${PROJECT}-verify-${label}-after.log"; then
    pass "${when}: scripts/verify-schema-postconditions.sh passes as deploy.sh runs it after a deploy"
  else
    fail "${when}: scripts/verify-schema-postconditions.sh exited ${VERIFIER_STATUS} after the deploy"
  fi
  remove_project "$PROJECT" || fail "removing Compose project ${PROJECT} failed"
}

if [[ "$MODE" == migrations ]]; then
  migration_case fresh
  for earlier in ${UPGRADE_FROM[@]+"${UPGRADE_FROM[@]}"}; do
    migration_case "${earlier%%=*}" "${earlier#*=}"
  done
  if (( failures > 0 )); then
    exit 1
  fi
  printf 'postgres migrations test passed\n'
  exit 0
fi

# The Kubernetes first-start script is the docker/init-replication.sh these cases run, byte for
# byte, so it names the role as a quoted identifier too.
if cmp -s "$ROOT_DIR/k8s/base/postgres-init/25-init-replication.sh" "$ROOT_DIR/docker/init-replication.sh"; then
  pass "k8s/base/postgres-init/25-init-replication.sh is the tested docker/init-replication.sh"
else
  fail "k8s/base/postgres-init/25-init-replication.sh differs from docker/init-replication.sh"
fi

fresh_init_case chronicle "$RUN_DIR/docker" chronicle yes
fresh_init_case Chronicle_Owner "$RUN_DIR/docker" chronicle-owner yes

# The repository's TLS generator, docker/init-postgres-ssl.sh, run into a fresh copy of docker/
# (no CA, server or client material) the way an operator runs it: as root, since it hands server.key
# to UID 26. Here it runs as root in the pinned image, then the material is handed back to this
# user so the run directory can be removed. The configuration it leaves must be the shipped policy
# (docker/postgres-ssl/pg_hba-ssl.conf, byte for byte), and on it a fresh volume initializes and a
# new replica streams, with both nodes enforcing it.
# Not covered here: docker/restore-chronicle.sh installs the postgres-ssl/ directory archived with
# a backup, pg_hba-ssl.conf included, in place of the repository's. An archive taken after the old
# generator overwrote the file carries its rules (no local socket rule, no replication rule), so a
# restored host then cannot initialize a fresh volume or build a new replica until restore installs,
# or requires, the repository's pg_hba-ssl.conf.
GEN_DOCKER="$RUN_DIR/docker-generated"
/bin/cp -pR "$ROOT_DIR/docker" "$GEN_DOCKER"
/bin/rm -rf -- "${GEN_DOCKER:?}/postgres-ssl/ca" "${GEN_DOCKER:?}/postgres-ssl/server" "${GEN_DOCKER:?}/postgres-ssl/client"
pg_image="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["services"]["postgres"]["image"])' "$RUN_DIR/merged.json")"
# shellcheck disable=SC2016 # $1 is expanded by the container's bash, not here.
if docker run --rm --network none --user 0:0 -v "$GEN_DOCKER:/work" --entrypoint bash "$pg_image" \
     -c 'bash /work/init-postgres-ssl.sh --dev && chown -R "$1" /work/postgres-ssl' generate "$(id -u):$(id -g)" \
     >"$RUN_DIR/generate.log" 2>&1; then
  pass "docker/init-postgres-ssl.sh generates the TLS material into a fresh copy of docker/"
  for shipped in pg_hba-ssl.conf postgresql-ssl.conf; do
    if cmp -s "$GEN_DOCKER/postgres-ssl/$shipped" "$ROOT_DIR/docker/postgres-ssl/$shipped"; then
      pass "after the generator, postgres-ssl/$shipped is the shipped file"
    else
      diff "$ROOT_DIR/docker/postgres-ssl/$shipped" "$GEN_DOCKER/postgres-ssl/$shipped" | sed 's/^/  shipped vs generated: /' >&2 || true
      fail "the generator left a $shipped that differs from the shipped file"
    fi
  done
  fresh_init_case chronicle "$GEN_DOCKER" generated yes
else
  tail -n 15 "$RUN_DIR/generate.log" | sed 's/^/  generator: /' >&2
  fail "docker/init-postgres-ssl.sh failed in a fresh copy of docker/"
fi

if (( failures > 0 )); then
  exit 1
fi
printf 'postgres fresh-init test passed\n'
