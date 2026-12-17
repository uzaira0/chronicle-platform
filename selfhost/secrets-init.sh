#!/usr/bin/env bash
# secrets-init: copy the credentials from .env into one volume per consumer, so the
# long-running containers read them from files and their Docker configuration (what
# `docker inspect` shows) carries no secret. One-shot, no network, runs on every `up`;
# Compose restarts the consumers (depends_on restart: true) whenever its inputs change.
#
#   /out/postgres  -> postgres          (uid 26)             postgres-password
#   /out/backend   -> backend           (uid 100, gid 101)   database, JWT, metrics, web-marker secrets
#   /out/operator  -> db-backup, operational-probe, restore (operator uid)   postgres-password
#   /out/database-init -> db-init   (root)                 postgres-password, postgres-app-password
#   /out/migrate   -> migrate       (uid 100, gid 101)   postgres-password
#   /out/guard     -> config-guard  (uid 26 or root)     every credential it checks
#   /out/web       -> web           (uid 10001)          internal-web-secret
#
# Each volume is mounted read-only into its consumers only; files are 0400 for their owner, and
# the guard's are 0440 for group 0 because config-guard runs as root under the monitoring overlay.
# It runs before config-guard, which validates the values it wrote.
set -Eeuo pipefail

fail() { printf '  ✖ %s\n    Details: %s\n' "$1" "$2" >&2; exit 1; }
ok() { printf '  ✔ %s\n' "$1"; }

for setting in POSTGRES_PASSWORD POSTGRES_APP_PASSWORD JWT_SECRET METRICS_PASSWORD CHRONICLE_INTERNAL_WEB_SECRET; do
  [[ -n "${!setting:-}" ]] || fail "Chronicle needs a private setting before preparing the sign-in files" "$setting is required"
done
operator_uid="${CHRONICLE_HOST_UID:-0}"
operator_gid="${CHRONICLE_HOST_GID:-0}"
[[ "$operator_uid" =~ ^(0|[1-9][0-9]*)$ && "$operator_gid" =~ ^(0|[1-9][0-9]*)$ ]] ||
  fail "Chronicle could not identify the account that can read the sign-in files" "CHRONICLE_HOST_UID and CHRONICLE_HOST_GID must be numeric"

umask 077

# write DIR OWNER NAME VALUE [MODE]: replace DIR/NAME atomically, readable only by OWNER (0400).
write() {
  local directory="$1" owner="$2" name="$3" value="$4" mode="${5:-0400}" temporary
  [[ -d "$directory" ]] || fail "Chronicle could not find a folder for the sign-in files" "$directory is not mounted"
  temporary="${directory}/.${name}.$$"
  printf '%s' "$value" >"$temporary"
  chown "$owner" "$temporary"
  chmod "$mode" "$temporary"
  mv -f "$temporary" "${directory}/${name}"
}

# own DIR OWNER [MODE]: give DIR to OWNER, list-only for nobody else (0500).
own() {
  [[ -d "$1" ]] || fail "Chronicle could not find a folder for the sign-in files" "$1 is not mounted"
  chown "$2" "$1"
  chmod "${3:-0500}" "$1"
}

# Record the identities only after verifying both the metadata and the exact enrolled bytes as root.
# The unprivileged scheduler can stat the files again, without gaining permission to read either.
backup_source_stamp() {
  local stamp
  stamp=$(stat -c '%u:%a:%h:%s:%F:%d:%i:%.9Z' -- "$1" 2>/dev/null) || return 1
  [[ "$stamp" == '0:600:1:29:regular file:'* ]] || return 1
  printf '%s' "${stamp#0:600:1:29:regular file:}"
}

registered_password_hash() {
  local record="$1/setup.json"
  local pattern='"hashes"[[:space:]]*:[[:space:]]*\[[[:space:]]*"([a-f0-9]{64})"'
  [[ -f "$record" && ! -L "$record" && $(stat -c %s "$record") -le 16384 ]] || return 1
  [[ $(<"$record") =~ $pattern ]] || return 1
  printf '%s' "${BASH_REMATCH[1]}"
}

select_backup_password() {
  local expected file before value digest
  local paths=("$1/backup-password-1") verified=()
  case "$CHRONICLE_PASSWORD_SOURCES" in
    state) ;;
    state-mirror) paths+=("$2/backup-password-1") ;;
    *) return 1 ;;
  esac
  expected=$(registered_password_hash "$1") || return 1
  first=
  for file in "${paths[@]}"; do
    if before=$(backup_source_stamp "$file") && value=$(<"$file") &&
       [[ "$value" =~ ^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){5}$ ]] &&
       digest=$(printf '%s' "$value" | sha256sum) && [[ "${digest%% *}" == "$expected" ]] &&
       [[ "$(backup_source_stamp "$file")" == "$before" ]]; then
      first=$value
      verified+=("$before")
    else
      verified+=("-")
    fi
  done
  [[ -n "$first" ]] || return 1
  printf -v sources '%s\n' "${verified[@]}"
  sources=${sources%$'\n'}
}

matches_saved_password() {
  local before
  before=$(backup_source_stamp "$1") && [[ $(<"$1") == "$first" ]] &&
    [[ $(backup_source_stamp "$1") == "$before" ]]
}

restore_backup_password() {
  local nonce="$1" expected digest directory file work stage size
  local -a folders=(/install-password)
  [[ $nonce =~ ^[a-f0-9]{32}$ && /install-password -ef /backup-source ]] || return 1
  case "${CHRONICLE_PASSWORD_SOURCES:-}" in
    state) [[ ! -e /mirror-password ]] || return 1 ;;
    state-mirror)
      [[ /mirror-password -ef /run/chronicle-password-mirror && ! /mirror-password -ef /install-password ]] || return 1
      folders+=(/mirror-password) ;;
    *) return 1 ;;
  esac
  expected=$(registered_password_hash /backup-source) || return 1
  digest=$(printf '%s' "$first" | sha256sum) || return 1
  [[ ${digest%% *} == "$expected" ]] || return 1

  # Refuse every conflict before publishing anything. This command never replaces a file.
  for directory in "${folders[@]}"; do
    file="$directory/backup-password-1"
    if [[ -e "$file" || -L "$file" ]]; then matches_saved_password "$file" || return 1; fi
  done
  if [[ ${2:-} == --check ]]; then return 0; fi
  # The private journal names the staging directory on each disk. A crash may leave a
  # partial write there. Complete only an exact prefix of the same verified password.
  for directory in "${folders[@]}"; do
    work="$directory/.restore-$nonce"
    stage="$work/password"
    if [[ ! -e "$work" && ! -L "$work" ]]; then
      [[ ! -e "$directory/backup-password-1" ]] || continue
      mkdir -m 0700 -- "$work" || return 1
    fi
    [[ $(stat -c '%u:%a:%F' -- "$work") == '0:700:directory' ]] || return 1
    if [[ -e "$stage" || -L "$stage" ]]; then
      [[ -f "$stage" && ! -L "$stage" && $(stat -c '%u:%a:%h' -- "$stage") == '0:600:1' ]] || return 1
      size=$(stat -c %s -- "$stage") || return 1
      [[ $size -le 29 && $(<"$stage") == "${first:0:size}" ]] || return 1
      printf '%s' "${first:size}" >>"$stage" || return 1
    else
      (set -C; printf '%s' "$first" >"$stage") || return 1
    fi
    matches_saved_password "$stage" && sync -f "$work" || return 1
  done
  for directory in "${folders[@]}"; do
    file="$directory/backup-password-1"
    work="$directory/.restore-$nonce"
    if [[ -d "$work" ]]; then
      [[ $(stat -c '%u:%a:%F' -- "$work") == '0:700:directory' ]] || return 1
      matches_saved_password "$work/password" || return 1
      mv -nT -- "$work/password" "$file" || return 1
      matches_saved_password "$file" || return 1
      # An interrupted rename can leave a verified live copy and an empty work directory.
      if [[ -e "$work/password" ]]; then unlink "$work/password" || return 1; fi
      rmdir -- "$work" || return 1
      sync -f "$directory" || return 1
    fi
    matches_saved_password "$file" || return 1
  done
}

# The caller holds the operation lock and verifies the replacement slot in every repository.
# Only the replacement password enters this service. The recovery password stays with the operator.
matches_prior_password() {
  local before digest
  before=$(backup_source_stamp "$1") && digest=$(sha256sum <"$1") &&
    [[ ${digest%% *} == "$2" && $(backup_source_stamp "$1") == "$before" ]]
}

stage_password_change() {
  local action="$1" payload nonce old new digest expected directory work file stage previous size
  local -a folders=(/install-password)
  # Exactly four newline-terminated fields. Reject NUL, extra bytes and unterminated records.
  if IFS= read -r -d '' -n 194 payload; then return 1; fi
  [[ ${#payload} == 193 ]] || return 1
  { IFS= read -r nonce && IFS= read -r old && IFS= read -r new && IFS= read -r first; } <<<"$payload" || return 1
  [[ $nonce =~ ^[a-f0-9]{32}$ && $old =~ ^[a-f0-9]{64}$ && $new =~ ^[a-f0-9]{64}$ && $old != "$new" &&
     "$first" =~ ^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){5}$ && /install-password -ef /backup-source ]] || return 1
  digest=$(printf '%s' "$first" | sha256sum) || return 1
  [[ ${digest%% *} == "$new" ]] || return 1
  case "${CHRONICLE_PASSWORD_SOURCES:-}" in
    state) [[ ! -e /mirror-password && ! -L /mirror-password ]] || return 1 ;;
    state-mirror)
      [[ /mirror-password -ef /run/chronicle-password-mirror && ! /mirror-password -ef /install-password ]] || return 1
      folders+=(/mirror-password) ;;
    *) return 1 ;;
  esac
  expected=$old
  if [[ $action == --commit-backup-password ]]; then expected=$new; fi
  [[ $(registered_password_hash /backup-source) == "$expected" ]] || return 1

  # Validate all disks before the first write. A previous file is evidence of a completed first rename.
  for directory in "${folders[@]}"; do
    [[ -d "$directory" && ! -L "$directory" ]] || return 1
    work="$directory/.rekey-$nonce"
    stage="$work/password"
    previous="$work/previous"
    file="$directory/backup-password-1"
    if [[ -e "$work" || -L "$work" ]]; then
      [[ $(stat -c '%u:%a:%F:%d' -- "$work") == "0:700:directory:$(stat -c %d -- "$directory")" ]] || return 1
      (shopt -s nullglob dotglob
       for entry in "$work"/*; do [[ $entry == "$stage" || $entry == "$previous" ]] || exit 1; done) || return 1
    else
      [[ $action == --stage-backup-password ]] || return 1
    fi
    if [[ -e "$previous" || -L "$previous" ]]; then
      [[ $action == --commit-backup-password ]] && matches_prior_password "$previous" "$old" || return 1
    fi
    if [[ $action == --commit-backup-password && ! -e "$stage" && ! -L "$stage" ]]; then
      matches_saved_password "$file" || return 1
      continue
    fi
    if [[ -e "$file" || -L "$file" ]]; then
      [[ ! -e "$previous" ]] && matches_prior_password "$file" "$old" || return 1
    fi
    if [[ $action == --commit-backup-password ]]; then
      matches_saved_password "$stage" || return 1
    elif [[ -e "$stage" || -L "$stage" ]]; then
      [[ -f "$stage" && ! -L "$stage" && $(stat -c '%u:%a:%h' -- "$stage") == '0:600:1' ]] || return 1
      size=$(stat -c %s -- "$stage") || return 1
      [[ $size -le 29 && $(<"$stage") == "${first:0:size}" ]] || return 1
    fi
  done

  for directory in "${folders[@]}"; do
    work="$directory/.rekey-$nonce"
    stage="$work/password"
    file="$directory/backup-password-1"
    if [[ $action == --stage-backup-password ]]; then
      if [[ ! -e "$work" ]]; then mkdir -m 0700 -- "$work" || return 1; fi
      if [[ ! -e "$stage" ]]; then (set -C; : >"$stage") || return 1; fi
      size=$(stat -c %s -- "$stage") || return 1
      printf '%s' "${first:size}" >>"$stage" || return 1
      matches_saved_password "$stage" || return 1
    elif [[ -e "$stage" ]]; then
      if [[ -e "$file" ]]; then
        matches_prior_password "$file" "$old" && mv -nT -- "$file" "$work/previous" &&
          [[ ! -e "$file" ]] && matches_prior_password "$work/previous" "$old" && sync -f "$work" || return 1
      fi
      matches_saved_password "$stage" && mv -nT -- "$stage" "$file" &&
        [[ ! -e "$stage" ]] && matches_saved_password "$file" || return 1
    fi
    sync -f "$directory" || return 1
  done
  [[ $(registered_password_hash /backup-source) == "$expected" ]]
}

if [[ ${1:-} == --stage-backup-password || ${1:-} == --commit-backup-password || ${1:-} == --refresh-backup-password ]]; then
  [[ $# == 1 && ${CHRONICLE_BACKUP_ENGINE:-} == restic ]] || exit 1
  export LC_ALL=C
  if [[ $1 == --refresh-backup-password ]]; then
    IFS= read -r expected
    [[ $expected =~ ^[a-f0-9]{64}$ && $(registered_password_hash /backup-source) == "$expected" ]] || exit 1
    candidate=
  else
    stage_password_change "$1" 2>/dev/null ||
      fail "Check the registered backup password folders and recovery step" "Preserve every file and resume on the original disks with the same saved replacement"
    if [[ $1 == --stage-backup-password ]]; then exit 0; fi
    candidate=$first
  fi
  select_backup_password /backup-source /run/chronicle-password-mirror &&
    [[ $sources != *-* && ( $first == "$candidate" || ( $1 == --refresh-backup-password && $(registered_password_hash /backup-source) == "$expected" ) ) ]] ||
    fail "Check every configured server copy of backup password 1" "Resume the same recovery before starting backups"
  write /out/backup "${operator_uid}:${operator_gid}" backup-password-1.sources "$sources"
  write /out/backup "${operator_uid}:${operator_gid}" backup-password-1 "$first"
  own /out/backup "${operator_uid}:${operator_gid}"
  exit 0
fi

# The backup operator creates the socket. The backend can traverse the directory but cannot list it.
if [[ "${1:-}" == --restore-backup-password ]]; then
  [[ ( $# == 2 || ( $# == 3 && $3 == --check ) ) && "${CHRONICLE_BACKUP_ENGINE:-}" == restic ]] || exit 1
elif [[ -d /out/receipt ]]; then
  own /out/receipt "${operator_uid}:101" 2710
fi

# This service alone reads the root-only server copy. Password 2 never enters it.
if [[ "${CHRONICLE_BACKUP_ENGINE:-}" == restic ]]; then
  export LC_ALL=C
  if [[ "${1:-}" == --restore-backup-password ]]; then
    IFS= read -r first
    [[ "$first" =~ ^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){5}$ ]] || exit 1
    restore_backup_password "${2:-}" "${3:-}" ||
      fail "Check the original server password copies" "Preserve conflicting files and retry chronicle passwords restore 1"
    if [[ ${3:-} == --check ]]; then exit 0; fi
  elif [[ "${1:-}" == --install-backup-password ]]; then
    IFS= read -r first
    [[ "$first" =~ ^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){5}$ ]] || exit 1
    for directory in /install-password /mirror-password; do
      [[ "$directory" == /install-password || -d "$directory" ]] || continue
      file="$directory/backup-password-1"
      if [[ ! -e "$file" ]]; then
        temporary=$(mktemp "$directory/.password.XXXXXXXX")
        printf '%s' "$first" >"$temporary"
        ln "$temporary" "$file"
        unlink "$temporary"
        sync -f "$directory"
      fi
      [[ $(stat -c '%u:%a:%h:%F' "$file") == '0:600:1:regular file' && "$(<"$file")" == "$first" ]] || exit 1
    done
  fi
  if [[ -n "${CHRONICLE_PASSWORD_SOURCES:-}" ]]; then
    select_backup_password /backup-source /run/chronicle-password-mirror ||
      fail "Check backup password 1" "No server copy matches the registered password and private permissions"
    if [[ "${1:-}" == --restore-backup-password && "$sources" == *-* ]]; then exit 1; fi
    write /out/backup "${operator_uid}:${operator_gid}" backup-password-1.sources "$sources"
  else
    source_file=/backup-source/backup-password-1
    [[ $(stat -c '%u:%a:%h:%F' "$source_file") == '0:600:1:regular file' ]] || exit 1
    first=$(<"$source_file")
  fi
  [[ "$first" =~ ^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){5}$ ]] || exit 1
  write /out/backup "${operator_uid}:${operator_gid}" backup-password-1 "$first"
  own /out/backup "${operator_uid}:${operator_gid}"
  unset first
  if [[ "${1:-}" == --install-backup-password || "${1:-}" == --restore-backup-password ]]; then exit 0; fi
fi

write /out/postgres 26:26 postgres-password "$POSTGRES_PASSWORD"
own /out/postgres 26:26

backend=100:101
write /out/backend "$backend" postgres-app-password "$POSTGRES_APP_PASSWORD"
write /out/backend "$backend" jwt-secret "$JWT_SECRET"
write /out/backend "$backend" jwt-secret-previous "${JWT_SECRET_PREVIOUS:-}"
write /out/backend "$backend" metrics-password "$METRICS_PASSWORD"
write /out/backend "$backend" internal-web-secret "$CHRONICLE_INTERNAL_WEB_SECRET"
write /out/backend "$backend" reviewer-access-secret "${CHRONICLE_REVIEWER_ACCESS_SECRET:-}"
own /out/backend "$backend"

write /out/operator "${operator_uid}:${operator_gid}" postgres-password "$POSTGRES_PASSWORD"
own /out/operator "${operator_uid}:${operator_gid}"

write /out/database-init 0:0 postgres-password "$POSTGRES_PASSWORD"
write /out/database-init 0:0 postgres-app-password "$POSTGRES_APP_PASSWORD"
own /out/database-init 0:0

write /out/migrate "$backend" postgres-password "$POSTGRES_PASSWORD"
own /out/migrate "$backend"

write /out/web 10001:0 internal-web-secret "$CHRONICLE_INTERNAL_WEB_SECRET"
own /out/web 10001:0

guard=26:0
write /out/guard "$guard" postgres-password "$POSTGRES_PASSWORD" 0440
write /out/guard "$guard" postgres-app-password "$POSTGRES_APP_PASSWORD" 0440
write /out/guard "$guard" jwt-secret "$JWT_SECRET" 0440
write /out/guard "$guard" jwt-secret-previous "${JWT_SECRET_PREVIOUS:-}" 0440
write /out/guard "$guard" metrics-password "$METRICS_PASSWORD" 0440
write /out/guard "$guard" internal-web-secret "$CHRONICLE_INTERNAL_WEB_SECRET" 0440
write /out/guard "$guard" reviewer-access-secret "${CHRONICLE_REVIEWER_ACCESS_SECRET:-}" 0440
write /out/guard "$guard" grafana-admin-password "${GRAFANA_ADMIN_PASSWORD:-}" 0440
own /out/guard "$guard" 0550

ok "Chronicle prepared the private sign-in files for the services that use the files"
