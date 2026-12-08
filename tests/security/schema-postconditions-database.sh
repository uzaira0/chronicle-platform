#!/usr/bin/env bash
# scripts/verify-schema-postconditions.sh checks the database the postgres container itself runs
# (its own POSTGRES_DB and POSTGRES_USER, the database deploy.sh reads the schema state of and the
# owner migration runs against), never a POSTGRES_DB/POSTGRES_USER the env file names, and it
# refuses to report on any database other than the one its caller expects
# (CHRONICLE_EXPECTED_DATABASE).
#
# A fake `docker exec` runs the command deploy.sh's verifier sends into the container on this host,
# with the container's environment (POSTGRES_DB=study_a, POSTGRES_USER=study_admin and a password
# file), and a fake `psql` records the database and role of every connection and answers the
# verifier's queries (tests/security/lib/schema-query-fixture.sh). The env file names another,
# reachable database first (other_db), as an operator's env file can when the deployment's
# effective POSTGRES_DB comes from the shell.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
RUN_PARENT="${SCHEMA_POSTCONDITIONS_DATABASE_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/schema-postconditions-database}"
[[ "$RUN_PARENT" == /* ]] || { printf 'test run parent must be absolute\n' >&2; exit 2; }
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    printf 'test run parent must not use a system temporary directory\n' >&2
    exit 2
    ;;
esac
umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
trap '/bin/rm -rf -- "$RUN_DIR"' EXIT

failures=0
fail() { printf 'schema postconditions database test failed: %s\n' "$*" >&2; failures=$((failures + 1)); }
pass() { printf 'PASS: %s\n' "$*"; }

PROJECT="$RUN_DIR/project"
/bin/mkdir -p "$PROJECT/scripts" "$PROJECT/chronicle-server/src/main/resources/db/migration" "$RUN_DIR/commands" \
  "$RUN_DIR/container"
/bin/cp "$ROOT_DIR/scripts/verify-schema-postconditions.sh" "$PROJECT/scripts/"
printf 'SELECT 1;\n' >"$PROJECT/chronicle-server/src/main/resources/db/migration/V1__fixture.sql"
printf 'POSTGRES_DB=other_db\nPOSTGRES_USER=other_admin\nPOSTGRES_PASSWORD=env-file-fixture-password\nPOSTGRES_DB=study_a\n' \
  >"$RUN_DIR/env"
printf 'container-fixture-password' >"$RUN_DIR/container/postgres_password"

cat >"$RUN_DIR/commands/docker" <<'DOCKER_FIXTURE'
#!/usr/bin/env bash
# docker exec [-i] [-e NAME[=value]]... <container> <command>...: runs <command> here, with the
# fixture container's environment.
set -euo pipefail
[[ "${1:-}" == exec ]] || { printf 'unexpected docker command: %s\n' "${1:-}" >&2; exit 90; }
shift
passed=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -i|-t|-it) shift ;;
    -e) passed+=("$2"); shift 2 ;;
    -e*) passed+=("${1#-e}"); shift ;;
    *) break ;;
  esac
done
printf '%s\n' "$1" >>"${FAKE_STATE:?}/containers"
shift
# The database inside: its ledger version and applied migrations, and what the fixture's queries find
# (tests/security/lib/schema-query-fixture.sh).
exec env -i PATH="$PATH" FAKE_STATE="$FAKE_STATE" FAKE_ROOT="${FAKE_ROOT:?}" \
  SCHEMA_EXPECTED_MAX="${FAKE_LEDGER_VERSION:-1}" SCHEMA_EXPECTED_ROWS="${FAKE_LEDGER_VERSION:-1}" \
  ${SCHEMA_FIXTURE_POLICIES:+SCHEMA_FIXTURE_POLICIES="$SCHEMA_FIXTURE_POLICIES"} \
  ${SCHEMA_FIXTURE_MISSING_FK:+SCHEMA_FIXTURE_MISSING_FK="$SCHEMA_FIXTURE_MISSING_FK"} \
  ${SCHEMA_FIXTURE_NO_STATEMENTS:+SCHEMA_FIXTURE_NO_STATEMENTS="$SCHEMA_FIXTURE_NO_STATEMENTS"} \
  POSTGRES_DB=study_a POSTGRES_USER=study_admin POSTGRES_PASSWORD_FILE="${FAKE_CONTAINER_PASSWORD_FILE:?}" \
  ${passed[@]+"${passed[@]}"} "$@"
DOCKER_FIXTURE
cat >"$RUN_DIR/commands/psql" <<'PSQL_FIXTURE'
#!/usr/bin/env bash
# Records "<role> <database>" of the connection and answers the query (-c or stdin).
set -euo pipefail
source "${FAKE_ROOT:?}/tests/security/lib/schema-query-fixture.sh"
role="" database="" query=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -U) role="$2"; shift 2 ;;
    -d) database="$2"; shift 2 ;;
    -c|-Atc) query="$2"; shift 2 ;;
    *) shift ;;
  esac
done
[[ -n "$query" ]] || query="$(cat)"
printf '%s %s\n' "$role" "$database" >>"${FAKE_STATE:?}/connections"
case "$query" in
  *'current_database()'*) printf '%s\n' "$database" ;;
  *) SCHEMA_FIXTURE_DATABASE="$database" schema_query_fixture "$query" ;;
esac
PSQL_FIXTURE
/bin/chmod 0700 "$RUN_DIR/commands/docker" "$RUN_DIR/commands/psql"

run_verifier() { # <case name> [CHRONICLE_EXPECTED_DATABASE]; sets case_dir and status
  case_dir="$RUN_DIR/$1"
  /bin/mkdir -p "$case_dir"
  status=0
  (
    export PATH="$RUN_DIR/commands:$PATH" FAKE_STATE="$case_dir" FAKE_ROOT="$ROOT_DIR"
    export FAKE_CONTAINER_PASSWORD_FILE="$RUN_DIR/container/postgres_password"
    export CHRONICLE_ENV_FILE="$RUN_DIR/env" CHRONICLE_PG_CONTAINER=fixture-postgres CHRONICLE_SKIP_TDE_CHECK=1
    if [[ -n "${2:-}" ]]; then export CHRONICLE_EXPECTED_DATABASE="$2"; else unset CHRONICLE_EXPECTED_DATABASE; fi
    exec "$PROJECT/scripts/verify-schema-postconditions.sh"
  ) >"$case_dir/output" 2>&1 || status=$?
}

# 1. Every query goes to the container's own database and role.
run_verifier container-database study_a
before=$failures
if [[ ! -s "$case_dir/connections" ]]; then
  fail "container-database: the verifier made no connection: $(tail -n 3 "$case_dir/output")"
elif grep -v -x 'study_admin study_a' "$case_dir/connections" >/dev/null; then
  fail "container-database: the verifier queried $(grep -v -x 'study_admin study_a' "$case_dir/connections" | sort -u | tr '\n' ';'), not the container's study_a as study_admin"
fi
if grep -q 'env-file-fixture-password' "$case_dir/output"; then
  fail 'container-database: the env file password reached the output'
fi
(( failures == before )) && pass "the verifier checks the container's own database (study_a), not the env file's other_db"

# Runs the verifier with only the given settings (NAME=value ...) besides the fixture's.
run_verifier_with() { # <case name> <NAME=value>...; sets case_dir and status
  case_dir="$RUN_DIR/$1"
  shift
  /bin/mkdir -p "$case_dir"
  status=0
  env -u CHRONICLE_PG_CONTAINER -u CHRONICLE_SKIP_TDE_CHECK -u CHRONICLE_EXPECTED_DATABASE \
    -u CHRONICLE_POSTCONDITIONS_FOR_DEPLOY PATH="$RUN_DIR/commands:$PATH" FAKE_STATE="$case_dir" FAKE_ROOT="$ROOT_DIR" \
    FAKE_CONTAINER_PASSWORD_FILE="$RUN_DIR/container/postgres_password" CHRONICLE_ENV_FILE="$RUN_DIR/env" "$@" \
    "$PROJECT/scripts/verify-schema-postconditions.sh" >"$case_dir/output" 2>&1 || status=$?
}

# 1b. Review 2A-r3 item 5: for a deploy (CHRONICLE_POSTCONDITIONS_FOR_DEPLOY=1) the rehearsal
# override that skips the TDE check is refused, and no check reports success.
run_verifier_with deploy-skip-tde CHRONICLE_POSTCONDITIONS_FOR_DEPLOY=1 CHRONICLE_PG_CONTAINER=id-postgres \
  CHRONICLE_EXPECTED_DATABASE=study_a CHRONICLE_SKIP_TDE_CHECK=1
before=$failures
[[ "$status" -ne 0 ]] || fail 'deploy-skip-tde: a deploy verification ran with the TDE check skipped'
grep -q 'CHRONICLE_SKIP_TDE_CHECK' "$case_dir/output" || fail 'deploy-skip-tde: the refusal does not name the skip'
(( failures == before )) && pass 'a deploy verification refuses to skip the TDE check'

# 1c. Item 5: a deploy verification names the container deploy.sh resolved; without it the verifier
# refuses instead of falling back to a container name.
run_verifier_with deploy-no-container CHRONICLE_POSTCONDITIONS_FOR_DEPLOY=1 CHRONICLE_EXPECTED_DATABASE=study_a
before=$failures
[[ "$status" -ne 0 ]] || fail 'deploy-no-container: a deploy verification ran without the resolved container'
[[ ! -s "$case_dir/containers" ]] || fail "deploy-no-container: it queried $(sort -u "$case_dir/containers" | tr '\n' ' ')"
(( failures == before )) && pass 'a deploy verification needs the container deploy.sh resolved'

# 1d. Review 2A-r3 item 1: the checkout's corpus is one migration ahead of the database (V2 pending).
# A deploy's post-migration check fails on it; the check before a recovery start
# (CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND=1) accepts it, and still checks the ledger up to its own
# version.
AHEAD="$RUN_DIR/project-ahead"
/bin/mkdir -p "$AHEAD/scripts" "$AHEAD/chronicle-server/src/main/resources/db/migration"
/bin/cp "$ROOT_DIR/scripts/verify-schema-postconditions.sh" "$AHEAD/scripts/"
printf 'SELECT 1;\n' >"$AHEAD/chronicle-server/src/main/resources/db/migration/V1__fixture.sql"
printf 'SELECT 2;\n' >"$AHEAD/chronicle-server/src/main/resources/db/migration/V2__pending.sql"
run_ahead() { # <case name> <NAME=value>...
  case_dir="$RUN_DIR/$1"
  shift
  /bin/mkdir -p "$case_dir"
  status=0
  env -u CHRONICLE_PG_CONTAINER -u CHRONICLE_SKIP_TDE_CHECK -u CHRONICLE_EXPECTED_DATABASE \
    -u CHRONICLE_POSTCONDITIONS_FOR_DEPLOY -u CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND PATH="$RUN_DIR/commands:$PATH" \
    FAKE_STATE="$case_dir" FAKE_ROOT="$ROOT_DIR" FAKE_CONTAINER_PASSWORD_FILE="$RUN_DIR/container/postgres_password" \
    CHRONICLE_ENV_FILE="$RUN_DIR/env" CHRONICLE_PG_CONTAINER=fixture-postgres CHRONICLE_SKIP_TDE_CHECK=1 "$@" \
    "$AHEAD/scripts/verify-schema-postconditions.sh" >"$case_dir/output" 2>&1 || status=$?
}
run_ahead behind-refused
before=$failures
[[ "$status" -ne 0 ]] || fail 'behind-refused: a ledger behind the corpus passed the post-migration check'
(( failures == before )) && pass 'a ledger behind the corpus fails the post-migration check'
run_ahead behind-allowed CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND=1
before=$failures
[[ "$status" -eq 0 ]] || fail "behind-allowed: a ledger behind the corpus failed the recovery check: $(grep -m2 'FAIL\|ERROR' "$case_dir/output" | tr '\n' ' ')"
(( failures == before )) && pass 'the recovery check accepts a ledger behind the corpus'

# 1e. Checks 3, 6 and 7 apply from the migration that establishes them, by the database's own ledger
# version: V1 creates 31 deletion-quarantine policies and V11 seven more (38); V17 indexes every
# foreign key and installs pg_stat_statements. Below V17 the verifier reports checks 6 and 7 as not
# applicable yet, which is not a pass. Each database's corpus is V1..V<version>, all applied.
versioned_case() { # <case name> <ledger version> [NAME=value]...
  local name="$1" version="$2" project="$RUN_DIR/project-v$2" n
  shift 2
  if [[ ! -d "$project" ]]; then
    /bin/mkdir -p "$project/scripts" "$project/chronicle-server/src/main/resources/db/migration"
    /bin/cp "$ROOT_DIR/scripts/verify-schema-postconditions.sh" "$project/scripts/"
    for ((n = 1; n <= version; n++)); do
      printf 'SELECT %d;\n' "$n" >"$project/chronicle-server/src/main/resources/db/migration/V${n}__fixture.sql"
    done
  fi
  case_dir="$RUN_DIR/$name"
  /bin/mkdir -p "$case_dir"
  status=0
  env -u CHRONICLE_EXPECTED_DATABASE -u CHRONICLE_POSTCONDITIONS_FOR_DEPLOY -u CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND \
    -u SCHEMA_FIXTURE_POLICIES -u SCHEMA_FIXTURE_MISSING_FK -u SCHEMA_FIXTURE_NO_STATEMENTS \
    PATH="$RUN_DIR/commands:$PATH" FAKE_STATE="$case_dir" FAKE_ROOT="$ROOT_DIR" FAKE_LEDGER_VERSION="$version" \
    FAKE_CONTAINER_PASSWORD_FILE="$RUN_DIR/container/postgres_password" CHRONICLE_ENV_FILE="$RUN_DIR/env" \
    CHRONICLE_PG_CONTAINER=fixture-postgres CHRONICLE_SKIP_TDE_CHECK=1 CHRONICLE_SCHEMA_EVIDENCE_DIR="$case_dir/evidence" "$@" \
    "$project/scripts/verify-schema-postconditions.sh" >"$case_dir/output" 2>&1 || status=$?
}
has_line() { grep -qF -- "$2" "$case_dir/output" || fail "$1: the output lacks '$2': $(grep -m3 'FAIL\|not applicable' "$case_dir/output" | tr '\n' ' ')"; }
lacks_line() { ! grep -qF -- "$2" "$case_dir/output" || fail "$1: the output has '$2'"; }

versioned_case v10 10
before=$failures
[[ "$status" -eq 0 ]] || fail "v10: a V10 database failed: $(grep -m3 'FAIL' "$case_dir/output" | tr '\n' ' ')"
has_line v10 'ok: 31 restrictive quarantine policies at V10'
has_line v10 'not applicable yet (not a pass): V17 indexes every foreign key; the database is at V10'
has_line v10 'not applicable yet (not a pass): V17 installs pg_stat_statements; the database is at V10'
lacks_line v10 'ok: all foreign keys have usable leading-column indexes'
lacks_line v10 'ok: normalized query fingerprints'
(( failures == before )) && pass 'a V10 database passes with its 31 quarantine policies; checks 6 and 7 are not applicable yet, not passed'

versioned_case v11 11
before=$failures
[[ "$status" -eq 0 ]] || fail "v11: a V11 database failed: $(grep -m3 'FAIL' "$case_dir/output" | tr '\n' ' ')"
has_line v11 'ok: 38 restrictive quarantine policies at V11'
has_line v11 'not applicable yet (not a pass): V17 indexes every foreign key; the database is at V11'
has_line v11 'not applicable yet (not a pass): V17 installs pg_stat_statements; the database is at V11'
(( failures == before )) && pass "a V11 database passes with V11's 38 quarantine policies; checks 6 and 7 are not applicable yet"

versioned_case v11-without-ios-policies 11 SCHEMA_FIXTURE_POLICIES=31
before=$failures
[[ "$status" -ne 0 ]] || fail 'v11-without-ios-policies: a V11 database with only V1 policies passed'
has_line v11-without-ios-policies 'FAIL: expected 38 quarantine policies at V11, found 31'
(( failures == before )) && pass "a V11 database without V11's quarantine policies fails"

versioned_case v17 17
before=$failures
[[ "$status" -eq 0 ]] || fail "v17: a complete V17 database failed: $(grep -m3 'FAIL' "$case_dir/output" | tr '\n' ' ')"
has_line v17 'ok: all foreign keys have usable leading-column indexes'
has_line v17 'ok: normalized query fingerprints/statistics recorded without SQL text'
lacks_line v17 'not applicable yet'
(( failures == before )) && pass 'a complete V17 database passes checks 3, 6 and 7'

versioned_case v17-missing-index 17 SCHEMA_FIXTURE_MISSING_FK=study_participants.study_participants_candidate_id_fkey
before=$failures
[[ "$status" -ne 0 ]] || fail 'v17-missing-index: a V17 database missing a foreign-key index passed'
has_line v17-missing-index 'FAIL: foreign keys without indexes: study_participants.study_participants_candidate_id_fkey'
(( failures == before )) && pass 'a V17 database missing a foreign-key index fails'

versioned_case v17-missing-statistics 17 SCHEMA_FIXTURE_NO_STATEMENTS=1
before=$failures
[[ "$status" -ne 0 ]] || fail 'v17-missing-statistics: a V17 database without pg_stat_statements passed'
has_line v17-missing-statistics 'FAIL: pg_stat_statements is missing'
(( failures == before )) && pass 'a V17 database without pg_stat_statements fails'

# 2. Asked for a database other than the one it reaches, the verifier refuses to report.
run_verifier expected-mismatch other_db
before=$failures
[[ "$status" -ne 0 ]] || fail 'expected-mismatch: the verifier reported on study_a when other_db was expected'
grep -q 'other_db' "$case_dir/output" || fail 'expected-mismatch: the refusal does not name the expected database'
(( failures == before )) && pass 'the verifier refuses a database other than the one its caller expects'

if (( failures > 0 )); then
  printf 'schema postconditions database test: %d failure(s)\n' "$failures" >&2
  exit 1
fi
echo "schema postconditions database test passed"
