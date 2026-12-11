#!/usr/bin/env bash
# Chronicle Deployment Script
#
# Performs rolling deployments with health verification and rollback capability.
# Designed for healthcare platform requirements: audit trail, zero-downtime,
# and automated rollback on failure.
#
# Usage:
#   ./scripts/deploy.sh --environment staging --tag sha-abc1234
#   ./scripts/deploy.sh --environment production --tag v1.2.0
#   ./scripts/deploy.sh --rollback --environment production
#   ./scripts/deploy.sh --verify-only --environment staging
#   ./scripts/deploy.sh --adopt-legacy-records --environment production
#
# Required environment or flags:
#   --environment   staging|production
#   --tag           Release tag used to resolve the immutable registry digest
#   --backend-image (optional) Override backend image name
#   --frontend-image (optional) Override frontend image name
#   --env-file      (optional) Explicit environment file; defaults to docker/.env.<environment>.local
#
# Environment variables (set in .env.<environment> or export):
#   BACKEND_IMAGE    ghcr.io registry path for backend
#   FRONTEND_IMAGE   ghcr.io registry path for frontend
#   IMAGE_TAG        Release tag used for the initial pull and release log
#   BACKEND_DIGEST   Optional pinned backend SHA-256 digest
#   FRONTEND_DIGEST  Optional pinned frontend SHA-256 digest

set -euo pipefail

# ─────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DOCKER_DIR="${PROJECT_ROOT}/docker"
DEPLOY_LOG="${PROJECT_ROOT}/deploy-audit.log"
# Deployment records and the lock, one folder per Docker daemon and Compose project, shared by every
# checkout that addresses them (docker/deployment-state.sh).
# shellcheck source=docker/deployment-state.sh
source "${DOCKER_DIR}/deployment-state.sh"
# The backup bundle layout and manifest readers (backup_bundles, manifest_deployment).
# shellcheck source=docker/backup-format.sh
source "${DOCKER_DIR}/backup-format.sh"
# The records earlier versions of deploy.sh kept in the checkout, read only to adopt them
# (adopt_legacy_records): the published release's flat files (current-*, previous-*), and the
# per-project folders (<project>/verified, rollback, stopped, attempt) of the revision before the
# shared state root.
LEGACY_STATE_DIR="${PROJECT_ROOT}/.deploy-state"
DEPLOY_PROJECT=""            # the Compose project compose_cmd acts on (resolve_compose_project)
PROJECT_STATE=""             # deployment_state_dir ${DEPLOY_PROJECT}
COMPOSE_BASE="${DOCKER_DIR}/docker-compose.traefik.yml"
COMPOSE_PROD="${DOCKER_DIR}/docker-compose.production.yml"
# Where docker/backup-chronicle.sh writes its bundles (it and scripts/security-log-alerts.sh read
# the same override), and the key it encrypts them with. deploy.sh takes a verified backup there
# before it migrates (take_pre_migration_backup).
# A path as an absolute one (its folder resolved when it exists): the restore command deploy.sh
# prints must work from a fresh shell in any directory, and docker/backup-chronicle.sh would read a
# relative path against docker/.
absolute_path() { # <path>
  local path="$1"
  [[ "${path}" == /* ]] || path="${PWD}/${path}"
  if [[ -d "$(dirname "${path}")" ]]; then
    path="$(cd "$(dirname "${path}")" && pwd -P)/$(basename "${path}")"
  fi
  printf '%s' "${path}"
}
BACKUP_ROOT="$(absolute_path "${CHRONICLE_BACKUP_ROOT:-/opt/chronicle/backups}")"
BACKUP_KEY="$(absolute_path "${CHRONICLE_BACKUP_KEY:-/etc/chronicle/backup-encryption-key}")"

# Timeouts
BACKEND_HEALTH_TIMEOUT=120    # seconds
FRONTEND_HEALTH_TIMEOUT=30    # seconds

# ─────────────────────────────────────────────────────────
# Parse arguments
# ─────────────────────────────────────────────────────────
ENVIRONMENT=""
IMAGE_TAG=""
BACKEND_DIGEST="${BACKEND_DIGEST:-}"
FRONTEND_DIGEST="${FRONTEND_DIGEST:-}"
BACKEND_IMAGE_ARG=""
FRONTEND_IMAGE_ARG=""
ENV_FILE_ARG=""
ROLLBACK=false
ADOPT_LEGACY=false
VERIFY_ONLY=false
DRY_RUN=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --environment|-e) ENVIRONMENT="$2"; shift 2 ;;
    --tag|-t) IMAGE_TAG="$2"; shift 2 ;;
    --backend-image) BACKEND_IMAGE_ARG="$2"; shift 2 ;;
    --frontend-image) FRONTEND_IMAGE_ARG="$2"; shift 2 ;;
    --env-file) ENV_FILE_ARG="$(absolute_path "$2")"; shift 2 ;;
    --rollback) ROLLBACK=true; shift ;;
    --adopt-legacy-records) ADOPT_LEGACY=true; shift ;;
    --verify-only) VERIFY_ONLY=true; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    --help|-h)
      echo "Usage: $0 --environment <staging|production> --tag <image-tag>"
      echo ""
      echo "Options:"
      echo "  --environment, -e   Target environment (staging or production)"
      echo "  --tag, -t           Docker image tag to deploy"
      echo "  --backend-image     Override backend image path"
      echo "  --frontend-image    Override frontend image path"
      echo "  --env-file          Explicit environment file"
      echo "  --rollback          Rollback to previous deployment"
      echo "  --adopt-legacy-records  Adopt the checkout's flat records (deploy.sh up to f6fcad0d) after checking the running deployment"
      echo "  --verify-only       Only run health verification"
      echo "  --dry-run           Show what would be done without executing"
      echo "  --help, -h          Show this help"
      exit 0
      ;;
    *) echo "ERROR: Unknown argument: $1"; exit 1 ;;
  esac
done

# ─────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────
log() {
  local level="$1"; shift
  local msg="$*"
  local ts
  ts="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  echo "[${ts}] [${level}] ${msg}"
  echo "[${ts}] [${level}] ${msg}" >> "${DEPLOY_LOG}" 2>/dev/null || true
}

log_info()  { log "INFO" "$@"; }
log_warn()  { log "WARN" "$@"; }
log_error() { log "ERROR" "$@"; }
log_audit() { log "AUDIT" "$@"; }

die() {
  log_error "$@"
  exit 1
}

# The backend reads its secrets from copies backend-secrets-init stages (see
# docker-compose.traefik.yml). `up --no-deps` skips that one-shot, so run it first and
# stop on failure; otherwise a rotated secret, or a fresh volume, never reaches the backend.
stage_backend_secrets() {
  compose_cmd run --rm --no-deps backend-secrets-init >/dev/null ||
    die "backend-secrets-init failed; the backend cannot read its secrets"
}

compose_cmd() {
  local env_file listed project anonymous
  env_file="$(env_file_path)"
  local -a compose_options=(--env-file "${env_file}" -f "${COMPOSE_BASE}" -f "${COMPOSE_PROD}")

  # A command that removes a container (an orphan, or one recreated from an image that no longer
  # declares a VOLUME path) leaves that container's anonymous volumes: five per container of the
  # Percona image. chronicle_ops lists them before such a command and removes them after it
  # (selfhost/chronicle_ops/common.py project_volumes_before, after_compose; named volumes are
  # never in the list). For every other command the list is empty.
  # No -p here, so the project is the one Compose resolves for these options: the caller's
  # COMPOSE_PROJECT_NAME, else the one in the --env-file file, else the Compose file's `name:`.
  # project_volumes_before asks Compose and prints that name first.
  listed="$(PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${PROJECT_ROOT}/selfhost" python3 -c \
    'import sys; from chronicle_ops.common import project_volumes_before; count = int(sys.argv[1]); print(*project_volumes_before(sys.argv[2:2 + count], sys.argv[2 + count:]))' \
    "${#compose_options[@]}" "${compose_options[@]}" "$@" </dev/null)" || listed=""
  if [[ -z "$listed" ]]; then
    docker compose "${compose_options[@]}" "$@"
    return $?
  fi
  project="${listed%% *}"
  anonymous="${listed#* }"
  # The subshell has its own signal handlers: an interrupt during Compose still stops Compose, and
  # the removal runs before the caller's handlers do.
  (
    trap : HUP INT TERM
    status=0
    docker compose "${compose_options[@]}" "$@" || status=$?
    # From here a signal ends this at once (after_compose_status stops the Docker call it waits
    # for), and the Docker calls together are limited to AFTER_COMPOSE_SECONDS.
    trap - HUP INT TERM
    after=0
    # shellcheck disable=SC2086 # one volume name per word
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${PROJECT_ROOT}/selfhost" python3 -c \
      'import sys; from chronicle_ops.common import after_compose_status; sys.exit(after_compose_status(sys.argv[1], sys.argv[2:]))' "$project" $anonymous || after=$?
    if (( after > 128 )); then exit "$after"; fi
    exit "$status"
  )
}

env_file_path() {
  if [[ -n "${ENV_FILE_ARG}" ]]; then
    printf '%s\n' "${ENV_FILE_ARG}"
    return $?
  fi

  if [[ -n "${ENVIRONMENT}" && -f "${DOCKER_DIR}/.env.${ENVIRONMENT}.local" ]]; then
    printf '%s\n' "${DOCKER_DIR}/.env.${ENVIRONMENT}.local"
    return $?
  fi

  if [[ -n "${ENVIRONMENT}" && -f "${DOCKER_DIR}/.env.${ENVIRONMENT}" ]]; then
    printf '%s\n' "${DOCKER_DIR}/.env.${ENVIRONMENT}"
    return $?
  fi

  printf '%s\n' "${DOCKER_DIR}/.env"
}

env_value() {
  local env_file="$1"
  local key="$2"
  awk -F= -v key="${key}" '
    $0 ~ /^[[:space:]]*#/ { next }
    $1 == key {
      value = substr($0, index($0, "=") + 1)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
      gsub(/^"|"$/, "", value)
      gsub(/^'\''|'\''$/, "", value)
      print value
    }
  ' "${env_file}" | tail -n 1
}

is_placeholder_value() {
  local value="$1"
  case "${value}" in
    ""|CHANGE_ME*|change-me*|change_me*|*CHANGE_ME*|*change-me*|*example.com*|unknown)
      return 0
      ;;
  esac
  return 1
}

require_env_value() {
  local env_file="$1"
  local key="$2"
  local value
  value="$(env_value "${env_file}" "${key}")"
  if is_placeholder_value "${value}"; then
    die "Environment file '${env_file}' must set a real value for ${key}"
  fi
}

require_env_equals() {
  local env_file="$1"
  local key="$2"
  local expected="$3"
  local value
  value="$(env_value "${env_file}" "${key}")"
  if [[ "${value}" != "${expected}" ]]; then
    die "Environment file '${env_file}' must set ${key}=${expected}"
  fi
}

validate_mobile_signing_config() {
  local env_file="$1"
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PROJECT_ROOT/selfhost" python3 - "$env_file" <<'PY_VALIDATE'
from pathlib import Path
import sys
from chronicle_ops.credentials import validate_mobile_signing_configuration
from chronicle_ops.envfile import read_env

try:
    validate_mobile_signing_configuration(read_env(Path(sys.argv[1])))
except ValueError as error:
    sys.exit(str(error))
PY_VALIDATE
}

require_env_url_scheme() {
  local env_file="$1"
  local key="$2"
  local expected_scheme="$3"
  local value
  value="$(env_value "${env_file}" "${key}")"
  if [[ "${value}" != "${expected_scheme}://"* ]]; then
    die "Environment file '${env_file}' must set ${key} to a ${expected_scheme}:// URL"
  fi
}

file_mode() {
  stat -c "%a" "$1" 2>/dev/null || stat -f "%Lp" "$1"
}

validate_env_file() {
  local env_file
  env_file="$(env_file_path)"

  if [[ ! -f "${env_file}" ]]; then
    die "Environment file '${env_file}' does not exist. Use --env-file or create docker/.env.${ENVIRONMENT}."
  fi
  if [[ ! -r "${env_file}" ]]; then
    die "Environment file '${env_file}' is not readable"
  fi
  if [[ "${ENVIRONMENT}" == "production" ]]; then
    local rel_env_file="${env_file}"
    case "${rel_env_file}" in
      "${PROJECT_ROOT}/"*) rel_env_file="${rel_env_file#"${PROJECT_ROOT}/"}" ;;
    esac
    if git -C "${PROJECT_ROOT}" ls-files --error-unmatch "${rel_env_file}" >/dev/null 2>&1; then
      die "Refusing to deploy production with git-tracked env file '${env_file}'. Copy it to docker/.env.production.local or pass --env-file to an untracked 0600 file."
    fi
    local mode
    mode="$(file_mode "${env_file}")"
    if (( (8#${mode} & 8#077) != 0 )); then
      die "Production env file '${env_file}' must not be readable or writable by group/other users. Run: chmod 600 '${env_file}'"
    fi
  fi

  log_info "Using environment file: ${env_file}"

  require_env_value "${env_file}" "DOMAIN"
  require_env_value "${env_file}" "POSTGRES_PASSWORD"
  require_env_value "${env_file}" "JWT_SECRET"
  require_env_value "${env_file}" "HAZELCAST_SERVER_PASSWORD"
  require_env_value "${env_file}" "HAZELCAST_CLIENT_PASSWORD"
  validate_mobile_signing_config "${env_file}"

  if [[ "${ENVIRONMENT}" == "production" ]]; then
    require_env_value "${env_file}" "CHRONICLE_INTERNAL_WEB_SECRET"
    require_env_value "${env_file}" "CROWDSEC_BOUNCER_API_KEY"
    require_env_value "${env_file}" "GRAFANA_ADMIN_PASSWORD"
    require_env_equals "${env_file}" "CHRONICLE_SECURITY_COOKIE_SECURE" "true"
    require_env_equals "${env_file}" "CHRONICLE_SECURITY_REQUIRE_MFA" "true"
    require_env_equals "${env_file}" "OIDC_ENABLED" "true"
    require_env_value "${env_file}" "OIDC_CLIENT_SECRET"
    local keycloak_default_idp oidc_idp_hint
    keycloak_default_idp="$(env_value "${env_file}" "KEYCLOAK_DEFAULT_IDP")"
    oidc_idp_hint="$(env_value "${env_file}" "OIDC_IDP_HINT")"
    keycloak_default_idp="${keycloak_default_idp:-upstream-oidc}"
    oidc_idp_hint="${oidc_idp_hint:-upstream-oidc}"
    if [[ "${keycloak_default_idp}" != "${oidc_idp_hint}" ]]; then
      die "KEYCLOAK_DEFAULT_IDP and OIDC_IDP_HINT must select the same broker"
    fi
    if [[ "${keycloak_default_idp}" == "upstream-saml" ]]; then
      die "MFA enforcement cannot use the disabled upstream SAML example until current-session AuthnContext is mapped to approved amr/acr assurance"
    fi
    require_env_equals "${env_file}" "CHRONICLE_SECURITY_MFA_IDP_PROOF_VERIFIED" "true"
    require_env_equals "${env_file}" "TESTING_LOGIN_ENABLED" "false"
    require_env_equals "${env_file}" "ALLOW_PRODUCTION_TESTING_LOGIN" "false"
    require_env_equals "${env_file}" "PG_TDE_KEY_PROVIDER" "vault"
    require_env_value "${env_file}" "PG_TDE_VAULT_URL"
    require_env_url_scheme "${env_file}" "PG_TDE_VAULT_URL" "https"
    require_env_value "${env_file}" "PG_TDE_VAULT_TOKEN"
    require_env_equals "${env_file}" "VAULT_ENABLED" "true"
    require_env_value "${env_file}" "VAULT_ADDR"
    require_env_url_scheme "${env_file}" "VAULT_ADDR" "https"
    require_env_value "${env_file}" "VAULT_TOKEN"
  fi
}

# ─────────────────────────────────────────────────────────
# Validation
# ─────────────────────────────────────────────────────────
validate_args() {
  if [[ -z "${ENVIRONMENT}" ]]; then
    die "Missing required --environment flag"
  fi

  if [[ "${ENVIRONMENT}" != "staging" && "${ENVIRONMENT}" != "production" ]]; then
    die "Invalid environment '${ENVIRONMENT}'. Must be 'staging' or 'production'."
  fi

  validate_env_file

  if [[ "${VERIFY_ONLY}" == true ]]; then
    return 0
  fi

  if [[ "${ROLLBACK}" == true || "${ADOPT_LEGACY}" == true ]]; then
    return 0
  fi

  if [[ -z "${IMAGE_TAG}" ]]; then
    die "Missing required --tag flag"
  fi

  case "${IMAGE_TAG}" in
    latest|main|master|develop|dev|staging|production|CHANGE_ME*|change_me*|change-me*)
      die "Refusing mutable or placeholder image tag '${IMAGE_TAG}'. Use a CD-produced sha-* or v* tag."
      ;;
  esac
}

# ─────────────────────────────────────────────────────────
# Deployment records (for restart, rollback and restore)
# ─────────────────────────────────────────────────────────
# ${PROJECT_STATE} holds, for one Compose project on one Docker daemon, files of KEY=value lines:
#   verified  the last deployment that passed every check: TAG, BACKEND_IMAGE, BACKEND_DIGEST,
#             FRONTEND_IMAGE, FRONTEND_DIGEST and SCHEMA, the schema state it was verified on.
#             Written only after a deploy or rollback has passed every check.
#   rollback  the verified deployment before it, the target of `--rollback`.
#   attempt   the deploy in progress (its images and the schema before it); removed when the
#             deploy ends with the backend in a known state. Left behind, it marks a deploy that
#             was killed before it could say what it left.
#   stopped   written when a deploy leaves the backend stopped, or cannot confirm it stopped,
#             after a migration it could not undo; removed by a deploy or rollback that succeeds.
#   recovery-point-required
#             written by adopt_legacy_records before it imports a verified record of an earlier
#             deploy.sh: no deploy migrates while it is there, and deploy removes it only once a
#             verified backup of the verified deployment, in the current bundle format, is
#             recorded with it (take_pre_migration_backup).
#   adopting, adopting.ready
#             the records an adoption imports, written into adopting and renamed to adopting.ready
#             once complete; finish_legacy_import moves them into place, so they are published
#             together even when a run ends half-way.
# The attempted images never enter `verified` or `rollback` before they pass every check.

# The Compose project compose_cmd acts on, as Compose itself resolves it for the same options: the
# shell's COMPOSE_PROJECT_NAME, else the --env-file file's, else docker-compose.traefik.yml's `name:`.
# --no-interpolate: the name needs no image reference, so `--rollback` from a fresh shell can find
# the project's records before it loads the references they hold.
resolve_compose_project() {
  local listed name
  listed="$(docker compose --env-file "$(env_file_path)" -f "${COMPOSE_BASE}" -f "${COMPOSE_PROD}" \
    config --no-interpolate 2>/dev/null)" || return 1
  name="$(awk '/^name:/ { sub(/^name:[[:space:]]*/, ""); gsub(/["'\'']/, ""); print; exit }' <<<"${listed}")"
  [[ "${name}" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || return 1
  printf '%s' "${name}"
}

# Deploy, rollback and restore of one Compose project on one Docker daemon run one at a time,
# whichever checkout runs them: the lock is held from before the first schema read until deploy.sh
# exits, so no other invocation can migrate or restore the database between a schema comparison and
# the start it allows. The kernel releases it when deploy.sh exits.
acquire_project_lock() {
  local status=0
  DEPLOY_PROJECT="$(resolve_compose_project)" ||
    die "Could not resolve the Compose project for $(env_file_path) (docker compose config --no-interpolate)"
  PROJECT_STATE="$(deployment_state_dir "${DEPLOY_PROJECT}")" ||
    die "No deploy records or lock for Compose project ${DEPLOY_PROJECT} (the reason is above); nothing was changed"
  acquire_deployment_lock "${PROJECT_STATE}" || status=$?
  case "${status}" in
    0) ;;
    1) die "Another deploy.sh or restore-chronicle.sh run holds the deploy lock for Compose project ${DEPLOY_PROJECT} (${PROJECT_STATE}.lock); deploy, rollback and restore of a project run one at a time" ;;
    *) die "Could not take the deploy lock ${PROJECT_STATE}.lock (flock and a writable ${DEPLOYMENT_STATE_ROOT} are required)" ;;
  esac
  log_info "Compose project: ${DEPLOY_PROJECT} (records in ${PROJECT_STATE})"
}

# Whether this project has no records under the state root yet and an earlier deploy.sh left some
# in the checkout: the first deploy or rollback after an update adopts them (adopt_legacy_records)
# before anything else, so the update from the published release needs no operator step. Runs
# after finish_legacy_import, so an import that was complete before a run ended counts as done.
legacy_records_pending() {
  [[ ! -e "${PROJECT_STATE}/verified" && ! -e "${PROJECT_STATE}/stopped" && ! -e "${PROJECT_STATE}/attempt" ]] &&
    { [[ -f "${LEGACY_STATE_DIR}/${DEPLOY_PROJECT}/verified" || -f "${LEGACY_STATE_DIR}/${DEPLOY_PROJECT}/stopped" ||
         -f "${LEGACY_STATE_DIR}/${DEPLOY_PROJECT}/attempt" || -f "${LEGACY_STATE_DIR}/current-tag" ]]; }
}

record_value() { # <record file> <KEY>: the value, or nothing
  [[ -f "$1" ]] || return 0
  awk -v key="$2" 'index($0, key "=") == 1 { print substr($0, length(key) + 2) }' "$1"
}

# Returns nonzero when the record could not be written or renamed into place: a caller in a
# conditional context (where Bash's errexit is off, such as the automatic adoption's subshell) sees
# the failure as well.
write_record() { # <record file> <KEY=value>...: replaces the record in one rename
  local file="$1" field
  shift
  for field in "$@"; do
    [[ "${field}" != *$'\n'* ]] || die "Refusing to record a value with a line break (${field%%=*})"
  done
  printf '%s\n' "$@" >"${file}.new" || return 1
  move_record_into_place "${file}.new" "${file}" || return 1
}

# Renames a record file to its exact path, replacing a regular file there and never anything else:
# a directory (or a symbolic link) at the destination would make mv put the record inside it, where
# no run reads it. Returns 1, changing nothing, when the destination is not absent or a regular
# file; GNU mv is also told the destination is no directory (-T).
move_record_into_place() { # <source> <destination>
  [[ -z "$(record_path_problem "$2")" ]] || return 1
  if mv --version >/dev/null 2>&1; then
    mv -f -T "$1" "$2"
  else
    mv -f "$1" "$2"
  fi
}

# The record files of a project's state root that deploy.sh reads and writes.
STATE_RECORDS=(verified rollback stopped attempt recovery-point-required)

# What is wrong with a record path of the state root, and the exact commands that resolve it; nothing
# when the path is absent or a regular file. A directory, a symbolic link or another non-regular file
# there can neither be read as the record nor replaced by one.
record_path_problem() { # <path>
  local path="$1" aside kind name command restore
  [[ -e "${path}" || -L "${path}" ]] || return 0
  [[ -f "${path}" && ! -L "${path}" ]] && return 0
  name="$(basename "${path}")"
  aside="${path}.aside-$(date -u +%Y%m%dT%H%M%SZ)"
  if [[ -L "${path}" ]]; then
    kind="a symbolic link (to $(readlink "${path}")), not a record file"
  elif [[ -d "${path}" ]]; then
    kind="a directory, not a record file"
  else
    kind="not a regular file"
  fi
  printf -v command '%q ' mv "${path}" "${aside}"
  printf '%s is %s, so deploy.sh can neither read the record there nor put one in place. Move it aside with: %s' \
    "${path}" "${kind}" "${command% }"
  if [[ -d "${path}" && ! -L "${path}" && -f "${path}/${name}" ]]; then
    printf -v restore '%q ' mv "${aside}/${name}" "${path}"
    printf '; it holds %s, the %s record an earlier run put inside it: then put that record back with: %s' \
      "${path}/${name}" "${name}" "${restore% }"
  fi
  printf '; then run deploy.sh again.'
}

# Refuses, before anything is read or moved, when a record path of the project's state root is not
# absent or a regular file (record_path_problem): a marker that cannot be read there (an unresolved
# backend's stopped record, the recovery-point requirement) would otherwise be missed.
refuse_irregular_records() {
  local name problem
  for name in "${STATE_RECORDS[@]}"; do
    problem="$(record_path_problem "${PROJECT_STATE}/${name}")"
    [[ -z "${problem}" ]] || die "${problem} Nothing was changed."
  done
}

# Sets the image references from a deployment record.
load_record_refs() { # <record file>
  IMAGE_TAG="$(record_value "$1" TAG)"
  BACKEND_IMAGE="$(record_value "$1" BACKEND_IMAGE)"
  BACKEND_DIGEST="$(record_value "$1" BACKEND_DIGEST)"
  FRONTEND_IMAGE="$(record_value "$1" FRONTEND_IMAGE)"
  FRONTEND_DIGEST="$(record_value "$1" FRONTEND_DIGEST)"
}

current_refs_record() { # <extra KEY=value>...: the record fields of the references in use
  printf '%s\n' "TAG=${IMAGE_TAG}" "BACKEND_IMAGE=${BACKEND_IMAGE}" "BACKEND_DIGEST=${BACKEND_DIGEST}" \
    "FRONTEND_IMAGE=${FRONTEND_IMAGE}" "FRONTEND_DIGEST=${FRONTEND_DIGEST}" "$@"
}

record_attempt() {
  local fields=()
  mapfile -t fields < <(current_refs_record "ENVIRONMENT=${ENVIRONMENT}" "SCHEMA_BEFORE=${PRE_SCHEMA_STATE}" \
    "STARTED=$(date -u +"%Y-%m-%dT%H:%M:%SZ")")
  write_record "${PROJECT_STATE}/attempt" "${fields[@]}"
}

# The deploy ended with the backend in a known state: nothing to carry into the next one.
finish_attempt() {
  rm -f "${PROJECT_STATE}/attempt"
}

# Every check passed: the attempted images on POST_SCHEMA_STATE become the verified deployment,
# and the deployment verified before them the rollback target.
record_verified_deployment() {
  local fields=()
  [[ -n "${POST_SCHEMA_STATE}" ]] || die "Refusing to record a verified deployment without the schema it was verified on"
  if [[ -f "${PROJECT_STATE}/verified" ]]; then
    mv -f "${PROJECT_STATE}/verified" "${PROJECT_STATE}/rollback"
  fi
  mapfile -t fields < <(current_refs_record "SCHEMA=${POST_SCHEMA_STATE}")
  write_record "${PROJECT_STATE}/verified" "${fields[@]}"
  rm -f "${PROJECT_STATE}/stopped"
  finish_attempt
}

record_backend_stopped() { # <reason>
  write_record "${PROJECT_STATE}/stopped" "REASON=$1" "STOP=${BACKEND_STOP}" "SCHEMA=${POST_SCHEMA_STATE}" \
    "BACKEND_CONTAINER_IMAGE=${STOPPED_BACKEND_IMAGE}" "ATTEMPTED_TAG=${IMAGE_TAG}" \
    "AT=$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  finish_attempt
}

# The ids of this Compose project's containers of a service, stopped ones included, one per line.
# Never the daemon-global container_name (chronicle-backend, chronicle-postgres): another Compose
# project on the same Docker daemon can own a container by that name.
service_container_ids() { # <compose service>
  compose_cmd ps --all -q "$1" 2>/dev/null
}

# What Docker reports for this project's backend container now: running (any of them runs),
# stopped (there is one and none runs), or unknown (no container, or no answer).
backend_container_state() {
  local ids id state seen=0
  ids="$(service_container_ids chronicle-backend)" || ids=""
  for id in ${ids}; do
    state="$(docker inspect --format '{{.State.Running}}' "${id}" 2>/dev/null || true)"
    case "${state}" in
      true) printf 'running'; return $? ;;
      false) seen=1 ;;
      *) printf 'unknown'; return $? ;;
    esac
  done
  if (( seen )); then printf 'stopped'; else printf 'unknown'; fi
}

# What the previous run left: a backend a failed deploy stopped (or could not confirm it stopped),
# or a deploy killed mid-way (only its attempt marker). Either way the backend container is not
# known to match the database until a deploy or rollback succeeds. A leftover attempt becomes a
# `stopped` record (backend state unknown) before this run records its own attempt, so the
# evidence survives a later run that fails before it touches the backend.
PREVIOUS_RUN_UNRESOLVED=false
note_previous_run() {
  local stopped="${PROJECT_STATE}/stopped" attempt="${PROJECT_STATE}/attempt"
  if [[ -f "${attempt}" ]]; then
    PREVIOUS_RUN_UNRESOLVED=true
    log_warn "A previous deploy of tag $(record_value "${attempt}" TAG) started at $(record_value "${attempt}" STARTED) never finished"
    if [[ ! -f "${stopped}" ]]; then
      write_record "${stopped}" \
        "REASON=a deploy of tag $(record_value "${attempt}" TAG) started at $(record_value "${attempt}" STARTED) never finished" \
        "STOP=unknown" "SCHEMA=$(record_value "${attempt}" SCHEMA_BEFORE)" "BACKEND_CONTAINER_IMAGE=" \
        "ATTEMPTED_TAG=$(record_value "${attempt}" TAG)" "AT=$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
    fi
  fi
  if [[ -f "${stopped}" ]]; then
    PREVIOUS_RUN_UNRESOLVED=true
    local where="stopped"
    case "$(record_value "${stopped}" STOP)" in
      confirmed) ;;
      running) where="serving after a recovery whose deployment then failed verification" ;;
      *) where="in an unknown state (deploy.sh could not confirm that it stopped)" ;;
    esac
    log_warn "A previous run left the backend ${where} ($(record_value "${stopped}" REASON); schema $(describe_schema_state "$(record_value "${stopped}" SCHEMA)") at $(record_value "${stopped}" AT)); Docker reports it $(backend_container_state) now"
  fi
}

# A one-shot migrate container left by an interrupted deploy may still be changing the schema:
# no deploy or rollback starts until it has exited. An unanswered query refuses as well.
refuse_running_migration() {
  local running
  running="$(docker ps -q --filter "label=com.docker.compose.project=${DEPLOY_PROJECT}" \
    --filter "label=com.docker.compose.service=migrate" 2>/dev/null)" ||
    die "Could not ask Docker whether a migrate container of Compose project ${DEPLOY_PROJECT} still runs"
  if [[ -n "${running}" ]]; then
    die "A migrate container of Compose project ${DEPLOY_PROJECT} is still running ($(tr '\n' ' ' <<<"${running}")): the schema may still be changing. Wait for it to exit (docker ps --filter label=com.docker.compose.service=migrate) before deploying or rolling back."
  fi
}

# docker/restore-chronicle.sh writes restore-in-progress in the project's record folder before it
# first changes the database or its TDE key, and removes it only once a restore has passed its
# final health and database checks. While it is there the database may hold part of a backup (the
# dump loaded, Flyway, TDE or the restored-data checks not done), whatever schema it reports: no
# deploy, rollback or adoption starts on it.
refuse_restore_in_progress() {
  local record="${PROJECT_STATE}/restore-in-progress" rerun
  [[ -e "${record}" || -L "${record}" ]] || return 0
  rerun="$(record_value "${record}" RERUN)"
  log_error "A restore of Compose project ${DEPLOY_PROJECT} has not completed: ${record} records restore-chronicle.sh $(record_value "${record}" BACKUP) into database $(record_value "${record}" DATABASE), started $(record_value "${record}" STARTED) on $(record_value "${record}" HOST). The database may hold a partly restored backup, so deploy.sh changes nothing."
  if [[ -n "${rerun}" ]]; then
    # RERUN is the exact, shell-quoted command restore-chronicle.sh recorded for running it again
    # (its env file, any v2 confirmation, and absolute script, backup and key paths): printed as it
    # is, on a line of its own, with no log prefix, so it can be pasted.
    log_error "Run that restore again until it reports Recovery Complete (it removes the record once its final health and database checks pass), with this command:"
    printf '%s\n' "${rerun}"
    printf '%s\n' "${rerun}" >>"${DEPLOY_LOG}" 2>/dev/null || true
  else
    log_error "The record predates restore-chronicle.sh recording the command to run it again (RERUN), so deploy.sh has no exact command to print. The restore was of backup $(record_value "${record}" BACKUP); run restore-chronicle.sh for that backup again, with the key and env file of the interrupted run, until it reports Recovery Complete."
  fi
  exit 1
}

# ─────────────────────────────────────────────────────────
# Health checks
# ─────────────────────────────────────────────────────────
# What Docker reports from the Compose service's own healthcheck: healthy, starting, unhealthy,
# none (no healthcheck), absent (no container) or unknown. The production Compose files publish no
# host port for the backend (40320) or the frontend (8080): Traefik reaches them on the Compose
# network, so the host cannot probe them itself. Each service's healthcheck already runs the
# readiness request inside its container (docker-compose.traefik.yml).
service_health() {
  local compose_service="$1" container
  container="$(compose_cmd ps -q "${compose_service}" 2>/dev/null | sed -n 1p)" || container=""
  if [[ -z "${container}" ]]; then
    printf 'absent'
    return $?
  fi
  docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
    "${container}" 2>/dev/null || printf 'unknown'
}

wait_for_healthy() {
  local service="$1"
  local compose_service="$2"
  local timeout="$3"
  local elapsed=0
  local interval=5
  local health=""

  log_info "Waiting for ${service} to become healthy (timeout: ${timeout}s)..."

  while [[ ${elapsed} -lt ${timeout} ]]; do
    health="$(service_health "${compose_service}")"
    if [[ "${health}" == healthy ]]; then
      log_info "${service} healthy after ${elapsed}s"
      return 0
    fi
    sleep "${interval}"
    elapsed=$((elapsed + interval))
  done

  log_error "${service} failed to become healthy after ${timeout}s (Docker reports ${health:-nothing} for ${compose_service})"
  return 1
}

verify_deployment() {
  local failed=0

  log_info "Verifying deployment health..."

  # Container states. Every serving service of the selected configuration (`docker compose config`,
  # with the profiles in force: each service that restarts, as opposed to the one-shot init and
  # migrate services) must have a container that runs and, when it has a healthcheck, is healthy:
  # the ingress (Traefik) owns the published port, so without it the deployment cannot be reached
  # however healthy the backend is. `ps --all` lists stopped containers too. Neither listing may be
  # missing: a failed command, no output, or output that is not Compose's JSON is a failed
  # verification, never an empty list of problems.
  # The model Compose prints is interpolated, PostgreSQL passwords included: it goes from Compose to
  # the projection through a pipe, never into a variable or onto a command line (every user of the
  # host can read process arguments), and only the projection leaves it: one line per serving
  # service, "<service> <1 when it has an enabled healthcheck, else 0>".
  local inventory serving problems
  if ! serving="$(compose_cmd config --format json 2>/dev/null | python3 -I -c '
import json, sys
try:
    services = json.load(sys.stdin)["services"]
    assert isinstance(services, dict) and services
except (ValueError, KeyError, TypeError, AssertionError):
    sys.exit("docker compose config failed or printed no services")
for name, spec in sorted(services.items()):
    if not isinstance(spec, dict) or str(spec.get("restart", "no")) == "no":
        continue
    check = spec.get("healthcheck")
    if not isinstance(name, str) or not name or any(c.isspace() for c in name):
        sys.exit("docker compose config printed a service name that is not one word")
    print(name, int(isinstance(check, dict) and bool(check) and not check.get("disable")))
' 2>&1)"; then
    log_error "The services of the selected configuration could not be read: ${serving}"
    failed=1
  elif ! inventory="$(compose_cmd ps --all --format json 2>/dev/null)"; then
    log_error "docker compose ps failed: the container inventory could not be read"
    failed=1
  elif ! problems="$(python3 -I -c '
import json, os, sys
with os.fdopen(3) as projection:
    serving = {name: checked == "1" for name, checked in (line.split() for line in projection if line.strip())}
text = sys.stdin.read().strip()
if not text:
    sys.exit("docker compose ps printed no containers")
try:
    if text.startswith("["):
        containers = json.loads(text)
    else:
        containers = [json.loads(line) for line in text.splitlines() if line.strip()]
except ValueError as error:
    sys.exit("docker compose ps printed something that is not JSON (%s)" % error)
if not all(isinstance(c, dict) for c in containers):
    sys.exit("docker compose ps printed JSON that is not a list of containers")
by_service = {}
for c in containers:
    by_service.setdefault(c.get("Service"), []).append(c)
for name, checked in sorted(serving.items()):
    found = by_service.get(name)
    if not found:
        print("%s: no container" % name)
        continue
    for c in found:
        state = c.get("State") or "unknown"
        health = c.get("Health") or ""
        if state != "running":
            print("%s: %s" % (name, state))
        elif checked and health != "healthy":
            print("%s: %s" % (name, health or "no health reported"))
' 3<<<"${serving}" <<<"${inventory}" 2>&1)"; then
    log_error "Container inventory invalid: ${problems}"
    failed=1
  elif [[ -n "${problems}" ]]; then
    log_error "Unhealthy containers detected:"
    echo "${problems}" | while read -r line; do log_error "  ${line}"; done
    failed=1
  fi

  # Backend dependency-aware readiness and frontend health, as each service's Compose
  # healthcheck reports them from inside its container.
  local health
  health="$(service_health chronicle-backend)"
  if [[ "${health}" != healthy ]]; then
    log_error "Backend readiness check failed (Docker reports ${health} for chronicle-backend)"
    failed=1
  else
    log_info "Backend readiness check passed"
  fi
  health="$(service_health chronicle-frontend)"
  if [[ "${health}" != healthy ]]; then
    log_error "Frontend health check failed (Docker reports ${health} for chronicle-frontend)"
    failed=1
  else
    log_info "Frontend health check passed"
  fi

  # PostgreSQL (via compose exec)
  if ! compose_cmd exec -T postgres pg_isready -q 2>/dev/null; then
    log_error "PostgreSQL health check failed"
    failed=1
  else
    log_info "PostgreSQL health check passed"
  fi

  if [[ ${failed} -ne 0 ]]; then
    log_error "Deployment verification FAILED"
    return 1
  fi

  log_info "Deployment verification PASSED"
  return 0
}

# ─────────────────────────────────────────────────────────
# Image operations
# ─────────────────────────────────────────────────────────
pull_images() {
  log_info "Resolving immutable image refs for release tag ${IMAGE_TAG}"

  if [[ "${DRY_RUN}" == true ]]; then
    log_info "[DRY RUN] Would pull images"
    return 0
  fi

  if [[ -n "${BACKEND_DIGEST}" ]]; then
    [[ "${BACKEND_DIGEST}" =~ ^[0-9a-f]{64}$ ]] || die "BACKEND_DIGEST must be 64 lowercase SHA-256 hex characters"
    docker pull "${BACKEND_IMAGE}@sha256:${BACKEND_DIGEST}" || die "Failed to pull pinned backend image"
  else
    docker pull "${BACKEND_IMAGE}:${IMAGE_TAG}" || die "Failed to pull backend image"
    BACKEND_DIGEST="$(resolve_image_digest "${BACKEND_IMAGE}:${IMAGE_TAG}" "${BACKEND_IMAGE}")"
  fi
  if [[ -n "${FRONTEND_DIGEST}" ]]; then
    [[ "${FRONTEND_DIGEST}" =~ ^[0-9a-f]{64}$ ]] || die "FRONTEND_DIGEST must be 64 lowercase SHA-256 hex characters"
    docker pull "${FRONTEND_IMAGE}@sha256:${FRONTEND_DIGEST}" || die "Failed to pull pinned frontend image"
  else
    docker pull "${FRONTEND_IMAGE}:${IMAGE_TAG}" || die "Failed to pull frontend image"
    FRONTEND_DIGEST="$(resolve_image_digest "${FRONTEND_IMAGE}:${IMAGE_TAG}" "${FRONTEND_IMAGE}")"
  fi

  log_info "Images pulled successfully"
}

resolve_image_digest() { # <pulled reference> <repository>
  local reference=$1 repository=$2 repo_digest digest
  local listed
  listed="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$reference")" \
    || die "Could not read immutable repository digest for ${reference}"
  while IFS= read -r repo_digest; do
    case "$repo_digest" in
      "${repository}"@sha256:*)
        digest=${repo_digest#"${repository}"@sha256:}
        [[ "$digest" =~ ^[0-9a-f]{64}$ ]] && { printf '%s' "$digest"; return 0; }
        ;;
    esac
  done <<< "$listed"
  die "Pulled image ${reference} did not expose a validated repository digest"
}

# ─────────────────────────────────────────────────────────
# Schema state (which migrations have committed)
# ─────────────────────────────────────────────────────────
# "<max successful version>|<history rows>|<max installed_rank>" from flyway_schema_history, or
# "none" before the first migration. Any committed migration changes it. The query runs in the
# postgres container with that container's own credentials; nothing secret is on the host argv.
PRE_SCHEMA_STATE=""          # read before the backend stops; empty when it could not be read
POST_SCHEMA_STATE=""         # read after the migration (or after it failed)
MIGRATION_STARTED=false      # the migrate service has been started in this deploy
MIGRATION_RUNNING=false      # deploy.sh is waiting for the migrate service
DATABASE_NAME=""             # the database the postgres service runs, read from it (read_database_identity)
DATABASE_ROLE=""             # the role Compose gives the postgres service (POSTGRES_USER)
BACKUP_NOTE=""               # why this deploy took no verified pre-migration backup, when it took none
STOPPED_BACKEND_IMAGE=""     # the image the backend container ran before this deploy stopped it
PRIOR_BACKEND_ID=""          # the id of that container (docker inspect .Id), read before it stopped
BACKEND_TRUSTED_AT_START=false  # that container was serving when this deploy began, no earlier run left
                                # the backend unresolved, and it runs the last verified backend image
BACKEND_STOP="unknown"       # confirmed: Docker reports the backend container not running after deploy.sh stopped it
STARTED_FAILURE=""           # why the deploy failed after the new backend started

SCHEMA_STATE_SQL=""
read -r -d '' SCHEMA_STATE_SQL <<'SQL' || true
SELECT to_regclass('public.flyway_schema_history') IS NOT NULL AS has_history \gset
\if :has_history
SELECT coalesce(max(version::int) FILTER (WHERE success AND version ~ '^[0-9]+$'), 0)
       || '|' || count(*) || '|' || coalesce(max(installed_rank), 0)
FROM public.flyway_schema_history;
\else
SELECT 'none';
\endif
SQL

read_schema_state() {
  local state
  # shellcheck disable=SC2016 # expanded by the shell in the postgres container
  state="$(compose_cmd exec -T postgres sh -euc \
    'export PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}"; exec psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' \
    2>/dev/null <<<"${SCHEMA_STATE_SQL}")" || return 1
  [[ "${state}" == none || "${state}" =~ ^[0-9]+\|[0-9]+\|[0-9]+$ ]] || return 1
  printf '%s' "${state}"
}

# "<database>|<role>" of the postgres service, as its own POSTGRES_DB and POSTGRES_USER name them:
# the database every migration, backup and restore of this deployment acts on.
read_database_identity() {
  local identity
  # shellcheck disable=SC2016 # expanded by the shell in the postgres container
  identity="$(compose_cmd exec -T postgres sh -euc \
    'export PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}"; exec psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' \
    2>/dev/null <<<"SELECT current_database() || '|' || current_user;")" || return 1
  [[ "${identity}" =~ ^[A-Za-z_][A-Za-z0-9_]*\|[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  printf '%s' "${identity}"
}

read_database() {
  local identity
  if identity="$(read_database_identity)"; then
    DATABASE_NAME="${identity%%|*}"
    DATABASE_ROLE="${identity#*|}"
    log_info "Database: ${DATABASE_NAME} (role ${DATABASE_ROLE}) in Compose project ${DEPLOY_PROJECT}"
  else
    log_warn "Could not read the database name from the postgres service"
  fi
}

describe_schema_state() {
  case "$1" in
    "") printf 'unknown (could not be read)' ;;
    none) printf 'no migrations applied (flyway_schema_history absent)' ;;
    *) printf 'V%s (%s history rows, last installed_rank %s)' "${1%%|*}" "$(cut -d'|' -f2 <<<"$1")" "${1##*|}" ;;
  esac
}

# True only when both reads succeeded and no migration committed in between.
schema_unchanged() {
  [[ -n "${PRE_SCHEMA_STATE}" && -n "${POST_SCHEMA_STATE}" && "${PRE_SCHEMA_STATE}" == "${POST_SCHEMA_STATE}" ]]
}

# ─────────────────────────────────────────────────────────
# Fail closed after a migration committed
# ─────────────────────────────────────────────────────────
# The previous backend image cannot run on a schema a later migration changed (V13 removed the
# zone-fill function the old Android drainer calls), and deploy.sh takes no dump before migrating,
# so it cannot put database and image back together itself. Once a migration may have committed,
# every failure leaves the backend stopped and prints the state and the restore command.
#
# The self-host updater's pre-update dump and rollback (`./chronicle rollback --from`,
# selfhost/chronicle_ops/restore.py rollback) belong to a selfhost/ release directory, which this
# Compose deployment does not have. This route's restore is docker/restore-chronicle.sh: it
# restores a docker/backup-chronicle.sh bundle into the Compose project and database it is given,
# migrates it with the backend image Compose is given, and starts the stack on those images.

# "<max version>|<successful history rows>" a backup bundle's manifest records, or nothing.
bundle_schema() { # <bundle>
  python3 -I -c '
import json, sys
try:
    flyway = json.load(open(sys.argv[1]))["flyway"]
    if flyway.get("failed_entry_count") == 0:
        print("%d|%d" % (int(flyway["max_version"]), int(flyway["successful_entry_count"])))
except (OSError, ValueError, KeyError, TypeError):
    pass
' "$1/manifest.json" 2>/dev/null
}

# The bundle format a manifest records (schema_version), or nothing.
bundle_format() { # <bundle>
  python3 -I -c '
import json, sys
try:
    version = json.load(open(sys.argv[1]))["schema_version"]
except (OSError, ValueError, KeyError, TypeError):
    sys.exit(1)
if isinstance(version, int) and not isinstance(version, bool):
    print(version)
' "$1/manifest.json" 2>/dev/null || true
}

# A backup bundle is of this deployment when its manifest names this Compose project, database
# and role (docker/backup-format.sh manifest_deployment).
bundle_matches_deployment() { # <bundle>
  [[ -n "${DATABASE_NAME}" && -f "$1/manifest.json" ]] || return 1
  [[ "$(manifest_deployment "$1/manifest.json" || true)" == "${DEPLOY_PROJECT}|${DATABASE_NAME}|${DATABASE_ROLE}" ]]
}

# When a bundle was taken (its manifest's timestamp), or nothing.
bundle_taken_at() { # <bundle>
  python3 -I -c '
import json, sys
try:
    taken = json.load(open(sys.argv[1]))["timestamp"]
except (OSError, ValueError, KeyError, TypeError):
    sys.exit(1)
if isinstance(taken, str) and taken:
    print(taken)
' "$1/manifest.json" 2>/dev/null || true
}

# The artifacts a bundle's manifest requires that the bundle lacks (missing or empty), one per line;
# "manifest.json" when the manifest lists none it can be checked against.
bundle_missing_artifacts() { # <bundle>
  python3 -I -c '
import json, os, sys
bundle = sys.argv[1]
try:
    required = json.load(open(os.path.join(bundle, "manifest.json")))["required_artifacts"]
except (OSError, ValueError, KeyError, TypeError):
    required = None
if not isinstance(required, list) or not required or not all(isinstance(name, str) for name in required):
    print("manifest.json")
    sys.exit(0)
for name in required:
    path = os.path.join(bundle, name)
    if "/" in name or not os.path.isfile(path) or os.path.getsize(path) == 0:
        print(name)
' "$1" 2>/dev/null || printf 'manifest.json\n'
}

# The SHA-256 of a file, read in 1 MiB chunks (an encrypted dump can be many gigabytes), or nothing.
file_sha256() { # <file>
  python3 -I -c '
import hashlib, sys
digest = hashlib.sha256()
try:
    with open(sys.argv[1], "rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            digest.update(chunk)
except OSError:
    sys.exit(1)
print(digest.hexdigest())
' "$1" 2>/dev/null || true
}

# "<name>:<sha256>,..." of a bundle's manifest.json and every artifact it requires, in manifest
# order, or nothing when the manifest cannot be read.
bundle_files_sha256() { # <bundle>
  python3 -I -c '
import hashlib, json, os, sys
bundle = sys.argv[1]
def digest(name):
    sha256 = hashlib.sha256()
    try:
        with open(os.path.join(bundle, name), "rb") as source:
            for chunk in iter(lambda: source.read(1 << 20), b""):
                sha256.update(chunk)
    except OSError:
        return "missing"
    return sha256.hexdigest()
try:
    names = ["manifest.json"] + list(json.load(open(os.path.join(bundle, "manifest.json")))["required_artifacts"])
except (OSError, ValueError, KeyError, TypeError):
    sys.exit(1)
print(",".join("%s:%s" % (name, digest(name)) for name in names))
' "$1" 2>/dev/null || true
}

# The names whose fingerprint differs between two bundle_files_sha256 lists, comma-separated.
changed_bundle_files() { # <recorded> <now>
  python3 -I -c '
import sys
recorded = dict(item.split(":", 1) for item in sys.argv[1].split(",") if ":" in item)
now = dict(item.split(":", 1) for item in sys.argv[2].split(",") if ":" in item)
print(",".join(sorted(name for name in set(recorded) | set(now) if recorded.get(name) != now.get(name))))
' "$1" "$2"
}

# A backup bundle is of a schema state "<version>|<rows>|<rank>" when its manifest records that
# version and that many successful history rows (and no failed one).
bundle_matches_schema() { # <bundle> <schema state>
  local schema="$2"
  [[ -n "${schema}" && "${schema}" != none && -f "$1/manifest.json" ]] || return 1
  [[ "$(bundle_schema "$1")" == "${schema%%|*}|$(cut -d'|' -f2 <<<"${schema}")" ]]
}

# Before the backend stops for the migration, a backup of the database the last verified
# deployment runs on: docker/backup-chronicle.sh --full, then --verify of that bundle, for this
# deployment's database. Recorded with the verified deployment (BACKUP), because together they
# are what docker/restore-chronicle.sh can put back if the migration cannot be undone. Taken only
# while the database is on the verified schema: a backup of any other schema has no images known
# to run on it. Without one the deploy goes on, and a failure later says recovery is unavailable.
take_pre_migration_backup() {
  local verified="${PROJECT_STATE}/verified" schema backup_script="${DOCKER_DIR}/backup-chronicle.sh" bundle fields=()
  local files_sha256="" key_sha256="" changed=""
  local published="${PROJECT_STATE}/backup-published"
  schema="$(record_value "${verified}" SCHEMA)"
  if [[ ! -f "${verified}" ]]; then
    BACKUP_NOTE="no verified deployment is recorded, so a backup would have no images known to run on it"
  elif [[ -z "${PRE_SCHEMA_STATE}" || "${PRE_SCHEMA_STATE}" != "${schema}" ]]; then
    BACKUP_NOTE="the database is on $(describe_schema_state "${PRE_SCHEMA_STATE}"), not on the verified deployment's $(describe_schema_state "${schema}")"
  elif [[ -z "${DATABASE_NAME}" ]]; then
    BACKUP_NOTE="the deployment's database name could not be read from the postgres service"
  elif [[ ! -x "${backup_script}" ]]; then
    BACKUP_NOTE="${backup_script} is missing or not executable"
  fi
  if [[ -n "${BACKUP_NOTE}" ]]; then
    log_warn "No pre-migration backup: ${BACKUP_NOTE}"
    return 0
  fi
  log_info "Taking a verified backup of database ${DATABASE_NAME} ($(describe_schema_state "${PRE_SCHEMA_STATE}")) before migrating..."
  mkdir -p "${BACKUP_ROOT}"
  rm -f "${published}"
  # The bundle is the one this backup run says it published (CHRONICLE_BACKUP_PUBLISHED_FILE), never
  # the newest in the folder: another backup job can publish one at any moment.
  if ! COMPOSE_PROJECT_NAME="${DEPLOY_PROJECT}" POSTGRES_DB="${DATABASE_NAME}" POSTGRES_USER="${DATABASE_ROLE}" \
       CHRONICLE_BACKUP_ENV_FILE="$(env_file_path)" CHRONICLE_BACKUP_ROOT="${BACKUP_ROOT}" \
       CHRONICLE_BACKUP_KEY="${BACKUP_KEY}" CHRONICLE_BACKUP_PUBLISHED_FILE="${published}" "${backup_script}" --full; then
    BACKUP_NOTE="docker/backup-chronicle.sh --full failed (output above)"
  else
    bundle="$(head -n 1 "${published}" 2>/dev/null || true)"
    rm -f "${published}"
    if [[ -z "${bundle}" || "$(dirname "${bundle}")" != "${BACKUP_ROOT}" || ! -d "${bundle}" ]]; then
      BACKUP_NOTE="docker/backup-chronicle.sh --full did not report a bundle it published in ${BACKUP_ROOT}"
    elif [[ "$(bundle_format "${bundle}")" != "${BACKUP_MANIFEST_VERSION}" ]]; then
      BACKUP_NOTE="${bundle} has bundle format $(bundle_format "${bundle}" | grep . || echo unknown), not the current ${BACKUP_MANIFEST_VERSION}"
    elif ! bundle_matches_deployment "${bundle}"; then
      BACKUP_NOTE="${bundle} was taken of $(manifest_deployment "${bundle}/manifest.json" || echo 'an unnamed deployment') (project|database|role), not ${DEPLOY_PROJECT}|${DATABASE_NAME}|${DATABASE_ROLE}"
    else
      # What is verified: the key's bytes and every payload's, read before --verify and again after
      # it. Only when both reads agree are they the bytes the verifier decrypted; they are recorded
      # with the backup, so the restore command is printed later only for that key and that bundle
      # (print_recovery). A key rotated or a payload rewritten while --verify ran (or as it
      # returned) is not recorded.
      files_sha256="$(bundle_files_sha256 "${bundle}")"
      key_sha256="$(file_sha256 "${BACKUP_KEY}")"
      if ! COMPOSE_PROJECT_NAME="${DEPLOY_PROJECT}" POSTGRES_DB="${DATABASE_NAME}" POSTGRES_USER="${DATABASE_ROLE}" \
           CHRONICLE_BACKUP_ENV_FILE="$(env_file_path)" CHRONICLE_BACKUP_ROOT="${BACKUP_ROOT}" \
           CHRONICLE_BACKUP_KEY="${BACKUP_KEY}" "${backup_script}" --verify "${bundle}"; then
        BACKUP_NOTE="docker/backup-chronicle.sh --verify ${bundle} failed (output above)"
      elif [[ "$(file_sha256 "${BACKUP_KEY}")" != "${key_sha256}" ]]; then
        BACKUP_NOTE="the backup key ${BACKUP_KEY} changed while ${bundle} was being verified"
      elif ! changed="$(changed_bundle_files "${files_sha256}" "$(bundle_files_sha256 "${bundle}")")" || [[ -n "${changed}" ]]; then
        BACKUP_NOTE="${bundle} changed while it was being verified (${changed:-its fingerprints could not be compared})"
      elif ! bundle_matches_schema "${bundle}" "${PRE_SCHEMA_STATE}"; then
        BACKUP_NOTE="${bundle} records schema $(bundle_schema "${bundle}"), not $(describe_schema_state "${PRE_SCHEMA_STATE}")"
      fi
    fi
  fi
  if [[ -z "${BACKUP_NOTE}" ]]; then
    if [[ -z "${files_sha256}" ]]; then
      BACKUP_NOTE="the manifest of the verified bundle ${bundle} could not be read to fingerprint it"
    elif [[ "${files_sha256}" == *:missing* ]]; then
      BACKUP_NOTE="the verified bundle ${bundle} lacks $(tr ',' '\n' <<<"${files_sha256}" | sed -n 's/:missing$//p' | paste -sd, -)"
    elif [[ -z "${key_sha256}" ]]; then
      BACKUP_NOTE="the backup key ${BACKUP_KEY} could not be read to fingerprint it"
    fi
  fi
  if [[ -n "${BACKUP_NOTE}" ]]; then
    log_warn "No verified pre-migration backup: ${BACKUP_NOTE}"
    return 0
  fi
  mapfile -t fields < <(grep -v -e '^BACKUP=' -e '^BACKUP_KEY=' -e '^BACKUP_PROJECT=' -e '^BACKUP_DATABASE=' \
    -e '^BACKUP_ROLE=' -e '^BACKUP_FILES_SHA256=' -e '^BACKUP_KEY_SHA256=' "${verified}")
  write_record "${verified}" "${fields[@]}" "BACKUP=${bundle}" "BACKUP_KEY=${BACKUP_KEY}" \
    "BACKUP_PROJECT=${DEPLOY_PROJECT}" "BACKUP_DATABASE=${DATABASE_NAME}" "BACKUP_ROLE=${DATABASE_ROLE}" \
    "BACKUP_FILES_SHA256=${files_sha256}" "BACKUP_KEY_SHA256=${key_sha256}"
  log_info "Verified pre-migration backup: ${bundle}"
}

# How to put database and images back together: the restore command for a deployment record's
# images (the last verified deployment for a failed deploy, the rollback target for a refused
# rollback) and the verified backup recorded with them, bound to this deployment's Compose
# project and database. When any of those is missing, it says recovery by restore is unavailable
# and why, and prints no command.
print_recovery() { # <record file>
  local record="$1" schema backup missing=() field command key absent taken_at changed
  schema="$(record_value "${record}" SCHEMA)"
  backup="$(record_value "${record}" BACKUP)"
  key="$(record_value "${record}" BACKUP_KEY)"
  if [[ ! -f "${record}" ]]; then
    missing+=("no verified deployment is recorded for Compose project ${DEPLOY_PROJECT}, so no images are known to run on any backup's schema (the stopped backend ran ${STOPPED_BACKEND_IMAGE:-an image deploy.sh could not read})")
  else
    for field in BACKEND_IMAGE FRONTEND_IMAGE; do
      [[ -n "$(record_value "${record}" "${field}")" ]] || missing+=("the record ${record} names no ${field}")
    done
    for field in BACKEND_DIGEST FRONTEND_DIGEST; do
      [[ "$(record_value "${record}" "${field}")" =~ ^[0-9a-f]{64}$ ]] || missing+=("the record ${record} has no valid ${field}")
    done
    log_error "Last verified deployment: tag $(record_value "${record}" TAG), backend $(record_value "${record}" BACKEND_IMAGE)@sha256:$(record_value "${record}" BACKEND_DIGEST), frontend $(record_value "${record}" FRONTEND_IMAGE)@sha256:$(record_value "${record}" FRONTEND_DIGEST), on $(describe_schema_state "${schema}")"
    if [[ -z "${backup}" ]]; then
      missing+=("no verified backup of $(describe_schema_state "${schema}") was taken before migrating${BACKUP_NOTE:+ (${BACKUP_NOTE})}")
    elif [[ ! -d "${backup}" ]] || ! bundle_matches_schema "${backup}" "${schema}"; then
      missing+=("the recorded backup ${backup} is gone or no longer records $(describe_schema_state "${schema}")")
    elif [[ "$(record_value "${record}" BACKUP_PROJECT)" != "${DEPLOY_PROJECT}" ]]; then
      missing+=("the recorded backup ${backup} was taken for Compose project $(record_value "${record}" BACKUP_PROJECT), not ${DEPLOY_PROJECT}")
    elif [[ -n "${DATABASE_NAME}" ]] && ! bundle_matches_deployment "${backup}"; then
      missing+=("the recorded backup ${backup} names $(manifest_deployment "${backup}/manifest.json" || echo 'no deployment') (project|database|role), not ${DEPLOY_PROJECT}|${DATABASE_NAME}|${DATABASE_ROLE}")
    fi
  fi
  # Every input the printed command needs: the deployment's identity (so the backup can be matched
  # to it), the backup's database and role, its key, and every payload its manifest requires.
  if [[ -z "${DATABASE_NAME}" ]]; then
    missing+=("the deployment's database could not be read from the postgres service, so no backup can be matched to it")
  fi
  if [[ -n "${backup}" && -z "$(record_value "${record}" BACKUP_DATABASE)" ]]; then
    missing+=("the record ${record} does not name the database the backup ${backup} was taken of")
  elif [[ -n "${backup}" && -n "${DATABASE_NAME}" && "$(record_value "${record}" BACKUP_DATABASE)" != "${DATABASE_NAME}" ]]; then
    missing+=("the backup ${backup} is of database $(record_value "${record}" BACKUP_DATABASE), and the deployment runs database ${DATABASE_NAME}")
  fi
  if [[ -n "${backup}" ]]; then
    if [[ -z "$(record_value "${record}" BACKUP_ROLE)" ]]; then
      missing+=("the record ${record} does not name the role the backup ${backup} restores as")
    elif [[ -n "${DATABASE_ROLE}" && "$(record_value "${record}" BACKUP_ROLE)" != "${DATABASE_ROLE}" ]]; then
      missing+=("the backup ${backup} restores as role $(record_value "${record}" BACKUP_ROLE), and the deployment runs as ${DATABASE_ROLE}")
    fi
    if [[ -z "${key}" || ! -f "${key}" || ! -r "${key}" || ! -s "${key}" ]]; then
      missing+=("the backup key ${key:-(none recorded)} is missing, empty or unreadable")
    fi
    if [[ -d "${backup}" ]]; then
      absent="$(bundle_missing_artifacts "${backup}" | paste -sd, -)"
      [[ -z "${absent}" ]] || missing+=("the backup ${backup} lacks ${absent}")
    fi
    # The same key and the same bytes that were verified (take_pre_migration_backup): a key rotated
    # in place or a truncated payload would make the restore fail.
    if [[ -z "$(record_value "${record}" BACKUP_FILES_SHA256)" || -z "$(record_value "${record}" BACKUP_KEY_SHA256)" ]]; then
      missing+=("the record ${record} holds no fingerprint of the backup ${backup} and its key as verified")
    else
      if [[ -n "${key}" && -f "${key}" && "$(file_sha256 "${key}")" != "$(record_value "${record}" BACKUP_KEY_SHA256)" ]]; then
        missing+=("the backup key ${key} changed since the backup was verified")
      fi
      changed="$(changed_bundle_files "$(record_value "${record}" BACKUP_FILES_SHA256)" "$(bundle_files_sha256 "${backup}")")"
      [[ -z "${changed}" ]] || missing+=("the backup ${backup} changed since it was verified (${changed})")
    fi
  fi
  if (( ${#missing[@]} > 0 )); then
    log_error "No restore command: recovery by restore is unavailable because $(printf '%s; ' "${missing[@]}" | sed 's/; $//')."
    return 0
  fi
  taken_at="$(bundle_taken_at "${backup}")"
  if [[ -n "${BACKUP_NOTE}" ]]; then
    # This deploy took no backup of its own (BACKUP_NOTE says why); the record's is from an earlier
    # deploy, and everything written since then is lost by the restore.
    log_error "This deploy took no verified backup of its own (${BACKUP_NOTE}). The command below restores the earlier backup ${backup}, taken at ${taken_at:-an unrecorded time}: every write accepted since then is lost."
  fi
  log_error "The restore replaces database $(record_value "${record}" BACKUP_DATABASE) of Compose project ${DEPLOY_PROJECT} with backup ${backup} (taken at ${taken_at:-an unrecorded time}) and starts the verified images on it; writes accepted after that backup are lost."
  printf -v command '%q ' \
    "COMPOSE_PROJECT_NAME=${DEPLOY_PROJECT}" \
    "POSTGRES_DB=$(record_value "${record}" BACKUP_DATABASE)" "POSTGRES_USER=$(record_value "${record}" BACKUP_ROLE)" \
    "BACKEND_IMAGE=$(record_value "${record}" BACKEND_IMAGE)" "BACKEND_DIGEST=$(record_value "${record}" BACKEND_DIGEST)" \
    "FRONTEND_IMAGE=$(record_value "${record}" FRONTEND_IMAGE)" "FRONTEND_DIGEST=$(record_value "${record}" FRONTEND_DIGEST)" \
    "CHRONICLE_RESTORE_ENV_FILE=$(env_file_path)" "CHRONICLE_DEPLOY_STATE_ROOT=${DEPLOYMENT_STATE_ROOT}" \
    "${DOCKER_DIR}/restore-chronicle.sh" "${backup}" "$(record_value "${record}" BACKUP_KEY)"
  log_error "To restore database and images together, run:"
  log_error "  ${command% }"
}

# Why the verified images cannot simply come back: the reason for the report, or nothing when they can.
verified_images_blocked() {
  local verified="${PROJECT_STATE}/verified" schema
  schema="$(record_value "${verified}" SCHEMA)"
  if [[ ! -f "${verified}" ]]; then
    printf 'no verified deployment is recorded for Compose project %s' "${DEPLOY_PROJECT}"
  elif [[ -z "${schema}" || -z "${POST_SCHEMA_STATE}" || "${POST_SCHEMA_STATE}" != "${schema}" ]]; then
    printf 'the database is on %s, and the last verified deployment ran on %s' \
      "$(describe_schema_state "${POST_SCHEMA_STATE}")" "$(describe_schema_state "${schema}")"
  fi
}

report_fail_closed() { # <reason>
  local reason="$1" blocked
  blocked="$(verified_images_blocked)"
  record_backend_stopped "${reason}"
  log_audit "DEPLOY_FAILED_CLOSED reason=${reason// /_} project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} tag=${IMAGE_TAG} backend=${BACKEND_STOP} schema_before=${PRE_SCHEMA_STATE:-unknown} schema_now=${POST_SCHEMA_STATE:-unknown}"
  log_error "DEPLOY FAILED CLOSED: ${reason}"
  if [[ "${BACKEND_STOP}" == confirmed ]]; then
    log_error "The backend is stopped (Docker reports container chronicle-backend not running) and deploy.sh did not restart it: ${blocked:-the previous backend container is not known to run on this schema}."
  else
    log_error "The backend's state is unknown: deploy.sh could not confirm that container chronicle-backend stopped, and it may still be serving. Stop it (docker compose -p ${DEPLOY_PROJECT} stop chronicle-backend) and check: docker inspect --format '{{.State.Running}}' chronicle-backend"
    log_error "deploy.sh did not restart the previous backend: ${blocked:-the previous backend container is not known to run on this schema}."
  fi
  log_error "Schema before this deploy: $(describe_schema_state "${PRE_SCHEMA_STATE}")"
  log_error "Schema now: $(describe_schema_state "${POST_SCHEMA_STATE}")"
  if [[ "${MIGRATION_RUNNING}" == true ]]; then
    log_error "deploy.sh stopped while the migrate service ran; check that it has exited: docker compose ps -a migrate"
  fi
  log_error "Deployed images: backend ${BACKEND_IMAGE}@sha256:${BACKEND_DIGEST}, frontend ${FRONTEND_IMAGE}@sha256:${FRONTEND_DIGEST} (tag ${IMAGE_TAG})"
  log_error "Do not start the previous backend on this database (docker compose start chronicle-backend, deploy.sh --rollback)."
  print_recovery "${PROJECT_STATE}/verified"
  log_error "Or keep the migrated database: fix the cause and run deploy.sh again with a backend image that runs on $(describe_schema_state "${POST_SCHEMA_STATE}")."
}

# The backend container this deploy stopped may start again only when that same container still
# exists (the id read before it stopped, created from the same image: a Compose replacement removes
# it, and starting chronicle-backend by name would then start the candidate), no migration is still
# running, and it is known to run on the database as it is now (POST_SCHEMA_STATE):
#   - it was trusted when this deploy began (BACKEND_TRUSTED_AT_START) and nothing has been
#     migrated since (the migration never started, or it committed nothing); or
#   - it runs the last verified backend image and the database is on the schema that deployment
#     was verified on.
# A container a failed deploy stopped earlier is neither until the database is back on its schema.
prior_backend_restartable() {
  local verified="${PROJECT_STATE}/verified" schema image
  [[ "${MIGRATION_RUNNING}" != true && -n "${PRIOR_BACKEND_ID}" && -n "${STOPPED_BACKEND_IMAGE}" ]] || return 1
  [[ "$(docker inspect --format '{{.Id}} {{.Config.Image}}' "${PRIOR_BACKEND_ID}" 2>/dev/null || true)" == \
     "${PRIOR_BACKEND_ID} ${STOPPED_BACKEND_IMAGE}" ]] || return 1
  if [[ "${BACKEND_TRUSTED_AT_START}" == true ]] && { [[ "${MIGRATION_STARTED}" != true ]] || schema_unchanged; }; then
    return 0
  fi
  [[ -f "${verified}" ]] || return 1
  schema="$(record_value "${verified}" SCHEMA)"
  image="$(record_value "${verified}" BACKEND_IMAGE)@sha256:$(record_value "${verified}" BACKEND_DIGEST)"
  [[ -n "${schema}" && "${POST_SCHEMA_STATE}" == "${schema}" && "${STOPPED_BACKEND_IMAGE}" == "${image}" ]]
}

# Starts the exact container this deploy stopped, by id, and confirms with Docker that it runs.
start_prior_backend() {
  docker start "${PRIOR_BACKEND_ID}" >/dev/null || log_error "docker start ${PRIOR_BACKEND_ID} failed"
  [[ "$(docker inspect --format '{{.State.Running}}' "${PRIOR_BACKEND_ID}" 2>/dev/null || true)" == true ]]
}

# Stops the backend and confirms it with Docker: BACKEND_STOP is "confirmed" only when this Compose
# project has a chronicle-backend container and Docker reports every one of them not running
# afterwards (backend_container_state). Returns 0 only then.
stop_backend() {
  BACKEND_STOP=unknown
  compose_cmd stop chronicle-backend || log_error "docker compose stop chronicle-backend failed"
  if [[ "$(backend_container_state)" == stopped ]]; then
    BACKEND_STOP=confirmed
    return 0
  fi
  log_error "Could not confirm that container chronicle-backend stopped"
  return 1
}

# After a failed or interrupted deploy, puts back a backend known to run on the database as it is
# now, or fails closed. The writer is fenced first: the backend is stopped (whichever container
# Compose left, the candidate or the same container started again) and Docker must confirm it, so
# nothing serves while the database is checked. Then:
#   1. the backend to put back is the exact container this deploy stopped, when
#      prior_backend_restartable allows it; else, when the database is on the schema the last
#      verified deployment ran on and no migration is still running, that deployment's images (a
#      new container from the verified image); else none, and the deploy fails closed;
#   2. the schema postconditions run on the database as it is, with the writer stopped: images
#      cannot repair a database invariant (forced RLS, TDE coverage, ...), so no backend starts on a
#      database that breaks one;
#   3. the backend starts, and the attempt is cleared only once Docker reports it healthy (and, for
#      the verified images, running exactly those images) and the whole serving deployment passes
#      verify_deployment (the ingress included); a backend that does not come back healthy is
#      stopped again and recorded as stopped, and one that does while the deployment still fails
#      verification keeps serving, unannounced, with the state left unresolved
#      (record_recovery_unverified).
recover_backend() { # <reason>
  local reason="$1" blocked put_back
  POST_SCHEMA_STATE="$(read_schema_state)" || POST_SCHEMA_STATE=""
  if ! stop_backend; then
    log_error "${reason} — deploy.sh could not confirm that the backend stopped, so it starts no backend"
    report_fail_closed "${reason}"
    return $?
  fi
  if prior_backend_restartable; then
    put_back=container
  else
    blocked="$(verified_images_blocked)"
    if [[ -z "${blocked}" && "${MIGRATION_RUNNING}" == true ]]; then
      blocked="the migrate service may still be running"
    fi
    if [[ -n "${blocked}" ]]; then
      log_error "${reason} — ${blocked}, so neither the previous container nor the previous images can come back alone; the backend stays stopped"
      report_fail_closed "${reason}"
      return $?
    fi
    put_back=images
  fi
  if ! check_schema_postconditions behind; then
    log_error "${reason} — the schema postconditions fail on the database as it is now ($(describe_schema_state "${POST_SCHEMA_STATE}")), so no backend starts on it"
    log_error "The backend is stopped (Docker reports container chronicle-backend not running): repair the database invariant reported above, then run deploy.sh --rollback."
    record_backend_stopped "${reason}; the schema postconditions fail on the database as it is now"
    return $?
  fi
  if [[ "${put_back}" == container ]]; then
    log_error "${reason} — the backend container this deploy stopped (${PRIOR_BACKEND_ID:0:12}, ${STOPPED_BACKEND_IMAGE}) runs on the database's schema ($(describe_schema_state "${POST_SCHEMA_STATE}")); starting it again"
    if start_prior_backend && wait_for_healthy backend chronicle-backend "${BACKEND_HEALTH_TIMEOUT}"; then
      if verify_deployment; then
        finish_attempt
      else
        record_recovery_unverified "${reason}" "the previous backend container ${PRIOR_BACKEND_ID:0:12}"
      fi
      return $?
    fi
    log_error "The previous backend container did not come back healthy (Docker reports it $(backend_container_state))"
    stop_backend_and_say "start it once the cause is fixed with: docker start ${PRIOR_BACKEND_ID}"
    record_backend_stopped "${reason}; the previous backend container did not come back healthy"
    return $?
  fi
  log_error "${reason} — the database is on the verified deployment's schema, restoring its images"
  # In a subshell: a failed pull exits it, not this handler.
  if ! (restore_record_images "${PROJECT_STATE}/verified" chronicle-backend chronicle-frontend); then
    log_error "Restoring the verified images failed; stopping the backend"
    stop_backend_and_say "start it on the verified images with deploy.sh --rollback once the cause is fixed"
    record_backend_stopped "${reason}; restoring the verified images failed"
  # The backend and frontend are back; the deployment they serve through is checked whole before the
  # recovery is announced: the failure that started it may have been another serving service.
  elif verify_deployment; then
    finish_attempt
    announce_rollback automatic "$(record_value "${PROJECT_STATE}/verified" TAG)"
  else
    record_recovery_unverified "${reason}" "the verified images (tag $(record_value "${PROJECT_STATE}/verified" TAG))"
  fi
}

# The backend came back on a deployment known to run on the database, healthy, but the whole serving
# deployment fails verification (verify_deployment logged which services): the recovery is not
# complete and is not announced. The backend keeps serving. A stopped record with STOP=running keeps
# the state unresolved, so the next deploy does not trust that backend, until a deploy or rollback
# passes every check.
record_recovery_unverified() { # <reason> <what came back>
  log_error "${1} — $2 came back healthy, but the serving deployment fails verification (the services above): the recovery is not complete"
  write_record "${PROJECT_STATE}/stopped" "REASON=$1; $2 came back healthy, but the serving deployment failed verification" \
    "STOP=running" "SCHEMA=${POST_SCHEMA_STATE}" "BACKEND_CONTAINER_IMAGE=${STOPPED_BACKEND_IMAGE}" \
    "ATTEMPTED_TAG=${IMAGE_TAG}" "AT=$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  finish_attempt
  log_audit "RECOVERY_INCOMPLETE project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} attempted_tag=${IMAGE_TAG} reason=serving_verification_failed"
}


# stop_backend, then says what Docker reports: stopped (with what to do next), or unknown.
stop_backend_and_say() { # <next step once stopped>
  if stop_backend; then
    log_error "The backend is stopped (Docker reports container chronicle-backend not running): $1."
  else
    log_error "The backend's state is unknown: stop it (docker compose -p ${DEPLOY_PROJECT} stop chronicle-backend) and check: docker inspect --format '{{.State.Running}}' chronicle-backend"
  fi
}

# EXIT handler while the backend is stopped and the new one has not been started (a failed
# migration, a failed TDE conversion or schema postcondition, a failed secrets step, or a signal).
FENCED_FAILURE=""
on_fenced_exit() {
  local status=$?
  trap '' HUP INT TERM
  trap - EXIT
  (( status != 0 )) || status=1
  recover_backend "${FENCED_FAILURE:-the deploy stopped after the backend was stopped for the migration (exit ${status})}"
  exit "${status}"
}

fence_backend() {
  trap on_fenced_exit EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
}

# EXIT handler from the moment deploy.sh asks Compose to replace the backend until every check
# (health, verification, schema postconditions) has passed: a failed `up`, a failed check or a
# signal never leaves the candidate serving, and never starts it (recover_backend).
on_started_exit() {
  local status=$?
  trap '' HUP INT TERM
  trap - EXIT
  (( status != 0 )) || status=1
  recover_backend "${STARTED_FAILURE:-the deploy stopped while or after the new backend was started (exit ${status})}"
  exit "${status}"
}

arm_started_handler() {
  trap on_started_exit EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
}

disarm_handlers() {
  trap - EXIT HUP INT TERM
}

# ─────────────────────────────────────────────────────────
# Database migrations (owner command, fail-closed)
# ─────────────────────────────────────────────────────────
# The backend image's owner migration command (the `migrate` Compose service,
# FlywayMigrationCommand) creates the framework tables and indexes, runs Flyway and
# reconciles any restore checkpoint, as the self-host updater does. It runs HERE, with
# the backend stopped: the migrations wait on locks without a timeout because no
# application writer is running, and the reconciliation needs the backend down. Each
# migration is its own transaction: when the migrate service fails with the schema state
# unchanged the previous backend restarts; when anything committed (or the state cannot be
# read) the deploy fails closed (on_fenced_exit). The backend itself never runs Flyway.
check_migrations() {
  if [[ "${DRY_RUN}" == true ]]; then
    local flyway_runner="${SCRIPT_DIR}/flyway-migrate.sh"
    [[ -x "${flyway_runner}" ]] || die "Migration status runner not found or not executable: ${flyway_runner}"
    log_info "[DRY RUN] Migration status (flyway info):"
    CHRONICLE_ENV_FILE="$(env_file_path)" "${flyway_runner}" info || log_warn "[DRY RUN] flyway info failed"
    return 0
  fi

  # The container this deploy stops, and whether it may start again (prior_backend_restartable).
  local prior verified="${PROJECT_STATE}/verified"
  # This Compose project's container, by the id Compose resolves (service_container_ids).
  prior="$(service_container_ids chronicle-backend | sed -n 1p || true)"
  [[ -z "${prior}" ]] || prior="$(docker inspect --format '{{.Id}} {{.Config.Image}}' "${prior}" 2>/dev/null || true)"
  if [[ "${prior}" == *' '* ]]; then
    PRIOR_BACKEND_ID="${prior%% *}"
    STOPPED_BACKEND_IMAGE="${prior#* }"
  fi
  # Trusted only when it is the verified deployment: it runs the verified image, and the database
  # is on the schema that deployment was verified on. An unrecorded backend, or one whose database
  # had already moved, is not known to run on it.
  if [[ -n "${PRIOR_BACKEND_ID}" && "${PREVIOUS_RUN_UNRESOLVED}" != true && -f "${verified}" &&
        "$(docker inspect --format '{{.State.Running}}' "${PRIOR_BACKEND_ID}" 2>/dev/null || true)" == true &&
        "${STOPPED_BACKEND_IMAGE}" == "$(record_value "${verified}" BACKEND_IMAGE)@sha256:$(record_value "${verified}" BACKEND_DIGEST)" &&
        -n "${PRE_SCHEMA_STATE}" && "${PRE_SCHEMA_STATE}" == "$(record_value "${verified}" SCHEMA)" ]]; then
    BACKEND_TRUSTED_AT_START=true
  fi
  log_info "Stopping the backend for the owner migration..."
  fence_backend
  stop_backend || die "The backend did not stop; no migration ran"
  log_info "Applying database migrations (owner migration command)..."
  MIGRATION_STARTED=true
  MIGRATION_RUNNING=true
  if ! compose_cmd run --rm migrate; then
    MIGRATION_RUNNING=false
    log_audit "DEPLOY_ABORTED reason=migration_failure environment=${ENVIRONMENT} tag=${IMAGE_TAG}"
    die "Owner migration failed — deploy aborted before the new backend started (investigate flyway_schema_history)"
  fi
  MIGRATION_RUNNING=false
  # The new backend starts, and is recorded, only on a schema that was read after the migration.
  POST_SCHEMA_STATE="$(read_schema_state)" ||
    die "The schema could not be read after the owner migration; the new backend does not start on an unknown schema"

  log_info "Database migrations applied: schema $(describe_schema_state "${POST_SCHEMA_STATE}")"
}

# ─────────────────────────────────────────────────────────
# Schema postconditions
# ─────────────────────────────────────────────────────────
# A healthy backend does NOT imply a correct schema (the pre-Flyway upgrade
# system swallowed failures for months). Assert the invariants directly.
# check_schema_postconditions [behind]: "behind" before a recovery start, a rollback or an adoption,
# where the database is on an earlier deployment's schema, behind the checkout's corpus (the release
# being deployed): the verifier then checks the ledger up to its own version and every other
# invariant. After a migration the database must be at the corpus.
check_schema_postconditions() {
  local postconditions="${SCRIPT_DIR}/verify-schema-postconditions.sh" behind=""
  [[ "${1:-}" != behind ]] || behind=1
  [[ -x "${postconditions}" ]] || { log_warn "Postcondition script missing: ${postconditions}"; return 1; }
  # The database the postgres service runs (read_database): the one the migration ran against.
  if [[ -z "${DATABASE_NAME}" ]]; then
    log_error "Schema postconditions not run: the deployment's database could not be read from the postgres service"
    return 1
  fi

  # The postgres container of this deployment's Compose project, by id: never a container named by
  # an inherited CHRONICLE_PG_CONTAINER, and never with an inherited CHRONICLE_SKIP_TDE_CHECK (both
  # are for standalone rehearsals of the verifier). CHRONICLE_POSTCONDITIONS_FOR_DEPLOY makes the
  # verifier refuse to run without that id or with any check skipped.
  local container
  container="$(postgres_container_id)"
  if [[ -z "${container}" ]]; then
    log_error "Schema postconditions not run: Compose project ${DEPLOY_PROJECT} has no postgres container"
    return 1
  fi

  log_info "Verifying schema postconditions on database ${DATABASE_NAME} (postgres container ${container:0:12})..."
  if ! env -u CHRONICLE_SKIP_TDE_CHECK -u CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND CHRONICLE_PG_CONTAINER="${container}" \
       CHRONICLE_EXPECTED_DATABASE="${DATABASE_NAME}" CHRONICLE_POSTCONDITIONS_FOR_DEPLOY=1 \
       ${behind:+CHRONICLE_POSTCONDITIONS_ALLOW_BEHIND=1} "${postconditions}"; then
    log_error "Schema postconditions FAILED — see output above"
    return 1
  fi
  log_info "Schema postconditions PASSED"
}

# The id of this Compose project's running postgres container, or nothing.
postgres_container_id() {
  compose_cmd ps -q postgres 2>/dev/null | sed -n 1p || true
}

# docker/migrate-tde.sh on this Compose project's postgres container (by id, with that container's
# own database settings): converts any public table a migration created to tde_heap. The live
# cluster sets default_table_access_method=tde_heap, making this a no-op, but on a rebuilt box
# without that setting the schema postconditions' TDE check would fail every table-adding deploy
# (the poller runs the same step; keep them symmetric). Returns nonzero, with the reason in
# FENCED_FAILURE, when it cannot run or fails.
convert_new_tables_to_tde() {
  local container
  if [[ ! -x "${DOCKER_DIR}/migrate-tde.sh" ]]; then
    FENCED_FAILURE="${DOCKER_DIR}/migrate-tde.sh is missing or not executable, so new tables were not converted to TDE"
    return 1
  fi
  container="$(postgres_container_id)"
  if [[ -z "${container}" ]]; then
    FENCED_FAILURE="Compose project ${DEPLOY_PROJECT} has no running postgres container, so new tables were not converted to TDE"
    return 1
  fi
  log_info "Ensuring TDE coverage for newly created tables (postgres container ${container:0:12})..."
  if ! CHRONICLE_TDE_CONTAINER="${container}" "${DOCKER_DIR}/migrate-tde.sh"; then
    FENCED_FAILURE="The TDE conversion of the new tables failed (docker/migrate-tde.sh, output above)"
    return 1
  fi
}

# ─────────────────────────────────────────────────────────
# Deployment
# ─────────────────────────────────────────────────────────
deploy() {
  log_audit "DEPLOY_START environment=${ENVIRONMENT} tag=${IMAGE_TAG} user=$(whoami) hostname=$(hostname)"

  # Export image references for docker-compose.production.yml
  export IMAGE_TAG BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST FRONTEND_DIGEST

  if [[ "${DRY_RUN}" == true ]]; then
    BACKEND_DIGEST="${BACKEND_DIGEST:-$(printf '%064d' 0)}"
    FRONTEND_DIGEST="${FRONTEND_DIGEST:-$(printf '%064d' 0)}"
    export BACKEND_DIGEST FRONTEND_DIGEST
    log_info "[DRY RUN] Would deploy with:"
    log_info "  BACKEND_IMAGE=${BACKEND_IMAGE}@sha256:${BACKEND_DIGEST}"
    log_info "  FRONTEND_IMAGE=${FRONTEND_IMAGE}@sha256:${FRONTEND_DIGEST}"
    log_info "  Environment: ${ENVIRONMENT}"
    compose_cmd config --quiet 2>/dev/null && log_info "  Compose config: valid" || log_warn "  Compose config: invalid"
    # Surface pending-migration status too — a surprise migration should show up in
    # the dry run, not first appear mid-real-deploy.
    check_migrations
    return 0
  fi

  refuse_running_migration
  refuse_restore_in_progress

  # Pull images
  pull_images
  export BACKEND_DIGEST FRONTEND_DIGEST

  # The schema the running backend uses, before anything changes, and the database it is in.
  if ! PRE_SCHEMA_STATE="$(read_schema_state)"; then
    PRE_SCHEMA_STATE=""
    log_warn "Could not read flyway_schema_history before migrating; if the deploy fails after the backend stops, it fails closed"
  fi
  read_database

  # The attempt is recorded apart from the verified deployment; it replaces that only after
  # every check below has passed.
  note_previous_run
  record_attempt
  take_pre_migration_backup
  # After an update from an earlier deploy.sh nothing migrates without a recovery point: a verified
  # backup of the adopted deployment in the current bundle format. The requirement is a file, written
  # before the adoption imported anything, so a retry, or a deploy after --adopt-legacy-records ran
  # on its own, is held to it as well; it goes only once take_pre_migration_backup has recorded
  # that backup with the verified deployment.
  local required="${PROJECT_STATE}/recovery-point-required"
  if [[ -e "${required}" || -L "${required}" ]]; then
    if [[ -n "${BACKUP_NOTE}" ]]; then
      finish_attempt
      die "The records of an earlier deploy.sh were adopted ($(record_value "${required}" LAYOUT) layout, $(record_value "${required}" AT)), and no deploy migrates that deployment before a verified backup of it is recorded; there is none (${BACKUP_NOTE}). Nothing was changed. ${required} stays until a deploy records one."
    fi
    rm -f "${required}"
    log_audit "LEGACY_RECOVERY_POINT_RECORDED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} backup=$(record_value "${PROJECT_STATE}/verified" BACKUP)"
  fi

  log_info "Starting rolling deployment..."

  # Step 1: Update the frontend while the previous backend keeps serving. No migration has run,
  # so an image-only rollback is safe here, and a failure leaves the backend untouched.
  log_info "Updating frontend..."
  compose_cmd up -d --no-deps --remove-orphans chronicle-frontend
  if ! wait_for_healthy "frontend" chronicle-frontend "${FRONTEND_HEALTH_TIMEOUT}"; then
    log_error "Frontend failed health check — restoring the verified frontend"
    if [[ -f "${PROJECT_STATE}/verified" ]]; then
      if (restore_record_images "${PROJECT_STATE}/verified" chronicle-frontend); then
        announce_rollback frontend "$(record_value "${PROJECT_STATE}/verified" TAG)"
      else
        log_error "Restoring the verified frontend failed (output above); the frontend's state needs a check"
      fi
    else
      log_error "No verified deployment is recorded for Compose project ${DEPLOY_PROJECT}; the new frontend stays. Manual intervention required."
    fi
    finish_attempt
    if [[ "${PREVIOUS_RUN_UNRESOLVED}" == true ]]; then
      die "Deploy aborted before the migration and before touching the backend; Docker reports the backend $(backend_container_state), and the previous run left it unresolved (see above): deploy.sh still does not trust it"
    fi
    case "$(backend_container_state)" in
      running) die "Deploy aborted before the migration; the previous backend is still running and the schema is unchanged" ;;
      *) die "Deploy aborted before the migration; the schema is unchanged and Docker reports the backend $(backend_container_state)" ;;
    esac
  fi

  # Step 2: Stop the backend and migrate. From here until the new backend starts, any exit
  # (failure or signal) goes through on_fenced_exit.
  check_migrations

  # Step 3: the database checks, with the writer still stopped: no request reaches the candidate
  # before the database it would write to holds every invariant. The TDE conversion of tables the
  # migration created, then the schema postconditions. A failure goes through on_fenced_exit like a
  # failed migration: the candidate never starts, and recover_backend puts back a backend known to
  # run on the database only when that database passes the postconditions.
  if ! convert_new_tables_to_tde; then
    exit 1
  fi
  if ! check_schema_postconditions; then
    log_audit "DEPLOY_SCHEMA_POSTCONDITIONS_FAILED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} tag=${IMAGE_TAG}"
    FENCED_FAILURE="Schema postconditions failed"
    exit 1
  fi

  # Step 4: Start the new backend on the checked database. From the replacement on, until every
  # check below has passed, any exit (a failed or interrupted `up`, a failed check, a signal) goes
  # through on_started_exit: Compose may already have replaced the previous container.
  log_info "Updating backend..."
  stage_backend_secrets
  arm_started_handler
  if ! compose_cmd up -d --no-deps chronicle-backend; then
    STARTED_FAILURE="docker compose up of the new backend failed"
    exit 1
  fi
  if ! wait_for_healthy "backend" chronicle-backend "${BACKEND_HEALTH_TIMEOUT}"; then
    STARTED_FAILURE="Backend failed health check"
    exit 1
  fi

  # Step 5: Full verification of the serving deployment, and the images it serves: a healthy
  # container proves nothing about which image it runs (Compose can report success and leave the
  # previous container or frontend running on its own image).
  if ! verify_deployment; then
    STARTED_FAILURE="Post-deploy verification failed"
    exit 1
  fi
  STARTED_FAILURE="$(service_image_problem chronicle-backend "${BACKEND_IMAGE}@sha256:${BACKEND_DIGEST}" "the deployed image")"
  [[ -n "${STARTED_FAILURE}" ]] ||
    STARTED_FAILURE="$(service_image_problem chronicle-frontend "${FRONTEND_IMAGE}@sha256:${FRONTEND_DIGEST}" "the deployed image")"
  if [[ -n "${STARTED_FAILURE}" ]]; then
    log_error "${STARTED_FAILURE}"
    exit 1
  fi

  record_verified_deployment
  disarm_handlers

  # Clean up old images (keep last 3)
  log_info "Cleaning up old images..."
  docker image prune -f --filter "until=168h" 2>/dev/null || true

  log_audit "DEPLOY_COMPLETE environment=${ENVIRONMENT} tag=${IMAGE_TAG} user=$(whoami)"
  log_info "Deployment successful: ${IMAGE_TAG} -> ${ENVIRONMENT}"

  # Show running containers
  compose_cmd ps
}

# Why a service does not run the given image ("<service> runs <image>, not <what> <expected>"), or
# nothing when it does.
service_image_problem() { # <compose service> <expected image> <what the expected image is>
  local actual
  actual="$(service_image "$1")"
  [[ "${actual}" == "$2" ]] || printf '%s runs %s, not %s %s' "$1" "${actual:-no container}" "$3" "$2"
}

# The image a service's container was created from (docker inspect .Config.Image), or nothing.
service_image() { # <compose service>
  local container
  container="$(compose_cmd ps -q "$1" 2>/dev/null | sed -n 1p)" || container=""
  [[ -n "${container}" ]] || return 0
  docker inspect --format '{{.Config.Image}}' "${container}" 2>/dev/null || true
}

# Loads a deployment record's image references and pulls them (and stages the backend's secrets
# when the backend is among the services). Changes no container.
prepare_record_images() { # <record file> <service>...
  local record="$1"
  shift
  load_record_refs "${record}"
  pull_images
  export IMAGE_TAG BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST FRONTEND_DIGEST
  if [[ " $* " == *' chronicle-backend '* ]]; then
    stage_backend_secrets
  fi
}

# Starts the given services on the loaded image references, waits for them, and confirms that
# each service's container runs exactly the loaded image. Returns nonzero, with ROLLBACK_FAILED in
# the audit log, when Compose fails, a service is not healthy, or a container runs another image.
start_loaded_images() { # <service>...
  local service expected problem=""
  log_audit "ROLLBACK_START project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} services=$* restored_tag=${IMAGE_TAG} user=$(whoami)"
  if ! compose_cmd up -d --no-deps "$@"; then
    problem="docker compose up -d --no-deps $* failed"
  fi
  for service in "$@"; do
    [[ -z "${problem}" ]] || break
    case "${service}" in
      chronicle-backend)
        expected="${BACKEND_IMAGE}@sha256:${BACKEND_DIGEST}"
        wait_for_healthy backend chronicle-backend "${BACKEND_HEALTH_TIMEOUT}" || problem="the backend did not become healthy"
        ;;
      chronicle-frontend)
        expected="${FRONTEND_IMAGE}@sha256:${FRONTEND_DIGEST}"
        wait_for_healthy frontend chronicle-frontend "${FRONTEND_HEALTH_TIMEOUT}" || problem="the frontend did not become healthy"
        ;;
      *) continue ;;
    esac
    [[ -n "${problem}" ]] && break
    problem="$(service_image_problem "${service}" "${expected}" "the restored image")"
  done
  if [[ -n "${problem}" ]]; then
    log_error "ROLLBACK FAILED: ${problem}. Manual intervention required!"
    log_error "Container logs:"
    compose_cmd logs --tail=50 chronicle-backend chronicle-frontend 2>&1 | tail -100
    log_audit "ROLLBACK_FAILED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} attempted_tag=${IMAGE_TAG}"
    return 1
  fi
}

# The one announcement that a rollback is complete. Its caller makes it after every check it runs
# and after updating the records, never start_loaded_images: a healthy image is not yet a
# completed rollback.
announce_rollback() { # <automatic|manual|frontend> <restored tag>
  log_audit "ROLLBACK_COMPLETE kind=$1 project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} restored_tag=$2"
  log_info "Rollback successful. Restored tag: $2"
}

# Starts the given services on a deployment record's images and checks them (start_loaded_images).
# Only valid while the database is on the schema that record was verified on; callers check that
# first.
restore_record_images() { # <record file> <service>...
  prepare_record_images "$@"
  shift
  start_loaded_images "$@"
}

# EXIT handler of deploy.sh --rollback from the moment it asks Compose to start the previous
# images until they have passed every check: the rolled-back writer does not keep serving
# unverified. The backend stops and is recorded as stopped; the verified record is unchanged.
ROLLBACK_FAILURE=""
on_rollback_exit() {
  local status=$?
  trap '' HUP INT TERM
  trap - EXIT
  (( status != 0 )) || status=1
  log_error "${ROLLBACK_FAILURE:-deploy.sh --rollback stopped before the previous images were verified (exit ${status})} — stopping the backend"
  stop_backend_and_say "the database is on the previous deployment's schema; fix the cause and run deploy.sh --rollback again"
  POST_SCHEMA_STATE="$(read_schema_state)" || POST_SCHEMA_STATE=""
  record_backend_stopped "deploy.sh --rollback to tag ${IMAGE_TAG} failed: ${ROLLBACK_FAILURE:-interrupted (exit ${status})}"
  log_audit "MANUAL_ROLLBACK_FAILED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} tag=${IMAGE_TAG} backend=${BACKEND_STOP}"
  exit "${status}"
}

arm_rollback_handler() {
  trap on_rollback_exit EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
}

# deploy.sh --rollback: the previous verified deployment's images, alone, onto the schema it was
# verified on.
manual_rollback() {
  local target="${PROJECT_STATE}/rollback" live_schema target_schema
  [[ -f "${target}" ]] || die "No previous deployment state found for Compose project ${DEPLOY_PROJECT}. Cannot rollback."
  refuse_running_migration
  refuse_restore_in_progress
  # The schema is read through Compose, and docker-compose.production.yml interpolates every image
  # reference to load the project at all. From a fresh shell they come from the records: the
  # deployment that runs now (else the target). Nothing starts before the comparison below.
  if [[ -f "${PROJECT_STATE}/verified" ]]; then
    load_record_refs "${PROJECT_STATE}/verified"
  else
    load_record_refs "${target}"
  fi
  export IMAGE_TAG BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST FRONTEND_DIGEST
  live_schema="$(read_schema_state)" || live_schema=""
  read_database
  target_schema="$(record_value "${target}" SCHEMA)"
  if [[ -z "${live_schema}" || "${live_schema}" != "${target_schema}" ]]; then
    log_audit "MANUAL_ROLLBACK_REFUSED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} schema_now=${live_schema:-unknown} schema_previous=${target_schema:-unrecorded}"
    log_error "Refusing to restore the previous images alone: the database is on $(describe_schema_state "${live_schema}"), and the previous deployment ran on $(describe_schema_state "${target_schema}")."
    print_recovery "${target}"
    exit 1
  fi
  # A schema postcondition is a database invariant no image repairs: refuse before anything starts.
  if ! check_schema_postconditions behind; then
    log_audit "MANUAL_ROLLBACK_REFUSED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} reason=schema_postconditions"
    die "Refusing to roll back: the database fails the schema postconditions reported above, and no image repairs a database invariant. Nothing was changed."
  fi
  prepare_record_images "${target}" chronicle-backend chronicle-frontend
  log_info "Initiating manual rollback to tag=${IMAGE_TAG}"
  # From the start of the previous images until every check passed, any exit goes through
  # on_rollback_exit.
  arm_rollback_handler
  if ! start_loaded_images chronicle-backend chronicle-frontend; then
    ROLLBACK_FAILURE="the previous images did not start as recorded"
    exit 1
  fi
  if ! verify_deployment; then
    ROLLBACK_FAILURE="the deployment verification failed"
    exit 1
  fi
  if ! check_schema_postconditions behind; then
    ROLLBACK_FAILURE="the schema postconditions failed"
    exit 1
  fi
  cp "${target}" "${PROJECT_STATE}/verified.new"
  mv -f "${PROJECT_STATE}/verified.new" "${PROJECT_STATE}/verified"
  rm -f "${PROJECT_STATE}/stopped"
  disarm_handlers
  announce_rollback manual "${IMAGE_TAG}"
}

# A record of the previous revision's per-project layout, checked field by field: image
# references with 64-hex digests and a schema state.
legacy_record_valid() { # <record file>
  [[ -f "$1" ]] &&
    [[ -n "$(record_value "$1" TAG)" && -n "$(record_value "$1" BACKEND_IMAGE)" && -n "$(record_value "$1" FRONTEND_IMAGE)" ]] &&
    [[ "$(record_value "$1" BACKEND_DIGEST)" =~ ^[0-9a-f]{64}$ && "$(record_value "$1" FRONTEND_DIGEST)" =~ ^[0-9a-f]{64}$ ]] &&
    [[ "$(record_value "$1" SCHEMA)" =~ ^[0-9]+\|[0-9]+\|[0-9]+$ ]]
}

# Adopts the records an earlier deploy.sh kept in the checkout, once, when the project has none
# under the state root (legacy_records_pending). Run by the first deploy or rollback after an
# update, and by deploy.sh --adopt-legacy-records on its own. Two layouts:
#   - the previous revision's ${LEGACY_STATE_DIR}/<project>/: its verified and rollback records
#     were written only after every check passed, so they carry over once each is well formed; its
#     unresolved markers (stopped, attempt) carry over as they are, so the next deploy does not
#     trust a backend an unfinished run left;
#   - the published release's flat ${LEGACY_STATE_DIR}/current-*: that deploy.sh wrote current-*
#     before a deploy succeeded, so it is adopted as the verified deployment only after checking
#     that the backend and frontend containers run exactly those images, that the deployment passes
#     verification and the schema postconditions, and reading the schema it runs on now. Its
#     previous-* is never adopted: it can name an attempted image that never passed a check.
# Nothing on the stack changes. The records are published together (publish_adopted_records), and
# when a verified deployment is among them, recovery-point-required is written first: no deploy
# migrates it before a verified backup of it is recorded (deploy).
adopt_legacy_records() {
  local legacy="${LEGACY_STATE_DIR}" folder="${LEGACY_STATE_DIR}/${DEPLOY_PROJECT}" verified="${PROJECT_STATE}/verified"
  local staging="${PROJECT_STATE}/adopting" name fields=() marker staged=()
  # Every copy, write and rename below is checked explicitly: the automatic adoption runs in a
  # subshell on the left of ||, where Bash does not stop on a failed command by itself.
  [[ ! -f "${verified}" ]] ||
    die "Compose project ${DEPLOY_PROJECT} already has a verified record (${verified}); nothing to adopt"
  refuse_running_migration
  refuse_restore_in_progress
  mkdir -p "${PROJECT_STATE}" || die "Could not create ${PROJECT_STATE}; nothing adopted"
  if [[ -f "${folder}/verified" || -f "${folder}/stopped" || -f "${folder}/attempt" ]]; then
    start_adoption_staging
    if [[ -f "${folder}/verified" ]]; then
      legacy_record_valid "${folder}/verified" ||
        die "The previous revision's record ${folder}/verified is not a complete deployment record; nothing adopted"
      staged+=(verified)
    fi
    if [[ -f "${folder}/rollback" ]]; then
      if legacy_record_valid "${folder}/rollback"; then
        staged+=(rollback)
      else
        log_warn "The previous revision's rollback record ${folder}/rollback is not a complete deployment record; no rollback target is adopted"
      fi
    fi
    for marker in stopped attempt; do
      [[ ! -f "${folder}/${marker}" ]] || staged+=("${marker}")
    done
    for name in "${staged[@]}"; do
      cp "${folder}/${name}" "${staging}/${name}" ||
        die "Could not copy ${folder}/${name} into ${staging}; nothing adopted"
      cmp -s "${folder}/${name}" "${staging}/${name}" ||
        die "The copy of ${folder}/${name} in ${staging} differs from it; nothing adopted"
    done
    publish_adopted_records per-project "${staged[@]}"
    log_audit "LEGACY_RECORDS_ADOPTED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} layout=per-project"
    log_info "Adopted the previous revision's records of ${DEPLOY_PROJECT} from ${folder} into ${PROJECT_STATE}"
    return 0
  fi
  for name in current-tag current-backend-image current-backend-digest current-frontend-image current-frontend-digest; do
    [[ -s "${legacy}/${name}" ]] || die "No flat record to adopt: ${legacy}/${name} is missing or empty"
  done
  IMAGE_TAG="$(<"${legacy}/current-tag")"
  BACKEND_IMAGE="$(<"${legacy}/current-backend-image")"
  BACKEND_DIGEST="$(<"${legacy}/current-backend-digest")"
  FRONTEND_IMAGE="$(<"${legacy}/current-frontend-image")"
  FRONTEND_DIGEST="$(<"${legacy}/current-frontend-digest")"
  [[ "${BACKEND_DIGEST}" =~ ^[0-9a-f]{64}$ && "${FRONTEND_DIGEST}" =~ ^[0-9a-f]{64}$ ]] ||
    die "The flat record in ${legacy} has no valid backend and frontend digests"
  export IMAGE_TAG BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST FRONTEND_DIGEST
  [[ "$(service_image chronicle-backend)" == "${BACKEND_IMAGE}@sha256:${BACKEND_DIGEST}" ]] ||
    die "The backend container runs $(service_image chronicle-backend), not ${BACKEND_IMAGE}@sha256:${BACKEND_DIGEST} from ${legacy}; nothing adopted. The flat records cannot say which images ran on this database; restore a verified state or deploy onto an empty database."
  [[ "$(service_image chronicle-frontend)" == "${FRONTEND_IMAGE}@sha256:${FRONTEND_DIGEST}" ]] ||
    die "The frontend container runs $(service_image chronicle-frontend), not ${FRONTEND_IMAGE}@sha256:${FRONTEND_DIGEST} from ${legacy}; nothing adopted."
  verify_deployment || die "The running deployment does not pass verification; nothing adopted"
  POST_SCHEMA_STATE="$(read_schema_state)" || die "The schema could not be read; nothing adopted"
  [[ "${POST_SCHEMA_STATE}" != none ]] || die "The database has no migration history; nothing adopted"
  read_database
  check_schema_postconditions behind || die "The schema postconditions fail; nothing adopted"
  if [[ -f "${legacy}/previous-tag" ]]; then
    log_warn "The flat previous-* record (tag $(<"${legacy}/previous-tag")) is not adopted as the rollback target: the release that wrote it recorded images before they passed a check"
  fi
  mapfile -t fields < <(current_refs_record "SCHEMA=${POST_SCHEMA_STATE}")
  start_adoption_staging
  write_record "${staging}/verified" "${fields[@]}" ||
    die "Could not write the adopted record ${staging}/verified; nothing adopted"
  [[ "$(<"${staging}/verified")" == "$(printf '%s\n' "${fields[@]}")" ]] ||
    die "The staged record ${staging}/verified is not the deployment that was checked; nothing adopted"
  publish_adopted_records flat verified
  log_audit "LEGACY_RECORDS_ADOPTED project=${DEPLOY_PROJECT} environment=${ENVIRONMENT} layout=flat tag=${IMAGE_TAG} schema=${POST_SCHEMA_STATE}"
  log_info "Adopted tag ${IMAGE_TAG} on $(describe_schema_state "${POST_SCHEMA_STATE}") as the verified deployment of ${DEPLOY_PROJECT} (${verified})"
}

# An empty ${PROJECT_STATE}/adopting for adopt_legacy_records to write the records into. An import a
# run left incomplete (never renamed to adopting.ready) is discarded and made again from the earlier
# deploy.sh's records, which adoption never changes.
start_adoption_staging() {
  rm -rf -- "${PROJECT_STATE:?}/adopting" && mkdir "${PROJECT_STATE}/adopting" ||
    die "Could not create an empty ${PROJECT_STATE}/adopting for the adopted records; nothing adopted"
}

# Publishes the complete record set adopt_legacy_records wrote into ${PROJECT_STATE}/adopting:
# checks that the staged folder holds exactly the named records, each a regular non-empty file and
# the deployment records well formed; then, when a verified deployment is among them, writes
# recovery-point-required and confirms it is there; only then marks the set complete by one rename
# (adopting.ready), and finish_legacy_import moves it into place. Any failure stops the adoption
# with nothing published.
publish_adopted_records() { # <layout> <record name>...
  local layout="$1" staging="${PROJECT_STATE}/adopting" name expected listed problem required="${PROJECT_STATE}/recovery-point-required"
  shift
  expected="$(printf '%s\n' "$@" | LC_ALL=C sort)"
  listed="$(cd "${staging}" && LC_ALL=C ls -A | LC_ALL=C sort)" ||
    die "Could not list the staged records in ${staging}; nothing adopted"
  [[ "${listed}" == "${expected}" ]] ||
    die "The staged records in ${staging} ($(tr '\n' ' ' <<<"${listed}")) are not the set being adopted ($*); nothing adopted"
  for name in "$@"; do
    [[ -f "${staging}/${name}" && ! -L "${staging}/${name}" && -s "${staging}/${name}" ]] ||
      die "The staged record ${staging}/${name} is missing or empty; nothing adopted"
    case "${name}" in
      verified|rollback) legacy_record_valid "${staging}/${name}" ||
        die "The staged record ${staging}/${name} is not a complete deployment record; nothing adopted" ;;
    esac
  done
  for name in "${STATE_RECORDS[@]}"; do
    problem="$(record_path_problem "${PROJECT_STATE}/${name}")"
    [[ -z "${problem}" ]] || die "${problem} Nothing adopted."
  done
  if [[ " $* " == *' verified '* ]]; then
    write_record "${required}" "LAYOUT=${layout}" "SOURCE=${LEGACY_STATE_DIR}" "AT=$(date -u +"%Y-%m-%dT%H:%M:%SZ")" ||
      die "Could not write ${required}, which must be in place before an adopted verified record is published; nothing adopted"
    [[ -f "${required}" && "$(record_value "${required}" LAYOUT)" == "${layout}" ]] ||
      die "${required} is not in place after writing it; nothing adopted"
  fi
  [[ ! -e "${PROJECT_STATE}/adopting.ready" ]] ||
    die "${PROJECT_STATE}/adopting.ready already holds an adopted record set; nothing adopted"
  mv "${staging}" "${PROJECT_STATE}/adopting.ready" ||
    die "Could not mark the adopted records complete (${staging} to adopting.ready); nothing adopted"
  finish_legacy_import ||
    die "The adopted records could not all be moved into ${PROJECT_STATE} (above); the next run finishes publishing them"
}

# Moves a complete adopted record set (adopting.ready) into place, unresolved markers first and the
# verified record last; the folder goes once it is empty. A run that ended half-way leaves the
# folder, and the next locked run of the project finishes it before it reads any record (main).
# Returns nonzero, publishing no verified record, when recovery-point-required is not in place for
# a set that holds one, or when a move fails.
finish_legacy_import() {
  local ready="${PROJECT_STATE}/adopting.ready" name problem
  [[ -d "${ready}" ]] || return 0
  # Before any move: every destination is absent or a regular file.
  for name in "${STATE_RECORDS[@]}"; do
    problem="$(record_path_problem "${PROJECT_STATE}/${name}")"
    if [[ -n "${problem}" ]]; then
      log_error "${problem} The adopted records stay in ${ready}; nothing was published."
      return 1
    fi
  done
  if [[ -f "${ready}/verified" && ! -f "${PROJECT_STATE}/recovery-point-required" ]]; then
    log_error "${ready} holds an adopted verified record but ${PROJECT_STATE}/recovery-point-required is not in place; it is not published"
    return 1
  fi
  for name in stopped attempt rollback; do
    if [[ -f "${ready}/${name}" ]]; then
      move_record_into_place "${ready}/${name}" "${PROJECT_STATE}/${name}" ||
        { log_error "Could not move ${ready}/${name} to ${PROJECT_STATE}/${name}; verified stays unpublished in ${ready}"; return 1; }
      [[ -f "${PROJECT_STATE}/${name}" && ! -L "${PROJECT_STATE}/${name}" && ! -e "${ready}/${name}" ]] ||
        { log_error "${PROJECT_STATE}/${name} is not the regular file just moved there; verified stays unpublished in ${ready}"; return 1; }
    fi
  done
  # verified last, and only with every marker it is published with in place at its exact path.
  if [[ -f "${ready}/verified" ]]; then
    [[ -f "${PROJECT_STATE}/recovery-point-required" && ! -L "${PROJECT_STATE}/recovery-point-required" ]] ||
      { log_error "${PROJECT_STATE}/recovery-point-required is not a regular file; verified stays unpublished in ${ready}"; return 1; }
    move_record_into_place "${ready}/verified" "${PROJECT_STATE}/verified" ||
      { log_error "Could not move ${ready}/verified to ${PROJECT_STATE}/verified; it stays in ${ready}"; return 1; }
  fi
  rmdir "${ready}" || { log_error "Could not remove the emptied ${ready}"; return 1; }
}

# ─────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────
main() {
  validate_args

  # Set default image names if not provided
  BACKEND_IMAGE="${BACKEND_IMAGE_ARG:-${BACKEND_IMAGE:-ghcr.io/uzaira0/chronicle/chronicle-backend}}"
  FRONTEND_IMAGE="${FRONTEND_IMAGE_ARG:-${FRONTEND_IMAGE:-ghcr.io/uzaira0/chronicle/chronicle-frontend}}"

  if [[ "${VERIFY_ONLY}" == true ]]; then
    verify_deployment
    exit $?
  fi

  # A dry run changes nothing; a rollback always changes the stack.
  if [[ "${DRY_RUN}" != true || "${ROLLBACK}" == true || "${ADOPT_LEGACY}" == true ]]; then
    acquire_project_lock
    refuse_irregular_records
    # An adopted record set a run published only in part is completed before any record is read.
    finish_legacy_import || die "The adopted records in ${PROJECT_STATE}/adopting.ready could not be published (above); nothing was changed"
  fi

  if [[ "${ADOPT_LEGACY}" == true ]]; then
    adopt_legacy_records
    exit 0
  fi
  # The first deploy or rollback after an update from an earlier deploy.sh adopts its records.
  if [[ "${DRY_RUN}" != true ]] && legacy_records_pending; then
    log_info "Compose project ${DEPLOY_PROJECT} has no records in ${PROJECT_STATE}, and an earlier deploy.sh left records in ${LEGACY_STATE_DIR}: adopting them first"
    ( adopt_legacy_records ) || die "The earlier records could not be adopted (above); nothing was changed"
  fi

  if [[ "${ROLLBACK}" == true ]]; then
    manual_rollback
    exit 0
  fi

  deploy
}

main "$@"
