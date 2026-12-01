#!/usr/bin/env bash
set -Eeo pipefail
# A failed run must not leave an earlier run's success marker reporting healthy.
trap '[[ $? -eq 0 ]] || rm -f "${BACKUP_SUCCESS_MARKER:?}"' EXIT
# Hold the whole publication transaction, including retention, tier links and health publication.
# The only competitor is go-cron overlapping its own run (manual `./chronicle backup` also starts
# through go-cron). The holder publishes and reports this slot's outcome; a non-zero exit here would
# make go-cron serve 503 until the holder finishes, so step aside successfully and change nothing.
exec 8<>"${BACKUP_DIR:?}/.backup.lock"
if ! flock -n 8; then
  trap - EXIT
  echo 'Backup skipped: another backup run is still publishing' >&2
  exit 0
fi

HOOKS_DIR="/hooks"
if [ -d "${HOOKS_DIR}" ]; then
  on_error(){
    run-parts -a "error" "${HOOKS_DIR}"
  }
  trap 'on_error' ERR
fi

source "$(dirname "$0")/env.sh"

#Initialize dirs
mkdir -p "${BACKUP_DIR}/last/" "${BACKUP_DIR}/daily/" "${BACKUP_DIR}/weekly/" "${BACKUP_DIR}/monthly/"

# Serialize the clock sample with backup publication. A dubious clock must still allow a new dump.
prune_time() {
  local sample
  sample=$(python3 -c 'import sys; from chronicle_ops.dump import retention_time; print(*(retention_time(sys.argv[1]) or ()))' "$BACKUP_DIR")
  read -r retention_time elapsed suffix <<< "$sample"
}
prune_time
# Prune every database before admitting a new dump.
all_databases_recoverable=true
for DB in ${POSTGRES_DBS}; do
  [[ -n "$retention_time" ]] || { all_databases_recoverable=false; continue; }
  # Reclaim expired history before the space-gated dump. Keep every hardlink to the
  # verified recovery point even when its normal retention has elapsed.
  recoverable=$(python3 - "$BACKUP_DIR" "$DB" "$BACKUP_SUFFIX" "$retention_time" "$elapsed" \
      "$KEEP_MINS" "$KEEP_DAYS" "$KEEP_WEEKS" "$KEEP_MONTHS" <<'PY_KEEP'
import os
from pathlib import Path
import stat
import sys
from chronicle_ops.dump import scheduled_backup_pattern, verified_backup
root, database, suffix, now, elapsed, *limits = sys.argv[1:]
try:
    protected = verified_backup(root, database, "", require_fresh=False).path.stat()
except (OSError, ValueError, KeyError, TypeError) as error:
    print(f"Deferring pruning for {database} until a restore-verified backup is available: {error}", file=sys.stderr)
    print("false")
else:
    for tier, unit, limit in zip(("last", "daily", "weekly", "monthly"), (60, 86400, 86400, 86400), limits):
        if limit == "all":
            continue
        # find -mtime/-mmin +N expired after N+1 whole units. Use the checked
        # sample even if the host clock changes while validating the previous dump.
        required = (int(limit) + 1) * unit
        if 0 <= float(elapsed) < required:
            continue
        cutoff = float(now) - required
        owned = scheduled_backup_pattern(database, tier, suffix)
        for path in (Path(root) / tier).iterdir():
            if not owned.fullmatch(path.name):
                continue
            try:
                entry = path.lstat()
                if stat.S_ISREG(entry.st_mode) and entry.st_mtime <= cutoff and not os.path.samestat(entry, protected):
                    path.unlink()
                    print(f"Pruned expired {tier} backup {path}", file=sys.stderr)
            except FileNotFoundError:
                continue
            except OSError as error:
                print(f"Could not prune {path}: {error}", file=sys.stderr)
    print("true")
PY_KEEP
  )
  [[ "$recoverable" == true ]] || all_databases_recoverable=false
done

if [ -d "${HOOKS_DIR}" ]; then
  CHRONICLE_BACKUPS_RECOVERABLE="$all_databases_recoverable" CHRONICLE_PRUNE_TIME="$retention_time" CHRONICLE_PRUNE_ELAPSED="$elapsed" run-parts -a "pre-backup" --exit-on-error "${HOOKS_DIR}"
fi

python3 - "$BACKUP_DIR" <<'PY_SPACE'
import os
import sys
from chronicle_ops.release import free_disk_floor
floor = int(free_disk_floor({}))
disk = os.statvfs(sys.argv[1])
free = disk.f_bavail * disk.f_frsize
if free < floor * 1024 ** 3:
    sys.exit(f"ERROR: {sys.argv[1]} has {free} bytes free, under MIN_FREE_DISK_GIB={floor} GiB; "
             "free backup space or choose a shorter retention with ./chronicle setup")
PY_SPACE

published=()
for DB in ${POSTGRES_DBS}; do
  # One instant labels every tier, including a dump started at a calendar boundary.
  labels=$(date -u '+%Y%m%d-%H%M%S %Y%m%d %G%V %Y%m')
  read -r stamp day week month <<< "$labels"
  LAST_FILENAME="${DB}-${stamp}${BACKUP_SUFFIX}"
  collision=0
  while [[ -e "${BACKUP_DIR}/last/${LAST_FILENAME}" || -L "${BACKUP_DIR}/last/${LAST_FILENAME}" ]]; do
    collision=$((collision + 1))
    LAST_FILENAME="${DB}-${stamp}-${collision}${BACKUP_SUFFIX}"
  done
  FILE="${BACKUP_DIR}/last/${LAST_FILENAME}"
  # Dump and restore-check before publishing any daily/weekly/monthly links.
  if [ "${POSTGRES_CLUSTER}" = "TRUE" ]; then
    echo 'Restore self-check FAIL: cluster dumps cannot be restore checked' >&2
    exit 1
  else
    echo "Creating dump of ${DB} database from ${POSTGRES_HOST}..."
    timeout --signal=TERM --kill-after=30 "${BACKUP_VERIFY_TIMEOUT_SECONDS:-3600}" "$(dirname "$0")/selfcheck.sh" dump "$DB" "$FILE" ${POSTGRES_EXTRA_OPTS}
  fi
  # A run can cross a clock correction during the dump. The ordinary latest alias
  # still advances, but a newly repeated calendar label must not replace older tiers.
  prune_time
  if [[ "$BACKUP_LATEST_TYPE" == symlink ]]; then
    ln -svf "${LAST_FILENAME}" "${BACKUP_DIR}/last/${DB}-latest${BACKUP_SUFFIX}"
  elif [[ "$BACKUP_LATEST_TYPE" == hardlink ]]; then
    ln -vf "${FILE}" "${BACKUP_DIR}/last/${DB}-latest${BACKUP_SUFFIX}"
  fi
  if [[ -z "$retention_time" ]]; then
    published+=("$FILE")
    continue
  fi
  # A repeated calendar slot belongs to a different snapshot history after a clock jump.
  tier_suffix=""
  [[ "$suffix" == "-" ]] || tier_suffix="-$suffix"
  DAILY_FILENAME="${DB}-${day}${tier_suffix}${BACKUP_SUFFIX}"
  WEEKLY_FILENAME="${DB}-${week}${tier_suffix}${BACKUP_SUFFIX}"
  MONTHLY_FILENAME="${DB}-${month}${tier_suffix}${BACKUP_SUFFIX}"
  DFILE="${BACKUP_DIR}/daily/${DAILY_FILENAME}"
  WFILE="${BACKUP_DIR}/weekly/${WEEKLY_FILENAME}"
  MFILE="${BACKUP_DIR}/monthly/${MONTHLY_FILENAME}"
  #Copy (hardlink) for each entry
  if [ -d "${FILE}" ]; then
    DFILENEW="${DFILE}-new"
    WFILENEW="${WFILE}-new"
    MFILENEW="${MFILE}-new"
    rm -rf "${DFILENEW}" "${WFILENEW}" "${MFILENEW}"
    mkdir "${DFILENEW}" "${WFILENEW}" "${MFILENEW}"
    (
      # Allow to hardlink more files than max arg list length
      # first CHDIR to avoid possible space problems with BACKUP_DIR
      cd "${FILE}"
      for F in *; do
        ln -f "$F" "${DFILENEW}/"
        ln -f "$F" "${WFILENEW}/"
        ln -f "$F" "${MFILENEW}/"
      done
    )
    rm -rf "${DFILE}" "${WFILE}" "${MFILE}"
    echo "Replacing daily backup ${DFILE} folder this last backup..."
    mv "${DFILENEW}" "${DFILE}"
    echo "Replacing weekly backup ${WFILE} folder this last backup..."
    mv "${WFILENEW}" "${WFILE}"
    echo "Replacing monthly backup ${MFILE} folder this last backup..."
    mv "${MFILENEW}" "${MFILE}"
  else
    echo "Replacing daily backup ${DFILE} file this last backup..."
    ln -vf "${FILE}" "${DFILE}"
    echo "Replacing weekly backup ${WFILE} file this last backup..."
    ln -vf "${FILE}" "${WFILE}"
    echo "Replacing monthly backup ${MFILE} file this last backup..."
    ln -vf "${FILE}" "${MFILE}"
  fi
  # Update latest symlinks
  LATEST_LN_ARG=""
  if [ "${BACKUP_LATEST_TYPE}" = "symlink" ]; then
    LATEST_LN_ARG="-s"
  fi
  if [[ "${BACKUP_LATEST_TYPE}" == symlink || "${BACKUP_LATEST_TYPE}" == hardlink ]]; then
    echo "Point latest daily backup to this last backup..."
    ln "${LATEST_LN_ARG}" -vf "${DAILY_FILENAME}" "${BACKUP_DIR}/daily/${DB}-latest${BACKUP_SUFFIX}"
    echo "Point latest weekly backup to this last backup..."
    ln "${LATEST_LN_ARG}" -vf "${WEEKLY_FILENAME}" "${BACKUP_DIR}/weekly/${DB}-latest${BACKUP_SUFFIX}"
    echo "Point latest monthly backup to this last backup..."
    ln "${LATEST_LN_ARG}" -vf "${MONTHLY_FILENAME}" "${BACKUP_DIR}/monthly/${DB}-latest${BACKUP_SUFFIX}"
  else # [ "${BACKUP_LATEST_TYPE}" = "none"  ]
    echo "Not updating lastest backup."
  fi
  published+=("$DFILE")
done

echo "SQL backup created successfully"

# Post-backup hook
if [ -d "${HOOKS_DIR}" ]; then
  prune_time
  CHRONICLE_PRUNE_TIME="$retention_time" CHRONICLE_PRUNE_ELAPSED="$elapsed" run-parts -a "post-backup" --reverse --exit-on-error "${HOOKS_DIR}"
fi

printf '%s\n' "${published[@]}" >"${BACKUP_SUCCESS_MARKER:?}.new"
mv -f "${BACKUP_SUCCESS_MARKER}.new" "$BACKUP_SUCCESS_MARKER"
