#!/usr/bin/env bash
set -Eeo pipefail
# Never change the holder's health marker or staging area on a lock conflict.
exec 8<>"${BACKUP_DIR:?}/.backup.lock"
# A restic dump and the consent worker can share the move lock. The self-check
# lock admits only one dump, before it can change any marker or staging file.
if [[ "${CHRONICLE_BACKUP_ENGINE:-gzip}" == restic ]]; then
  flock -s -n 8 || { echo 'Backup storage is busy' >&2; exit 75; }
  umask 077
  exec 9<>"$BACKUP_DIR/.selfcheck.lock"
  if ! flock -n 9; then
    echo 'Backup or restore self-check already running' >&2
    exit 75
  fi
elif ! flock -n 8; then
  echo 'Backup skipped: another backup run is still publishing' >&2
  exit 75
fi

check="$(dirname "$0")/selfcheck.py"
# Only init.sh resets the first-attempt marker. A child can outlive this
# publisher, so its inherited backup serialization lock cannot prove progress.
tracking=false
if [[ "${CHRONICLE_BACKUP_ENGINE:-gzip}" == restic ]]; then
  # Only the admitted publisher can discard a killed run's unfinished marker.
  rm -f "${BACKUP_SUCCESS_MARKER:?}.new"
fi
if [[ "${BACKUP_ON_START}" == "TRUE" && ! -e "${BACKUP_SUCCESS_MARKER:?}.first" ]]; then
  : >"${BACKUP_SUCCESS_MARKER}.first"
  python3 "$check" first-publisher >"${BACKUP_SUCCESS_MARKER}.publisher" ||
    echo 'Cannot confirm startup publisher identity. Upgrade verification will require a completed backup.' >&2
  tracking=true
elif [[ "${CHRONICLE_BACKUP_ENGINE:-gzip}" == restic && -f "$BACKUP_SUCCESS_MARKER" ]]; then
  python3 "$check" scheduled-publisher >"${BACKUP_SUCCESS_MARKER}.publisher" ||
    echo 'Cannot confirm the previous backup. Health requires a new completed backup.' >&2
  tracking=true
fi
end_publication() {
  if [[ "$tracking" == true ]]; then
    : >"${BACKUP_SUCCESS_MARKER}.publisher"
    tracking=false
  fi
}

stage=""
backup_exit() {
  local status=$?
  end_publication
  if (( status != 0 )); then
    rm -f "${BACKUP_SUCCESS_MARKER:?}" "${BACKUP_SUCCESS_MARKER}.new"
    if [[ -n "$stage" ]]; then
      echo "Backup incomplete: retention blocked. Check backup logs and available space." >&2
      timeout --kill-after=5 20 python3 "$check" stage >/dev/null || echo 'Could not discard staged backup data' >&2
    fi
  fi
}
trap backup_exit EXIT

HOOKS_DIR="/hooks"
if [ -d "${HOOKS_DIR}" ]; then
  on_error(){
    end_publication
    timeout --kill-after=5 20 run-parts -a "error" "${HOOKS_DIR}"
  }
  trap 'on_error' ERR
fi

source "$(dirname "$0")/env.sh"
limit=${BACKUP_VERIFY_TIMEOUT_SECONDS:-3600}
[[ "$limit" =~ ^[1-9][0-9]{0,8}$ ]] || { echo 'Invalid BACKUP_VERIFY_TIMEOUT_SECONDS' >&2; exit 1; }
# A killed job might have left full dumps. Clean only the private unpublished run before admission.
stage=$(timeout --kill-after=5 20 python3 "$check" stage)

# The scheduler can restart independently of the launcher. Verify before any pruning.
identity=${CHRONICLE_POSTGRES_ID_FILE:?missing PostgreSQL identity path}
[[ -f "$identity" && ! -L "$identity" ]] || { echo 'Missing or unsafe PostgreSQL identity' >&2; exit 1; }
CHRONICLE_EXPECTED_POSTGRES_ID=$(cat "$identity")
export CHRONICLE_EXPECTED_POSTGRES_ID
for DB in ${POSTGRES_DBS}; do
  actual=$(PGCONNECT_TIMEOUT=10 timeout --kill-after=5 20 psql -X -qAt -v ON_ERROR_STOP=1 -d "$DB" -c 'SELECT system_identifier FROM pg_control_system()')
  if [[ ! "$CHRONICLE_EXPECTED_POSTGRES_ID" =~ ^[1-9][0-9]{0,19}$ || "$actual" != "$CHRONICLE_EXPECTED_POSTGRES_ID" ]]; then
    echo 'PostgreSQL cluster identity mismatch. Backup and retention skipped.' >&2
    exit 1
  fi
done

#Initialize dirs
mkdir -p "${BACKUP_DIR}/last/" "${BACKUP_DIR}/daily/" "${BACKUP_DIR}/weekly/" "${BACKUP_DIR}/monthly/"

export POSTGRES_DBS KEEP_MINS KEEP_DAYS KEEP_WEEKS KEEP_MONTHS
if [ -d "${HOOKS_DIR}" ]; then
  CHRONICLE_BACKUPS_RECOVERABLE=false CHRONICLE_PRUNE_TIME="" timeout --kill-after=5 "$limit" run-parts -a "pre-backup" --exit-on-error "${HOOKS_DIR}"
fi

case "${CHRONICLE_BACKUP_ENGINE:-gzip}" in
  restic)
    timeout --kill-after=30 "$limit" python3 "$(dirname "$0")/restic_set.py" scheduled
    if [[ -d "$HOOKS_DIR" ]]; then
      CHRONICLE_BACKUPS_RECOVERABLE=false CHRONICLE_PRUNE_TIME="" timeout --kill-after=5 "$limit" run-parts -a "post-backup" --reverse --exit-on-error "$HOOKS_DIR"
    fi
    mv -f "$BACKUP_SUCCESS_MARKER.new" "$BACKUP_SUCCESS_MARKER"
    if [[ -n "${CHRONICLE_OPTIONAL_REPOSITORY:-}" ]]; then
      timeout --kill-after=30 "$limit" python3 "$(dirname "$0")/restic_set.py" scheduled-optional ||
        echo 'Optional repository backup failed. Check its mount, keys and free space.' >&2
    fi
    exit 0
    ;;
  gzip) ;;
  *) echo 'Unknown backup engine' >&2; exit 1 ;;
esac

files=()
dates=()
for DB in ${POSTGRES_DBS}; do
  # One instant labels every tier, including a dump started at a calendar boundary.
  labels=$(date -u '+%Y%m%d-%H%M%S %Y%m%d %G%V %Y%m')
  stamp=${labels%% *}
  LAST_FILENAME="${DB}-${stamp}${BACKUP_SUFFIX}"
  collision=0
  FILE="${BACKUP_DIR}/last/${LAST_FILENAME}"
  while [[ -e "$FILE" || -L "$FILE" || -e "$FILE.partial" || -L "$FILE.partial" ||
           -e "$FILE.partial.release.partial" || -L "$FILE.partial.release.partial" ]]; do
    collision=$((collision + 1))
    LAST_FILENAME="${DB}-${stamp}-${collision}${BACKUP_SUFFIX}"
    FILE="${BACKUP_DIR}/last/${LAST_FILENAME}"
  done
  # Dump and restore-check before publishing any daily/weekly/monthly links.
  if [ "${POSTGRES_CLUSTER}" = "TRUE" ]; then
    echo 'Restore self-check FAIL: cluster dumps cannot be restore checked' >&2
    exit 1
  else
    echo "Creating dump of ${DB} database from ${POSTGRES_HOST}..."
    timeout --signal=TERM --kill-after=30 "$limit" "$(dirname "$0")/selfcheck.sh" dump "$DB" "$stage/$LAST_FILENAME" ${POSTGRES_EXTRA_OPTS}
  fi
  files+=("$FILE")
  dates+=("$labels")
done

# Only a complete run can authorize pruning or replacement of existing tier links.
if [[ ! -f "$identity" || -L "$identity" || "$(cat "$identity")" != "$CHRONICLE_EXPECTED_POSTGRES_ID" ]]; then
  echo 'PostgreSQL cluster identity changed. Retention skipped.' >&2
  exit 1
fi
sample=$(timeout --kill-after=30 "$limit" python3 "$check" retain "${files[@]}")
stage=""
read -r retention_time elapsed suffix <<< "$sample"
published=()
for DB in ${POSTGRES_DBS}; do
  index=${#published[@]}
  FILE=${files[$index]}
  LAST_FILENAME=${FILE##*/}
  read -r _ day week month <<< "${dates[$index]}"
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
  CHRONICLE_BACKUPS_RECOVERABLE=true CHRONICLE_PRUNE_TIME="$retention_time" CHRONICLE_PRUNE_ELAPSED="$elapsed" timeout --kill-after=5 "$limit" run-parts -a "post-backup" --reverse --exit-on-error "${HOOKS_DIR}"
fi

printf '%s\n' "${published[@]}" >"${BACKUP_SUCCESS_MARKER:?}.new"
mv -f "${BACKUP_SUCCESS_MARKER}.new" "$BACKUP_SUCCESS_MARKER"
