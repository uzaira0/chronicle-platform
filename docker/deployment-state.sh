#!/usr/bin/env bash
# Where scripts/deploy.sh keeps a Compose project's deployment records, and the lock that runs
# deploy, rollback and restore of that project one at a time. Sourced by scripts/deploy.sh and
# docker/restore-chronicle.sh.
#
# Both belong to the Docker daemon and the Compose project, not to a source checkout: two
# checkouts that address the same daemon and project share one record folder and one lock, so
# neither can migrate or restore the database between the other's schema comparison and the start
# it allows. The folder is ${CHRONICLE_DEPLOY_STATE_ROOT:-/var/lib/chronicle/deploy-state}/<daemon
# id>/<project>, the lock <that folder>.lock; the daemon id is `docker info --format '{{.ID}}'`.

DEPLOYMENT_STATE_ROOT="${CHRONICLE_DEPLOY_STATE_ROOT:-/var/lib/chronicle/deploy-state}"
case "${DEPLOYMENT_STATE_ROOT}" in
  /*) ;;
  *) DEPLOYMENT_STATE_ROOT="${PWD}/${DEPLOYMENT_STATE_ROOT}" ;;
esac

# The Docker daemon's id, usable as one path segment, or nothing (returns 1) when Docker does not
# answer with one.
deployment_daemon_id() {
  local id
  id="$(docker info --format '{{.ID}}' 2>/dev/null)" || return 1
  [[ "${id}" =~ ^[A-Za-z0-9:_-]+$ ]] || return 1
  printf '%s' "${id//:/_}"
}

# One record folder, and so one lock file, per Docker daemon and Compose project. The lock is a flock
# on a file under the state root, so it excludes only runs that open that same file: a run with
# another CHRONICLE_DEPLOY_STATE_ROOT, from another host driving the same daemon, or from a runner
# container with the same hostname and path on another filesystem, would take a lock of its own. So
# the daemon records which record folder a project's deploys and restores use, as the label
# chronicle.deploy-state-root=<identifier>@<host>:<path> of a volume named
# chronicle-deploy-state-root-<project> that the first run creates. <identifier> is a random value
# that the first run writes, once, into the record folder (state-root-id, mode 0600): a second
# filesystem at the same host and path holds another identifier, or none, and is refused, naming both.
#
# A marker written before identifiers (label <host>:<path>) is upgraded in place by a run from the
# host and path it names whose record folder holds no identifier yet: that run puts a new identifier
# in state-root-id.pending, replaces the volume (Docker cannot relabel one) with the marker carrying
# it, and publishes the identifier as state-root-id once the daemon returns it. Replacing is a
# removal and a create, which another runner could interleave with its own (both read the old label,
# one removes the other's new marker by name), so only one record folder may replace the marker: the
# one whose pending identifier the daemon records first in the label chronicle.deploy-state-upgrade
# of the volume chronicle-deploy-state-upgrade-<project>, which stays. A run from any other folder is
# refused before it removes anything. Runs from the claiming folder share its pending identifier and
# replace the marker one at a time under the folder's state-root-upgrade.lock, rereading it first.
# While the claimant's marker is down (between its removal and the create, or for good when the
# claimant was interrupted there) the claim still holds: a run that finds no marker binds afresh only
# when there is no claim, resumes the upgrade when the claim is its own folder's, and is otherwise
# refused, naming the claim and the command that finishes the upgrade from the claimant's runner
# (deployment_resume_command).
# A run interrupted anywhere in between finishes the upgrade with the same pending identifier. A
# record folder that already holds an identifier is not bound to an old marker: it was bound to
# another marker since.
# Returns 1, saying why on stderr, when the marker names another folder or the daemon cannot record it.
deployment_bind_state_root() { # <project> [<record folder>]
  local project="$1" dir="${2:-}" volume="chronicle-deploy-state-root-$1" here bound bound_id bound_root
  local own pending candidate claimed _
  here="$(hostname 2>/dev/null || uname -n):${DEPLOYMENT_STATE_ROOT}"
  if [[ -z "${dir}" ]]; then
    dir="${DEPLOYMENT_STATE_ROOT}/$(deployment_daemon_id)/${project}" ||
      { printf 'The Docker daemon did not report its id (docker info)\n' >&2; return 1; }
  fi
  if ! own="$(deployment_read_state_id "${dir}/state-root-id")"; then
    printf 'The record folder %s holds a malformed identifier (state-root-id); it cannot be matched to the Docker daemon'"'"'s marker of Compose project %s\n' "${dir}" "${project}" >&2
    return 1
  fi
  pending="$(deployment_read_state_id "${dir}/state-root-id.pending")" || pending=""
  for _ in 1 2 3; do
    if ! bound="$(deployment_state_marker "${volume}")"; then
      # No marker. With an upgrade claim the marker is down mid-upgrade: only the claiming folder
      # recreates it, with the identifier the claim records. Without one this is a first binding:
      # this folder's identifier, or a new one, becomes it. The first create wins.
      if claimed="$(deployment_upgrade_claim "${project}")"; then
        if [[ -n "${own}" && "${claimed}" == "${own}@${here}" ]]; then
          candidate="${own}"
        elif [[ -n "${pending}" && "${claimed}" == "${pending}@${here}" ]]; then
          candidate="${pending}"
        else
          deployment_refuse_claimed "${project}" "${dir}" "${claimed}" "${own:-${pending}}" "no marker"
          return 1
        fi
      else
        candidate="${own:-${pending}}"
      fi
      if [[ -z "${candidate}" ]]; then
        candidate="$(deployment_pending_state_id "${dir}")" || return 1
        pending="${candidate}"
      fi
      docker volume create --label "chronicle.deploy-state-root=${candidate}@${here}" "${volume}" >/dev/null 2>&1 || true
      if ! bound="$(deployment_state_marker "${volume}")"; then
        printf 'The Docker daemon could not record the deploy state root of Compose project %s (docker volume %s)\n' "${project}" "${volume}" >&2
        return 1
      fi
    fi
    if [[ "${bound}" =~ ^([0-9a-f]{32})@(.+)$ ]]; then
      bound_id="${BASH_REMATCH[1]}"
      bound_root="${BASH_REMATCH[2]}"
    else
      bound_id=""
      bound_root="${bound}"
    fi
    if [[ "${bound_root}" != "${here}" ]]; then
      printf 'Compose project %s on this Docker daemon keeps its deploy records and lock at %s, and this run uses %s. Deploy, rollback and restore of one project use one state root on one host (CHRONICLE_DEPLOY_STATE_ROOT), so that they exclude each other; run this from there.\n' \
        "${project}" "${bound_root:-an unnamed root}" "${here}" >&2
      return 1
    fi
    if [[ -z "${bound_id}" ]]; then
      if [[ -n "${own}" ]]; then
        printf 'Compose project %s on this Docker daemon has a marker without an identifier (%s), and this run'"'"'s record folder %s already holds identifier %s from an earlier binding, so the daemon'"'"'s marker was replaced since (an older deploy.sh recreates it so). Run this from the runner whose record folder the project uses. If it is this one, remove the marker (docker volume rm %s) while no other runner uses the project, and run this again.\n' \
          "${project}" "${bound}" "${dir}" "${own}" "${volume}" >&2
        return 1
      fi
      # The upgrade: replace the old marker with one carrying this folder's pending identifier.
      if [[ -z "${pending}" ]]; then
        pending="$(deployment_pending_state_id "${dir}")" || return 1
      fi
      deployment_replace_old_marker "${project}" "${dir}" "${pending}" "${here}" "${bound}" || return 1
      continue
    fi
    if [[ -n "${own}" ]]; then
      [[ "${own}" == "${bound_id}" ]] && return 0
    elif [[ "${pending}" == "${bound_id}" ]]; then
      # This folder's pending identifier is the daemon's: publish it (the first link wins).
      own="$(deployment_publish_state_id "${dir}" "${pending}")" || {
        printf 'Could not write the identifier of record folder %s (state-root-id)\n' "${dir}" >&2
        return 1
      }
      [[ "${own}" == "${bound_id}" ]] && return 0
    fi
    printf 'Compose project %s on this Docker daemon keeps its deploy records and lock in the record folder at %s holding identifier %s, and this run'"'"'s record folder %s, at the same host and path, holds %s: it is another filesystem, whose lock would not exclude the other'"'"'s runs. Run this from the runner whose %s/state-root-id reads %s. If this folder is that one and lost its identifier, remove the marker (docker volume rm %s) while no other runner uses the project, and run this again.\n' \
      "${project}" "${bound_root}" "${bound_id}" "${dir}" "${own:-no identifier}" "${dir}" "${bound_id}" "${volume}" >&2
    return 1
  done
  printf 'The Docker daemon'"'"'s deploy state marker of Compose project %s (docker volume %s) kept changing while this run upgraded it (last: %s); run this again once no other runner uses the project\n' \
    "${project}" "${volume}" "${bound}" >&2
  return 1
}

# Replaces a project's old marker <old label> with one carrying <pending identifier>, once the
# daemon records that this record folder is the one upgrading it (deployment_bind_state_root).
# Returns 1, saying why on stderr, when another folder claimed the upgrade or the claim cannot be made.
deployment_replace_old_marker() { # <project> <record folder> <pending identifier> <host:path> <old label>
  local volume="chronicle-deploy-state-root-$1" claim="chronicle-deploy-state-upgrade-$1" claimed
  docker volume create --label "chronicle.deploy-state-upgrade=$3@$4" "${claim}" >/dev/null 2>&1 || true
  if ! claimed="$(deployment_upgrade_claim "$1")"; then
    printf 'The Docker daemon could not record which record folder upgrades the deploy state marker of Compose project %s (docker volume %s)\n' "$1" "${claim}" >&2
    return 1
  fi
  if [[ "${claimed}" != "$3@$4" ]]; then
    deployment_refuse_claimed "$1" "$2" "${claimed}" "$3" "a marker without an identifier ($5)"
    return 1
  fi
  # Runs from this folder replace the marker one at a time, each rereading it first: a second run
  # finds the new marker and leaves it.
  command -v flock >/dev/null 2>&1 && exec 7>>"$2/state-root-upgrade.lock" && flock -w 120 7 || {
    printf 'Could not take %s/state-root-upgrade.lock (flock is required)\n' "$2" >&2
    return 1
  }
  if [[ "$(deployment_state_marker "${volume}")" == "$5" ]]; then
    docker volume rm "${volume}" >/dev/null 2>&1 || true
  fi
  # The caller reads the marker again: a create that failed leaves no marker, and is retried there.
  docker volume create --label "chronicle.deploy-state-root=$3@$4" "${volume}" >/dev/null 2>&1 || true
  exec 7>&-
}

# The label of a project's upgrade claim (<pending identifier>@<host>:<path>); returns 1 when there is
# no claim volume.
deployment_upgrade_claim() { # <project>
  docker volume inspect --format '{{index .Labels "chronicle.deploy-state-upgrade"}}' "chronicle-deploy-state-upgrade-$1" 2>/dev/null
}

# The command that, run on the claimant's runner from a Chronicle checkout, finishes an interrupted
# upgrade of a project's marker (this file run as a script: deployment_state_dir and nothing else).
deployment_resume_command() { # <project> <claim label>
  printf 'CHRONICLE_DEPLOY_STATE_ROOT=%s bash docker/deployment-state.sh bind %s' "${2#*@*:}" "$1"
}

# Refuses a run from <record folder> because the daemon's upgrade claim names another folder.
deployment_refuse_claimed() { # <project> <record folder> <claim label> <this folder's identifier> <marker state>
  local claim="chronicle-deploy-state-upgrade-$1" claim_id="${3%%@*}" claim_root="${3#*@}" folder
  folder="${claim_root}${2#"${DEPLOYMENT_STATE_ROOT}"}"
  printf 'Compose project %s on this Docker daemon has %s, and its upgrade claim (docker volume %s) reads %s: the record folder %s, holding identifier %s (state-root-id.pending or state-root-id), is upgrading the marker. This run'"'"'s record folder %s holds %s: it is another filesystem, whose lock would not exclude the claimant'"'"'s runs. To finish the upgrade, run this on the claimant'"'"'s runner (host %s), from a Chronicle checkout, against this Docker daemon: %s; then run this from there. If no runner holds that identifier any more, remove the claim and any marker (docker volume rm %s chronicle-deploy-state-root-%s) while no other runner uses the project, and run this again.\n' \
    "$1" "$5" "${claim}" "${3:-no label}" "${folder}" "${claim_id:-none}" "$2" "${4:-no identifier}" \
    "${claim_root%%:*}" "$(deployment_resume_command "$1" "$3")" "${claim}" "$1" >&2
}

# The label of a project's marker volume; returns 1 when the volume does not exist.
deployment_state_marker() { # <volume>
  docker volume inspect --format '{{index .Labels "chronicle.deploy-state-root"}}' "$1" 2>/dev/null
}

# The identifier in a record folder's identifier file, nothing when there is none; returns 1 when the
# file exists and is not a regular file holding 32 lower-case hex digits.
deployment_read_state_id() { # <file>
  local id=""
  [[ -e "$1" || -L "$1" ]] || return 0
  [[ -f "$1" && ! -L "$1" ]] || return 1
  IFS= read -r id <"$1" || [[ -n "${id}" ]] || return 1
  [[ "${id}" =~ ^[0-9a-f]{32}$ ]] || return 1
  printf '%s' "${id}"
}

# Writes <value> to <file> unless it exists, readable by its owner only, atomically (link(2) of a
# complete private file, so the first writer wins), and prints what the file then holds.
deployment_write_state_id_once() { # <file> <value>
  local tmp="$1.$$.${RANDOM}.tmp"
  (umask 077 && printf '%s\n' "$2" >"${tmp}") || return 1
  ln "${tmp}" "$1" 2>/dev/null || true
  rm -f "${tmp}"
  deployment_read_state_id "$1"
}

# A new random identifier for a record folder, kept as its pending identifier until the daemon's
# marker carries it; prints the pending identifier (another process's, if it wrote one first).
deployment_pending_state_id() { # <record folder>
  local id=""
  id="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')"
  if [[ ! "${id}" =~ ^[0-9a-f]{32}$ ]] || ! mkdir -p "$1" ||
     ! id="$(deployment_write_state_id_once "$1/state-root-id.pending" "${id}")" || [[ -z "${id}" ]]; then
    printf 'Could not write a new identifier into record folder %s (state-root-id.pending)\n' "$1" >&2
    return 1
  fi
  printf '%s' "${id}"
}

# Publishes a record folder's pending identifier as its identifier and prints the identifier.
deployment_publish_state_id() { # <record folder> <pending identifier>
  local id=""
  id="$(deployment_write_state_id_once "$1/state-root-id" "$2")" && [[ -n "${id}" ]] || return 1
  rm -f "$1/state-root-id.pending"
  printf '%s' "${id}"
}

# The record folder of a Compose project on this daemon, once the daemon confirms that it is the
# project's (deployment_bind_state_root).
deployment_state_dir() { # <project>
  local daemon
  [[ "$1" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || return 1
  daemon="$(deployment_daemon_id)" || { printf 'The Docker daemon did not report its id (docker info)\n' >&2; return 1; }
  deployment_bind_state_root "$1" "${DEPLOYMENT_STATE_ROOT}/${daemon}/$1" || return 1
  printf '%s/%s/%s' "${DEPLOYMENT_STATE_ROOT}" "${daemon}" "$1"
}

# Takes the lock of a record folder on file descriptor 9; the kernel releases it when the calling
# process exits. Returns 1 when another process holds it, 2 when it cannot be taken at all.
acquire_deployment_lock() { # <record folder>
  command -v flock >/dev/null 2>&1 || return 2
  mkdir -p "$1" || return 2
  exec 9>>"$1.lock" || return 2
  flock -n 9 || return 1
}

# Run as a script: `CHRONICLE_DEPLOY_STATE_ROOT=<root> bash docker/deployment-state.sh bind <project>`
# binds the project's record folder on this runner (finishing an interrupted marker upgrade it
# claimed, deployment_resume_command) and prints it, changing nothing else.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  if [[ $# -ne 2 || "$1" != bind ]]; then
    printf 'usage: CHRONICLE_DEPLOY_STATE_ROOT=<root> bash %s bind <project>\n' "$0" >&2
    exit 2
  fi
  folder="$(deployment_state_dir "$2")" || exit 1
  printf 'Compose project %s on this Docker daemon uses record folder %s\n' "$2" "${folder}"
fi
