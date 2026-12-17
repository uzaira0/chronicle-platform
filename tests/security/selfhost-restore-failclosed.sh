#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
source "${ROOT_DIR}/tests/security/lib/selfhost-fixtures.sh"
RESTORE_SCRIPT="${ROOT_DIR}/selfhost/restore.sh"
FIXTURE_BIN="${ROOT_DIR}/tests/security/fixtures/selfhost-restore/commands"
RUN_PARENT="${SELFHOST_RESTORE_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/selfhost-restore}"

fail() {
  echo "selfhost restore fail-closed test failed: $*" >&2
  exit 1
}

[[ "$RUN_PARENT" == /* ]] || fail "test run parent must be absolute"
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    fail "test run parent must not use a system temporary directory"
    ;;
esac
[[ ! -L "$RUN_PARENT" ]] || fail "test run parent must not be a symlink"

bash -n "$RESTORE_SCRIPT"
# The test intentionally matches the literal default-preserving expansion.
# shellcheck disable=SC2016
grep -Fq 'BACKUPS_DIR="${BACKUPS_DIR:-/backups}"' "$RESTORE_SCRIPT" ||
  fail "restore script must support a caller-owned backup directory for isolated contract tests"
REAL_PYTHON="$(command -v python3)"
export REAL_PYTHON ROOT_DIR
for fixture_command in date gzip pg_dump psql; do
  [[ -x "${FIXTURE_BIN}/${fixture_command}" ]] ||
    fail "required fixture command is missing or not executable: ${FIXTURE_BIN}/${fixture_command}"
done
for database_command in pg_dump psql; do
  resolved_command="$(PATH="${FIXTURE_BIN}:/usr/bin:/bin" command -v "$database_command")"
  [[ "$resolved_command" == "${FIXTURE_BIN}/${database_command}" ]] ||
    fail "database fixture did not resolve exactly: ${database_command} -> ${resolved_command}"
done

umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
/bin/chmod 0700 "$RUN_DIR"
export TMPDIR="$RUN_DIR" TMP="$RUN_DIR" TEMP="$RUN_DIR"

# The moved validator needs real gzip streams and the fixture's /selfhost mount.
original_fixture_bin="$FIXTURE_BIN"
FIXTURE_BIN="${RUN_DIR}/commands"
mkdir "$FIXTURE_BIN"
cp "${original_fixture_bin}/"* "$FIXTURE_BIN/"
cat >"${FIXTURE_BIN}/python3" <<'SH'
#!/usr/bin/env bash
exec env PYTHONPATH="${ROOT_DIR}/selfhost" PYTHONDONTWRITEBYTECODE=1 "$REAL_PYTHON" -s "$@"
SH
cat >"${FIXTURE_BIN}/psql" <<'PY'
#!/usr/bin/env python3
import os
from pathlib import Path
import sys
from chronicle_ops.dump import CATALOG_GATE_SQL
args = sys.argv[1:]
commands = [args[i + 1] for i, arg in enumerate(args) if arg == '-c']
guard = commands.pop(0)
assert guard.startswith('BEGIN;') and 'pg_catalog.pg_control_system()' in guard
assert "IS DISTINCT FROM '123'" in guard and "RAISE EXCEPTION 'restore target changed'" in guard
assert 'ON_ERROR_STOP=1' in args
if commands == [CATALOG_GATE_SQL.rstrip('\n')]:
    sys.exit(0)
if commands and 'pg_export_snapshot()' in commands[0]:
    assert 'inet_server_addr()' in commands[0] and args[-2:] == ['-f', '-']
    if os.environ.get('SELFHOST_RESTORE_TEST_REJECT_SNAPSHOT') == 'yes':
        print('restore target changed', file=sys.stderr)
        sys.exit(3)
    print('127.0.0.1|00000003-00000001-1', flush=True)
    assert sys.stdin.readline() == 'ROLLBACK;\n'
    sys.exit(0)
if '-f' in args:
    assert args[args.index('-f') + 1] == '-'
    sql = sys.stdin.read()
    host = Path(os.environ['ROOT_DIR']) / 'selfhost'
    if sql.startswith('REVOKE ALL ON SCHEMA') or sql == (host / 'restore-checkpoint-capture.sql').read_text():
        assert commands == ['COMMIT']
    else:
        marker = Path(os.environ['SELFHOST_RESTORE_TEST_PSQL_MARKER'])
        marker.touch()
        probe = sql.index("to_regclass('public.flyway_schema_history')")
        assert probe < sql.index(r'\gset') < sql.index('ALTER DEFAULT PRIVILEGES')
        assert "to_regclass('public.chronicle_storage_history')" in sql[:probe]
        assert sql.count("Incomplete or inactive storage baseline") == 2
        assert not commands
        if os.environ.get('SELFHOST_RESTORE_TEST_INTERRUPT') == 'before-commit':
            assert '-- PostgreSQL database dump complete' in sql and 'COMMIT;' not in sql
            marker.write_text('truncated')
        else:
            proof = (host / 'restore-checkpoint-verify.sql').read_text().rstrip()
            assert sql.index(r'\if :apply_containment') < sql.index('Participant token key differs') < sql.index(proof) < sql.rindex(r'\endif')
            assert sql.rstrip().endswith('COMMIT;')
            marker.write_text('complete')
        sys.exit(int(os.environ['SELFHOST_RESTORE_TEST_PSQL_EXIT']))
    sys.exit(0)
if 'flyway_schema_history' in commands[0]:
    assert "to_regclass('public.chronicle_storage_history')" in commands[0]
    assert "v17-cutover-approved" in commands[0] and "Unrecognized or incomplete" in commands[0]
    print('t')
elif 'to_regnamespace' in commands[0]:
    print('0')
elif 'a.amname <>' in commands[0]:
    # Reject only the last connection. A failed check after commit still blocks startup.
    sys.exit(99)
else:
    assert commands[0] == 'ANALYZE' or 'pg_stat_user_tables' in commands[0] or 'Tables stored as' in commands[0]
    print('0')
PY
mv "${FIXTURE_BIN}/pg_dump" "${FIXTURE_BIN}/pg_dump-original"
cat >"${FIXTURE_BIN}/pg_dump" <<'SH'
#!/usr/bin/env bash
set -eu
[[ "$PGHOSTADDR" == 127.0.0.1 && " $* " == *' --snapshot=00000003-00000001-1 '* ]]
exec "$(dirname "$0")/pg_dump-original" "$@"
SH
cat >"${FIXTURE_BIN}/cat" <<'SH'
#!/usr/bin/env bash
if [[ $# == 0 && "${SELFHOST_RESTORE_TEST_INTERRUPT:-no}" != no ]]; then
  sql=$(/bin/cat)
  if [[ "$SELFHOST_RESTORE_TEST_INTERRUPT" == before-commit && "$sql" == *'\if :apply_containment'* ]]; then
    exit 59
  fi
  printf '%s\n' "$sql"
  if [[ "$SELFHOST_RESTORE_TEST_INTERRUPT" == after-commit && "$sql" == *'COMMIT;' ]]; then
    exit 59
  fi
else
  exec /bin/cat "$@"
fi
SH
chmod 0755 "${FIXTURE_BIN}/"*

cleanup() {
  /bin/rm -rf -- "$RUN_DIR"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

run_direct_invocation_case() {
  local case_dir="${RUN_DIR}/direct-invocation"
  local backups_dir="${case_dir}/backups"
  local restore_file="${case_dir}/restore.sql.gz"
  local pg_dump_marker="${case_dir}/pg-dump.invoked"
  local psql_marker="${case_dir}/psql.invoked"
  local output_file="${case_dir}/output.log" trusted_sha256

  /bin/mkdir -p "$backups_dir"
  /bin/chmod 0700 "$case_dir" "$backups_dir"
  trusted_sha256="$(write_trusted_restore_fixture "$restore_file")"

  set +e
  PATH="${FIXTURE_BIN}:/usr/bin:/bin" \
    BACKUPS_DIR="$backups_dir" \
    RESTORE_FILE="$restore_file" \
    CHRONICLE_RESTORE_TRUSTED_SHA256="$trusted_sha256" \
    POSTGRES_PASSWORD="fixture-password" \
    POSTGRES_USER="chronicle" \
    POSTGRES_DB="chronicle" \
    SELFHOST_RESTORE_TEST_PG_DUMP_MARKER="$pg_dump_marker" \
    SELFHOST_RESTORE_TEST_PSQL_MARKER="$psql_marker" \
    "$BASH" "$RESTORE_SCRIPT" >"$output_file" 2>&1
  local result_code=$?
  set -e

  [[ "$result_code" -ne 0 ]] || fail "direct invocation unexpectedly succeeded"
  [[ ! -e "$pg_dump_marker" && ! -e "$psql_marker" ]] ||
    fail "direct invocation reached a database command"
  grep -Fq "Chronicle runs this restore only through the chronicle restore command." "$output_file" ||
    fail "direct invocation rejection did not explain the guarded command"
}

run_missing_sql_case() {
  local case_dir="${RUN_DIR}/missing-sql" file digest
  local proof="restore-checkpoint-verify.sql"
  mkdir -p "$case_dir/backups"
  cp -p "$RESTORE_SCRIPT" "$ROOT_DIR"/selfhost/restore-*.sql "$ROOT_DIR/selfhost/restore-continuity.version" "$case_dir/"
  digest="$(write_trusted_restore_fixture "$case_dir/restore.sql.gz")"
  for file in "$proof" restore-checkpoint-capture.sql restore-restrictions-verify.sql; do
    mv "$case_dir/$file" "$case_dir/saved"
    if [[ "$file" != "$proof" ]]; then printf ' \n' >"$case_dir/$file"; fi
    if PATH="$FIXTURE_BIN:/usr/bin:/bin" BACKUPS_DIR="$case_dir/backups" RESTORE_FILE="$case_dir/restore.sql.gz" \
      CHRONICLE_RESTORE_ORCHESTRATED=true CHRONICLE_RESTORE_TARGET=123 CHRONICLE_RESTORE_ROLLBACK=true \
      CHRONICLE_RESTORE_TRUSTED_SHA256="$digest" POSTGRES_PASSWORD=fixture-password POSTGRES_USER=chronicle POSTGRES_DB=chronicle \
      SELFHOST_RESTORE_TEST_PG_DUMP_MARKER="$case_dir/dump" SELFHOST_RESTORE_TEST_PSQL_MARKER="$case_dir/replay" \
      "$BASH" "$case_dir/restore.sh" >"$case_dir/output" 2>&1; then
      fail "restore accepted missing or empty $file"
    fi
    [[ ! -e "$case_dir/dump" && ! -e "$case_dir/replay" ]] || fail "restore ran a dump or replay without $file"
    grep -Fq "$file" "$case_dir/output" || fail "restore did not identify missing or empty $file"
    mv "$case_dir/saved" "$case_dir/$file"
  done
}

run_failure_case() {
  local case_name="$1"
  local pg_dump_exit="$2"
  local gzip_exit="$3"
  local reject_snapshot="${4:-no}"
  local case_dir="${RUN_DIR}/${case_name}"
  local backups_dir="${case_dir}/backups"
  local restore_file="${case_dir}/restore.sql.gz"
  local pg_dump_marker="${case_dir}/pg-dump.invoked"
  local psql_marker="${case_dir}/psql.invoked"
  local output_file="${case_dir}/output.log" trusted_sha256

  /bin/mkdir -p "$backups_dir"
  /bin/chmod 0700 "$case_dir" "$backups_dir"
  trusted_sha256="$(write_trusted_restore_fixture "$restore_file")"

  set +e
  PATH="${FIXTURE_BIN}:/usr/bin:/bin" \
    CHRONICLE_RESTORE_ORCHESTRATED=true CHRONICLE_RESTORE_TARGET=123 \
    BACKUPS_DIR="$backups_dir" \
    RESTORE_FILE="$restore_file" \
    CHRONICLE_RESTORE_TRUSTED_SHA256="$trusted_sha256" \
    POSTGRES_PASSWORD="fixture-password" \
    POSTGRES_USER="chronicle" \
    POSTGRES_DB="chronicle" \
    SELFHOST_RESTORE_TEST_PG_DUMP_MARKER="$pg_dump_marker" \
    SELFHOST_RESTORE_TEST_PSQL_MARKER="$psql_marker" \
    SELFHOST_RESTORE_TEST_PG_DUMP_EXIT="$pg_dump_exit" \
    SELFHOST_RESTORE_TEST_GZIP_PIPE_EXIT="$gzip_exit" \
    SELFHOST_RESTORE_TEST_REJECT_SNAPSHOT="$reject_snapshot" \
    "$BASH" "$RESTORE_SCRIPT" > "$output_file" 2>&1
  local result_code=$?
  set -e

  [[ "$result_code" -ne 0 ]] || fail "${case_name}: restore returned success after safety dump failure"
  # ./chronicle restore already pinned this file; a second dump-sized copy only costs free space.
  grep -Fq "The backup file ${restore_file} passed the completeness check." "$output_file" ||
    fail "${case_name}: restore.sh did not validate the pinned input in place"
  if /usr/bin/find "$backups_dir" -name '.reviewed-restore.*' -print -quit | /usr/bin/grep . >/dev/null; then
    fail "${case_name}: restore.sh left a second copy of the pinned input"
  fi
  if [[ "$reject_snapshot" == yes ]]; then
    [[ ! -e "$pg_dump_marker" ]] || fail "${case_name}: pg_dump ran after snapshot refusal"
    grep -Fq 'restore target changed' "$output_file" || fail "${case_name}: snapshot refusal was hidden"
  else
    [[ -f "$pg_dump_marker" ]] || fail "${case_name}: pg_dump failure fixture was not exercised"
  fi
  [[ ! -e "$psql_marker" ]] || fail "${case_name}: destructive psql path ran after safety dump failure"
  grep -Fq "Chronicle could not save a safety copy. The study's data is unchanged." "$output_file" ||
    fail "${case_name}: operator output did not explain the fail-closed stop"
  if /usr/bin/find "$backups_dir" -name 'pre-restore-*.sql.gz' -type f -print -quit | /usr/bin/grep . >/dev/null; then
    fail "${case_name}: partial safety dump was not removed"
  fi
  if /usr/bin/grep -Fq "continuing" "$output_file"; then
    fail "${case_name}: operator output still claims it will continue"
  fi
}

run_unique_safety_dump_case() {
  local case_dir="${RUN_DIR}/unique-safety-dump-$1-$2"
  local backups_dir="${case_dir}/backups"
  local restore_file="${case_dir}/restore.sql.gz"
  local pg_dump_marker="${case_dir}/pg-dump.invoked"
  local psql_marker="${case_dir}/psql.invoked"
  local output_file="${case_dir}/output.log" trusted_sha256
  local victim="${case_dir}/must-not-be-overwritten"
  local legacy_name="${backups_dir}/pre-restore-20260811T120000Z.sql.gz"

  /bin/mkdir -p "$backups_dir"
  /bin/chmod 0700 "$case_dir" "$backups_dir"
  trusted_sha256="$(write_trusted_restore_fixture "$restore_file")"
  printf 'preserve-me\n' >"$victim"
  /bin/ln -s "$victim" "$legacy_name"

  set +e
  PATH="${FIXTURE_BIN}:/usr/bin:/bin" \
    CHRONICLE_RESTORE_ORCHESTRATED=true CHRONICLE_RESTORE_TARGET=123 \
    BACKUPS_DIR="$backups_dir" \
    RESTORE_FILE="$restore_file" \
    CHRONICLE_RESTORE_TRUSTED_SHA256="$trusted_sha256" \
    POSTGRES_PASSWORD="fixture-password" \
    POSTGRES_USER="chronicle" \
    POSTGRES_DB="chronicle" \
    SELFHOST_RESTORE_TEST_PG_DUMP_MARKER="$pg_dump_marker" \
    SELFHOST_RESTORE_TEST_PSQL_MARKER="$psql_marker" \
    SELFHOST_RESTORE_TEST_PG_DUMP_EXIT=0 \
    SELFHOST_RESTORE_TEST_GZIP_PIPE_EXIT=0 \
    CHRONICLE_RESTORE_ROLLBACK=true SELFHOST_RESTORE_TEST_INTERRUPT="$1" SELFHOST_RESTORE_TEST_PSQL_EXIT="$2" \
    "$BASH" "$RESTORE_SCRIPT" >"$output_file" 2>&1
  local result_code=$?
  set -e

  if [[ "$1" != no ]]; then
    local expected=complete
    if [[ "$1" == before-commit ]]; then expected=truncated; fi
    [[ -f "$psql_marker" && "$(<"$psql_marker")" == "$expected" ]] || fail "$1: psql received unexpected SQL"
    [[ -s "$backups_dir/.chronicle-restore-mutation-started" ]] || fail "$1: missing mutation marker"
    if [[ "$2" == 3 ]]; then
      [[ "$result_code" == 47 ]] || fail "$1: SQL error did not report rollback"
    elif [[ "$result_code" != 1 ]] || ! grep -Fq 'outcome is uncertain' "$output_file"; then
      fail "$1: failed SQL producer with psql status $2 must leave the outcome uncertain"
    fi
    return $?
  fi
  [[ "$result_code" == 99 ]] || fail "unique-safety-dump: restore did not stop on the last connection"
  [[ "$(cat "$victim")" == preserve-me ]] ||
    fail "unique-safety-dump: a predictable safety-dump name overwrote an existing target"
  [[ -L "$legacy_name" ]] ||
    fail "unique-safety-dump: existing predictable path was replaced"
  local safety_dump
  safety_dump="$(find "$backups_dir" -name 'pre-restore-*.sql.gz' -type f -print -quit)"
  [[ -n "$safety_dump" && -s "$safety_dump" ]] ||
    fail "unique-safety-dump: no complete safety dump survived the later restore failure"
  local safety_mode
  safety_mode="$(stat -c '%a' "$safety_dump" 2>/dev/null || stat -f '%Lp' "$safety_dump")"
  [[ "$safety_mode" == 600 ]] ||
    fail "unique-safety-dump: safety dump mode is ${safety_mode}, expected 600"
  grep -Fq "The data being replaced is saved in the safety copy" "$output_file" ||
    fail "unique-safety-dump: successful safety dump was not reported"
  if [[ ! -f "$psql_marker" ]] || ! grep -Fq 'A copy of the record of withdrawals is saved in' "$output_file" ||
      ! grep -Fq 'The backup data, the withdrawals and the access rules are in place together.' "$output_file"; then
    fail "unique-safety-dump: guarded queries did not reach the final reporting connection"
  fi
}

run_direct_invocation_case
run_missing_sql_case
run_failure_case "snapshot-target-changed" 0 0 yes
run_failure_case "pg-dump-failure" 42 0
run_failure_case "gzip-failure" 0 43
run_unique_safety_dump_case after-commit 0
run_unique_safety_dump_case after-commit 3
run_unique_safety_dump_case before-commit 0
run_unique_safety_dump_case no 0

echo "PASS: restore fail-closed shell fixture cases"
