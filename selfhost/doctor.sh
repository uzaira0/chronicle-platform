#!/usr/bin/env bash
# Diagnostic checks share the caller's structured doctor rows.

# Returns a secret-free state label for the operator-pinned Play reviewer scope. Inputs are
# delivered over stdin and revalidated in the database container before entering SQL.
reviewer_scope_state() {
  local study_id="$1" participant_id="$2"
  dc exec -T postgres /bin/bash -euc '
    POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-$(cat "${POSTGRES_PASSWORD_FILE:?POSTGRES_PASSWORD is unavailable in the postgres container}")}"
    IFS= read -r study_id
    IFS= read -r participant_id
    uuid_pattern="^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
    participant_pattern="^[a-zA-Z0-9_.-]{1,255}$"
    [[ "$study_id" =~ $uuid_pattern ]]
    [[ "$participant_id" =~ $participant_pattern ]]
    export PGPASSWORD="$POSTGRES_PASSWORD"
    # The values reach the SQL only as psql variables, never spliced into its text (AF-P11).
    exec psql -X -qAt -v ON_ERROR_STOP=1 -v study_id="$study_id" -v participant_id="$participant_id" \
      -h 127.0.0.1 -U "${POSTGRES_USER:-chronicle_owner}" -d "${POSTGRES_DB:-chronicle}" <<'"'"'SQL'"'"'
SELECT CASE
  WHEN NOT EXISTS (
    SELECT 1 FROM studies WHERE study_id = (:'\''study_id'\'')::uuid
  ) THEN '\''missing-study'\''
  WHEN NOT EXISTS (
    SELECT 1 FROM studies
    WHERE study_id = (:'\''study_id'\'')::uuid
      AND lifecycle_status = '\''ACTIVE'\''
      AND CURRENT_TIMESTAMP >= started_at
      AND CURRENT_TIMESTAMP < ended_at
  ) THEN '\''inactive-study'\''
  WHEN NOT EXISTS (
    SELECT 1 FROM study_participants
    WHERE study_id = (:'\''study_id'\'')::uuid
      AND participant_id = :'\''participant_id'\''
  ) THEN '\''missing-participant'\''
  WHEN NOT EXISTS (
    SELECT 1 FROM study_participants
    WHERE study_id = (:'\''study_id'\'')::uuid
      AND participant_id = :'\''participant_id'\''
      AND participation_status = '\''ENROLLED'\''
  ) THEN '\''inactive-participant'\''
  ELSE '\''ok'\''
END;
SQL
  ' <<< "$study_id"$'\n'"$participant_id"
}

# doctor_note ID STATUS SUMMARY ACTION MESSAGE_ID [NAME=VALUE ...]: doctor_add, plus the operator
# message the screen shows for the row (chronicle_ops/doctor_view.py). Both formats prioritize recovery.
doctor_note() {
  local fields="" pair
  for pair in "${@:6}"; do fields="${fields}${fields:+$'\x1e'}${pair}"; done
  doctor_add "$1" "$2" "$3" "$4"
  ((${#DOCTOR_ROWS[@]})) || return 0
  DOCTOR_ROWS[${#DOCTOR_ROWS[@]}-1]+=$'\x1f'"$5"$'\x1f'"$fields"
}

doctor_add_rows() {
  local ident outcome summary action
  while IFS=$'\x1f' read -r ident outcome summary action; do
    doctor_add "$ident" "$outcome" "$summary" "$action"
  done <<<"$1"
}

doctor_check_runtime() {
  if [[ "${CHRONICLE_RECONCILE_ENABLED:-true}" == true ]] && ops_python reconcile stopped; then
    doctor_note reconciliation warn "Periodic reconciliation is paused" "Run ./chronicle up from the active release to resume" \
      doctor.reconciliation.paused
  fi
  local recovery
  if ! recovery="$(ops_python --diagnostic-errors reconcile check 2>&1)"; then
    doctor_note operation-lock warn "An incomplete operation is preserved" "${recovery#error: }" \
      doctor.operation-lock.preserved
  fi

  if docker info >/dev/null 2>&1; then
    doctor_note docker ok "Docker daemon is reachable" "none" doctor.docker.ok
  else
    doctor_note docker fail "Docker daemon is unreachable" "Start Docker, then rerun ./chronicle doctor" doctor.docker.fail
  fi

  if dc config --quiet >/dev/null 2>&1; then
    doctor_note compose ok "Compose configuration renders" "none" doctor.compose.ok
  else
    doctor_note compose fail "Compose configuration does not render" "Run ./chronicle compose config and correct the reported .env or YAML error" \
      doctor.compose.fail
  fi

  # Reconcile starts with --no-recreate, so an unapplied .env or Compose edit is reported here (PR-O13).
  local drift
  if drift="$(ops_python config-drift 2>/dev/null)" && [[ -n "$drift" ]]; then
    doctor_add_rows "$drift"
  else
    doctor_note config-drift warn "Could not compare running services with the configuration" "Run ./chronicle compose config and correct the reported error" \
      doctor.config-drift.unread
  fi

  local public_check
  if public_check="$(ops_python --diagnostic-errors public-check 2>&1)"; then
    doctor_note public-readiness ok "Public HTTPS has dependency-aware readiness" "none" doctor.public-readiness.ok
  else
    doctor_note public-readiness fail "${public_check:-Public HTTPS could not be checked}" "Resolve the reported public HTTPS check and rerun doctor" \
      doctor.public-readiness.fail
  fi
}

doctor_check_reconcile_host() {
  local reason
  reason="$(ops_python reconcile host 2>/dev/null)" || reason="could not check the cron prerequisites"
  [[ -n "$reason" ]] || return 0
  doctor_note reconciliation-host warn "Automatic reconciliation is unavailable: $reason" \
    "Install and enable cron (cron or cronie), then run ./chronicle up; or set CHRONICLE_RECONCILE_ENABLED=false" \
    doctor.reconciliation-host.unavailable
}

doctor_check_host_versions() {
  local rows row_status message
  if rows="$(ops_python host-versions 2>/dev/null)" && [[ -n "$rows" ]]; then
    while IFS=$'\t' read -r row_status message; do
      [[ -n "$row_status" ]] || continue
      if [[ "$row_status" == ok ]]; then
        doctor_note host-versions ok "$message" "none" doctor.host-versions.ok
      else
        doctor_note host-versions warn "$message" "Upgrade Docker or the kernel as described; Chronicle keeps running meanwhile" \
          doctor.host-versions.old
      fi
    done <<<"$rows"
  else
    doctor_note host-versions warn "Could not read the Docker Engine, containerd, runc and kernel versions" "Run docker version and docker info" \
      doctor.host-versions.unread
  fi
}

doctor_check_keys() {
  local result flag
  if ! result="$(ops_python -c 'from chronicle_ops.key_readiness import doctor; raise SystemExit(doctor())' 2>/dev/null)"; then
    IFS=$'\x1f' read -r result flag <<<"$result"
    doctor_note encryption-keys fail "${result:-Could not verify PostgreSQL encryption readiness}" \
      "Keep PostgreSQL running. For a missing keyring, run ./chronicle keys restore-from-backup before any restart. Preserve existing files. Rerun chronicle doctor." \
      doctor.keys.unsafe "severity=$flag"
    return 1
  fi
  if [[ -n "$result" ]]; then
    doctor_note encryption-keys ok "$result" none doctor.keys.ok
  fi
}

doctor_check_database() {
  local service
  for service in postgres backend web; do
    local health summary action message
    health=$(dc ps -a -q "$service" | xargs -r docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' 2>/dev/null) || health=unknown
    if [[ "$health" == 'running healthy' ]]; then
      doctor_note "service-${service}" ok "${service} is healthy" "none" doctor.service.ok "service=${service}"
    else
      action="Run ./chronicle logs ${service}, correct the first error, then run ./chronicle up"
      message=doctor.service.stopped
      if [[ "$health" == running* ]]; then
        health="${health#running }"
        summary="${service} is running (health: ${health:-unknown})"
        message=doctor.service.unhealthy
      elif [[ "$health" == unknown ]]; then
        summary="Could not check ${service} container state"
        action="Check Docker connectivity and rerun doctor"
        message=doctor.service.unread
      else
        summary="${service} is not running (state: ${health:-missing})"
        # No container, so no logs to read: `up` prints why Compose cannot create it.
        [[ -n "$health" ]] || { action="Run ./chronicle up and correct the error Docker Compose prints"; message=doctor.service.missing; }
      fi
      doctor_note "service-${service}" fail "$summary" "$action" "$message" "service=${service}"
    fi
  done

  local privileges_status=0 privileges_message privileges_violation privileges_recovery privileges_retry
  local privileges_contract
  if ! privileges_contract="$(ops_python -c \
    'from chronicle_ops.verify import DATABASE_PRIVILEGES_VIOLATION, DATABASE_PRIVILEGES_RECOVERY, DATABASE_PRIVILEGES_RETRY; print("\x1f".join((str(DATABASE_PRIVILEGES_VIOLATION), DATABASE_PRIVILEGES_RECOVERY, DATABASE_PRIVILEGES_RETRY)))')" || [[ -z "$privileges_contract" ]]; then
    doctor_note database-privileges fail "Could not load database privilege checks" "Repair the installed diagnostic package and rerun doctor" \
      doctor.privileges.broken
    return $?
  fi
  IFS=$'\x1f' read -r privileges_violation privileges_recovery privileges_retry <<<"$privileges_contract"
  privileges_message=$(ops_python database-privileges 2>/dev/null) || privileges_status=$?
  if [[ "$privileges_status" -eq 0 ]]; then
    doctor_note database-privileges ok "$privileges_message" "none" doctor.privileges.ok
  elif [[ "$privileges_status" -eq "$privileges_violation" ]]; then
    doctor_note database-privileges fail "$privileges_message" "$privileges_recovery" doctor.privileges.violation
  else
    doctor_note database-privileges fail "${privileges_message:-Could not check database privileges}" "$privileges_retry" \
      doctor.privileges.unread
  fi
}

doctor_check_reviewer() {
  local running="$1"
  if [[ "${CHRONICLE_REVIEWER_ACCESS_ENABLED:-false}" == true ||
        -n "${CHRONICLE_REVIEWER_STUDY_ID:-}" ||
        -n "${CHRONICLE_REVIEWER_PARTICIPANT_ID:-}" ]]; then
    local reviewer_state="query-failed"
    if [[ "${CHRONICLE_REVIEWER_STUDY_ID:-}" =~ ^[0-9A-Fa-f-]{36}$ &&
          "${CHRONICLE_REVIEWER_PARTICIPANT_ID:-}" =~ ^[a-zA-Z0-9_.-]{1,255}$ ]] &&
       grep -Fxq postgres <<<"$running"; then
      reviewer_state="$(reviewer_scope_state \
        "$CHRONICLE_REVIEWER_STUDY_ID" "$CHRONICLE_REVIEWER_PARTICIPANT_ID" 2>/dev/null || true)"
    fi
    if [[ "$reviewer_state" == ok ]]; then
      doctor_note reviewer-scope ok \
        "Play reviewer study and synthetic participant are active" "none" doctor.reviewer.ok
    else
      doctor_note reviewer-scope fail \
        "Play reviewer scope is unavailable (${reviewer_state:-query-failed})" \
        "Use the dashboard to create/activate the synthetic reviewer study and participant, then rerun ./chronicle doctor" \
        doctor.reviewer.unavailable
    fi
  else
    doctor_note reviewer-scope warn "Play reviewer bootstrap is not configured" \
      "Follow the Play reviewer setup in README.md before submitting the app for review" doctor.reviewer.unset
  fi
}

doctor_check_disk() {
  local rows
  if rows="$(ops_python - <<'PY_DISK'
from chronicle_ops.verify import disk_rows
from chronicle_ops.envfile import read_env
import os
try:
    rows = disk_rows(read_env('.env'), os.environ['CHRONICLE_OPS_STATE'])
except Exception:
    rows = [('disk', 'fail', 'Host filesystem capacity could not be read', 'Check Docker connectivity, then run df -h on the Chronicle state filesystem')]
for row in rows:
    print('\x1f'.join(row))
PY_DISK
)" && [[ -n "$rows" ]]; then
    doctor_add_rows "$rows"
  else
    doctor_note disk fail "Host filesystem capacity could not be read" "Check Docker connectivity, then run df -h on the Chronicle state filesystem" \
      doctor.space.check-failed
  fi
}

doctor_check_backups() {
  if [[ "${COMPOSE_FILE:-}" == *overlays/backups.yml* ]]; then
    # Update and rollback start db-backup without waiting for its first dump
    # (chronicle_ops/services.py UNAWAITED_BY_UPDATE), so its state is reported here.
    local backup_state
    backup_state=$(dc ps -a -q db-backup | xargs -r docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' 2>/dev/null) || backup_state=unknown
    case "$backup_state" in
      'running healthy')
        doctor_note service-db-backup ok "db-backup is healthy: its last dump passed the restore check" "none" doctor.db-backup.ok ;;
      'running starting')
        doctor_note service-db-backup warn "db-backup is taking its first backup since it started" \
          "Nothing to do; rerun ./chronicle doctor later. ./chronicle logs db-backup shows its progress" doctor.db-backup.starting ;;
      '')
        doctor_note service-db-backup fail "db-backup has no container: scheduled backups are not running" \
          "Run ./chronicle up and correct the error Docker Compose prints" doctor.db-backup.missing ;;
      *)
        doctor_note service-db-backup fail "db-backup is ${backup_state}: scheduled backups are not running" \
          "Run ./chronicle logs db-backup, correct the first error, then run ./chronicle up" doctor.db-backup.stopped ;;
    esac

    if [[ "${COMPOSE_FILE:-}" != *overlays/restic.yml* &&
          ( "${CHRONICLE_BACKUP_ENGINE:-}" == restic || -f "$STATE_ROOT/.chronicle-passwords/setup.json" ) ]]; then
      doctor_note backup-passwords warn "Backup password setup is unfinished" "chronicle passwords setup" doctor.passwords.pending
    elif [[ "${CHRONICLE_BACKUP_ENGINE:-}" == restic ]]; then
      local password_row outcome summary flag location folder level found key_status
      for location in 1 2; do
        [[ "$location" == 1 || -n "${CHRONICLE_OPTIONAL_BACKUP_DIR:-}" ]] || continue
        folder="$BACKUPS_HOST_DIR"
        level=fail
        if [[ "$location" == 2 ]]; then
          folder="$CHRONICLE_OPTIONAL_BACKUP_DIR"
          level=warn
        fi
        if ! found="$(ops_python -c 'import sys; from chronicle_ops.storage import optional; print(optional("loose-dump", sys.argv[1]))' "$folder" 2>/dev/null)"; then
          doctor_note "backup-dump-$location" "$level" "Could not check location $location for unencrypted dumps" \
            "Check the backup mount and permissions" doctor.dump.unread "number=$location"
          if [[ "$location" == 2 ]] && ! ops_python -c 'import sys; from chronicle_ops.storage import optional; optional("reachable", sys.argv[1])' "$folder" 2>/dev/null; then
            continue
          fi
        fi
        if [[ "$found" == safety ]]; then
          doctor_note "backup-dump-$location" warn "Owner-only unencrypted update recovery copy at location $location" \
            "Restrict access to the recovery copy" doctor.dump.safety "number=$location"
        elif [[ "$found" == True ]]; then
          doctor_note "backup-dump-$location" fail "Possible unencrypted database dump at location $location" \
            "Restrict access and secure the dump before sharing this folder" doctor.dump.found "number=$location"
        fi
        if password_row="$(ops_python -c 'import sys; from chronicle_ops.backup_setup import COPY, REPOSITORY, doctor; raise SystemExit(doctor(REPOSITORY if sys.argv[1]=="1" else COPY))' "$location")"; then
          IFS=$'\x1f' read -r outcome summary flag <<<"$password_row"
          if [[ "$flag" == conflict ]]; then
            doctor_note "backup-passwords-$location" fail "$summary" "Preserve existing password files and check permissions" \
              doctor.passwords.conflict "summary=$summary" "severity=recovery"
          elif [[ "$flag" == restore ]]; then
            doctor_note "backup-passwords-$location" fail "$summary" "chronicle passwords restore 1" \
              doctor.passwords.restore "summary=$summary" "severity=recovery"
          elif [[ "$outcome" == warn ]]; then
            # Only server copies can warn. Testing a saved password cannot verify those files.
            doctor_note "backup-passwords-$location" warn "$summary" "chronicle doctor" \
              doctor.passwords.server "summary=$summary"
          else
            doctor_note "backup-passwords-$location" "$outcome" "$summary" "chronicle passwords check 1 and chronicle passwords check 2" \
              doctor.passwords "summary=$summary" "severity=$flag"
          fi
          key_status="$(ops_python -c 'import sys; from chronicle_ops.backup_setup import COPY, REPOSITORY, keyring_status; print(keyring_status(REPOSITORY if sys.argv[1]=="1" else COPY))' "$location" 2>/dev/null)" || key_status=unchecked
          if [[ "$key_status" == mismatch ]]; then
            doctor_note "backup-keyring-$location" fail "No matching copy of the active keyring at location $location" \
              "Keep the current encryption key and check the backup destination" verify.restic.key-mismatch "number=$location"
          elif [[ "$key_status" == verified ]]; then
            doctor_note "backup-keyring-$location" ok "Encrypted copy at location $location matches the active keyring" none \
              verify.restic.key-checked "number=$location"
          else
            doctor_note "backup-keyring-$location" "$level" "Could not confirm the active keyring at location $location" \
              "Check db-backup logs and retry after the current backup finishes" verify.restic.key-unchecked "number=$location"
          fi
        else
          doctor_note "backup-passwords-$location" fail "Password entries not checked at location $location" \
            "chronicle logs db-backup" doctor.passwords.unread "number=$location"
        fi
      done
    fi

    if ! ops_python backup-storage >/dev/null 2>&1; then
      doctor_note backup-encryption fail "Backup backing-device encryption is unconfirmed" \
        "Enable storage encryption or record a reviewed BACKUP_STORAGE_ENCRYPTION_WAIVER" doctor.backup-encryption.unconfirmed
    fi

  fi
  # The keyring and host metadata still require disk encryption.
  if ! ops_python database-storage >/dev/null 2>&1; then
    doctor_note database-encryption fail "Database volume backing-device encryption is unconfirmed" \
      "Put the Docker data root on encrypted storage or record a reviewed BACKUP_STORAGE_ENCRYPTION_WAIVER" \
      doctor.data-encryption.unconfirmed
  fi
  local rows
  if rows="$(ops_python - <<'PY_CAPACITY'
from chronicle_ops.verify import capacity_checks
from chronicle_ops.envfile import read_env
import os
try:
    settings = read_env('.env')
    backups = os.environ['CHRONICLE_OPS_BACKUPS']
except Exception:
    raise SystemExit(1)
try:
    rows = capacity_checks(settings, backups)
except Exception:
    rows = []
if not rows:
    rows = [('backup-capacity', 'fail', 'Could not measure database/backup/WAL capacity', 'Inspect PostgreSQL and backing filesystems')]
# Disk placement can still be checked while PostgreSQL is offline.
enabled = 'overlays/backups.yml' in settings.get('COMPOSE_FILE', '') or settings.get('CHRONICLE_BACKUP_DIR')
if enabled or settings.get('CHRONICLE_DATA_DIR'):
    try:
        from chronicle_ops.storage import doctor_disk_rows
        rows += doctor_disk_rows(settings, backups if enabled else None)
    except Exception:
        from chronicle_ops.text import translated
        message = translated(
            'Physical separation of the database and backups could not be verified.',
            'No se pudo confirmar que la base de datos y las copias estén en discos distintos.') if enabled else translated(
            'Could not inspect database storage.', 'No se pudo comprobar el almacenamiento de la base de datos.')
        rows.append(('backup-disk-unknown', 'warn', message, 'chronicle storage'))
for row in rows:
    print('\x1f'.join(row))
PY_CAPACITY
)" && [[ -n "$rows" ]]; then
    doctor_add_rows "$rows"
  else
    doctor_note backup-capacity fail "Could not measure database/backup/WAL capacity" "Inspect PostgreSQL and backing filesystems" \
      doctor.capacity.unread
  fi
}

doctor_check_secrets() {
  local rows
  if rows="$(ops_python - <<'PY_SECRET_AGES'
import os
import subprocess
from chronicle_ops.envfile import read_env, value
from chronicle_ops.verify import secret_age_rows, tde_key_generated_at
settings = read_env('.env')
try:
    tde = tde_key_generated_at() if value(settings, 'ENABLE_ENCRYPTION', 'true') == 'true' else None
except (OSError, ValueError, subprocess.SubprocessError):
    tde = None
for row in secret_age_rows(settings, os.environ['CHRONICLE_OPS_STATE'], tde):
    print('\x1f'.join(row))
PY_SECRET_AGES
)" && [[ -n "$rows" ]]; then
    doctor_add_rows "$rows"
  else
    doctor_note secret-ages warn "Secret generation and rotation dates could not be read" \
      "Check CHRONICLE_SECRET_GENERATED_AT in .env and the receipts in operator-receipts/secret-rotations" \
      doctor.secret-ages.unread
  fi
}

doctor_check_monitoring() {
  if [[ "${COMPOSE_FILE:-}" == *overlays/monitoring.yml* ]]; then
    # Optional monitoring never gates Chronicle, so its services are warnings; the pipeline
    # check below still fails when metrics or logs are not delivered.
    local health monitor_service monitor_state
    if health="$(ops_python monitoring-health 2>/dev/null)" && [[ -n "$health" ]]; then
      while IFS=$'\t' read -r monitor_service monitor_state; do
        [[ -n "$monitor_service" ]] || continue
        if [[ "$monitor_state" == healthy || "$monitor_state" == completed ]]; then
          doctor_note "monitor-${monitor_service}" ok "${monitor_service} is ${monitor_state}" "none" \
            doctor.monitoring.ok "services=${monitor_service}"
        elif [[ "$monitor_state" == "not created" ]]; then
          # No container, so no logs to read: `up` warns with Compose's own error (services.py report).
          doctor_note "monitor-${monitor_service}" warn "${monitor_service} is ${monitor_state}" "Run ./chronicle up and correct the Docker Compose error its warning names" \
            doctor.monitoring.missing "service=${monitor_service}"
        else
          doctor_note "monitor-${monitor_service}" warn "${monitor_service} is ${monitor_state}" "Run ./chronicle logs ${monitor_service}, correct the first error, then ./chronicle compose up -d ${monitor_service}" \
            doctor.monitoring.unhealthy "service=${monitor_service}" "state=${monitor_state}"
        fi
      done <<<"$health"
    else
      doctor_note monitoring-services warn "Could not read monitoring service health" "Run ./chronicle monitoring status" \
        doctor.monitoring.unread
    fi
    local rows
    if rows="$(ops_python - <<'PY_MONITORING'
from chronicle_ops.verify import monitoring_checks
try:
    rows = monitoring_checks()
except Exception:
    rows = [('monitoring-pipeline', 'fail', 'Could not qualify metrics/log delivery', 'Inspect monitoring service logs')]
for row in rows:
    print('\x1f'.join(row))
PY_MONITORING
)" && [[ -n "$rows" ]]; then
      doctor_add_rows "$rows"
    else
      doctor_note monitoring-pipeline fail "Could not qualify metrics/log delivery" "Inspect monitoring service logs" \
        doctor.monitoring-check.fail
    fi
    doctor_check_alerts
    # Where alerts go. With no webhook, the scheduled doctor writes firing alerts to the host's
    # system log (chronicle_ops/alerts.py); with no schedule either, they stay in Grafana only.
    # Never a failure: a failing row here made every reconciliation record a failure (AF-P2).
    local schedule_gap=""
    if [[ "${CHRONICLE_RECONCILE_ENABLED:-true}" != true ]]; then
      schedule_gap="scheduled reconciliation is off"
    else
      schedule_gap="$(ops_python reconcile host 2>/dev/null)" || schedule_gap="the cron prerequisites could not be checked"
    fi
    if [[ -n "${CHRONICLE_ALERT_WEBHOOK_URL:-}" ]]; then
      local also=", and to the host system log"
      [[ -z "$schedule_gap" ]] || also=""
      local route=doctor.alert-route.webhook-and-log
      [[ -z "$schedule_gap" ]] || route=doctor.alert-route.webhook
      doctor_note alert-route ok "Alerts go to the configured webhook${also}" "none" "$route"
    elif [[ -z "$schedule_gap" ]]; then
      doctor_note alert-route ok "Firing alerts go to the host system log every 15 minutes (journalctl -t chronicle, priority crit); no webhook is set" "none" \
        doctor.alert-route.log
    else
      local gap_text="the automatic restart is off, so nothing writes alerts to this computer's system record"
      [[ "$schedule_gap" == "scheduled reconciliation is off" ]] ||
        gap_text="the automatic restart cannot run here, so nothing writes alerts to this computer's system record"
      doctor_note alert-route warn "Alerts reach no one: no CHRONICLE_ALERT_WEBHOOK_URL, and ${schedule_gap}, so nothing writes them to the system log" \
        "Set CHRONICLE_RECONCILE_ENABLED=true in .env, install and enable cron, then run ./chronicle up; or add CHRONICLE_ALERT_WEBHOOK_URL=<your alert receiver's https URL> to .env and run ./chronicle up (docs/MONITORING-RUNBOOK.md, Where alerts go)" \
        doctor.alert-route.nowhere "gap=${gap_text}"
    fi
  else
    doctor_note monitoring warn "Monitoring overlay is disabled" "Run ./chronicle setup to enable it, or add overlays/monitoring.yml as documented" \
      doctor.monitoring.off
  fi
}

# Firing alerts from Grafana (chronicle_ops/alerts.py). The scheduled run (reconcile.sh sets
# CHRONICLE_ALERT_SYSLOG=true) also writes them to the host's system log.
doctor_check_alerts() {
  local rows
  local -a flags=()
  [[ "${CHRONICLE_ALERT_SYSLOG:-}" != true ]] || flags=(--syslog)
  if rows="$(ops_python alerts "${flags[@]}" 2>/dev/null)" && [[ -n "$rows" ]]; then
    doctor_add_rows "$rows"
  else
    doctor_note alerts-firing warn "Could not read alerts from Grafana" "Run ./chronicle monitoring status" doctor.alerts.unread
  fi
}

doctor_render() {
  printf '%s\0' "${DOCTOR_ROWS[@]}" | ops_python -c \
    'import sys; from chronicle_ops.doctor_view import main; main(as_json=sys.argv[1] == "true")' "$1"
}

