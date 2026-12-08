#!/usr/bin/env bash
# Python operator tests must not execute user-site startup hooks.
# Shipped shell scripts can launch Python children without inheriting the parent's -s flag.
export PYTHONNOUSERSITE=1

selfhost_python() {
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${SELFHOST_PYTHON_PACKAGE:-$ROOT_DIR/selfhost}:$ROOT_DIR/tests/selfhost-py" \
    python3 -s "$@"
}

run_selfhost_python_suite() {
  selfhost_python "${BASH_SOURCE[0]%/*}/../../selfhost-py/run_suite.py" "$@"
}

# Remove a disposable Compose project for good: `docker compose down --volumes --remove-orphans`
# (containers, networks, its named volumes), then the anonymous volumes its containers mounted.
# `down --volumes` alone leaves the anonymous volumes of every container `up` recreated, because
# Compose mounts those by name. The operator code leaves them too, because it cannot tell them from
# an operator's own volume; a harness owns what its project made and takes them
# (tests/selfhost-py/selfhost_fixture.py disposable_project_volumes). The arguments after the
# project are Compose's own options (--env-file FILE, -f FILE), then `--` and options for `down`.
# Two more things `down` cannot take (tests/security/test-project-cleanup.sh): a container that
# joined one of the project's networks from outside Compose (a `docker run --network`, as
# restore-chronicle.sh starts its migration container), which keeps Docker from removing that
# network; and the volume chronicle-deploy-state-root-<project> through which
# docker/deployment-state.sh binds the project to one deploy state root, which carries no Compose
# label. Both go too. Anything of the project still on the daemon afterwards is named on stderr and
# fails the call, so a harness that leaks fails instead of using up the daemon's address pools.
#   remove_compose_project PROJECT [COMPOSE_OPTION...] [-- DOWN_OPTION...]
remove_compose_project() {
  local project="$1" anonymous status=0 label="com.docker.compose.project=$1" network attached container
  local -a compose_options=() down_options=() foreign=() left=()
  shift
  while (($#)); do
    if [[ "$1" == -- ]]; then shift; down_options=("$@"); break; fi
    compose_options+=("$1"); shift
  done
  for network in $(docker network ls -q --filter "label=${label}" 2>/dev/null); do
    attached="$(docker network inspect -f '{{range $id, $c := .Containers}}{{$id}} {{end}}' "$network" 2>/dev/null)" || continue
    for container in $attached; do
      [[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$container" 2>/dev/null)" == "$project" ]] ||
        foreign+=("$container")
    done
  done
  if ((${#foreign[@]})); then
    docker rm -f -v "${foreign[@]}" >/dev/null || status=$?
  fi
  anonymous="$(selfhost_python -c 'import sys; from selfhost_fixture import disposable_project_volumes; print(*disposable_project_volumes(sys.argv[1]))' "$project")" || anonymous=""
  docker compose -p "$project" ${compose_options[@]+"${compose_options[@]}"} down --volumes --remove-orphans \
    ${down_options[@]+"${down_options[@]}"} || status=$?
  if [[ -n "$anonymous" ]]; then
    # shellcheck disable=SC2086 # one volume name per word
    selfhost_python -c 'import sys; from chronicle_ops.common import DOCKER_QUERY_TIMEOUT_SECONDS, after_compose; after_compose(sys.argv[1], sys.argv[2:], seconds=DOCKER_QUERY_TIMEOUT_SECONDS)' "$project" $anonymous || status=$?
  fi
  if docker volume inspect "chronicle-deploy-state-root-${project}" >/dev/null 2>&1; then
    docker volume rm "chronicle-deploy-state-root-${project}" >/dev/null || status=$?
  fi
  mapfile -t left < <({
    docker ps -aq --filter "label=${label}" | sed 's/^/container /'
    docker network ls --format '{{.Name}}' --filter "label=${label}" | sed 's/^/network /'
    docker volume ls -q --filter "label=${label}" | sed 's/^/volume /'
    ! docker volume inspect "chronicle-deploy-state-root-${project}" >/dev/null 2>&1 ||
      printf 'volume chronicle-deploy-state-root-%s\n' "$project"
  } 2>/dev/null)
  if ((${#left[@]})); then
    printf 'remove_compose_project: Compose project %s left on the Docker daemon: %s\n' "$project" "${left[*]}" >&2
    status=1
  fi
  return "$status"
}
