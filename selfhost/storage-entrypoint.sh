#!/usr/bin/env bash
# Docker can restart this container without running Compose or the host launcher.
set -euo pipefail
guard=/run/chronicle-storage
refuse() {
  echo "PostgreSQL storage check failed. $1 Run chronicle storage on the host." >&2
  exit 1
}
[[ "${PGDATA:-}" == /data/db && -d "$PGDATA" && -d "$guard" ]] || refuse 'Missing data disk.'
actual="$(stat -f -c %i "$PGDATA"):$(stat -c %i "$PGDATA")"
[[ "${CHRONICLE_DATA_GUARD:?}" == "$actual:"* &&
   "$(stat -f -c %i "$guard")" == "${actual%%:*}" ]] || refuse 'Unexpected filesystem or data directory.'
if [[ -f "$guard/initialize" && ! -L "$guard/initialize" ]]; then
  [[ ! -e "$guard/installed" && "$(<"$guard/initialize")" == "$CHRONICLE_DATA_GUARD" ]] ||
    refuse 'Invalid first-start authorization.'
  contents="$(ls -Aq "$PGDATA")"
  [[ -z "$contents" ]] || refuse 'First startup requires an empty directory.'
  # Spend the authorization before initdb. A crash must never permit a second initdb.
  mv "$guard/initialize" "$guard/installed"
  sync -f "$guard"
else
  [[ -f "$guard/installed" && ! -L "$guard/installed" && "$(<"$guard/installed")" == "$CHRONICLE_DATA_GUARD" ]] ||
    refuse 'Wrong or missing disk marker.'
  for file in PG_VERSION global/pg_control .chronicle-init; do
    [[ -s "$PGDATA/$file" && ! -L "$PGDATA/$file" ]] || refuse "Missing or unreadable $file."
  done
  read -r origin identifier < "$PGDATA/.chronicle-init"
  [[ "$origin" =~ ^[0-9a-f]{12}$ && "$identifier" =~ ^[1-9][0-9]{0,19}$ ]] || refuse 'Invalid cluster marker.'
  LC_ALL=C pg_controldata "$PGDATA" | grep -E "^Database system identifier:[[:space:]]+$identifier$" >/dev/null ||
    refuse 'The cluster identifier changed.'
fi
exec /entrypoint.sh "$@"
