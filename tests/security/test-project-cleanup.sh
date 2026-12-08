#!/usr/bin/env bash
# The real-Docker tests leave nothing on the daemon when they exit, pass or fail.
# remove_compose_project (tests/security/lib/selfhost-python.sh) is how they remove their Compose
# projects. This starts a one-service project on a network with a named subnet, attaches a
# container started with `docker run` (as restore-chronicle.sh starts its migration container),
# creates the project's deploy-state-root marker volume (docker/deployment-state.sh), and checks
# that remove_compose_project removes all of it and that each real-Docker harness uses it.
# Needs Docker and the alpine:3.24 image; pulls nothing. CLEANUP_LIB names another copy of the
# library (the red run uses the previous one).
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RUN_PARENT="${CHRONICLE_TEST_RUN_DIR:-${ROOT_DIR}/build/operator-test-runs/test-project-cleanup}"
IMAGE="${CHRONICLE_CLEANUP_TEST_IMAGE:-alpine:3.24}"
failures=0
fail() { printf 'test project cleanup test failed: %s\n' "$*" >&2; failures=$((failures + 1)); }

# shellcheck source=tests/security/lib/selfhost-python.sh
source "${CLEANUP_LIB:-$ROOT_DIR/tests/security/lib/selfhost-python.sh}"

# Each harness that starts real Compose projects removes them with remove_compose_project.
for harness in tests/security/postgres-fresh-init.sh tests/security/restore-identifiers-keyring.sh tests/drill/restore-drill.sh; do
  if [[ ! -f "$ROOT_DIR/$harness" ]]; then
    fail "$harness is missing"
  elif ! grep -q 'remove_compose_project ' "$ROOT_DIR/$harness"; then
    fail "$harness does not remove its Compose projects with remove_compose_project"
  fi
done

docker image inspect "$IMAGE" >/dev/null 2>&1 || { printf 'missing image %s (no pull)\n' "$IMAGE" >&2; exit 2; }
/bin/mkdir -p "$RUN_PARENT"
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
PROJECT="tpc-$(basename "$RUN_DIR" | tr -cd 'a-z0-9')"
SUBNET="$(python3 -I "$ROOT_DIR/selfhost/network-subnet.py" select 10.251.9.0/24 "$PROJECT" 2>/dev/null)" ||
  { printf 'no free subnet\n' >&2; exit 2; }
cat >"$RUN_DIR/compose.json" <<EOF
{"name": "$PROJECT",
 "services": {"idle": {"image": "$IMAGE", "command": ["sleep", "600"], "networks": ["internal"], "volumes": ["data:/data"]}},
 "networks": {"internal": {"internal": true, "ipam": {"config": [{"subnet": "$SUBNET"}]}}},
 "volumes": {"data": {}}}
EOF
leftovers() {
  {
    docker ps -aq --filter "label=com.docker.compose.project=${PROJECT}"
    docker ps -aq --filter "name=^${PROJECT}-migrate$"
    docker network ls -q --filter "name=^${PROJECT}_"
    docker volume ls -q --filter "name=^${PROJECT}_"
    docker volume ls -q --filter "name=^chronicle-deploy-state-root-${PROJECT}$"
  } 2>/dev/null | wc -l | tr -d ' '
}
# Whatever the result, this test's own objects go, by their exact names.
final_cleanup() {
  docker rm -f -v "${PROJECT}-migrate" >/dev/null 2>&1
  remove_compose_project "$PROJECT" -f "$RUN_DIR/compose.json" >/dev/null 2>&1
  docker network rm "${PROJECT}_internal" >/dev/null 2>&1
  docker volume rm -f "${PROJECT}_data" "chronicle-deploy-state-root-${PROJECT}" >/dev/null 2>&1
  /bin/rm -rf -- "${RUN_DIR:?}"
}
trap final_cleanup EXIT

if ! docker compose -p "$PROJECT" -f "$RUN_DIR/compose.json" up -d >/dev/null 2>&1 ||
   ! docker run -d --name "${PROJECT}-migrate" --network "${PROJECT}_internal" "$IMAGE" sleep 600 >/dev/null ||
   ! docker volume create --label "chronicle.deploy-state-root=host:/x" "chronicle-deploy-state-root-${PROJECT}" >/dev/null; then
  fail 'the project, its docker-run container or its marker volume did not start'
  exit 1
fi
if ! remove_compose_project "$PROJECT" -f "$RUN_DIR/compose.json" >"$RUN_DIR/remove.log" 2>&1; then
  fail "remove_compose_project failed: $(tr '\n' ' ' <"$RUN_DIR/remove.log")"
fi
n="$(leftovers)"
[[ "$n" == 0 ]] || fail "remove_compose_project left $n object(s) of $PROJECT (a docker-run container on its network, the network, or the state-root marker)"

if ((failures)); then printf 'test project cleanup test: %s failure(s)\n' "$failures" >&2; exit 1; fi
printf 'PASS: remove_compose_project removes the project, a docker-run container on its network and the state-root marker, and each real-Docker harness uses it\n'
