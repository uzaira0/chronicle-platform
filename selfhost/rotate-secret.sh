#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

# Strip inherited secret exports before startup probes or any external command.
SECRET_ENV_KEYS=(
  DASHBOARD_PASSWORD DASHBOARD_PASSWORD_HASH POSTGRES_PASSWORD POSTGRES_APP_PASSWORD JWT_SECRET JWT_SECRET_PREVIOUS METRICS_PASSWORD
  CHRONICLE_INTERNAL_WEB_SECRET GRAFANA_ADMIN_PASSWORD
  CHRONICLE_REVIEWER_ACCESS_SECRET CHRONICLE_ALERT_WEBHOOK_URL
)
for secret_key in "${SECRET_ENV_KEYS[@]}"; do
  export -n "${secret_key?}" 2>/dev/null || true
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROTATION_ARGS=("$@")
OLD_TDE_KEY=""
cd "$SCRIPT_DIR"
source "$SCRIPT_DIR/network-policy.sh"
# shellcheck source=selfhost/chronicle_ops/clock.sh
source "$SCRIPT_DIR/chronicle_ops/clock.sh"

# Every operator message is defined in chronicle_ops/text/rotate.py and shown by the one renderer,
# chronicle_ops/ui.py: Rich on a colour terminal, plain text otherwise. If python3 cannot show a
# message, its id and values are written instead, so a failure is never silent. No value passed here
# is ever a secret.
ui_message() { # [--err] MESSAGE_ID [name=value ...]
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -m chronicle_ops.ui "$@" ||
    printf '%s\n' "$*" >&2
}

fail() {
  local status=1
  if [[ "$1" == --status ]]; then
    status="$2"
    shift 2
  fi
  ui_message --err "$@"
  exit "$status"
}

warn() {
  ui_message --err "$@"
}

log() {
  ui_message "$@"
}

usage() {
  ui_message rotate.usage
}

THIS_COMMAND="chronicle rotate-secret $*"
ENV_FILE="${SCRIPT_DIR}/.env"
RUNBOOK="${SCRIPT_DIR}/docs/SECRET-ROTATION.md"

# Bound the Docker client as well as libpq. Passwords and SQL stay on stdin.
rotation_docker() {
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c '
import subprocess, sys
from chronicle_ops.common import run
try:
    sys.exit(run(["docker", *sys.argv[2:]], timeout=int(sys.argv[1])).returncode)
except subprocess.TimeoutExpired:
    print("Docker did not respond before the rotation timeout", file=sys.stderr)
    sys.exit(124)
' "$@"
}

dc() {
  if [[ "${1:-}" == ps ]]; then
    rotation_docker 15 compose -p "$PROJECT" "$@"
    return $?
  fi
  local anonymous
  anonymous="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
    'import sys; from chronicle_ops.common import before_compose; print(*before_compose(sys.argv[1], sys.argv[2:]))' "$PROJECT" "$@")"
  if [[ -z "$anonymous" ]]; then
    docker compose -p "$PROJECT" "$@"
    # Explicit status: in the EXIT-trap rollback, bash 5.1 makes a bare return give the pre-trap status.
    return $?
  fi
  # This command can remove containers that mount anonymous volumes (one per VOLUME path of the
  # PostgreSQL image that no named volume covers). Compose leaves those volumes, so they are
  # removed after it (chronicle_ops/common.py after_compose). The subshell has its own signal
  # handlers: an interrupt during Compose still stops Compose, and the removal runs before this
  # script's traps do.
  (
    trap : HUP INT TERM
    status=0
    docker compose -p "$PROJECT" "$@" || status=$?
    # From here a signal ends this at once (after_compose_status stops the Docker call it waits
    # for), and the Docker calls together are limited to AFTER_COMPOSE_SECONDS.
    trap - HUP INT TERM
    after=0
    # shellcheck disable=SC2086 # one volume name per word
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
      'import sys; from chronicle_ops.common import after_compose_status; sys.exit(after_compose_status(sys.argv[1], sys.argv[2:]))' "$PROJECT" $anonymous || after=$?
    if (( after > 128 )); then exit "$after"; fi
    if (( after )); then warn rotate.anonymous-volumes-unchecked; fi
    exit "$status"
  )
}

# Core and monitoring service lists come from chronicle_ops/services.py, as for ./chronicle up.
service_roles() {
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" CHRONICLE_OPS_PROJECT="$PROJECT" python3 -m chronicle_ops "$@"
}

database_identity() {
  CHRONICLE_OPS_STATE="$STATE_ROOT" CHRONICLE_OPS_POSTGRES_CONTAINER="$ROTATION_POSTGRES_CONTAINER" \
    service_roles database-identity "$1"
}

confirm() {
  local answer
  [[ "$ASSUME_YES" == true ]] && return 0
  [[ -t 0 ]] || fail rotate.confirm-needs-terminal "runbook=$RUNBOOK" "command=$THIS_COMMAND --yes"
  # The question is a message id from chronicle_ops/text/rotate.py; Enter alone answers no.
  ui_message "$@"
  read -r answer || fail --status "$?" rotate.cancelled
  [[ "$answer" =~ ^[Yy]$ ]] || fail rotate.cancelled
}

# Compose diagnostics can contain settings. Only report the service and failure category.
service_check_failed() {
  local detail="Docker could not check the $1 service"
  [[ "$2" != 124 ]] || detail="Docker did not respond before the rotation timeout for $1"
  fail launcher.status.failed "detail=$detail"
}

service_running() {
  local service="$1" container_id running=false
  container_id="$(dc ps -q "$service" 2>/dev/null)" || service_check_failed "$service" "$?"
  if [[ -n "$container_id" ]]; then
    running="$(rotation_docker 15 inspect -f '{{.State.Running}}' "$container_id" 2>/dev/null)" ||
      service_check_failed "$service" "$?"
  fi
  [[ "$running" == true ]] || fail rotate.service-not-running "service=$service" "command=$THIS_COMMAND"
}

write_phase() {
  local phase="$1"
  python3 - "$ROTATION_DIR" "$phase" <<'PY'
from pathlib import Path
import os
import sys

root = Path(sys.argv[1])
phase = sys.argv[2]
temporary = root / f".phase.{os.getpid()}"
destination = root / "phase"
flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
fd = os.open(temporary, flags, 0o600)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"{phase}\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, destination)
    directory_fd = os.open(root, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
PY
}

sync_transaction_metadata() {
  python3 - "$ROTATION_DIR" <<'PY'
from pathlib import Path
import os
import sys

root = Path(sys.argv[1])
for name in ("old.env", "kind", "action", "owner-pid", "started-at"):
    fd = os.open(root / name, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
directory_fd = os.open(root, os.O_RDONLY)
try:
    os.fsync(directory_fd)
finally:
    os.close(directory_fd)
PY
}

write_tde_recovery_metadata() {
  printf '%s\0%s\0' "$OLD_TDE_KEY" "$NEW_TDE_KEY" | python3 /dev/fd/3 "$ROTATION_DIR" 3<<'PY'
from pathlib import Path
import os
import sys

root = Path(sys.argv[1])
values = sys.stdin.buffer.read().split(b"\0")
if values and values[-1] == b"":
    values.pop()
if len(values) != 2 or any(not value for value in values):
    raise SystemExit("malformed TDE recovery metadata")

for name, value in zip(("old-tde-key", "new-tde-key"), values):
    temporary = root / f".{name}.{os.getpid()}"
    destination = root / name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(value + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass

directory_fd = os.open(root, os.O_RDONLY)
try:
    os.fsync(directory_fd)
finally:
    os.close(directory_fd)
PY
}

# The one supported command that resumes or settles another operation's marker.
recovery_command() {
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
    'import sys; from pathlib import Path; from chronicle_ops.reconcile import recovery_command; print(recovery_command(Path(sys.argv[1])))' "$1"
}

begin_transaction() {
  local kind="$1" action="$2"
  [[ ! -e "$UPGRADE_LOCK_DIR" && ! -L "$UPGRADE_LOCK_DIR" ]] ||
    fail rotate.update-active "lock=$UPGRADE_LOCK_DIR" "recovery=$(recovery_command "$UPGRADE_LOCK_DIR")" "command=$THIS_COMMAND"
  [[ ! -e "$RESTORE_LOCK_DIR" && ! -L "$RESTORE_LOCK_DIR" ]] ||
    fail rotate.restore-active "lock=$RESTORE_LOCK_DIR" "recovery=$(recovery_command "$RESTORE_LOCK_DIR")" "command=$THIS_COMMAND"
  if ! /bin/mkdir "$ROTATION_DIR" 2>/dev/null; then
    fail rotate.rotation-active "folder=$ROTATION_DIR" "runbook=$RUNBOOK"
  fi
  if ! /bin/chmod 0700 "$ROTATION_DIR"; then
    /bin/rmdir "$ROTATION_DIR" 2>/dev/null || true
    fail rotate.protect-failed "folder=$ROTATION_DIR" "command=$THIS_COMMAND"
  fi
  # Close the check-then-mkdir race with the other state-changing operator commands. If a
  # competing lock appeared, this directory is still empty and can be released safely.
  if [[ -e "$UPGRADE_LOCK_DIR" || -L "$UPGRADE_LOCK_DIR" ]]; then
    /bin/rmdir "$ROTATION_DIR" 2>/dev/null || true
    fail rotate.raced-update "command=$THIS_COMMAND"
  fi
  if [[ -e "$RESTORE_LOCK_DIR" || -L "$RESTORE_LOCK_DIR" ]]; then
    /bin/rmdir "$ROTATION_DIR" 2>/dev/null || true
    fail rotate.raced-restore "command=$THIS_COMMAND"
  fi
  /bin/cp .env "${ROTATION_DIR}/old.env"
  /bin/chmod 0600 "${ROTATION_DIR}/old.env"
  printf '%s\n' "$kind" >"${ROTATION_DIR}/kind"
  printf '%s\n' "$action" >"${ROTATION_DIR}/action"
  printf '%s\n' "$$" >"${ROTATION_DIR}/owner-pid"
  printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"${ROTATION_DIR}/started-at"
  /bin/chmod 0600 "${ROTATION_DIR}/kind" "${ROTATION_DIR}/action" \
    "${ROTATION_DIR}/owner-pid" "${ROTATION_DIR}/started-at"
  # The durable phase marker is the recovery commit point. Flush every file it refers to
  # before publishing it so a power loss cannot preserve `prepared` without its metadata.
  sync_transaction_metadata
  write_phase prepared
  TRANSACTION_ACTIVE=true
  ROLLBACK_REQUIRED=true
}

remove_transaction() {
  [[ -d "$ROTATION_DIR" ]] || return 0
  /bin/rm -f -- \
    "${ROTATION_DIR}/old.env" \
    "${ROTATION_DIR}/kind" \
    "${ROTATION_DIR}/action" \
    "${ROTATION_DIR}/phase" \
    "${ROTATION_DIR}/owner-pid" \
    "${ROTATION_DIR}/started-at" \
    "${ROTATION_DIR}/old-tde-key" \
    "${ROTATION_DIR}/new-tde-key"
  local phase_temporary
  for phase_temporary in \
      "${ROTATION_DIR}"/.phase.* \
      "${ROTATION_DIR}"/.old-tde-key.* \
      "${ROTATION_DIR}"/.new-tde-key.*; do
    [[ -e "$phase_temporary" || -L "$phase_temporary" ]] || continue
    /bin/rm -f -- "$phase_temporary"
  done
  /bin/rmdir "$ROTATION_DIR"
  TRANSACTION_ACTIVE=false
}

env_update() {
  (($# >= 2 && $# % 2 == 0)) || fail general.stopped "detail=internal error: env_update needs key/value pairs"
  local detail
  detail="$({
    while (($#)); do
      printf '%s\0%s\0' "$1" "$2"
      shift 2
    done
  } | PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 /dev/fd/3 .env 2>&1 3<<'PY'
from pathlib import Path
import os
import sys
from chronicle_ops.envfile import assignment, quote_env

path = Path(sys.argv[1])
raw = sys.stdin.buffer.read().split(b"\0")
if raw and raw[-1] == b"":
    raw.pop()
if len(raw) % 2:
    raise SystemExit("malformed secret update payload")

allowed = {
    "DASHBOARD_PASSWORD_HASH",
    "POSTGRES_PASSWORD",
    "POSTGRES_APP_PASSWORD",
    "JWT_SECRET",
    "JWT_SECRET_PREVIOUS",
    "JWT_SECRET_PREVIOUS_EXPIRES_AT",
    "METRICS_PASSWORD",
    "CHRONICLE_INTERNAL_WEB_SECRET",
    "CHRONICLE_REVIEWER_ACCESS_ENABLED",
    "CHRONICLE_REVIEWER_ACCESS_SECRET",
    "GRAFANA_ADMIN_PASSWORD",
}
updates = {}
for index in range(0, len(raw), 2):
    try:
        key = raw[index].decode("ascii")
        value = raw[index + 1].decode("utf-8")
    except UnicodeDecodeError:
        raise SystemExit("a setting name or value could not be decoded") from None
    if key not in allowed:
        raise SystemExit(f"unsupported secret key: {key}")
    if key in updates:
        raise SystemExit(f"duplicate secret update: {key}")
    if any(character in value for character in ("\x00", "\n", "\r")):
        raise SystemExit(f"{key} contains a character that cannot be represented safely in .env")
    updates[key] = value

try:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
except UnicodeDecodeError:
    raise SystemExit("the settings file is not UTF-8") from None
for key, value in updates.items():
    encoded = quote_env(value)
    if not encoded.startswith(("'", '"')):
        encoded = "'" + encoded + "'"
    matches = [index for index, line in enumerate(lines)
               if (match := assignment.fullmatch(line.strip())) and match[1] == key]
    if not matches and key in {"JWT_SECRET_PREVIOUS", "JWT_SECRET_PREVIOUS_EXPIRES_AT"}:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"{key}={encoded}\n")
        continue
    if len(matches) != 1:
        raise SystemExit(f"expected exactly one {key} assignment in .env")
    lines[matches[0]] = f"{key}={encoded}\n"
text = "".join(lines)

temporary = path.with_name(f".{path.name}.rotation-{os.getpid()}")
fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
PY
  )" || fail --status "$?" rotate.env-write-failed "file=$ENV_FILE" "detail=$detail"
  /bin/chmod 0600 .env
}

restore_old_env() {
  python3 - .env "${ROTATION_DIR}/old.env" <<'PY'
from pathlib import Path
import os
import sys

destination = Path(sys.argv[1])
source = Path(sys.argv[2])
data = source.read_bytes()
temporary = destination.with_name(f".{destination.name}.rollback-{os.getpid()}")
fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, destination)
    directory_fd = os.open(destination.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
PY
  /bin/chmod 0600 .env
}

# Scheduled repair uses --no-recreate. Replace the stopped job as well as
# its output files so the next repair cannot write the old credentials back.
refresh_credential_job() {
  dc up --no-deps --force-recreate --renew-anon-volumes --exit-code-from "$1" "$1"
}

apply_configuration() {
  if [[ "$APPLY_MODE" == full ]]; then
    local service service_list published
    local -a startup_services=()
    local export_ca=false start_backup=false
    # Only core services gate the rotation; optional monitoring restarts after them and only warns.
    service_list="$(service_roles compose-services core)" || return 1
    while IFS= read -r service; do
      if [[ "$service" == postgres || "$service" == db-init || "$service" == migrate ]]; then continue
      elif [[ "$service" == ca-export ]]; then export_ca=true
      elif [[ "$service" == db-backup ]]; then start_backup=true
      elif [[ -n "$service" ]]; then startup_services+=("$service"); fi
    done <<< "$service_list"
    ((${#startup_services[@]} > 0)) || return 1
    # ALTER ROLE needs no PostgreSQL restart. Keep that verified server while
    # refreshing the mounted password, then check it before starting dependents.
    published="$(env_value_from_file .env POSTGRES_PASSWORD)" || return 1
    verify_rotation_database "$published" || return 1
    refresh_credential_job secrets-init || return 1
    database_identity backup || return 1
    dc up -d --wait --wait-timeout "$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS" --remove-orphans --no-deps "${startup_services[@]}" || return 1
    if [[ "$start_backup" == true ]]; then
      database_identity backup || return 1
      dc up -d --wait --wait-timeout "$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS" --no-deps db-backup || return 1
    fi
    service_roles start-monitoring --no-deps
    if [[ "$export_ca" == true ]]; then dc run --rm --no-deps ca-export || return 1; fi
  else
    ((${#APPLY_SERVICES[@]} > 0)) || fail general.stopped "detail=internal error: no services selected for rotation"
    local -a running_services=()
    local service refresh_monitoring=false
    # The services below are recreated with --no-deps, so rewrite their credential files first.
    database_identity backup || return 1
    refresh_credential_job secrets-init || return 1
    for service in "${APPLY_SERVICES[@]}"; do
      if [[ "$service" == monitoring-config || "$service" == config-guard ]]; then
        refresh_credential_job "$service" || return 1
      else
        running_services+=("$service")
        if [[ "$service" == victoriametrics ]]; then refresh_monitoring=true; fi
      fi
    done
    ((${#running_services[@]} > 0)) || fail general.stopped "detail=internal error: no running services selected for rotation"
    dc up -d --wait --wait-timeout "$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS" \
      --no-deps --force-recreate --renew-anon-volumes "${running_services[@]}" || {
      warn rotate.services-failed
      return 1
    }
    if [[ "$refresh_monitoring" == true ]] && ! wait_for_metrics_target; then
      warn rotate.metrics-target-down "detail=VictoriaMetrics did not report the chronicle-backend target up after credential refresh"
      return 1
    fi
  fi
}

wait_for_metrics_target() {
  local targets deadline now
  now=$(monotonic_seconds) || return 1
  deadline=$((now + SECRET_ROTATION_WAIT_TIMEOUT_SECONDS))
  while (( now < deadline )); do
    if targets="$(dc exec -T grafana wget -T 8 -qO- \
        http://victoriametrics:8428/api/v1/targets 2>/dev/null)" &&
      printf '%s' "$targets" | python3 -c '
import json
import sys

try:
    targets = json.load(sys.stdin).get("data", {}).get("activeTargets", [])
except (ValueError, AttributeError):
    raise SystemExit(1)
raise SystemExit(0 if any(
    target.get("labels", {}).get("job") == "chronicle-backend" and target.get("health") == "up"
    for target in targets if isinstance(target, dict)
) else 1)
'; then
      return 0
    fi
    sleep 1
    now=$(monotonic_seconds) || return 1
  done
  return 1
}

dashboard_login_code() { # password url -> status; password goes as JSON on stdin
  local password="$1" url="$2"
  printf '%s' "$password" |
    python3 -c 'import json,sys; sys.stdout.write(json.dumps({"password": sys.stdin.read()}))' |
    curl -s --cacert "$DASHBOARD_CA" --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 15 \
      -H 'Content-Type: application/json' --data-binary @- "$url"
}

postgres_query() {
  local auth_password="$1" sql="$2" username="${3:-${POSTGRES_USER:-chronicle_owner}}"
  {
    printf '%s\0' "$auth_password"
    # The app login only tests its password. Return the owner probe's actual ID
    # so an identity mismatch can stop recovery without trying another password.
    if [[ "$sql" == 'SELECT system_identifier FROM pg_catalog.pg_control_system();' ||
          "$username" == chronicle_app && "$sql" == 'SELECT 1;' ]]; then
      printf '%s\n' "$sql"
    else
      printf '%s\n' "BEGIN;
DO \$\$ BEGIN
  IF (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) IS DISTINCT FROM '$ROTATION_SYSTEM_ID'
  THEN RAISE EXCEPTION 'rotation database changed'; END IF;
END \$\$;
$sql
COMMIT;"
    fi
  } | rotation_docker 30 exec -i "$ROTATION_POSTGRES_CONTAINER" /bin/bash -euc '
    IFS= read -r -d "" PGPASSWORD
    export PGPASSWORD PGCONNECT_TIMEOUT=5 PGOPTIONS="-c statement_timeout=15000 -c lock_timeout=5000 -c idle_in_transaction_session_timeout=15000"
    exec psql -X -w -qAt -v ON_ERROR_STOP=1 -h 127.0.0.1 \
      -U "$1" -d "${POSTGRES_DB:-chronicle}" -f -
  ' bash "$username"
}

postgres_can_auth() {
  postgres_query "$1" 'SELECT 1;' "${POSTGRES_ROTATION_ROLE:-${POSTGRES_USER:-chronicle_owner}}" 2>/dev/null | grep -x 1 >/dev/null
}

# A committed ALTER may precede both its acknowledgement and secrets-init. Only
# the owner rotation needs to try the two saved passwords instead of the mount.
verify_rotation_database() {
  local expected actual password
  if [[ "${POSTGRES_ROTATION_KEY:-}" != POSTGRES_PASSWORD ]]; then
    database_identity backup
    return $?
  fi
  expected="$(database_identity disk)" || return 1
  [[ "$expected" == "$ROTATION_SYSTEM_ID" ]] || return 1
  [[ "$(rotation_docker 15 inspect -f '{{.State.Health.Status}}' "$ROTATION_POSTGRES_CONTAINER")" == healthy ]] || return 1
  for password in "$@"; do
    if actual="$(postgres_query "$password" 'SELECT system_identifier FROM pg_catalog.pg_control_system();' 2>/dev/null)"; then
      [[ "$actual" == "$expected" ]] && return 0
      warn "the live PostgreSQL cluster differs from the recorded database"
      return 1
    fi
  done
  warn "could not verify PostgreSQL with the saved credentials"
  return 1
}

postgres_alter_password() {
  local auth_password="$1" target_password="$2" escaped
  escaped="${target_password//\'/\'\'}"
  if [[ "${POSTGRES_ROTATION_KEY:-POSTGRES_PASSWORD}" == POSTGRES_APP_PASSWORD ]]; then
    postgres_query "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}" \
      "ALTER ROLE chronicle_app WITH PASSWORD '${escaped}';"
  else
    postgres_query "$auth_password" "ALTER ROLE CURRENT_USER WITH PASSWORD '${escaped}';"
  fi >/dev/null 2>&1 || { warn "PostgreSQL did not acknowledge the password change"; return 1; }
}

tde_state() {
  postgres_query "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}" \
    "SELECT key_name || '|' || provider_name FROM pg_tde_key_info();"
}

tde_set_active_key() {
  local key_name="$1" escaped_key
  escaped_key="${key_name//\'/\'\'}"
  postgres_query "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}" \
    "SELECT pg_advisory_xact_lock(83411, 0);
SELECT pg_tde_set_key_using_database_key_provider('${escaped_key}', 'chronicle_keyring');" \
    >/dev/null
}

verify_tde_encrypted_tables() {
  local counts plain encrypted
  counts="$(postgres_query "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}" "
SELECT
  count(*) FILTER (WHERE a.amname <> 'tde_heap')::text || '|' ||
  count(*) FILTER (WHERE a.amname = 'tde_heap')::text
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_am a ON a.oid = c.relam
WHERE n.nspname = 'public' AND c.relkind = 'r';
")"
  plain="${counts%%|*}"
  encrypted="${counts#*|}"
  [[ "$counts" == *'|'* && "$plain" =~ ^[0-9]+$ && "$encrypted" =~ ^[0-9]+$ ]] ||
    fail rotate.tde-check-failed "detail=could not verify the encrypted-table state after TDE rotation"
  [[ "$plain" -eq 0 && "$encrypted" -gt 0 ]] ||
    fail rotate.tde-check-failed "detail=TDE rotation verification found ${plain} plain and ${encrypted} encrypted public tables"
}

copy_and_verify_live_keyring() {
  local backup_keyring="${CHRONICLE_BACKUP_DIR:-${STATE_ROOT}/backups}/keyring/chronicle-keyring.per" mode digest
  database_identity keyring || fail "could not verify the mounted PostgreSQL keyring"
  digest="$(rotation_docker 30 exec "$ROTATION_POSTGRES_CONTAINER" /bin/bash -euc '
    keyring=/var/lib/postgresql/tde-keyring/chronicle-keyring.per
    [[ -f "$keyring" && ! -L "$keyring" && -s "$keyring" ]]
    exec openssl dgst -sha256 -r "$keyring"
  ')" || fail "could not read the live PostgreSQL keyring digest"
  digest="${digest%% *}"
  [[ "$digest" =~ ^[0-9a-f]{64}$ ]] || fail "invalid live PostgreSQL keyring digest"
  if [[ "${CHRONICLE_BACKUP_ENGINE:-}" == restic ]]; then
    printf '%s\n' "$digest" | dc run --rm --no-deps -T --entrypoint python3 db-backup /restic_set.py keyring-copy ||
      fail "could not verify the encrypted keyring copy"
    return $?
  fi
  printf '%s\n' "$digest" | dc run -T --rm --no-deps db-init --copy-keyring ||
    fail "could not verify the keyring copy before publication"
  [[ -s "$backup_keyring" ]] || fail "the rotated live keyring was not copied into the backup set"
  mode="$(printf '%s\n' "$digest" | PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 /dev/fd/3 "$backup_keyring" 3<<'PY'
from chronicle_ops.dump import file_sha256
from pathlib import Path
import stat
import sys

path = Path(sys.argv[1])
metadata = path.lstat()
if not stat.S_ISREG(metadata.st_mode) or path.is_symlink():
    raise SystemExit("keyring backup is not a regular file")
if file_sha256(path) != sys.stdin.readline().strip():
    raise SystemExit("keyring backup differs from the live PostgreSQL keyring")
print(oct(stat.S_IMODE(metadata.st_mode))[2:])
PY
)"
  [[ "$mode" == 600 ]] || fail rotate.tde-check-failed "detail=the keyring backup $backup_keyring is mode ${mode}, expected 600"
}

take_pre_rotation_backup() {
  if [[ "${CHRONICLE_BACKUP_ENGINE:-}" == restic ]]; then
    local snapshot
    snapshot="$(dc run --rm --no-deps -T --entrypoint python3 db-backup /restic_set.py pre-rotation)" ||
      fail rotate.backup-failed "command=$THIS_COMMAND" "detail=the encrypted pre-rotation backup failed"
    [[ "$snapshot" =~ ^[0-9a-f]{64}$ ]] ||
      fail rotate.backup-failed "command=$THIS_COMMAND" "detail=missing encrypted backup manifest ID"
    RECEIPT_DETAIL="restic_snapshot=$snapshot"
    return $?
  fi
  command -v gzip >/dev/null 2>&1 || fail rotate.backup-failed "command=$THIS_COMMAND" "detail=gzip is required for the pre-rotation backup"
  local directory="${CHRONICLE_BACKUP_DIR:-${STATE_ROOT}/backups}/secret-rotation"
  local timestamp partial final checksum dump
  # Use the upgrade dump's checked catalog and snapshot for pg_dump's separate connection.
  dump="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
    'from chronicle_ops.release import ROLLBACK_DUMP; print(ROLLBACK_DUMP)')" ||
    fail "could not load the SQL backup policy"
  timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
  /bin/mkdir -p "$directory"
  /bin/chmod 0700 "${CHRONICLE_BACKUP_DIR:-${STATE_ROOT}/backups}" "$directory" ||
    fail rotate.backup-folder-private "folder=$directory" "command=$THIS_COMMAND" "detail=chmod 0700 failed on the backup directory ${directory}"
  final="${directory}/chronicle-pre-tde-${timestamp}-$(python3 -c 'import uuid; print(uuid.uuid4().hex)').sql.gz"
  partial="${final}.partial"
  BACKUP_PARTIAL="$partial"
  exec 8>"$partial"
  python3 -c 'import fcntl; fcntl.flock(8, fcntl.LOCK_EX)' || fail rotate.backup-failed "command=$THIS_COMMAND" "detail=could not lock the pre-rotation dump"
  if ! rotation_docker "${BACKUP_VERIFY_TIMEOUT_SECONDS:-3600}" exec "$ROTATION_POSTGRES_CONTAINER" \
      /bin/bash -euc "$dump" chronicle-dump "$ROTATION_SYSTEM_ID" | gzip -9 >&8; then
    /bin/rm -f -- "$partial"
    BACKUP_PARTIAL=""
    fail rotate.backup-failed "command=$THIS_COMMAND" "detail=the pre-rotation SQL dump failed"
  fi
  if [[ ! -s "$partial" ]] || ! gzip -t "$partial"; then
    /bin/rm -f -- "$partial"
    BACKUP_PARTIAL=""
    fail rotate.backup-failed "command=$THIS_COMMAND" "detail=the pre-rotation SQL dump failed gzip verification"
  fi
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -m chronicle_ops.dump \
    --stamp-installed "$partial" "$SCRIPT_DIR" || fail rotate.backup-failed "command=$THIS_COMMAND" "detail=could not stamp the pre-rotation backup"
  /bin/mv "$partial" "$final"
  exec 8>&-
  BACKUP_PARTIAL=""
  /bin/chmod 0600 "$final"
  checksum="$(python3 -c 'import hashlib,sys
h=hashlib.sha256()
with open(sys.argv[1],"rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())' "$final")"
  RECEIPT_DETAIL="backup=${final};sha256=${checksum}"
}

write_receipt() {
  local kind="$1" action="$2" timestamp path
  timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
  /bin/mkdir -p "$RECEIPT_DIR"
  /bin/chmod 0700 "$RECEIPT_DIR"
  path="$(
  ROTATION_RECEIPT_KIND="$kind" \
  ROTATION_RECEIPT_ACTION="$action" \
  ROTATION_RECEIPT_VERSION="${RELEASE_VERSION:-unknown}" \
  ROTATION_RECEIPT_TIMESTAMP="$timestamp" \
  ROTATION_RECEIPT_DETAIL="$RECEIPT_DETAIL" \
    python3 - "$RECEIPT_DIR" <<'PY'
from pathlib import Path
import json
import os
import sys
import uuid

document = {
    "schema_version": 1,
    "status": "completed",
    "secret": os.environ["ROTATION_RECEIPT_KIND"],
    "action": os.environ["ROTATION_RECEIPT_ACTION"],
    "release_version": os.environ["ROTATION_RECEIPT_VERSION"],
    "completed_at_utc": os.environ["ROTATION_RECEIPT_TIMESTAMP"],
}
path = Path(sys.argv[1]) / f"{document['completed_at_utc']}-{document['secret']}-{document['action']}-{uuid.uuid4().hex}.json"
detail = os.environ.get("ROTATION_RECEIPT_DETAIL", "")
if detail:
    document["verification"] = detail
temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
finally:
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
print(path)
PY
  )"
  /bin/chmod 0600 "$path"
  log rotate.receipt "path=$path"
}

complete_transaction() {
  local kind="$1" action="$2"
  write_phase verified
  write_receipt "$kind" "$action"
  ROLLBACK_REQUIRED=false
  remove_transaction
}

verify_tde_rollback() {
  [[ "$(tde_state)" == "${OLD_TDE_KEY}|chronicle_keyring" ]] ||
    fail rotate.tde-not-switched "command=$THIS_COMMAND" "detail=rollback recovery did not reactivate the saved old TDE key"
  copy_and_verify_live_keyring
  verify_tde_encrypted_tables
}

rollback_on_error() {
  local original_status=$?
  trap - EXIT
  if [[ -n "$BACKUP_PARTIAL" ]]; then
    /bin/rm -f -- "$BACKUP_PARTIAL"
    BACKUP_PARTIAL=""
  fi
  if [[ "$original_status" -eq 0 || "$ROLLBACK_REQUIRED" != true || "$TRANSACTION_ACTIVE" != true ]]; then
    exit "$original_status"
  fi

  set +e
  warn rotate.rollback-start
  local rollback_status=0
  verify_rotation_database "$NEW_SECRET" "$OLD_SECRET" || rollback_status=1
  if [[ "$rollback_status" -eq 0 && "$EXTERNAL_CHANGED" == true ]]; then
    case "$ROTATION_KIND" in
      postgres|postgres-app)
        # The ALTER may or may not have committed: reverse it, or confirm it never applied.
        postgres_alter_password "$NEW_SECRET" "$OLD_SECRET" ||
          postgres_can_auth "$OLD_SECRET" || rollback_status=1
        ;;
      grafana)
        # The change may or may not have applied: reverse it, or confirm it never did.
        grafana_change_password "$NEW_SECRET" "$OLD_SECRET" "$GRAFANA_URL" ||
          grafana_can_auth "$OLD_SECRET" || rollback_status=1
        ;;
      tde)
        # Verification can exit via fail. Keep the trap running to report the retained journal.
        (tde_set_active_key "$OLD_TDE_KEY" && verify_tde_rollback) || rollback_status=1
        ;;
    esac
  fi

  if [[ "$rollback_status" -eq 0 && "$ROTATION_KIND" != tde ]]; then
    restore_old_env || rollback_status=1
    if [[ "$rollback_status" -eq 0 ]]; then
      apply_configuration >/dev/null 2>&1 || rollback_status=1
    fi
  fi

  if [[ "$rollback_status" -eq 0 ]]; then
    remove_transaction || rollback_status=1
    warn rotate.rollback-done "command=$THIS_COMMAND"
  fi
  if [[ "$rollback_status" -ne 0 ]]; then
    warn rotate.rollback-incomplete "folder=$ROTATION_DIR" "runbook=$RUNBOOK"
  fi
  exit "$original_status"
}

env_value_from_file() {
  local path="$1" key="$2"
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 - "$path" "$key" <<'PY'
from chronicle_ops.envfile import read_env, value
from chronicle_ops.common import require
from pathlib import Path
import sys

path = Path(sys.argv[1])
key = sys.argv[2]
settings = read_env(path)
require(key in settings, f"expected exactly one {key} assignment in {path}")
decoded = value(settings, key)
if "\x00" in decoded or "\n" in decoded or "\r" in decoded:
    raise SystemExit(f"invalid control character in {key}")
sys.stdout.write(decoded)
PY
}

env_differs_from_saved() {
  local key current_value old_value
  for key in "$@"; do
    current_value="$(env_value_from_file .env "$key")" ||
      fail rotate.env-read-failed "setting=$key" "file=$ENV_FILE" "folder=$ROTATION_DIR"
    old_value="$(env_value_from_file "${ROTATION_DIR}/old.env" "$key")" ||
      fail rotate.env-read-failed "setting=$key" "file=${ROTATION_DIR}/old.env" "folder=$ROTATION_DIR"
    if [[ "$current_value" != "$old_value" ]]; then
      current_value=""; old_value=""
      return 0
    fi
    current_value=""; old_value=""
  done
  return 1
}

check_transaction_files() {
  local detail
  detail="$(python3 - "$ROTATION_DIR" "$@" 2>&1 <<'PY'
from pathlib import Path
import os
import stat
import sys

root = Path(sys.argv[1])
for name in sys.argv[2:]:
    path = root / name
    try:
        metadata = path.lstat()
    except OSError as error:
        raise SystemExit(str(error)) from None
    if path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
        raise SystemExit(f"unsafe rotation transaction file: {path}")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise SystemExit(f"rotation transaction file is not private: {path}")
    if metadata.st_uid != os.geteuid():
        raise SystemExit(f"rotation transaction file has the wrong owner: {path}")
PY
  )" || fail --status "$?" rotate.record-unreadable "folder=$ROTATION_DIR" "detail=$detail"
}

load_transaction() {
  [[ -d "$ROTATION_DIR" && ! -L "$ROTATION_DIR" ]] ||
    fail rotate.no-record "folder=$ROTATION_DIR"
  [[ ! -e "$UPGRADE_LOCK_DIR" && ! -L "$UPGRADE_LOCK_DIR" ]] ||
    fail rotate.update-active "lock=$UPGRADE_LOCK_DIR" "recovery=$(recovery_command "$UPGRADE_LOCK_DIR")" "command=$THIS_COMMAND"
  [[ ! -e "$RESTORE_LOCK_DIR" && ! -L "$RESTORE_LOCK_DIR" ]] ||
    fail rotate.restore-active "lock=$RESTORE_LOCK_DIR" "recovery=$(recovery_command "$RESTORE_LOCK_DIR")" "command=$THIS_COMMAND"

  TRANSACTION_ACTIVE=true
  ROLLBACK_REQUIRED=false
  if [[ ! -e "${ROTATION_DIR}/phase" ]]; then
    TRANSACTION_PREPARED=false
    return 0
  fi

  check_transaction_files old.env kind action phase

  SAVED_ROTATION_KIND="$(<"${ROTATION_DIR}/kind")"
  SAVED_ROTATION_ACTION="$(<"${ROTATION_DIR}/action")"
  SAVED_ROTATION_PHASE="$(<"${ROTATION_DIR}/phase")"
  case "${SAVED_ROTATION_KIND}:${SAVED_ROTATION_ACTION}" in
    dashboard:rotate|jwt:rotate|internal-web:rotate|reviewer:rotate|metrics:rotate|postgres:rotate|postgres-app:rotate|grafana:rotate|tde:rotate) ;;
    *) fail rotate.record-unreadable "folder=$ROTATION_DIR" "detail=rotation transaction kind/action metadata is unsupported" ;;
  esac
  case "$SAVED_ROTATION_PHASE" in
    prepared|env-published|database-updated|grafana-updated|tde-metadata-ready|tde-updated|verified) ;;
    *) fail rotate.record-unreadable "folder=$ROTATION_DIR" "detail=rotation transaction phase metadata is unsupported" ;;
  esac
  if [[ "$SAVED_ROTATION_KIND" == tde && "$SAVED_ROTATION_PHASE" != prepared ]]; then
    check_transaction_files old-tde-key new-tde-key
  fi
  TRANSACTION_PREPARED=true
}

configure_apply() {
  APPLY_MODE=services
  APPLY_SERVICES=()
  case "$1" in
    dashboard) APPLY_SERVICES=(backend web) ;;
    jwt) APPLY_SERVICES=(config-guard backend) ;;
    reviewer) APPLY_SERVICES=(backend) ;;
    metrics)
      APPLY_SERVICES=(backend)
      if [[ "${COMPOSE_FILE:-}" == *overlays/monitoring.yml* ]]; then
        APPLY_SERVICES+=(victoriametrics monitoring-config)
      fi
      ;;
    internal-web) APPLY_SERVICES=(backend web) ;;
    postgres|postgres-app)
      POSTGRES_ROTATION_KEY=POSTGRES_PASSWORD
      POSTGRES_ROTATION_ROLE="${POSTGRES_USER:-chronicle_owner}"
      if [[ "$1" == postgres-app ]]; then
        POSTGRES_ROTATION_KEY=POSTGRES_APP_PASSWORD
        POSTGRES_ROTATION_ROLE=chronicle_app
        APPLY_SERVICES=(backend)
      else
        APPLY_MODE=full
      fi
      ;;
    grafana) APPLY_SERVICES=(grafana monitoring-config) ;;
    tde) ;;
    *) fail general.stopped "detail=internal error: unsupported rotation kind" ;;
  esac
}

ensure_recovery_service_running() {
  local service="$1" container_id deadline now
  container_id="$(dc ps -q "$service" 2>/dev/null)" || service_check_failed "$service" "$?"
  if [[ -z "$container_id" ]]; then
    log rotate.recovery-starting-service "service=$service"
    if [[ "$service" == postgres ]]; then
      [[ "$(database_identity disk)" == "$ROTATION_SYSTEM_ID" ]] ||
        fail "database verification failed before recovery startup"
      PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
        'import sys; from chronicle_ops.database_identity import start_pinned; start_pinned(*sys.argv[1:])' \
        "$ROTATION_POSTGRES_CONTAINER" "$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS" ||
        fail "the verified PostgreSQL container did not start"
      return 0
    else
      dc up -d --no-deps "$service"
    fi
  fi
  now=$(monotonic_seconds)
  deadline=$((now + SECRET_ROTATION_WAIT_TIMEOUT_SECONDS))
  while (( now < deadline )); do
    container_id="$(dc ps -q "$service" 2>/dev/null || true)"
    if [[ -n "$container_id" ]] &&
        [[ "$(rotation_docker 15 inspect -f '{{.State.Running}}' "$container_id" 2>/dev/null || true)" == true ]]; then
      return 0
    fi
    sleep 1
    now=$(monotonic_seconds)
  done
  fail rotate.service-not-started "service=$service" "seconds=$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS" "command=$THIS_COMMAND"
}

complete_recovery() {
  local detail="$1"
  RECEIPT_DETAIL="original_action=${SAVED_ROTATION_ACTION};original_phase=${SAVED_ROTATION_PHASE};${detail}"
  complete_transaction "$SAVED_ROTATION_KIND" "recover-${RECOVERY_DIRECTION}"
  log "rotate.recovered-${RECOVERY_DIRECTION}" "kind=$SAVED_ROTATION_KIND" "detail=$RECEIPT_DETAIL"
}

recover_environment_rotation() {
  local -a keys=()
  configure_apply "$SAVED_ROTATION_KIND"
  case "$SAVED_ROTATION_KIND" in
    dashboard) keys=(DASHBOARD_PASSWORD_HASH) ;;
    jwt) keys=(JWT_SECRET) ;;
    internal-web) keys=(CHRONICLE_INTERNAL_WEB_SECRET) ;;
    reviewer) keys=(CHRONICLE_REVIEWER_ACCESS_ENABLED CHRONICLE_REVIEWER_ACCESS_SECRET) ;;
    metrics) keys=(METRICS_PASSWORD) ;;
    *) fail general.stopped "detail=internal error: not an environment-only rotation" ;;
  esac

  if [[ "$RECOVERY_DIRECTION" == forward ]]; then
    env_differs_from_saved "${keys[@]}" ||
      fail rotate.forward-impossible "kind=$SAVED_ROTATION_KIND"
    apply_configuration
    if [[ "$SAVED_ROTATION_KIND" == dashboard ]]; then
      end_dashboard_sessions
      complete_recovery "web_health=verified;dashboard_auth=operator_check_required"
      warn rotate.dashboard-check-needed
    else
      complete_recovery "service_health=verified;published_configuration=retained"
    fi
  else
    restore_old_env
    apply_configuration
    complete_recovery "service_health=verified;previous_configuration=restored"
  fi
}

recover_postgres_rotation() {
  local current_secret old_secret
  configure_apply "$SAVED_ROTATION_KIND"
  current_secret="$(env_value_from_file .env "$POSTGRES_ROTATION_KEY")" ||
    fail rotate.env-read-failed "setting=$POSTGRES_ROTATION_KEY" "file=$ENV_FILE" "folder=$ROTATION_DIR"
  old_secret="$(env_value_from_file "${ROTATION_DIR}/old.env" "$POSTGRES_ROTATION_KEY")" ||
    fail rotate.env-read-failed "setting=$POSTGRES_ROTATION_KEY" "file=${ROTATION_DIR}/old.env" "folder=$ROTATION_DIR"
  [[ -n "$current_secret" && -n "$old_secret" ]] || fail rotate.env-read-failed "setting=$POSTGRES_ROTATION_KEY" "file=$ENV_FILE" "folder=$ROTATION_DIR" "detail=PostgreSQL recovery found an empty password"
  ensure_recovery_service_running postgres
  verify_rotation_database "$current_secret" "$old_secret" || fail "database verification failed before PostgreSQL recovery"

  if [[ "$RECOVERY_DIRECTION" == forward ]]; then
    [[ "$current_secret" != "$old_secret" ]] ||
      fail rotate.forward-impossible "kind=$SAVED_ROTATION_KIND"
    if postgres_can_auth "$current_secret"; then
      :
    elif postgres_can_auth "$old_secret"; then
      postgres_alter_password "$old_secret" "$current_secret"
    else
      fail rotate.no-password-works "service=postgres" "folder=$ROTATION_DIR"
    fi
    apply_configuration
    postgres_can_auth "$current_secret" || fail rotate.recovery-rejected "service=postgres" "command=$THIS_COMMAND" "detail=PostgreSQL rejected the forward-recovered password"
    complete_recovery "database_auth=verified;compose_stack=healthy;published_configuration=retained"
  else
    if postgres_can_auth "$old_secret"; then
      :
    elif [[ "$current_secret" != "$old_secret" ]] && postgres_can_auth "$current_secret"; then
      postgres_alter_password "$current_secret" "$old_secret"
    else
      fail rotate.no-password-works "service=postgres" "folder=$ROTATION_DIR"
    fi
    restore_old_env
    apply_configuration
    postgres_can_auth "$old_secret" || fail rotate.recovery-rejected "service=postgres" "command=$THIS_COMMAND" "detail=PostgreSQL rejected the restored password"
    complete_recovery "database_auth=verified;compose_stack=healthy;previous_configuration=restored"
  fi
  current_secret=""; old_secret=""
}

create_and_activate_tde_key() {
  local key_name="$1" escaped_key outcome state
  escaped_key="${key_name//\'/\'\'}"
  # Catch only the lock refusal. A later failure, including loss of the COMMIT
  # acknowledgement, must still trigger rollback or leave the recovery journal.
  outcome="$(postgres_query "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}" "
DO \$\$
BEGIN
  BEGIN
    PERFORM pg_advisory_xact_lock(83411, 0);
  EXCEPTION WHEN lock_not_available THEN
    SET LOCAL chronicle.tde_rotation = 'busy';
    RETURN;
  END;
  PERFORM pg_tde_create_key_using_database_key_provider('${escaped_key}', 'chronicle_keyring');
  PERFORM pg_tde_set_key_using_database_key_provider('${escaped_key}', 'chronicle_keyring');
  SET LOCAL chronicle.tde_rotation = 'activated';
END \$\$;
SELECT current_setting('chronicle.tde_rotation');
")" || return 1
  if [[ "$outcome" == busy ]]; then
    if [[ -n "${OLD_TDE_KEY:-}" ]] && state="$(tde_state)" && [[ "$state" == "${OLD_TDE_KEY}|chronicle_keyring" ]]; then
      EXTERNAL_CHANGED=false
    fi
    warn rotate.tde-check-failed "detail=PostgreSQL maintenance lock timeout before key creation"
    return 1
  fi
  [[ "$outcome" == activated ]]
}

recover_tde_rotation() {
  local state provider
  configure_apply "$SAVED_ROTATION_KIND"
  OLD_TDE_KEY="$(<"${ROTATION_DIR}/old-tde-key")"
  NEW_TDE_KEY="$(<"${ROTATION_DIR}/new-tde-key")"
  [[ "$OLD_TDE_KEY" =~ ^[A-Za-z0-9_.-]{1,128}$ ]] || fail rotate.record-unreadable "folder=$ROTATION_DIR" "detail=saved old TDE key name is malformed"
  [[ "$NEW_TDE_KEY" =~ ^[A-Za-z0-9_.-]{1,128}$ ]] || fail rotate.record-unreadable "folder=$ROTATION_DIR" "detail=saved new TDE key name is malformed"
  [[ "$OLD_TDE_KEY" != "$NEW_TDE_KEY" ]] || fail rotate.record-unreadable "folder=$ROTATION_DIR" "detail=saved TDE key names are identical"
  ensure_recovery_service_running postgres
  database_identity keyring || fail "database or keyring verification failed before TDE recovery"
  state="$(tde_state)"
  provider="${state#*|}"
  [[ "$state" == *'|'* && "$provider" == chronicle_keyring ]] ||
    fail rotate.tde-check-failed "detail=could not verify the active chronicle_keyring TDE provider"

  if [[ "$RECOVERY_DIRECTION" == forward ]]; then
    case "${state%%|*}" in
      "$NEW_TDE_KEY") ;;
      "$OLD_TDE_KEY")
        # A prior automatic rollback may have left the new key in the keyring. Adopt it if
        # present; otherwise create and activate it as one database transaction.
        tde_set_active_key "$NEW_TDE_KEY" 2>/dev/null || create_and_activate_tde_key "$NEW_TDE_KEY"
        ;;
      *) fail rotate.tde-key-unknown "folder=$ROTATION_DIR" ;;
    esac
    [[ "$(tde_state)" == "${NEW_TDE_KEY}|chronicle_keyring" ]] ||
      fail rotate.tde-not-switched "command=$THIS_COMMAND" "detail=forward recovery did not activate the saved new TDE key"
    copy_and_verify_live_keyring
    verify_tde_encrypted_tables
    complete_recovery "tde_provider=chronicle_keyring;encrypted_tables=verified;keyring_backup=verified"
  else
    case "${state%%|*}" in
      "$OLD_TDE_KEY") ;;
      "$NEW_TDE_KEY") tde_set_active_key "$OLD_TDE_KEY" ;;
      *) fail rotate.tde-key-unknown "folder=$ROTATION_DIR" ;;
    esac
    verify_tde_rollback
    complete_recovery "tde_provider=chronicle_keyring;encrypted_tables=verified;keyring_backup=verified;previous_key=reactivated"
  fi
  OLD_TDE_KEY=""; NEW_TDE_KEY=""
}

recover_transaction() {
  load_transaction
  if [[ "$TRANSACTION_PREPARED" != true ]]; then
    [[ "$RECOVERY_DIRECTION" == rollback ]] ||
      fail rotate.rollback-only "detail=the crash occurred before transaction preparation completed"
    confirm rotate.confirm-remove-early-record
    remove_transaction
    log rotate.removed-early-record
    return 0
  fi

  if [[ "$SAVED_ROTATION_KIND" == tde && "$SAVED_ROTATION_PHASE" == prepared ]]; then
    [[ "$RECOVERY_DIRECTION" == rollback ]] ||
      fail rotate.rollback-only "detail=TDE key activation had not reached its durable metadata checkpoint"
    confirm rotate.confirm-remove-early-tde-record
    remove_transaction
    log rotate.removed-early-tde-record "detail=removed before its durable key-activation checkpoint"
    return 0
  fi

  confirm rotate.confirm-recover "kind=$SAVED_ROTATION_KIND" "direction=--${RECOVERY_DIRECTION}"
  case "$SAVED_ROTATION_KIND" in
    postgres|postgres-app|tde) ;; # Verified after starting the existing database if needed.
    *) database_identity backup || fail "database verification failed before secret recovery" ;;
  esac
  case "$SAVED_ROTATION_KIND" in
    dashboard|jwt|internal-web|reviewer|metrics) recover_environment_rotation ;;
    postgres|postgres-app) recover_postgres_rotation ;;
    grafana) recover_grafana_rotation ;;
    tde) recover_tde_rotation ;;
    *) fail general.stopped "detail=internal error: unsupported recovery kind" ;;
  esac
}

# The backend refuses every token issued at or before this cutoff (the one restore writes).
# Runs only after the new hash is live, so the old password cannot mint a session behind it.
end_dashboard_sessions() {
  postgres_query "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}" "$(PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH="$SCRIPT_DIR" python3 -c 'from chronicle_ops.dump import SESSION_CUTOFF_SQL; print(SESSION_CUTOFF_SQL)')" \
    >/dev/null || fail rotate.dashboard-sessions-failed "detail=could not end dashboard sessions issued under the old password"
}

rotate_dashboard() {
  case "${COMPOSE_FILE:-}" in
    *mode-*-internal.yml*|*mode-local-https.yml*) ;;
    *) fail rotate.dashboard-not-internal ;;
  esac
  service_running backend
  service_running web
  DASHBOARD_URL="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
    'from chronicle_ops.common import dashboard_origin; from chronicle_ops.envfile import read_env; print(dashboard_origin(read_env(".env")))')"
  [[ "$DASHBOARD_URL" == https://* ]] || fail rotate.dashboard-origin "command=$THIS_COMMAND" "detail=management origin: $DASHBOARD_URL"
  DASHBOARD_CA="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
    'import sys; from chronicle_ops.common import dashboard_ca; print(dashboard_ca(sys.argv[1]))' "$STATE_ROOT/tls")"
  local password confirmation hash image dashboard_unchecked=false
  log rotate.dashboard-prompt
  if [[ -t 0 ]]; then ui_message --err rotate.dashboard-password-first; fi
  read -rs password || fail --status "$?" rotate.dashboard-input-ended "command=$THIS_COMMAND"
  if [[ -t 0 ]]; then ui_message --err rotate.dashboard-password-again; fi
  read -rs confirmation || fail --status "$?" rotate.dashboard-input-ended "command=$THIS_COMMAND"
  [[ "$password" == "$confirmation" ]] || fail rotate.dashboard-mismatch "command=$THIS_COMMAND"
  [[ ${#password} -ge 16 ]] || fail rotate.dashboard-short "command=$THIS_COMMAND"
  image="${CADDY_IMAGE:-}"
  case "$image" in
    ""|__CHRONICLE_*)
      image='caddy:2.10.2-alpine@sha256:4c6e91c6ed0e2fa03efd5b44747b625fec79bc9cd06ac5235a779726618e530d'
      ;;
  esac
  hash="$(printf '%s\n' "$password" | docker run --rm -i --network none --read-only \
    --entrypoint caddy "$image" hash-password | tr -d '\r\n')" ||
    fail --status "$?" rotate.dashboard-hash-failed "command=$THIS_COMMAND" "detail=Caddy hash-password failed"
  [[ "$hash" == \$2* ]] || fail rotate.dashboard-hash-failed "command=$THIS_COMMAND" "detail=Caddy did not return a bcrypt password hash"

  configure_apply dashboard
  OLD_SECRET="${DASHBOARD_PASSWORD_HASH:-}"
  NEW_SECRET="$hash"
  begin_transaction dashboard rotate
  env_update DASHBOARD_PASSWORD_HASH "$hash"
  write_phase env-published
  apply_configuration
  end_dashboard_sessions

  # Check the source ACL before submitting the new password to the app login.
  local code deadline now
  code="$(curl -s --cacert "$DASHBOARD_CA" --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 15 \
    "${DASHBOARD_URL}/chronicle/api/web/study")" ||
    fail --status "$?" rotate.dashboard-unreachable "detail=curl could not reach the dashboard API over HTTPS"
  if [[ "$code" == 403 && "${INTERNAL_BIND:-127.0.0.1}" != 127.* && "${INTERNAL_BIND:-}" != ::1 && "${INTERNAL_BIND:-}" != '[::1]' ]]; then
    RECEIPT_DETAIL="dashboard_source=denied;dashboard_auth=operator_check_required"
    dashboard_unchecked=true
  else
    case "$code" in
      401) ;;
      2??) fail rotate.dashboard-api-open "detail=dashboard API accepted an unauthenticated request (HTTP $code)" ;;
      *) fail rotate.dashboard-unreachable "detail=unexpected response from the dashboard API (HTTP $code)" ;;
    esac
    now=$(monotonic_seconds)
    deadline=$((now + 75))
    while :; do
      code="$(dashboard_login_code "$password" "${DASHBOARD_URL}/chronicle/v3/auth/dashboard-login")" ||
        fail --status "$?" rotate.dashboard-unreachable "detail=curl could not reach the dashboard login over HTTPS"
      [[ "$code" == 429 ]] || break
      now=$(monotonic_seconds)
      (( now < deadline )) || break
      sleep 15
    done
    [[ "$code" == 200 ]] || fail rotate.dashboard-login-failed "command=$THIS_COMMAND" "detail=new dashboard credential did not establish a backend session (HTTP $code)"
    RECEIPT_DETAIL="dashboard_application_session=verified"
  fi
  complete_transaction dashboard rotate
  password=""; confirmation=""; hash=""; NEW_SECRET=""; OLD_SECRET=""
  if [[ "$dashboard_unchecked" == true ]]; then
    log rotate.dashboard-done-unchecked "detail=$RECEIPT_DETAIL; dashboard: $DASHBOARD_URL/chronicle/"
  else
    log rotate.dashboard-done "detail=$RECEIPT_DETAIL"
  fi
}

rotate_jwt() {
  local now expires_at
  service_running backend
  now="$(date +%s)"
  [[ "${DASHBOARD_SESSION_MINUTES:-480}" =~ ^[1-9][0-9]{0,4}$ ]] || fail rotate.jwt-session-minutes "file=$ENV_FILE" "command=$THIS_COMMAND"
  if [[ "$REVOKE_JWT_SESSIONS" == true ]]; then
    confirm rotate.confirm-jwt-revoke
    expires_at=0
  else
    if [[ -n "${JWT_SECRET_PREVIOUS:-}" && "${JWT_SECRET_PREVIOUS_EXPIRES_AT:-0}" =~ ^[0-9]{1,11}$ ]] &&
        (( JWT_SECRET_PREVIOUS_EXPIRES_AT > now )); then
      fail rotate.jwt-overlap "detail=the previous JWT overlap is still active until Unix time $JWT_SECRET_PREVIOUS_EXPIRES_AT"
    fi
    confirm rotate.confirm-jwt-keep
    expires_at=$((now + ${DASHBOARD_SESSION_MINUTES:-480} * 60))
  fi
  configure_apply jwt
  OLD_SECRET="${JWT_SECRET:?JWT_SECRET is not set}"
  # 64 bytes: the HS512 key size.
  NEW_SECRET="$(openssl rand -hex 64)"
  begin_transaction jwt rotate
  if [[ "$REVOKE_JWT_SESSIONS" == true ]]; then
    env_update JWT_SECRET "$NEW_SECRET" JWT_SECRET_PREVIOUS "" JWT_SECRET_PREVIOUS_EXPIRES_AT 0
  else
    env_update JWT_SECRET "$NEW_SECRET" JWT_SECRET_PREVIOUS "$OLD_SECRET" JWT_SECRET_PREVIOUS_EXPIRES_AT "$expires_at"
  fi
  write_phase env-published
  apply_configuration
  RECEIPT_DETAIL="backend_health=verified;previous_key_expires_at=$expires_at"
  complete_transaction jwt rotate
  NEW_SECRET=""; OLD_SECRET=""
  if [[ "$REVOKE_JWT_SESSIONS" == true ]]; then
    log rotate.jwt-done-revoked
  else
    log rotate.jwt-done-kept
  fi
}

rotate_internal_web() {
  service_running backend
  service_running web
  confirm rotate.confirm-internal-web
  configure_apply internal-web
  OLD_SECRET="${CHRONICLE_INTERNAL_WEB_SECRET:?CHRONICLE_INTERNAL_WEB_SECRET is not set}"
  NEW_SECRET="$(openssl rand -hex 32)"
  begin_transaction internal-web rotate
  env_update CHRONICLE_INTERNAL_WEB_SECRET "$NEW_SECRET"
  write_phase env-published
  apply_configuration
  RECEIPT_DETAIL="backend_health=verified;web_health=verified"
  complete_transaction internal-web rotate
  NEW_SECRET=""; OLD_SECRET=""
  log rotate.internal-web-done
}

rotate_reviewer() {
  service_running backend
  service_running postgres
  [[ "${CHRONICLE_REVIEWER_STUDY_ID:-}" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] ||
    fail rotate.reviewer-study-unset "file=$ENV_FILE" "command=$THIS_COMMAND"
  [[ "${CHRONICLE_REVIEWER_PARTICIPANT_ID:-}" =~ ^[a-zA-Z0-9_.-]{1,255}$ ]] ||
    fail rotate.reviewer-participant-unset "file=$ENV_FILE" "command=$THIS_COMMAND"
  local scope_state
  source "$SCRIPT_DIR/doctor.sh"
  scope_state="$(reviewer_scope_state "$CHRONICLE_REVIEWER_STUDY_ID" "$CHRONICLE_REVIEWER_PARTICIPANT_ID")" || fail rotate.reviewer-scope-unchecked "command=$THIS_COMMAND"
  [[ "$scope_state" == ok ]] ||
    fail rotate.reviewer-scope-unavailable "scope=${scope_state:-query-failed}" "command=$THIS_COMMAND"
  confirm rotate.confirm-reviewer
  configure_apply reviewer
  OLD_SECRET="${CHRONICLE_REVIEWER_ACCESS_SECRET:-}"
  NEW_SECRET="$(openssl rand -hex 32)"
  begin_transaction reviewer rotate
  env_update CHRONICLE_REVIEWER_ACCESS_ENABLED true CHRONICLE_REVIEWER_ACCESS_SECRET "$NEW_SECRET"
  write_phase env-published
  apply_configuration
  RECEIPT_DETAIL="backend_health=verified;reviewer_scope=${CHRONICLE_REVIEWER_STUDY_ID}"
  complete_transaction reviewer rotate
  NEW_SECRET=""; OLD_SECRET=""
  log rotate.reviewer-done "file=$ENV_FILE"
}

rotate_metrics() {
  service_running backend
  local monitoring_enabled=false
  configure_apply metrics
  if ((${#APPLY_SERVICES[@]} > 1)); then
    monitoring_enabled=true
    service_running victoriametrics
    service_running grafana
  fi
  if [[ "$monitoring_enabled" == true ]]; then
    confirm rotate.confirm-metrics-monitoring
  else
    confirm rotate.confirm-metrics
  fi
  OLD_SECRET="${METRICS_PASSWORD:?METRICS_PASSWORD is not set}"
  NEW_SECRET="$(openssl rand -hex 32)"
  begin_transaction metrics rotate
  env_update METRICS_PASSWORD "$NEW_SECRET"
  write_phase env-published
  apply_configuration
  RECEIPT_DETAIL="backend_health=verified"
  [[ "$monitoring_enabled" != true ]] || RECEIPT_DETAIL="${RECEIPT_DETAIL};backend_scrape_target=verified"
  complete_transaction metrics rotate
  NEW_SECRET=""; OLD_SECRET=""
  if [[ "$monitoring_enabled" == true ]]; then
    log rotate.metrics-done-monitoring
  else
    log rotate.metrics-done "file=$ENV_FILE"
  fi
}

rotate_postgres() {
  service_running postgres
  service_running backend
  confirm rotate.confirm-postgres "kind=$ROTATION_KIND"
  database_identity backup || fail "database verification failed after confirmation"
  configure_apply "$ROTATION_KIND"
  OLD_SECRET="${!POSTGRES_ROTATION_KEY}"
  postgres_can_auth "$OLD_SECRET" || fail rotate.postgres-auth "kind=$ROTATION_KIND" "command=$THIS_COMMAND"
  NEW_SECRET="$(openssl rand -hex 32)"
  begin_transaction "$ROTATION_KIND" rotate
  env_update "$POSTGRES_ROTATION_KEY" "$NEW_SECRET"
  write_phase env-published
  # As for TDE: a lost acknowledgement can hide a committed ALTER. Mark it begun first so a
  # failure reverses it, or preserves the transaction with NEW_SECRET still in .env.
  EXTERNAL_CHANGED=true
  postgres_alter_password "$OLD_SECRET" "$NEW_SECRET"
  write_phase database-updated
  apply_configuration
  postgres_can_auth "$NEW_SECRET" || fail rotate.postgres-rejected "detail=PostgreSQL rejected the rotated password after restart"
  RECEIPT_DETAIL="database_auth=verified;compose_stack=healthy"
  complete_transaction "$ROTATION_KIND" rotate
  printf -v "$POSTGRES_ROTATION_KEY" '%s' "$NEW_SECRET"
  NEW_SECRET=""; OLD_SECRET=""
  log rotate.postgres-done "kind=$ROTATION_KIND"
}


rotate_tde() {
  [[ "${ENABLE_ENCRYPTION:-true}" == true ]] || fail rotate.tde-off
  [[ "${COMPOSE_FILE:-}" == *overlays/backups.yml* ]] ||
    fail rotate.tde-needs-backups
  service_running postgres
  confirm rotate.confirm-tde
  database_identity keyring || fail "database or keyring verification failed after confirmation"
  begin_transaction tde rotate
  take_pre_rotation_backup
  local state provider
  POSTGRES_PASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is not set}"
  state="$(tde_state)"
  OLD_TDE_KEY="${state%%|*}"
  provider="${state#*|}"
  [[ -n "$OLD_TDE_KEY" && "$state" == *'|'* ]] || fail rotate.tde-check-failed "detail=could not determine the active TDE key"
  [[ "$provider" == chronicle_keyring ]] ||
    fail rotate.tde-check-failed "detail=unexpected TDE provider '$provider' (expected chronicle_keyring)"
  NEW_TDE_KEY="chronicle_key_$(date -u +%Y%m%dT%H%M%SZ)_${RANDOM}"
  # Publish and fsync both candidate names and then a durable phase marker before changing
  # PostgreSQL. Thus `prepared` always means activation was never attempted, while
  # `tde-metadata-ready` is sufficient to recover either side of the database transaction.
  write_tde_recovery_metadata
  write_phase tde-metadata-ready
  # A connection loss can make the result of COMMIT ambiguous to the caller. Mark the
  # external operation as begun before invoking it so the EXIT trap either reactivates the
  # old key or preserves the durable transaction for explicit recovery.
  EXTERNAL_CHANGED=true
  create_and_activate_tde_key "$NEW_TDE_KEY"
  write_phase tde-updated
  state="$(tde_state)"
  [[ "$state" == "${NEW_TDE_KEY}|chronicle_keyring" ]] ||
    fail rotate.tde-check-failed "detail=TDE key verification did not report the newly activated key"
  copy_and_verify_live_keyring
  verify_tde_encrypted_tables
  RECEIPT_DETAIL="${RECEIPT_DETAIL};tde_provider=chronicle_keyring;encrypted_tables=verified;keyring_backup=verified"
  complete_transaction tde rotate
  log rotate.tde-done "detail=$RECEIPT_DETAIL"
}

# Tests source this file for its functions; only a direct run rotates anything.
[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0

ASSUME_YES=false
VALIDATE_ONLY=false
REVOKE_JWT_SESSIONS=false
RECOVERY_DIRECTION=""
POSITIONAL=()
while (($#)); do
  case "$1" in
    --yes) ASSUME_YES=true ;;
    --validate) VALIDATE_ONLY=true ;;
    --revoke-sessions) REVOKE_JWT_SESSIONS=true ;;
    --forward|--rollback)
      [[ -z "$RECOVERY_DIRECTION" ]] || fail rotate.usage-two-directions
      RECOVERY_DIRECTION="${1#--}"
      ;;
    -h|--help) usage; exit 0 ;;
    --*) fail rotate.usage-unknown-option ;;
    *) POSITIONAL+=("$1") ;;
  esac
  shift
done

[[ ${#POSITIONAL[@]} -eq 1 ]] || {
  ui_message --err rotate.usage-one-secret
  exit 2
}
ROTATION_KIND="${POSITIONAL[0]}"
[[ "$REVOKE_JWT_SESSIONS" != true || "$ROTATION_KIND" == jwt ]] || fail rotate.usage-revoke-needs-jwt
ROTATION_ACTION=rotate
if [[ "$ROTATION_KIND" == recover ]]; then
  [[ -n "$RECOVERY_DIRECTION" ]] || fail rotate.usage-recover-needs-direction
  ROTATION_ACTION="$RECOVERY_DIRECTION"
elif [[ -n "$RECOVERY_DIRECTION" ]]; then
  fail rotate.usage-direction-needs-recover
fi

case "$ROTATION_KIND" in
  recover) ROTATION_HANDLER=recover_transaction ;;
  dashboard) ROTATION_HANDLER=rotate_dashboard ;;
  jwt) ROTATION_HANDLER=rotate_jwt ;;
  internal-web) ROTATION_HANDLER=rotate_internal_web ;;
  reviewer) ROTATION_HANDLER=rotate_reviewer ;;
  metrics) ROTATION_HANDLER=rotate_metrics ;;
  postgres|postgres-app) ROTATION_HANDLER=rotate_postgres ;;
  grafana) ROTATION_HANDLER=rotate_grafana ;;
  tde) ROTATION_HANDLER=rotate_tde ;;
  *) fail rotate.usage-unknown-secret ;;
esac

if [[ "$VALIDATE_ONLY" == true ]]; then
  log rotate.validated "kind=$ROTATION_KIND" "action=$ROTATION_ACTION"
  exit 0
fi

for command in docker python3 openssl curl date; do
  command -v "$command" >/dev/null 2>&1 || fail rotate.tool-missing "tool=$command" "command=$THIS_COMMAND"
done
if ! PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c \
    'import os, sys; from chronicle_ops.common import holds_operation_lock; sys.exit(0 if holds_operation_lock(os.environ.get("CHRONICLE_OPS_STATE", ".")) else 1)'; then
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" exec python3 -m chronicle_ops operation-lock -- "$SCRIPT_DIR/rotate-secret.sh" "${ROTATION_ARGS[@]}"
fi
docker compose version >/dev/null 2>&1 || fail rotate.compose-missing "command=$THIS_COMMAND" "detail=docker compose version failed"
[[ -f .env && ! -L .env ]] || fail rotate.env-missing "file=$ENV_FILE" "command=$THIS_COMMAND"
env_mode="$(stat -c '%a' .env 2>/dev/null || stat -f '%Lp' .env 2>/dev/null || true)"
[[ "$env_mode" == 600 ]] ||
  fail rotate.env-mode "file=$ENV_FILE" "mode=${env_mode:-unknown}" "command=$THIS_COMMAND" "detail=chmod 600 $ENV_FILE"

# .env is the deployment authority. Load values for shell decisions without exporting the
# entire secret set into docker, curl, Python, or any other child process.
unset CHRONICLE_BACKUP_DIR CHRONICLE_BACKUP_ENGINE
# shellcheck disable=SC1091
. ./.env
for secret_key in "${SECRET_ENV_KEYS[@]}"; do
  export -n "${secret_key?}" 2>/dev/null || true
done

PROJECT="${COMPOSE_PROJECT_NAME:-chronicle-selfhost}"
STATE_TEXT="${CHRONICLE_STATE_DIR:-.}"
if [[ "$STATE_TEXT" == /* ]]; then
  STATE_ROOT="$STATE_TEXT"
else
  STATE_ROOT="${SCRIPT_DIR}/${STATE_TEXT#./}"
fi
STATE_ROOT="$(python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$STATE_ROOT")"
[[ -d "$STATE_ROOT" ]] || fail rotate.state-missing "folder=$STATE_ROOT"
CHRONICLE_OPS_STATE="$STATE_ROOT" CHRONICLE_OPS_PROJECT="$PROJECT" \
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$SCRIPT_DIR" python3 -m chronicle_ops owner-check ||
  fail "secret rotation must run from the active selfhost directory"
ROTATION_POSTGRES_CONTAINER="$(dc ps --all -q postgres 2>/dev/null)" || service_check_failed postgres "$?"
[[ "$ROTATION_POSTGRES_CONTAINER" =~ ^[0-9a-f]{64}$ ]] || fail "expected one existing PostgreSQL container"
ROTATION_SYSTEM_ID="$(database_identity disk)" || fail "database verification failed before secret rotation"
[[ "$ROTATION_SYSTEM_ID" =~ ^[1-9][0-9]{0,19}$ ]] || fail "invalid PostgreSQL system identifier"
readonly ROTATION_POSTGRES_CONTAINER ROTATION_SYSTEM_ID
if [[ "$ROTATION_KIND" != recover ]]; then
  database_identity backup || fail "database verification failed before secret rotation"
fi
: "${SECRET_ROTATION_WAIT_TIMEOUT_SECONDS:=300}"
[[ "$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] ||
  fail rotate.wait-invalid "file=$ENV_FILE" "command=$THIS_COMMAND" "detail=SECRET_ROTATION_WAIT_TIMEOUT_SECONDS=$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS"
(( SECRET_ROTATION_WAIT_TIMEOUT_SECONDS <= 3600 )) ||
  fail rotate.wait-too-long "file=$ENV_FILE" "command=$THIS_COMMAND" "detail=SECRET_ROTATION_WAIT_TIMEOUT_SECONDS=$SECRET_ROTATION_WAIT_TIMEOUT_SECONDS"

ROTATION_DIR="${STATE_ROOT}/.chronicle-secret-rotation"
UPGRADE_LOCK_DIR="${STATE_ROOT}/.chronicle-upgrade.lock"
RESTORE_LOCK_DIR="${STATE_ROOT}/.chronicle-restore.lock"
RECEIPT_DIR="${STATE_ROOT}/operator-receipts/secret-rotations"
TRANSACTION_ACTIVE=false
ROLLBACK_REQUIRED=false
EXTERNAL_CHANGED=false
APPLY_MODE=services
APPLY_SERVICES=()
OLD_SECRET=""
NEW_SECRET=""
NEW_TDE_KEY=""
RECEIPT_DETAIL=""
BACKUP_PARTIAL=""
SAVED_ROTATION_KIND=""
SAVED_ROTATION_ACTION=""
SAVED_ROTATION_PHASE=""
TRANSACTION_PREPARED=false
GRAFANA_URL=""
DASHBOARD_URL=""
DASHBOARD_CA=""

trap rollback_on_error EXIT
source "$SCRIPT_DIR/rotation-http.sh" 2>/dev/null ||
  fail --status "$?" rotate.module-unreadable "file=$SCRIPT_DIR/rotation-http.sh"
"$ROTATION_HANDLER"
