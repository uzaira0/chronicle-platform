#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
source "${ROOT_DIR}/tests/security/lib/selfhost-fixtures.sh"
CHRONICLE_SCRIPT="${ROOT_DIR}/selfhost/chronicle"
WRITER_SERVICES=""
TARGET_PROJECT=chronicle-selfhost-restore-fixture
TARGET_KEYRING_SHA256=cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
RUN_PARENT="${SELFHOST_RESTORE_ORCHESTRATION_TEST_ROOT:-${ROOT_DIR}/build/operator-test-runs/selfhost-restore-orchestration}"

fail() {
  echo "self-host restore orchestration test failed: $*" >&2
  exit 1
}

[[ "$RUN_PARENT" == /* ]] || fail "test run parent must be absolute"
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    fail "test run parent must not use a system temporary directory"
    ;;
esac
[[ ! -L "$RUN_PARENT" ]] || fail "test run parent must not be a symlink"
bash -n "$CHRONICLE_SCRIPT"

umask 077
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
/bin/chmod 0700 "$RUN_DIR"
trap '/bin/rm -rf -- "$RUN_DIR"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

setup_case() {
  local name="$1"
  CASE_DIR="${RUN_DIR}/${name}"
  SELFHOST_DIR="${CASE_DIR}/selfhost"
  COMMAND_DIR="${CASE_DIR}/commands"
  COMMAND_LOG="${CASE_DIR}/docker.log"
  STOPPED_MARKER="${CASE_DIR}/writers-stopped"
  OUTPUT="${CASE_DIR}/output.log"
  CASE_STOP_EXIT=0
  CASE_INCLUDE_CA_EXPORT=0
  CASE_RESTORE_MUTATES=1
  CASE_RECREATED_ID=123
  CASE_POSTGRES_STOPPED=0
  CASE_FINAL_HEALTH=healthy
  CASE_KEYRING_SHA256="$TARGET_KEYRING_SHA256"
  /bin/mkdir -p "${SELFHOST_DIR}/backups/last" "$COMMAND_DIR"
  copy_selfhost_setup_fixture "$SELFHOST_DIR"
  mkdir -m 700 "$SELFHOST_DIR/.chronicle-database"
  echo 123 > "$SELFHOST_DIR/.chronicle-database/system-id"
  /bin/chmod 0755 "${SELFHOST_DIR}/chronicle"
  CASE_TRUSTED_SHA256="$(write_trusted_restore_fixture "${SELFHOST_DIR}/backups/last/chronicle-latest.sql.gz")"
  cat >"${SELFHOST_DIR}/.env" <<'EOF'
COMPOSE_PROJECT_NAME=chronicle-selfhost-restore-fixture
CHRONICLE_STATE_DIR=.
COMPOSE_FILE=docker-compose.yml:overlays/mode-behind-proxy-internal.yml:overlays/backups.yml
POSTGRES_PASSWORD=fixture-postgres-password
JWT_SECRET=fixture-jwt-secret
METRICS_PASSWORD=fixture-metrics-secret
CHRONICLE_INTERNAL_WEB_SECRET=fixture-internal-secret
DASHBOARD_PASSWORD_HASH='fixture-dashboard-hash'
RESTORE_START_WAIT_TIMEOUT_SECONDS=17
EOF
  /bin/chmod 0600 "${SELFHOST_DIR}/.env"

  /bin/cp "${ROOT_DIR}/tests/security/fixtures/selfhost-restore/commands/docker" "${COMMAND_DIR}/docker"
  /bin/chmod 0755 "${COMMAND_DIR}/docker"
  selfhost_python -c 'import sys; from compose_shim import install_source_git; install_source_git(sys.argv[1])' "$COMMAND_DIR"
  WRITER_SERVICES=$(SELFHOST_RESTORE_ORCHESTRATION_LOG="$COMMAND_LOG" \
    SELFHOST_RESTORE_ORCHESTRATION_STOPPED="$STOPPED_MARKER" \
    "${COMMAND_DIR}/docker" compose --profile restore config --services |
    selfhost_python -c 'import sys; from chronicle_ops.common import application_services; print(" ".join(application_services(sys.stdin.read().splitlines())))')
}

run_restore() {
  local run_exit="${1:-0}" up_exit="${2:-0}"
  shift 2 || true
  if [[ " $* " != *' --recover '* ]]; then set -- "--trusted-sha256=${CASE_TRUSTED_SHA256}" "$@"; fi
  set +e
  (
    cd "$SELFHOST_DIR"
    env \
      "PATH=${COMMAND_DIR}:${PATH}" \
      "SELFHOST_RESTORE_ORCHESTRATION_LOG=${COMMAND_LOG}" \
      "SELFHOST_RESTORE_ORCHESTRATION_STOPPED=${STOPPED_MARKER}" \
      "SELFHOST_RESTORE_ORCHESTRATION_STOP_EXIT=${CASE_STOP_EXIT}" \
      "SELFHOST_RESTORE_ORCHESTRATION_RUN_EXIT=${run_exit}" \
      "SELFHOST_RESTORE_ORCHESTRATION_UP_EXIT=${up_exit}" \
      "SELFHOST_RESTORE_INCLUDE_CA_EXPORT=${CASE_INCLUDE_CA_EXPORT}" \
      "SELFHOST_RESTORE_ORCHESTRATION_MUTATES=${CASE_RESTORE_MUTATES}" \
      "SELFHOST_RESTORE_RECREATED_ID=${CASE_RECREATED_ID}" \
      "SELFHOST_RESTORE_POSTGRES_STOPPED=${CASE_POSTGRES_STOPPED}" \
      "SELFHOST_RESTORE_FINAL_HEALTH=${CASE_FINAL_HEALTH}" \
      "SELFHOST_RESTORE_KEYRING_DIGEST=${CASE_KEYRING_SHA256}" \
      "SELFHOST_RESTORE_ORCHESTRATION_MUTATION_MARKER=${SELFHOST_DIR}/backups/$(selfhost_python -c \
        'from chronicle_ops.dump import RESTORE_MUTATION_MARKER; print(RESTORE_MUTATION_MARKER)')" \
      /bin/bash ./chronicle restore "$@"
  ) >"$OUTPUT" 2>&1
  RESTORE_STATUS=$?
  set -e
}

assert_ordered_success() {
  local stop_line run_line up_line
  stop_line="$(grep -n '^stop:' "$COMMAND_LOG" | sed -n 1p | cut -d: -f1)"
  run_line="$(grep -n '^run:' "$COMMAND_LOG" | sed -n 1p | cut -d: -f1)"
  up_line="$(grep -n '^up:' "$COMMAND_LOG" | sed -n 1p | cut -d: -f1)"
  [[ -n "$stop_line" && -n "$run_line" && -n "$up_line" ]] ||
    fail "success case omitted stop, restore, or startup"
  (( stop_line < run_line && run_line < up_line )) ||
    fail "restore operations ran out of order"
}

setup_case success
CASE_INCLUDE_CA_EXPORT=1
run_restore 0 0 --yes
if [[ "$RESTORE_STATUS" -ne 0 ]]; then
  /bin/cat "$OUTPUT" >&2
  fail "guarded restore success case failed"
fi
assert_ordered_success
awk '/^up:.* postgres$/ {pg=1}
     /^prepared:/ && pg {prepared=substr($0,10)}
     /^started:/ && prepared == substr($0,9) {started=1}
     /^health:starting:/ && started && prepared == substr($0,17) {starting=1}
     /^health:healthy:/ && starting && prepared == substr($0,16) {healthy=1}
     /^identity$/ && healthy {verified=1}
     /^up:.* db-init$/ && verified {initialized=1}
     /^up:.* migrate$/ && initialized {migrated=1}
     /^up:.* backend web$/ && migrated {serving=1}
     /^up:.* db-backup$/ && serving {ok=1}
     END {exit !ok}' "$COMMAND_LOG" || fail "database startup, verification or dependent services ran out of order"
grep -Fq "stop:${WRITER_SERVICES}" "$COMMAND_LOG" ||
  fail "guarded restore did not stop every configured application/backup service"
[[ ! -e "${SELFHOST_DIR}/.chronicle-restore.lock" ]] ||
  fail "successful restore left its ownership lock"
grep -Fxq 'The restore is complete' "$OUTPUT" || fail "success was not reported"
grep -Fxq 'ca-export' "$COMMAND_LOG" || fail "local restore did not run CA export after healthy startup"
! grep -Fq 'CHRONICLE_RESTORE_ROLLBACK=true' "$COMMAND_LOG" ||
  fail "normal restore incorrectly selected prior-binary rollback verification"

setup_case unhealthy-recreation
CASE_FINAL_HEALTH=unhealthy
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "an unhealthy PostgreSQL recreation allowed startup"
grep -q '^health:starting:' "$COMMAND_LOG" && grep -q '^health:unhealthy:' "$COMMAND_LOG" ||
  fail "the recreated database did not go through both health checks"
[[ "$(grep -c '^started:' "$COMMAND_LOG")" -eq 1 && "$(grep -c '^up:' "$COMMAND_LOG")" -eq 1 ]] ||
  fail "an unhealthy database was started twice or allowed dependent services to start"
[[ -f "$STOPPED_MARKER" && "$(cat "$SELFHOST_DIR/.chronicle-restore.lock/phase")" == starting-services ]] ||
  fail "an unhealthy database lost the writer stop or recovery phase"

setup_case replacement
mv "$SELFHOST_DIR/.chronicle-database/system-id" "$CASE_DIR/original-id"
run_restore 0 0 --yes --no-start
[[ "$RESTORE_STATUS" -ne 0 && ! -e "$STOPPED_MARKER" ]] ||
  fail "an unbound database allowed writer shutdown without --replace-database"
[[ ! -e "$SELFHOST_DIR/.chronicle-restore.lock" ]] || fail "failed preflight stranded a restore lock"
replace_review=(--yes --no-start --replace-database "--target-project=$TARGET_PROJECT")
run_restore 0 0 --yes --no-start --replace-database
[[ "$RESTORE_STATUS" -ne 0 && ! -e "$STOPPED_MARKER" ]] || fail "an unspecified replacement target stopped writers"
run_restore 0 0 --yes --no-start --replace-database --target-project=other --target-system-id=123 \
  "--target-keyring-sha256=$TARGET_KEYRING_SHA256"
[[ "$RESTORE_STATUS" -ne 0 && ! -e "$STOPPED_MARKER" ]] || fail "a different replacement project stopped writers"
grep -Fq -- '--target-project' "$OUTPUT" || fail "project mismatch was not explained"
run_restore 0 0 "${replace_review[@]}" --target-system-id=456 "--target-keyring-sha256=$TARGET_KEYRING_SHA256"
[[ "$RESTORE_STATUS" -ne 0 && ! -e "$STOPPED_MARKER" ]] || fail "a different replacement cluster stopped writers"
grep -Fq -- '--target-system-id' "$OUTPUT" || fail "system ID mismatch was not explained"
CASE_KEYRING_SHA256=dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd
run_restore 0 0 "${replace_review[@]}" --target-system-id=123 "--target-keyring-sha256=$TARGET_KEYRING_SHA256"
[[ "$RESTORE_STATUS" -ne 0 && ! -e "$STOPPED_MARKER" ]] || fail "a different keyring stopped writers"
grep -Fq -- '--target-keyring-sha256' "$OUTPUT" || fail "keyring mismatch was not explained"
grep -q '^keyring-digest$' "$COMMAND_LOG" || fail "the keyring digest was never inspected"
CASE_KEYRING_SHA256="$TARGET_KEYRING_SHA256"
run_restore 0 0 "${replace_review[@]}" --target-system-id=123 "--target-keyring-sha256=$TARGET_KEYRING_SHA256"
if [[ "$RESTORE_STATUS" -ne 0 ]]; then
  /bin/cat "$OUTPUT" >&2
  fail "explicit reviewed replacement failed"
fi
[[ "$(cat "$SELFHOST_DIR/.chronicle-database/system-id")" == 123 ]] ||
  fail "reviewed replacement did not enroll its verified database"
! grep -q '^up:' "$COMMAND_LOG" || fail "replacement ignored --no-start"
grep -q '^keyring-provider$' "$COMMAND_LOG" || fail "replacement did not check the live key provider"

empty_replacement() {
  setup_case "$1"
  echo absent >"$STOPPED_MARKER.pg"
  : >"$STOPPED_MARKER.fresh"
  echo 456 >"$SELFHOST_DIR/.chronicle-database/system-id"
}

empty_replacement fresh-startup-failure
CASE_FINAL_HEALTH=unhealthy
run_restore 0 0 "${replace_review[@]}" --target-system-id=empty
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "an unhealthy fresh restore target was accepted"
grep -q '^health:unhealthy:' "$COMMAND_LOG" || fail "fresh replacement never reached the failed health check"
! grep -Eq '^(db-init|run:|up:)' "$COMMAND_LOG" || fail "unhealthy fresh replacement allowed initialization or replay"
[[ "$(cat "$SELFHOST_DIR/.chronicle-database/system-id")" == 456 && -e "$STOPPED_MARKER" ]] ||
  fail "fresh startup failure enrolled the wrong cluster or restarted writers"
selfhost_python - "$SELFHOST_DIR" "$TARGET_PROJECT" "$CASE_TRUSTED_SHA256" <<'PY'
import sys
from chronicle_ops.database_identity import require_restore_fence, restore_reservation
state, project, digest = sys.argv[1:]
require_restore_fence(state, project=project, target='empty', digest=digest)
assert restore_reservation(state), 'fresh startup failure lost the container reservation'
PY

empty_replacement fresh-replacement
run_restore 0 0 "${replace_review[@]}" --target-system-id=empty
if [[ "$RESTORE_STATUS" -ne 0 ]]; then
  /bin/cat "$OUTPUT" >&2
  fail "reviewed replacement into empty storage failed"
fi
awk '/^stop:/ {stopped=1}
     /^created$/ && stopped {created=1}
     /^keyring-empty$/ && created {empty=1}
     /^started:/ && empty {started=1}
     /^health:starting:/ && started {starting=1}
     /^health:healthy:/ && starting {healthy=1}
     /^identity$/ && healthy {verified=1}
     /^db-init$/ && verified {initialized=1}
     /^keyring-digest$/ && initialized {digest=1}
     /^keyring-provider$/ && digest {paired=1}
     /^run:/ && paired {ok=1}
     END {exit !ok}' "$COMMAND_LOG" || fail "fresh replacement did not verify empty storage and startup before restore"
[[ "$(cat "$SELFHOST_DIR/.chronicle-database/system-id")" == 123 &&
   ! -e "$SELFHOST_DIR/.chronicle-database/restore-required" &&
   ! -e "$SELFHOST_DIR/.chronicle-database/restore-reservation" ]] ||
  fail "completed fresh replacement did not enroll and clear its recovery fences"
! grep -q '^up:' "$COMMAND_LOG" || fail "fresh replacement started writers despite --no-start"

setup_case changed-after-recreation
CASE_RECREATED_ID=456
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "restore accepted the wrong recreated PostgreSQL cluster"
grep -q '^up:.* postgres$' "$COMMAND_LOG" || fail "restore did not recreate PostgreSQL"
! grep -q '^up:.* db-backup' "$COMMAND_LOG" || fail "restore restarted backups against the wrong cluster"
[[ -f "$SELFHOST_DIR/.chronicle-restore.lock/database-id" ]] || fail "restore lost its target on verification failure"

setup_case no-start
run_restore 0 0 --yes --no-start
[[ "$RESTORE_STATUS" -eq 0 ]] || fail "--no-start restore failed"
grep -q '^run:' "$COMMAND_LOG" || fail "--no-start omitted the restore"
# --no-start only leaves services stopped; the rollback continuity proof belongs to ./chronicle rollback.
! grep -Fq 'CHRONICLE_RESTORE_ROLLBACK=true' "$COMMAND_LOG" ||
  fail "--no-start selected prior-binary rollback verification"
! grep -q '^up:' "$COMMAND_LOG" || fail "--no-start restarted the application"
[[ ! -e "${SELFHOST_DIR}/.chronicle-restore.lock" ]] ||
  fail "successful --no-start restore left its ownership lock"
grep -Fxq 'The restore is complete. Chronicle stays stopped' "$OUTPUT" ||
  fail "--no-start output did not describe the resulting state"

# Only ./chronicle rollback asks restore.sh for the prior-binary continuity proof. Drive the Rollback
# step itself (its constructor needs two installed releases) against the same Compose stub.
setup_case rollback-proof
set +e
(
  cd "$SELFHOST_DIR"
  export "PATH=${COMMAND_DIR}:${PATH}" \
    "SELFHOST_RESTORE_ORCHESTRATION_LOG=${COMMAND_LOG}" \
    "SELFHOST_RESTORE_ORCHESTRATION_STOPPED=${STOPPED_MARKER}" \
    SELFHOST_RESTORE_RECREATED_ID=123 SELFHOST_RESTORE_POSTGRES_STOPPED=0 \
    "SELFHOST_RESTORE_ORCHESTRATION_MUTATION_MARKER=${SELFHOST_DIR}/backups/$(selfhost_python -c \
      'from chronicle_ops.dump import RESTORE_MUTATION_MARKER; print(RESTORE_MUTATION_MARKER)')" \
    CHRONICLE_OPS_PROJECT=chronicle-selfhost-restore-fixture "CHRONICLE_OPS_STATE=${SELFHOST_DIR}" \
    "CHRONICLE_OPS_BACKUPS=${SELFHOST_DIR}/backups" RESTORE_START_WAIT_TIMEOUT_SECONDS=17
  selfhost_python -c '
import sys
from pathlib import Path
from chronicle_ops.reconcile import UPGRADE_LOCK
from chronicle_ops.restore import Rollback
step = Rollback.__new__(Rollback)
step.state = step.current = Path.cwd()
from chronicle_ops.envfile import read_env
step.current_settings = read_env(step.current / ".env")
step.previous, step.assume_yes = Path.cwd() / "previous", True
step.marker = step.state / UPGRADE_LOCK
step.marker.mkdir()
step.record = dict(dump="/backups/last/chronicle-latest.sql.gz", sha256=sys.argv[1],
                   owner=str(step.current), previous_database_id="123")
step.save("rollback-restore")
step.restore_dump()
assert step.record["restored_database_id"] == "123"
' "$CASE_TRUSTED_SHA256"
) >"$OUTPUT" 2>&1
RESTORE_STATUS=$?
set -e
if [[ "$RESTORE_STATUS" -ne 0 ]]; then
  /bin/cat "$OUTPUT" >&2
  fail "rollback restore step failed"
fi
grep '^run:' "$COMMAND_LOG" | grep -F ' -e CHRONICLE_RESTORE_ROLLBACK=true ' >/dev/null ||
  fail "rollback did not ask restore.sh for the prior-binary continuity proof"
! grep -q '^up:' "$COMMAND_LOG" || fail "rollback restore started the application before the previous release took over"
! grep -Fq 'Start Chronicle when you are ready' "$OUTPUT" ||
  fail "rollback restore told the operator to start Chronicle before the previous release took over"

setup_case no-start-restore-failure
run_restore 45 0 --yes --no-start
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "failed --no-start restore returned success"
! grep -q '^up:' "$COMMAND_LOG" || fail "failed --no-start restore restarted the application"
[[ "$(cat "${SELFHOST_DIR}/.chronicle-restore.lock/phase")" == restoring ]] ||
  fail "failed --no-start restore did not preserve its destructive phase"

setup_case stop-failure
CASE_STOP_EXIT=44
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "partial service-stop failure returned success"
grep -Fq "stop:${WRITER_SERVICES}" "$COMMAND_LOG" ||
  fail "partial service-stop failure did not exercise the stop command"
! grep -q '^run:' "$COMMAND_LOG" || fail "restore ran after the service-stop command failed"
grep -Eq 'up -d --wait --wait-timeout ([1-9]|1[0-7]) --no-deps backend web' "$COMMAND_LOG" ||
  fail "partial service-stop failure did not restart writers"
grep -Eq 'up -d --wait --wait-timeout ([1-9]|1[0-7]) --no-deps db-backup' "$COMMAND_LOG" ||
  fail "pre-restore failure did not restart the services that were previously running"
[[ ! -e "${SELFHOST_DIR}/.chronicle-restore.lock" ]] ||
  fail "pre-restore stop failure left a destructive-operation lock"
grep -Fq 'The parts that were running before the restore are running again.' "$OUTPUT" ||
  fail "pre-restore stop failure did not report service recovery"

setup_case stopped-postgres
CASE_STOP_EXIT=44
CASE_POSTGRES_STOPPED=1
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "stopped PostgreSQL allowed a compensating restart"
! grep -q '^up:' "$COMMAND_LOG" || fail "stopped PostgreSQL allowed a backup restart"
[[ -f "$SELFHOST_DIR/.chronicle-restore.lock/phase" ]] || fail "refused compensation lost its lock"

setup_case changed-backup
CASE_RESTORE_MUTATES=0
rejected_status="$(selfhost_python -c 'from chronicle_ops.dump import EXIT_REJECTED_BEFORE_MUTATION; print(EXIT_REJECTED_BEFORE_MUTATION)')"
run_restore "$rejected_status" 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "changed backup rejection returned success"
assert_ordered_success
grep -Eq 'up -d --wait --wait-timeout ([1-9]|1[0-7]) --no-deps backend web' "$COMMAND_LOG" ||
  fail "changed backup rejection did not restart writers"
grep -Eq 'up -d --wait --wait-timeout ([1-9]|1[0-7]) --no-deps db-backup' "$COMMAND_LOG" ||
  fail "changed backup rejection did not restart the previously running services"
[[ ! -e "$STOPPED_MARKER" ]] || fail "changed backup rejection left services stopped"
[[ ! -e "${SELFHOST_DIR}/.chronicle-restore.lock" ]] ||
  fail "changed backup rejection left a destructive-operation lock"
grep -Fxq 'The restore stopped before the restore changed anything' "$OUTPUT" ||
  fail "changed backup rejection omitted the mutation boundary"
grep -Fq 'The parts that were running before the restore are running again.' "$OUTPUT" ||
  fail "changed backup rejection omitted the service restart result"

setup_case rolled-back-transaction
rollback_status="$(selfhost_python -c \
  'from chronicle_ops.dump import EXIT_RESTORE_TRANSACTION_ROLLED_BACK; print(EXIT_RESTORE_TRANSACTION_ROLLED_BACK)')"
run_restore "$rollback_status" 0 --yes --no-start
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "rolled-back restore returned success"
assert_ordered_success
awk '/^up:up --no-deps --exit-code-from migrate migrate$/ {replayed=1}
     /^up:.* backend web$/ {if (!replayed) exit 1; serving=1}
     END {if (!serving) exit 1}' "$COMMAND_LOG" || fail "rolled-back restore did not replay continuity before writers"
[[ ! -e "$STOPPED_MARKER" ]] || fail "rolled-back restore left the preserved live deployment stopped"
[[ ! -e "${SELFHOST_DIR}/.chronicle-restore.lock" ]] || fail "rolled-back restore retained its mutation lock"
grep -Fxq "The backup could not be applied, so Chronicle kept the study's data as before" "$OUTPUT" ||
  fail "rolled-back restore omitted its preservation result"

setup_case restore-failure
run_restore 42 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "failed restore returned success"
grep -q '^stop:' "$COMMAND_LOG" || fail "failed restore did not stop writers"
grep -q '^run:' "$COMMAND_LOG" || fail "restore failure fixture was not exercised"
! grep -q '^up:' "$COMMAND_LOG" || fail "failed restore restarted the application"
[[ "$(cat "${SELFHOST_DIR}/.chronicle-restore.lock/phase")" == restoring ]] ||
  fail "failed restore did not preserve its destructive phase"
grep -Fxq 'Do not start Chronicle until the interrupted restore is settled' "$OUTPUT" ||
  fail "failed restore did not explain its fail-closed state"

# The lock is a durable containment boundary, not just an instruction in the failed
# process's stderr. The ordinary startup command must refuse before it reaches Compose,
# including after the original restore process has exited.
restore_log_lines="$(wc -l <"$COMMAND_LOG" | tr -d '[:space:]')"
set +e
(
  cd "$SELFHOST_DIR"
  env \
    "PATH=${COMMAND_DIR}:${PATH}" \
    "SELFHOST_RESTORE_ORCHESTRATION_LOG=${COMMAND_LOG}" \
    "SELFHOST_RESTORE_ORCHESTRATION_STOPPED=${STOPPED_MARKER}" \
    /bin/bash ./chronicle up
) >"${CASE_DIR}/blocked-up.log" 2>&1
blocked_up_status=$?
set -e
[[ "$blocked_up_status" -ne 0 ]] || fail "ordinary startup ignored an incomplete restore lock"
grep -Fq 'incomplete operation at ' \
  "${CASE_DIR}/blocked-up.log" || fail "blocked startup did not explain the restore interlock"
grep -Fq '.chronicle-restore.lock' "${CASE_DIR}/blocked-up.log" || fail "blocked startup omitted the recovery path"
[[ "$(wc -l <"$COMMAND_LOG" | tr -d '[:space:]')" == "$restore_log_lines" ]] ||
  fail "blocked startup reached Docker Compose despite the incomplete restore lock"

setup_case startup-failure
run_restore 0 43 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "post-restore startup failure returned success"
[[ "$(grep -c '^stop:' "$COMMAND_LOG")" -eq 2 ]] ||
  fail "startup failure did not stop application services again"
[[ "$(cat "${SELFHOST_DIR}/.chronicle-restore.lock/phase")" == starting-services ]] ||
  fail "startup failure did not preserve its recovery phase"
grep -Fq "The study's data is restored, but Chronicle did not become ready" "$OUTPUT" ||
  fail "startup failure was not explained"
[[ "$(cat "$STOPPED_MARKER.pg")" == created ]] || fail "a prepared container was already running"
run_restore 0 0 --yes --recover --no-start
if [[ "$RESTORE_STATUS" -ne 0 ]]; then
  /bin/cat "$OUTPUT" >&2
  fail "guarded database-only startup failed during recovery"
fi
[[ "$(cat "$STOPPED_MARKER.pg")" == running && "$(grep -c '^started:' "$COMMAND_LOG")" -eq 1 ]] ||
  fail "recovery did not start only the verified database"
grep -q '^catalog-gate$' "$COMMAND_LOG" || fail "recovery skipped live catalog verification"
[[ "$(grep -c '^run:' "$COMMAND_LOG")" -eq 1 && "$(grep -c '^up:' "$COMMAND_LOG")" -eq 1 ]] ||
  fail "recovery replayed the committed dump or started application services"

setup_case upgrade-interlock
/bin/mkdir "${SELFHOST_DIR}/.chronicle-upgrade.lock"
printf '{}\n' >"${SELFHOST_DIR}/.chronicle-upgrade.lock/recovery.json"
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "restore ignored an upgrade lock"
[[ ! -e "$COMMAND_LOG" ]] || ! grep -Eq '^(stop|run|up):' "$COMMAND_LOG" ||
  fail "restore changed services despite an upgrade lock"
grep -Fxq 'Chronicle cannot restore while an update is unfinished' "$OUTPUT" ||
  fail "upgrade interlock was not explained"

setup_case rotation-interlock
/bin/mkdir "${SELFHOST_DIR}/.chronicle-secret-rotation"
printf 'prepared\n' >"${SELFHOST_DIR}/.chronicle-secret-rotation/phase"
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "restore ignored a secret-rotation lock"
[[ ! -e "$COMMAND_LOG" ]] || ! grep -Eq '^(stop|run|up):' "$COMMAND_LOG" ||
  fail "restore changed services despite a secret-rotation lock"
grep -Fxq 'Chronicle cannot restore while a secret change is unfinished' "$OUTPUT" ||
  fail "secret-rotation interlock was not explained"

setup_case dangling-lock-interlock
/bin/ln -s missing-operation-owner "${SELFHOST_DIR}/.chronicle-upgrade.lock"
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "restore ignored a dangling operation-lock symlink"
[[ ! -e "$COMMAND_LOG" ]] || ! grep -Eq '^(stop|run|up):' "$COMMAND_LOG" ||
  fail "restore changed services despite a dangling operation lock"

setup_case existing-restore-lock
/bin/mkdir "${SELFHOST_DIR}/.chronicle-restore.lock"
printf 'prepared\n' >"${SELFHOST_DIR}/.chronicle-restore.lock/phase"
run_restore 0 0 --yes
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "restore ignored an existing restore lock"
grep -Fxq 'Another restore is running or did not finish' "$OUTPUT" ||
  fail "existing restore lock was not explained"

setup_case escaped-path
printf 'outside restore payload\n' | gzip -c >"${SELFHOST_DIR}/outside.sql.gz"
/bin/ln -s ../../outside.sql.gz "${SELFHOST_DIR}/backups/last/escaped.sql.gz"
run_restore 0 0 --yes /backups/last/escaped.sql.gz
[[ "$RESTORE_STATUS" -ne 0 ]] || fail "restore accepted a dump resolving outside backups"
[[ ! -e "$COMMAND_LOG" ]] || fail "unsafe path reached Docker Compose"
grep -Fxq 'Chronicle cannot use the backup file /backups/last/escaped.sql.gz' "$OUTPUT" ||
  fail "unsafe restore path was not explained"

echo "PASS: restore orchestration fixture cases"
