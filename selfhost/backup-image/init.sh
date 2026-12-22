#!/usr/bin/env bash
set -Eeo pipefail
trap 'exit 0' TERM INT

rm -f "${BACKUP_SUCCESS_MARKER:?}" "${BACKUP_SUCCESS_MARKER}.first"

# Prevalidate configuration (don't source)
if [ "${VALIDATE_ON_START}" = "TRUE" ]; then
  /env.sh
fi

EXTRA_ARGS=()
# Initial background backup
if [ "${BACKUP_ON_START}" = "TRUE" ]; then
  EXTRA_ARGS=(-i)
fi

# shellcheck source=selfhost/chronicle_ops/clock.sh
source /chronicle_ops/clock.sh

clock_offset() {
  local wall uptime
  wall="$(date +%s)"
  uptime="$(monotonic_seconds)"
  printf '%s\n' "$((wall - uptime))"
}

watch_clock() {
  local baseline="$1" offset delta
  while sleep 60; do
    offset="$(clock_offset)"
    delta=$((offset - baseline))
    if (( delta < -300 || delta > 300 )); then
      echo "Host clock changed by ${delta}s relative to uptime; restarting the backup scheduler after any active dump." >&2
      # go-cron handles TERM by stopping the schedule and waiting for active jobs.
      kill -TERM "$$"
      return $?
    fi
  done
}

baseline="$(clock_offset)"
watch_clock "$baseline" &
scheduler=(/usr/local/bin/go-cron -s "$SCHEDULE" -p "$HEALTHCHECK_PORT" "${EXTRA_ARGS[@]}" -- /backup.sh)
if [[ "${CHRONICLE_BACKUP_ENGINE:-}" == restic && -n "${CHRONICLE_CONSENT_AUTHORITY_DIR:-}" ]]; then
  # Exiting PID 1 kills the independent consent and receipt workers mid-Restic.
  # Stop scheduling, then drain in publisher lock order and hold both until exit.
  drain() {
    trap '' TERM INT
    exec 8<>"${BACKUP_DIR:?}/.backup.lock"
    flock -x 8
    exec 9<>"$BACKUP_DIR/.consent.lock"
    flock -x 9
    exit "$status"
  }
  stop_scheduler() {
    trap '' TERM INT
    kill -TERM "$cron" 2>/dev/null || true
    wait "$cron" || status=$?
    drain
  }
  stopping=false
  trap 'stopping=true' TERM INT
  "${scheduler[@]}" &
  cron=$!
  status=0
  trap 'stop_scheduler' TERM INT
  if [[ "$stopping" == true ]]; then stop_scheduler; fi
  if [[ -n "${CHRONICLE_RECEIPT_SOCKET:-}" ]]; then
    while true; do
      python3 /receipt_authority.py || echo "Receipt authority stopped. Retrying." >&2
      sleep 2
    done &
  fi
  # Poll faster than the five-second enrollment retry. Keep one publisher at a time.
  while sleep 1; do
    timeout --kill-after=5 120 python3 /restic_set.py consent-pending ||
      echo "Consent recovery copy pending. Check the backup authority and PostgreSQL." >&2
  done &
  wait "$cron" || status=$?
  drain
fi
exec "${scheduler[@]}"
