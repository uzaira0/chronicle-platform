#!/usr/bin/env bash
set -Eeo pipefail

rm -f "${BACKUP_SUCCESS_MARKER:?}"

# Prevalidate configuration (don't source)
if [ "${VALIDATE_ON_START}" = "TRUE" ]; then
  /env.sh
fi

EXTRA_ARGS=""
# Initial background backup
if [ "${BACKUP_ON_START}" = "TRUE" ]; then
  EXTRA_ARGS="-i"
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

# Once exec replaces this shell, $$ names go-cron. The container restart policy
# rearms its schedule at corrected UTC and BACKUP_ON_START takes a verified dump.
baseline="$(clock_offset)"
watch_clock "$baseline" &
exec /usr/local/bin/go-cron -s "$SCHEDULE" -p "$HEALTHCHECK_PORT" $EXTRA_ARGS -- /backup.sh
