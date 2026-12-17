#!/usr/bin/env bash
# Read credentials from the files secrets-init writes, so no container's Compose configuration
# carries one (docs/NETWORK-EGRESS.md). Sourced by the bash one-shot jobs: config-guard, db-init
# and restore. The backend and migrate load theirs in backend-entrypoint.sh.
#
#   load_secret_files DIRECTORY VARIABLE:file [VARIABLE:file ...]
#
# Each file becomes the exported variable. A variable that is already set is kept, so a job
# started with it in its environment behaves as before. Every required file must be readable.
load_secret_files() {
  local directory="$1" pair variable file value
  shift
  for pair in "$@"; do
    variable="${pair%%:*}" file="${directory}/${pair#*:}"
    [[ -z "${!variable:-}" ]] || continue
    if [[ ! -f "$file" ]] || ! value=$(<"$file") 2>/dev/null; then
      # Plain operator text (this runs in a container, without chronicle_ops): what is missing,
      # then the technical detail on its own line.
      printf '  ✖ Chronicle cannot read the setting file %s\n' "$file" >&2
      printf '    To start the job, you need to run chronicle up again. Chronicle writes the file first.\n' >&2
      printf '    Details: secrets-init writes it before this job starts\n' >&2
      exit 1
    fi
    printf -v "$variable" '%s' "$value"
    export "${variable?}"
  done
}
