#!/usr/bin/env bash
set -Eeuo pipefail

operator_crontab() {
  if command -v crontab >/dev/null 2>&1; then
    crontab -l 2>/dev/null || [[ $? == 1 ]]
  fi
}

fail() {
  echo "self-host release smoke failed: $*" >&2
  exit 1
}

run_container_security_audit() { # <report-path>
  local report="$1" status
  if COMPOSE_PROJECT="$PROJECT" "${ROOT_DIR}/tests/security/container-security-tests.sh" \
      >"$report" 2>&1; then
    container_security_audit=pass
    return 0
  else
    status=$?
  fi
  container_security_audit=fail
  cat "$report" >&2
  fail "container security audit failed (exit ${status}); see ${report}"
}

bounded_curl() { # Every smoke HTTP request has a short connection and total deadline.
  curl --connect-timeout 5 --max-time 15 "$@"
}

cleanup() {
  local original_status=$? evidence_file=result.txt
  if [[ -n "${driver_pid:-}" ]]; then
    kill -TERM "$driver_pid" 2>/dev/null || true
    wait "$driver_pid" 2>/dev/null || true
  fi
  if [[ "${SMOKE_WORKER:-false}" != true && -f "${RUN_DIR}/plan.json" ]]; then
    python3 "$SMOKE_DRIVER" cleanup "$RUN_DIR" || original_status=1
  fi
  set +e
  if [[ -n "${interrupted_up:-}" ]]; then
    kill -KILL -- "-$interrupted_up" 2>/dev/null || true
    wait "$interrupted_up" 2>/dev/null || true
  fi
  [[ -z "$TLS_PROXY_CONTAINER" ]] || docker rm -fv "$TLS_PROXY_CONTAINER" >/dev/null 2>&1
  if [[ -n "${BENCHMARK_LISTENER_CONTAINER:-}" ]]; then
    # The listener is not a Compose service, so final-compose-logs.txt has nothing of it. On 2026-11-16 a
    # 502 of its own failed the k6 job, and its output (caddy logs each failed round trip) was gone.
    [[ "$SMOKE_PASSED" == true ]] ||
      docker logs --timestamps "$BENCHMARK_LISTENER_CONTAINER" >"${RUN_DIR}/final-benchmark-listener.log" 2>&1
    docker rm -fv "$BENCHMARK_LISTENER_CONTAINER" >/dev/null 2>&1
  fi
  [[ -z "${BENCHMARK_EDGE_NETWORK:-}" ]] || docker network rm "$BENCHMARK_EDGE_NETWORK" >/dev/null 2>&1
  if [[ -n "$REDIRECT_SERVER_PID" ]]; then
    kill "$REDIRECT_SERVER_PID" 2>/dev/null || true
    wait "$REDIRECT_SERVER_PID" 2>/dev/null || true
  fi
  local event_pid
  for event_pid in $DOCKER_EVENT_PIDS; do
    kill "$event_pid" 2>/dev/null || true
    wait "$event_pid" 2>/dev/null || true
  done
  if [[ -n "$BUNDLE" && -d "$BUNDLE" && -n "$PROJECT" && ( "${SMOKE_WORKER:-false}" != true || "${NEEDS_SNAPSHOT:-false}" == true ) ]]; then
    (
      cd "$BUNDLE" || exit 0
      docker compose -p "$PROJECT" ps --all --format json >"${RUN_DIR}/final-compose-state.jsonl" 2>/dev/null
      # A failed run's only diagnosis is the container output; the stack is gone after down.
      if [[ "$SMOKE_PASSED" != true ]]; then
        docker compose -p "$PROJECT" logs --no-color --tail 300 >"${RUN_DIR}/final-compose-logs.txt" 2>&1
        # shellcheck disable=SC2046
        docker network inspect $(docker network ls -q --filter "label=com.docker.compose.project=$PROJECT") \
          >"${RUN_DIR}/final-networks.json" 2>&1
      fi
      # -v: the keeper runs the Postgres image, whose six VOLUME paths each got an anonymous volume.
      [[ -z "$DISK_VOLUME_KEEPER" ]] || docker rm -fv "$DISK_VOLUME_KEEPER" >/dev/null 2>&1
      # Sourced in this subshell only: the library exports PYTHONNOUSERSITE, which the operator
      # commands under test must not inherit before the point where the smoke sources it itself.
      # shellcheck source=tests/security/lib/selfhost-python.sh
      source "$ROOT_DIR/tests/security/lib/selfhost-python.sh"
      # Compose preserves the setup-owned volume. Detach its two consumers and release
      # only the keyring carrying this disposable installation's reservation.
      if [[ -e .chronicle-database/keyring-reservation ]]; then
        selfhost_python "$SMOKE_DRIVER" remove-keyring "$PWD" "$PROJECT" || exit 1
      fi
      remove_compose_project "$PROJECT" >/dev/null 2>&1
    ) || original_status=1
    /bin/rm -f -- "$BUNDLE/.env"
  fi
  if [[ "${SMOKE_WORKER:-false}" == true ]]; then
    wait || true
    if ! /bin/rm -rf -- "${RUN_DIR:?}/tmp" 2>/dev/null; then
      # Drill containers can leave root-owned TLS files in their synthetic installations.
      docker run --rm --name "${PROJECT}-cleanup" --label "com.docker.compose.project=$PROJECT" \
        --user 0 --read-only --network none --memory 32m --entrypoint /usr/bin/find \
        --mount "type=bind,source=${RUN_DIR:?}/tmp,target=/cleanup" \
        "$postgres_image" /cleanup -mindepth 1 -delete || original_status=1
      /bin/rm -rf -- "${RUN_DIR:?}/tmp" || original_status=1
    fi
  fi
  if ! operator_crontab >"${RUN_DIR}/crontab-after" ||
     ! cmp -s "${RUN_DIR}/crontab-before" "${RUN_DIR}/crontab-after"; then
    echo 'self-host release smoke changed the operator crontab' >&2
    SMOKE_PASSED=false
    original_status=1
    printf 'status=failed\n' >"${RUN_DIR}/result.txt"
  fi
  if [[ "$SMOKE_PASSED" != true || "$original_status" != 0 ]]; then
    SMOKE_PASSED=false
    printf 'status=failed\n' >"${RUN_DIR}/result.txt"
  fi
  /bin/chmod 0600 "${RUN_DIR}/result.txt" 2>/dev/null || true
  if [[ "$SMOKE_PASSED" == true ]]; then
    [[ "${SMOKE_WORKER:-false}" != true ]] || evidence_file=evidence.json
    printf 'Self-host release smoke passed; redacted evidence: %s/%s\n' "$RUN_DIR" "$evidence_file"
  else
    printf 'Self-host release smoke failed; evidence directory: %s\n' "$RUN_DIR" >&2
  fi
  exit "$original_status"
}
is_immutable_image() {
  [[ "$1" =~ @sha256:[0-9a-f]{64}$ ]]
}

verify_release_signature() {
  python3 - "$BUILDER" "$@" <<'PY_SIGNATURE'
from pathlib import Path
import runpy
import sys
builder, checksum, signature, key, slh_signature, slh_key = map(Path, sys.argv[1:])
helpers = runpy.run_path(str(builder))
helpers['verify_release_signature'](checksum, signature, key, slh_signature, slh_key)
print(helpers['SMOKE_ARCHIVE_HASH_FIELD'])
PY_SIGNATURE
}

start_proxy() {
# Stands in for the operator's TLS proxy: behind-proxy `verify` requires plain HTTP on the
# public name to redirect to HTTPS. curl reads $CURL_HOME/.curlrc, so only the fixture's
# public name on port 80 reaches this loopback listener; product code is unchanged.
python3 - "${RUN_DIR}/redirect-port" "$SMOKE_PUBLIC_HOST" "$redirect_port" >"${RUN_DIR}/redirect-server.log" 2>&1 <<'REDIRECT' &
import http.server
import os
import sys

port_file, host = sys.argv[1], sys.argv[2]


class Redirect(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(301)
        self.send_header("Location", f"https://{host}{self.path}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_HEAD = do_GET


server = http.server.HTTPServer(("127.0.0.1", int(sys.argv[3])), Redirect)
with open(port_file + ".tmp", "w", encoding="utf-8") as handle:
    handle.write(str(server.server_port))
os.replace(port_file + ".tmp", port_file)
server.serve_forever()
REDIRECT
REDIRECT_SERVER_PID=$!
for _ in {1..20}; do
  [[ -s "${RUN_DIR}/redirect-port" ]] && break
  sleep 0.25
done
[[ -s "${RUN_DIR}/redirect-port" ]] || fail "loopback HTTPS-redirect fixture did not become ready"
/bin/mkdir -m 0700 "${RUN_DIR}/curl-home"
printf 'connect-to = %s:80:127.0.0.1:%s\n' "$SMOKE_PUBLIC_HOST" "$(<"${RUN_DIR}/redirect-port")" \
  >"${RUN_DIR}/curl-home/.curlrc"
# Host checks use a real TLS-terminating HAProxy; remote acceptance runs separately below.
mkdir -p "$RUN_DIR/proxy-fixture"
# shellcheck source=tests/security/lib/fixture-pki.sh
source "$ROOT_DIR/tests/security/lib/fixture-pki.sh"
fixture_ca "$RUN_DIR/proxy-fixture" selfhost-smoke-CA || fail "could not create the proxy fixture CA"
fixture_leaf "$RUN_DIR/proxy-fixture" lb "$SMOKE_PUBLIC_HOST" || fail "could not issue the proxy fixture certificate"
cat "$RUN_DIR/proxy-fixture/lb.crt" "$RUN_DIR/proxy-fixture/lb.key" >"$RUN_DIR/proxy-fixture/lb.pem"
cat >"$RUN_DIR/proxy-fixture/lb.cfg" <<EOF
global
    maxconn 128
defaults
    mode http
    timeout connect 5s
    timeout client 300s
    timeout server 300s
frontend public
    bind 127.0.0.1:$proxy_port ssl crt /fixture/lb.pem
    http-request set-header X-Forwarded-For %[src]
    http-request set-header X-Forwarded-Proto https
    default_backend chronicle
backend chronicle
    # The pool listener serves TLS (POOL_LISTENER_TLS=true, the setup default). Its CA is created
    # during setup, after this fixture starts, so the hop is encrypted but unverified here;
    # selfhost-topology verifies it against the stack CA.
    server web 127.0.0.1:$http_port ssl verify none sni str(localhost)
EOF
TLS_PROXY_CONTAINER="${PROJECT}-tls-fixture"
docker run -d --name "$TLS_PROXY_CONTAINER" --network host --read-only --cap-drop ALL \
  --label "chronicle.sat-r1.fixture=$PROJECT" \
  --user "$(id -u):$(id -g)" -v "$RUN_DIR/proxy-fixture:/fixture:ro" --entrypoint haproxy \
  "$(sed -n '/image: tecnativa\/docker-socket-proxy/s/^    image: //p' "$BUNDLE/overlays/monitoring.yml")" \
  -W -db -f /fixture/lb.cfg >/dev/null
printf 'connect-to = %s:443:127.0.0.1:%s\ncacert = %s\n' "$SMOKE_PUBLIC_HOST" "$proxy_port" \
  "$RUN_DIR/proxy-fixture/ca.crt" >>"${RUN_DIR}/curl-home/.curlrc"
export CURL_HOME="${RUN_DIR}/curl-home"

}

write_client_ca() {
  cat "$RUN_DIR/proxy-fixture/ca.crt" "$BUNDLE/tls/dashboard-ca.crt" >"$RUN_DIR/client-ca.crt"
  cp "$RUN_DIR/client-ca.crt" "$RUN_DIR/client-candidate-ca.crt"
}

setup_release_bundle() { # <clean selfhost directory>
  local bundle="$1"
  shift
  COMPOSE_PROJECT_NAME="$PROJECT" HTTP_PORT="$http_port" INTERNAL_PORT="$internal_port" \
    GRAFANA_PORT="$grafana_port" DOMAIN="$SMOKE_PUBLIC_HOST" SMOKE_PASSWORD="$SMOKE_PASSWORD" \
    ENABLE_MONITORING="$MONITORING" python3 -s "$ROOT_DIR/tests/smoke/selfhost_release_setup.py" "$bundle" "$@"
}

verify_with_dashboard_password() {
  local canary_directory
  canary_directory=$(mktemp -d "$RUN_DIR/mobile-canary.XXXXXX")
  cat "$RUN_DIR/proxy-fixture/ca.crt" \
    "$BUNDLE/tls/dashboard-ca.crt" \
    >"$canary_directory/ca.crt"
  printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" \
    --public "https://$SMOKE_PUBLIC_HOST" --management "https://127.0.0.1:$internal_port" \
    --ca "$canary_directory/ca.crt" --resolve-public "127.0.0.1:$proxy_port" \
    --records "$canary_directory/records.json" --mobile-canary "$canary_directory/recipe.json" --seed-only
  PYTHONPATH="$BUNDLE" python3 - "$canary_directory/recipe.json" "https://$SMOKE_PUBLIC_HOST" <<'PY_RELEASE_CANARY'
import sys
from chronicle_ops.mobile_canary import verify_canary
from chronicle_ops.verify import send_canary
verify_canary(sys.argv[1], sys.argv[2], send_canary)
PY_RELEASE_CANARY
  printf '%s\n' "$SMOKE_PASSWORD" | ./chronicle verify --dashboard-password
}
assert_upload_rows() {
  python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" --assert-db --project "$PROJECT" --records "$RUN_DIR/client.json"
}
sentinel_marker() {
  docker compose exec -T postgres /bin/bash -ceu \
    'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAqc "SELECT marker FROM release_smoke_sentinel WHERE id = 1"'
}
active_tde_key() {
  docker compose exec -T postgres /bin/bash -ceu \
    'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -qAt -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT key_name FROM pg_tde_key_info();"'
}

service_container() {
  local service="$1" container
  container="$(docker compose ps -q "$service")"
  [[ -n "$container" ]] || fail "service has no container: $service"
  printf '%s' "$container"
}

wait_healthy_container() {
  local container="$1" timeout_seconds="$2" label="$3"
  local started_at=$SECONDS health_state
  while (( SECONDS - started_at < timeout_seconds )); do
    health_state="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container")"
    if [[ "$health_state" == healthy ]]; then
      printf '%s is healthy.\n' "$label"
      return 0
    fi
    if [[ "$health_state" == exited || "$health_state" == dead ]]; then
      fail "$label entered state $health_state"
    fi
    sleep 2
  done
  fail "$label did not become healthy within ${timeout_seconds}s"
}

curl_internal() { # curl_internal <path> [curl args...]
  local path="$1"; shift
  # client-candidate-ca.crt holds the dashboard CA (tls/dashboard-ca.crt).
  bounded_curl -s --cacert "$RUN_DIR/client-candidate-ca.crt" "$@" "https://127.0.0.1:${internal_port}${path}"
}
load_monitoring_ca() {
  monitoring_ca="$(PYTHONPATH="$ROOT_DIR/selfhost" python3 - "$BUNDLE" <<'PY_MONITORING_CA'
from pathlib import Path
import sys
from chronicle_ops.envfile import read_env, value

bundle = Path(sys.argv[1])
state = (bundle / (value(read_env(bundle / ".env"), "CHRONICLE_STATE_DIR", ".") or ".")).resolve()
print(state / "tls/monitoring.crt")
PY_MONITORING_CA
)"
}

wait_monitoring_target() { # <job> <timeout-seconds> [sample-after]
  local job="$1" deadline=$((SECONDS + $2)) after="${3:-}" response
  # Compare whole UTC seconds so differently sized fractional timestamps cannot look newer.
  after="${after:0:19}"
  response="$RUN_DIR/vm-targets-$job.json"
  until docker compose exec -T grafana wget -T 10 -qO- http://victoriametrics:8428/api/v1/targets >"$response" &&
      jq -e --arg job "$job" --arg after "$after" '.status == "success" and any(.data.activeTargets[]?;
        .health == "up" and .labels.job == $job and .lastScrape[:19] > $after)' "$response" >/dev/null; do
    ((SECONDS < deadline)) || fail "monitoring target $job did not produce a healthy new scrape; see $response"
    sleep 2
  done
}

# The service can be healthy on yesterday's receipt while a new set is staged.
# Match the required repository's completed publication to this container start.
require_no_validator_warnings() { # <backend container>
  # hibernate-validator announces a mapping it will stop honouring with a coded warning. HV000271 was `@Valid` on
  # a list instead of on its type argument: the rows of an upload were still checked, and a later validator
  # release would have accepted them unchecked. Its version banner (HV000001) is INFO and is not matched.
  local container="$1" started log
  started="$(docker inspect --format '{{.State.StartedAt}}' "$container")"
  log="$(docker logs --since "$started" "$container" 2>&1)"
  ! grep -E 'HV0[0-9]{5}:' <<<"$log" | grep -Ev '"severity":"(INFO|DEBUG|TRACE)"' >&2 ||
    fail "the backend log has a hibernate-validator warning"
}

wait_encrypted_backup() {
  # go-cron prefixes scheduled output with the timestamp and child PID.
  local prefix='([0-9]{4}/[0-9]{2}/[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]+: )?'
  local container="$1" started manifest log deadline=$((SECONDS + 600))
  started="$(docker inspect --format '{{.State.StartedAt}}' "$container")"
  while ((SECONDS < deadline)); do
    log="$(docker logs --since "$started" "$container" 2>&1)"
    ! grep -F 'Encrypted backup check failed:' <<<"$log" >&2 || fail "encrypted backup verification failed"
    if manifest="$(jq -er '.manifest_id | select(test("^[0-9a-f]{64}$"))' \
        "$BUNDLE/backups/.chronicle-restic-verified.json" 2>/dev/null)" &&
        [[ $manifest =~ ^[0-9a-f]{64}$ ]] &&
        grep -Ex "${prefix}Verified encrypted backup $manifest at /backups/restic" <<<"$log" >/dev/null &&
        docker exec "$container" sh -ec 'test ! -e "${BACKUP_SUCCESS_MARKER:?}.new" && python3 /selfcheck.py health'; then
      return 0
    fi
    sleep 5
  done
  fail "no newly published encrypted backup matched its restore receipt"
}

drill_restore() {
printf 'Rotating the TDE principal key and proving db-init preserves it across reruns.\n'
pre_rotation_key="$(active_tde_key)"
./chronicle rotate-secret --yes tde
rotated_key="$(active_tde_key)"
[[ -n "$rotated_key" && "$rotated_key" != "$pre_rotation_key" ]] \
  || fail "TDE rotation did not advance the active principal key"
docker compose run --rm --no-deps db-init >/dev/null
[[ "$(active_tde_key)" == "$rotated_key" ]] \
  || fail "db-init reset the rotated TDE principal key"
[[ ! -e "${BUNDLE}/backups/keyring/chronicle-keyring.per" ]] ||
  fail "TDE rotation left a plaintext keyring in the encrypted backup directory"
# Verify compares the encrypted keyring copy with the live, rotated keyring.
verify_with_dashboard_password >/dev/null

backup_container="$(service_container db-backup)"
backend_container="$(service_container backend)"
postgres_container="$(service_container postgres)"

printf 'Forcing restart-order inversion: backup first, dependencies unavailable.\n'
backup_restart_started="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
docker stop "$backup_container" "$backend_container" "$postgres_container" >/dev/null
docker start "$backup_container" >/dev/null
sleep 3
[[ "$(docker inspect --format '{{.State.Status}}' "$backup_container")" == running ]] ||
  fail "backup wrapper exited instead of waiting for dependencies"
docker logs --since "$backup_restart_started" "$backup_container" 2>&1 | grep -F 'Waiting for backup dependencies' >/dev/null ||
  fail "backup wrapper did not report dependency waiting"
docker start "$postgres_container" >/dev/null
wait_healthy_container "$postgres_container" 90 'PostgreSQL'
docker start "$backend_container" >/dev/null
wait_healthy_container "$backend_container" 240 'Backend'
wait_healthy_container "$backup_container" 90 'Backup sidecar'
docker logs --since "$backup_restart_started" "$backup_container" 2>&1 | grep -F 'Backup dependencies are ready' >/dev/null ||
  fail "backup wrapper did not hand off after dependency recovery"
printf 'Waiting for a newly published, restore-checked backup.\n'
wait_encrypted_backup "$backup_container"
# A fresh canary enrollment would advance consent beyond the backup being tested.
printf '%s\n' "$SMOKE_PASSWORD" | ./chronicle verify --dashboard-password >/dev/null

printf 'Recovering the verified encrypted set for the isolated SQL restore.\n'
restore_started=$SECONDS
CLEAN_RESTORE_SHA256="$(docker exec -i -w / "$backup_container" python3 - <"$ROOT_DIR/tests/smoke/restic_restore_fixture.py")"
[[ "$CLEAN_RESTORE_SHA256" =~ ^[0-9a-f]{64}$ ]] || fail "clean restore SHA-256 is unavailable"
assert_upload_rows
docker compose exec -T postgres /bin/bash -ceu \
  'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL_MARKER'
INSERT INTO release_smoke_sentinel (id, marker) VALUES (2, 'after-clean-backup');
SQL_MARKER
./chronicle restore /backups/clean-restore-smoke.sql.gz --yes --trusted-sha256="$CLEAN_RESTORE_SHA256"
assert_upload_rows
printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" --assert-usage \
  --management "https://127.0.0.1:$internal_port" --ca "$RUN_DIR/client-ca.crt" --records "$RUN_DIR/client.json"
rm -f "$BUNDLE/backups/clean-restore-smoke.sql.gz"
post_backup_marker="$(docker compose exec -T postgres /bin/bash -ceu \
  'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -qAt -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT count(*) FROM release_smoke_sentinel WHERE id = 2"')"
[[ "$post_backup_marker" == 0 ]] || fail "clean restore retained the post-backup marker"
clean_restore_seconds=$((SECONDS - restore_started))
printf '%s\n' "$clean_restore_seconds" >"$RUN_DIR/clean-restore-seconds"
[[ ! -e "${BUNDLE}/.chronicle-restore.lock" ]] || fail "clean restore lock was not released"
verify_with_dashboard_password >/dev/null

printf 'Proving the TDE data volume is unreadable without its keyring.\n'
postgres_query() {
  docker compose exec -T postgres /bin/bash -ceu \
    'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -qAt -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT marker FROM release_smoke_sentinel WHERE id = 1;"'
}
keyring_path=/var/lib/postgresql/tde-keyring/chronicle-keyring.per
# Take the database offline the way restore does: every service but postgres
# (chronicle_ops.common.application_services). Stopping only backend left web running against it;
# web's health check failed for longer than its retries allow, and `up --wait` below then refused
# the unhealthy web although the backend had recovered.
if ! configured_services="$(docker compose config --services)" || [[ -z "$configured_services" ]]; then
  fail "could not list the configured services"
fi
offline_services=()
while IFS= read -r service; do offline_services+=("$service"); done < <(
  PYTHONPATH=. python3 -c \
    'import sys; from chronicle_ops.common import application_services; print("\n".join(application_services(sys.argv[1].split())))' \
    "$configured_services")
[[ " ${offline_services[*]} " == *" web "* ]] || fail "the application services to stop do not include web: ${offline_services[*]}"
docker compose stop "${offline_services[@]}" postgres >/dev/null
docker compose run --rm --no-deps --entrypoint /bin/sh postgres -ceu "mv '$keyring_path' '$keyring_path.smoke-aside'" \
  || fail "could not move the keyring aside"
docker compose start postgres >/dev/null 2>&1 || true
sleep 5
keyless_output="$(postgres_query 2>&1 || true)"
keyless_output+="$(docker compose logs --tail=50 postgres 2>&1)"
! grep -qx 'before-backup' <<<"$(postgres_query 2>/dev/null || true)" ||
  fail "encrypted data was readable without the keyring"
grep -Eqi 'key provider|principal key' <<<"$keyless_output" ||
  fail "keyless start did not report the missing TDE key"
docker compose stop postgres >/dev/null
docker compose run --rm --no-deps --entrypoint /bin/sh postgres -ceu "mv '$keyring_path.smoke-aside' '$keyring_path'" \
  || fail "could not put the keyring back"
docker compose up -d --wait --wait-timeout 300 >/dev/null
[[ "$(postgres_query)" == before-backup ]] || fail "data did not recover after the keyring was restored"
verify_with_dashboard_password >/dev/null

}

drill_disk() {
printf 'Exhausting the size-capped synthetic database volume and checking recovery.\n'
[[ "$PROJECT" == chronicle-release-smoke-* ]] || fail "disk drill requires the isolated smoke project"
smoke_sql() {
  timeout "$DISK_DRILL_MAX_SECONDS" docker compose exec -T postgres /bin/bash -ceu \
    "PGPASSWORD=\"\${POSTGRES_PASSWORD:-\$(cat \"\$POSTGRES_PASSWORD_FILE\")}\" psql -X -q -h 127.0.0.1 -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -v ON_ERROR_STOP=1"
}
smoke_sql <<'SQL'
CREATE TABLE release_smoke_disk_pressure (payload text);
ALTER TABLE release_smoke_disk_pressure ALTER COLUMN payload SET STORAGE EXTERNAL;
SQL
# The named volume itself is capped; neither the host disk nor another project's data is filled.
# PGDATA's owner writes the file: root has no DAC_OVERRIDE in this container and is refused.
timeout "$DISK_DRILL_MAX_SECONDS" docker compose exec -T -u postgres postgres /bin/bash -ceu "
  total_kb=\$(df -Pk \"\$PGDATA\" | awk \"NR==2 {print \\\$2}\")
  [[ \"\$total_kb\" =~ ^[0-9]+\$ && \"\$total_kb\" -le \"\$1\" ]] || exit 91
  dd if=/dev/zero of=\"\$PGDATA/.chronicle-disk-drill\" bs=1M count=\"\$2\" 2>/tmp/disk-drill-error && exit 92
  grep -q \"No space left on device\" /tmp/disk-drill-error
" disk-drill "$((DISK_SMOKE_VOLUME_BYTES / 1024))" "$((DISK_SMOKE_VOLUME_BYTES / 1048576 + 1))" || fail "capped volume did not reach ENOSPC within its bound"
./chronicle doctor --json >"${RUN_DIR}/disk-full-doctor.json" || true
# With the reserve at 0 the full volume is advice on database-disk; the backup reserve on it fails doctor.
jq -e '.overall == "fail"
  and ([.checks[] | select(.check == "database-disk" and .status == "warn")] | length == 1)
  and ([.checks[] | select(.check == "backup-reserve" and .status == "fail")] | length == 1)' \
  "${RUN_DIR}/disk-full-doctor.json" >/dev/null || fail "doctor did not report the full database volume"
if smoke_sql <<'SQL' >"${RUN_DIR}/disk-full-write.log" 2>&1
INSERT INTO release_smoke_disk_pressure SELECT repeat('x', 65536) FROM generate_series(1, 128);
SQL
then
  fail "database writes unexpectedly succeeded on a full volume"
fi
docker compose exec -T -u postgres postgres /bin/bash -ceu 'rm -f "$PGDATA/.chronicle-disk-drill"'
./chronicle up --no-reconcile
docker compose ps --all -q | sort >"${RUN_DIR}/containers-before-reconcile"
# Linux setup leaves the schedule paused. Resume only this clone without installing cron.
[[ "$PWD" -ef "$RUN_DIR/install/selfhost" ]] || fail "scheduled repair requires the disk clone"
CHRONICLE_OPS_STATE="$PWD" CHRONICLE_RECONCILE_ENABLED=false python3 -B -m chronicle_ops reconcile resume
# Reproduce the previous scheduled doctor's private state even when monitoring is off.
python3 -B -c 'from chronicle_ops.alerts import log_to_syslog; log_to_syslog([], ".")'
[[ "$(stat -c %a alert-syslog.json)" == 600 ]] || fail "alert history is not private"
# A disabled scheduled up exits successfully without doing work. Require a real restart.
local web_before_reconcile
web_before_reconcile="$(service_container web)"
docker compose stop web
[[ "$(docker inspect --format '{{.State.Status}}' "$web_before_reconcile")" == exited ]] ||
  fail "web did not stop before the scheduled repair"
CHRONICLE_RECONCILE_ENABLED=true CHRONICLE_RECONCILE_RUN=true ./chronicle up
wait_healthy_container "$web_before_reconcile" 120 "web after scheduled repair"
[[ "$(stat -c %a alert-syslog.json)" == 600 ]] || fail "repair exposed alert history"
docker compose ps --all -q | sort >"${RUN_DIR}/containers-after-reconcile"
cmp -s "${RUN_DIR}/containers-before-reconcile" "${RUN_DIR}/containers-after-reconcile" ||
  fail "scheduled up recreated containers with unchanged configuration"
smoke_sql <<'SQL'
INSERT INTO release_smoke_disk_pressure VALUES ('recovered');
DROP TABLE release_smoke_disk_pressure;
SQL
[[ "$(sentinel_marker)" == before-backup ]] || fail "disk recovery lost the restored sentinel"
verify_with_dashboard_password >/dev/null

printf 'Exhausting the inode-capped database volume and checking recovery.\n'
# A throwaway container mounts the volume (PGDATA's root) at /hold, so cleanup works even if
# PostgreSQL stops; its memory limit covers the kernel memory of the filler inodes.
inode_drill() {
  timeout "$DISK_DRILL_MAX_SECONDS" docker run --rm --user postgres --read-only --cap-drop ALL \
    --label "com.docker.compose.project=$PROJECT" \
    --security-opt no-new-privileges --network none --memory 256m --pids-limit 16 --entrypoint /bin/bash \
    --mount "type=volume,source=$disk_volume,target=/hold" "$postgres_image" -ceu "$@"
}
inode_drill "
  mkdir /hold/.chronicle-inode-drill
  for ((i = 0; i < \$1; i++)); do { : >\"/hold/.chronicle-inode-drill/\$i\"; } 2>/dev/null || break; done
  ((i < \$1)) || exit 92
  reason=\$({ : >/hold/.chronicle-inode-drill/last; } 2>&1) && exit 93
  [[ \"\$reason\" == *\"No space left on device\"* ]]
" inode-drill "$DISK_SMOKE_VOLUME_INODES" || fail "capped volume did not run out of inodes within its bound"
./chronicle doctor --json >"${RUN_DIR}/inode-full-doctor.json" || true
jq -e '.overall == "fail"
  and ([.checks[] | select(.check == "database-volume-reserve" and .status == "fail")] | length == 1)' \
  "${RUN_DIR}/inode-full-doctor.json" >/dev/null || fail "doctor did not report the exhausted database inodes"
if ./chronicle up --no-reconcile >"${RUN_DIR}/inode-full-up.log" 2>&1; then
  fail "startup accepted a database volume without its inode reserve"
fi
if smoke_sql <<'SQL' >"${RUN_DIR}/inode-full-write.log" 2>&1
CREATE TABLE release_smoke_inode_pressure (id integer);
SQL
then
  fail "a new relation was created on a volume without free inodes"
fi
inode_drill 'rm -rf /hold/.chronicle-inode-drill'
./chronicle up --no-reconcile
smoke_sql <<'SQL'
CREATE TABLE release_smoke_inode_pressure (id integer);
DROP TABLE release_smoke_inode_pressure;
SQL
[[ "$(sentinel_marker)" == before-backup ]] || fail "inode recovery lost the restored sentinel"
verify_with_dashboard_password >/dev/null

}

drill_credentials() {
printf 'Proving API-created study and researcher permissions survive backend restart.\n'
docker compose restart backend >/dev/null
wait_healthy_container "$(service_container backend)" 240 'Backend persistence restart'
printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" \
  --assert-study --management "https://127.0.0.1:$internal_port" \
  --ca "$RUN_DIR/client-ca.crt" --records "$RUN_DIR/persistent-study.json"

printf 'Proving rotated researcher credentials and sessions are refused by the live backend.\n'
dashboard_probe=(python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" --management "https://127.0.0.1:$internal_port"
  --ca "$RUN_DIR/client-ca.crt" --records "$RUN_DIR/persistent-study.json")
session_state() { "${dashboard_probe[@]}" --session-check "$RUN_DIR/$1.json"; }
printf '%s\n' "$SMOKE_PASSWORD" | "${dashboard_probe[@]}" --session-save "$RUN_DIR/session-before-password.json"
[[ "$(session_state session-before-password)" == valid ]] || fail "the saved dashboard session cannot read its study"
rotated_password="smoke-rotated-$(openssl rand -hex 12)"
printf '%s\n%s\n' "$rotated_password" "$rotated_password" | ./chronicle rotate-secret --yes dashboard
printf '%s\n' "$SMOKE_PASSWORD" | "${dashboard_probe[@]}" --expect-login-refused
[[ "$(session_state session-before-password)" == refused ]] || fail "a session from the retired password still reads study data"
SMOKE_PASSWORD="$rotated_password"
printf '%s\n' "$SMOKE_PASSWORD" | "${dashboard_probe[@]}" --session-save "$RUN_DIR/session-before-jwt.json"
./chronicle rotate-secret --yes jwt
[[ "$(session_state session-before-jwt)" == valid ]] || fail "routine JWT rotation ended an active dashboard session"
printf '%s\n' "$SMOKE_PASSWORD" | "${dashboard_probe[@]}" --session-save "$RUN_DIR/session-during-overlap.json"
./chronicle rotate-secret --yes jwt --revoke-sessions
[[ "$(session_state session-before-jwt)" == refused ]] || fail "a session signed with the retired JWT secret is still accepted"
[[ "$(session_state session-during-overlap)" == refused ]] || fail "compromise rotation retained the current-key dashboard session"
printf '%s\n' "$SMOKE_PASSWORD" | "${dashboard_probe[@]}" --session-save "$RUN_DIR/session-after-jwt.json"
docker compose restart backend >/dev/null
wait_healthy_container "$(service_container backend)" 240 'Backend after credential rotation'
for retired in session-before-password session-before-jwt session-during-overlap; do
  [[ "$(session_state "$retired")" == refused ]] || fail "$retired became valid again after backend restart"
done
[[ "$(session_state session-after-jwt)" == valid ]] || fail "the current dashboard session did not survive backend restart"
printf '%s\n' "chronicle-smoke-only-password" | "${dashboard_probe[@]}" --expect-login-refused
# The internal web secret also authorizes the update verifier through a closed ingress.
internal_web_header() {
  PYTHONPATH="$BUNDLE" python3 - "$1" <<'PY_VERIFIER'
import os, sys
from chronicle_ops.envfile import read_env, value
with open(sys.argv[1], "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
    output.write("Authorization: ChronicleUpdate " + value(read_env(".env"), "CHRONICLE_INTERNAL_WEB_SECRET") + "\n")
PY_VERIFIER
}
ingress_fence() { PYTHONPATH="$BUNDLE" python3 -c 'import sys; from chronicle_ops import ingress; getattr(ingress, sys.argv[1])(sys.argv[2])' "$1" "$BUNDLE"; }
fenced_status() { bounded_curl -s -o /dev/null -w '%{http_code}' ${1:+-H "@$1"} "https://$SMOKE_PUBLIC_HOST/chronicle/"; }
internal_web_header "$RUN_DIR/verifier-before.txt"
./chronicle rotate-secret --yes internal-web
internal_web_header "$RUN_DIR/verifier-after.txt"
! cmp -s "$RUN_DIR/verifier-before.txt" "$RUN_DIR/verifier-after.txt" || fail "internal web rotation kept the secret"
open_code="$(fenced_status)"
[[ "$open_code" != 503 ]] || fail "public listener answers 503 with ingress open"
ingress_fence close_ingress
fence_codes="$(fenced_status) $(fenced_status "$RUN_DIR/verifier-before.txt") $(fenced_status "$RUN_DIR/verifier-after.txt")"
ingress_fence open_ingress
rm -f "$RUN_DIR/verifier-before.txt" "$RUN_DIR/verifier-after.txt"
[[ "$fence_codes" == "503 503 $open_code" ]] ||
  fail "update verifier through a closed ingress (none, retired secret, current secret): $fence_codes; open: $open_code"
printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" \
  --assert-study --management "https://127.0.0.1:$internal_port" \
  --ca "$RUN_DIR/client-ca.crt" --records "$RUN_DIR/persistent-study.json"
metrics_credential() {
  PYTHONPATH="$BUNDLE" python3 -c 'import base64; from chronicle_ops.envfile import read_env, value; settings = read_env(".env")
print(base64.b64encode((value(settings, "METRICS_USERNAME", "chronicle-metrics") + ":" + value(settings, "METRICS_PASSWORD")).encode()).decode())'
}
metrics_status() { # A failed command or a 503 is not proof of refusal.
  printf '%s\n' "$1" | docker compose exec -T backend sh -c 'IFS= read -r credential || exit 1
    wget -S -T 10 -O /dev/null --no-check-certificate --header "Authorization: Basic $credential" https://127.0.0.1:8443/prometheus/ 2>&1 || :' |
    awk 'match($0, /HTTP\/[0-9.]+ [0-9][0-9][0-9]/) { code=substr($0,RSTART+RLENGTH-3,3) } END { print code }'
}
check_rotated_metrics() {
  [[ "$(metrics_status "$retired_metrics")" == 401 ]] || fail "retired metrics credential did not return HTTP 401"
  [[ "$(metrics_status "$current_metrics")" == 200 ]] || fail "the backend refused the rotated metrics credential"
}
retired_metrics="$(metrics_credential)"
[[ "$(metrics_status "$retired_metrics")" == 200 ]] || fail "the backend refused its configured metrics credential"
./chronicle rotate-secret --yes metrics
current_metrics="$(metrics_credential)"
[[ "$current_metrics" != "$retired_metrics" ]] || fail "metrics rotation kept the credential"
check_rotated_metrics
# A paused scheduled up silently succeeds. Stop the clone's backend to require a real repair.
[[ "$PWD" -ef "$RUN_DIR/install/selfhost" ]] || fail "scheduled repair requires the credentials clone"
CHRONICLE_OPS_STATE="$PWD" CHRONICLE_RECONCILE_ENABLED=false python3 -B -m chronicle_ops reconcile resume
local metrics_backend metrics_started
metrics_backend="$(service_container backend)"
docker compose stop backend
[[ "$(docker inspect --format '{{.State.Status}}' "$metrics_backend")" == exited ]] ||
  fail "backend did not stop before scheduled repair"
CHRONICLE_RECONCILE_ENABLED=true CHRONICLE_RECONCILE_RUN=true ./chronicle up
metrics_backend="$(service_container backend)"
wait_healthy_container "$metrics_backend" 240 'Backend after metrics rotation and scheduled repair'
check_rotated_metrics
if [[ "$MONITORING" == true ]]; then
  metrics_started="$(docker inspect --format '{{.State.StartedAt}}' "$metrics_backend")"
  [[ -n "$metrics_started" ]] || fail "missing backend start time after scheduled repair"
  wait_monitoring_target chronicle-backend 120 "$metrics_started"
fi
retired_metrics=""; current_metrics=""
./chronicle rotate-secret --yes postgres
./chronicle rotate-secret --yes postgres-app
if [[ "$MONITORING" == true ]]; then
  ./chronicle rotate-secret --yes grafana
fi
verify_with_dashboard_password >/dev/null

}

drill_certificates() {
printf 'Renewing expiring service certificates and proving every consumer adopts them.\n'
ca_before="$(sha256sum "$BUNDLE/tls/internal-ca.crt" "$BUNDLE/tls/dashboard-ca.crt")"
# Short-lived leaves in place of the generated ones: cert-init renews within 30 days of expiry.
expiring_leaf="openssl req -x509 -newkey rsa:2048 -sha256 -days 10 -nodes -keyout \"\$1/\$2.key\" -out \"\$1/\$2.crt\" -subj \"/CN=\$2\" -addext \"subjectAltName=\$3\" 2>/dev/null"
docker compose run --rm --no-deps --entrypoint /bin/bash cert-init -ceu "
  set -- /postgres-tls postgres DNS:postgres,DNS:localhost,IP:127.0.0.1; $expiring_leaf
  set -- /backend-tls backend DNS:backend,DNS:localhost,IP:127.0.0.1; $expiring_leaf
  openssl x509 -req -in <(openssl req -new -newkey rsa:2048 -nodes -keyout /tls/internal-key.pem -subj /CN=chronicle-dashboard 2>/dev/null) \\
    -CA /tls/internal-ca.crt -CAkey /tls/internal-ca.key -CAcreateserial -days 10 -sha256 \\
    -extfile <(printf 'subjectAltName=DNS:localhost,DNS:web,IP:127.0.0.1\\nextendedKeyUsage=serverAuth\\nsubjectKeyIdentifier=hash\\nauthorityKeyIdentifier=keyid,issuer\\n') -out /tls/internal-cert.pem 2>/dev/null
  openssl x509 -req -in <(openssl req -new -newkey rsa:2048 -nodes -keyout /tls/dashboard-key.pem -subj /CN=chronicle-dashboard 2>/dev/null) \\
    -CA /tls/dashboard-ca.crt -CAkey /tls/dashboard-ca.key -set_serial 0x\$(openssl rand -hex 16) -days 10 -sha256 \\
    -extfile <(printf 'subjectAltName=DNS:localhost,IP:127.0.0.1\\nextendedKeyUsage=serverAuth\\nsubjectKeyIdentifier=hash\\nauthorityKeyIdentifier=keyid,issuer\\n') -out /tls/dashboard-cert.pem 2>/dev/null" >/dev/null
renewed_leaves=(cert-init:/postgres-tls/postgres.crt cert-init:/backend-tls/backend.crt cert-init:/tls/internal-cert.pem cert-init:/tls/dashboard-cert.pem)
if [[ "$MONITORING" == true ]]; then
  docker compose run --rm --no-deps --entrypoint /bin/bash monitoring-cert-init -ceu "
    set -- /monitoring-tls monitoring DNS:grafana,DNS:localhost,IP:127.0.0.1; $expiring_leaf" >/dev/null
  renewed_leaves+=(monitoring-cert-init:/monitoring-tls/monitoring.crt)
fi
# A startup interrupted while it recreates services must not record the new certificates as applied.
postgres_before="$(service_container postgres)"
# Its own session and process group, so one signal reaches the command and its Compose child.
# util-linux setsid is Linux-only; os.setsid then exec does the same on macOS.
python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' \
  ./chronicle up --no-reconcile >"$RUN_DIR/renewal-interrupted-up.log" 2>&1 &
interrupted_up=$!
renewal_deadline=$((SECONDS + 300))
until [[ "$(docker compose ps -aq postgres)" != "$postgres_before" ]]; do
  ((SECONDS < renewal_deadline)) || fail "startup after certificate renewal did not recreate PostgreSQL"
  sleep 1
done
kill -TERM -- "-$interrupted_up"
! wait "$interrupted_up" || fail "the interrupted startup reported success"
# The operator retries once the interrupted command and its Compose child have exited.
# The group that was signalled; procps' session filter is Linux-only (BSD ps has none).
until ! ps -A -o pgid= | awk -v group="$interrupted_up" '$1 == group {found = 1} END {exit !found}'; do
  ((SECONDS < renewal_deadline)) || fail "the interrupted startup left processes running"
  sleep 1
done
interrupted_up=""
renewal_started="$(date -u '+%Y-%m-%dT%H:%M:%S.%NZ')"
./chronicle up --no-reconcile
for leaf in "${renewed_leaves[@]}"; do
  docker compose run --rm --no-deps --entrypoint /bin/bash "${leaf%%:*}" -ceu 'openssl x509 -checkend $((700 * 86400)) -noout -in "$1"' \
    leaf "${leaf#*:}" >/dev/null || fail "${leaf#*:} was not renewed"
done
[[ "$(sha256sum "$BUNDLE/tls/internal-ca.crt" "$BUNDLE/tls/dashboard-ca.crt")" == "$ca_before" ]] ||
  fail "certificate renewal replaced the pool listener or dashboard CA"
for service in postgres backend web db-backup; do
  started="$(docker inspect --format '{{.State.StartedAt}}' "$(service_container "$service")")"
  [[ "$started" > "$renewal_started" ]] || fail "$service was not recreated with the renewed certificate after a failed start"
done
if [[ "$MONITORING" == true ]]; then
  # VictoriaMetrics trusts the backend leaf itself; a stale copy fails this scrape.
  wait_monitoring_target chronicle-backend 120 "$renewal_started"
  bounded_curl -fsS --cacert "$monitoring_ca" "https://127.0.0.1:${grafana_port}/api/health" | jq -e '.database == "ok"' >/dev/null ||
    fail "Grafana is unreachable with the renewed monitoring certificate"
fi
wait_encrypted_backup "$(service_container db-backup)"
verify_with_dashboard_password >/dev/null
printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" \
  --assert-study --management "https://127.0.0.1:$internal_port" \
  --ca "$RUN_DIR/client-ca.crt" --records "$RUN_DIR/persistent-study.json"

}

drill_container_audit() {
printf 'Auditing the running self-host containers.\n'
# Every applicable container contract is a release gate. The audit owns explicit N/A cases
# for checks that genuinely do not apply to this configured self-host stack.
container_security_audit=unrun
run_container_security_audit "${RUN_DIR}/container-security.txt"

}

drill_guard() {
printf 'Checking dashboard response headers on the internal listener.\n'
dashboard_user="$(sed -n 's/^DASHBOARD_USER=//p' .env | sed -n 1p)"
shell_headers="$(curl_internal /chronicle/ -u "${dashboard_user}:${SMOKE_PASSWORD}" -D - -o /dev/null)"
grep -qi "^content-security-policy: default-src 'self'" <<<"$shell_headers" || fail "dashboard shell lacks a CSP"
grep -qi '^cache-control: no-cache' <<<"$shell_headers" || fail "dashboard shell is cacheable"
chunk_path="$(curl_internal /chronicle/ -u "${dashboard_user}:${SMOKE_PASSWORD}" | grep -oE '/chronicle/chunk-[a-z0-9]+\.js' | sed -n 1p)"
[[ -n "$chunk_path" ]] || fail "dashboard shell references no hashed chunk"
curl_internal "$chunk_path" -u "${dashboard_user}:${SMOKE_PASSWORD}" -D - -o /dev/null |
  grep -i '^cache-control: public, max-age=31536000, immutable' >/dev/null || fail "hashed chunk is not immutable"


printf 'Proving the internal password guard rate-limits repeated failures.\n'
perl -pi -e 's/^RATE_LIMIT_GUARD_EVENTS=.*/RATE_LIMIT_GUARD_EVENTS=5/' .env
grep -q '^RATE_LIMIT_GUARD_EVENTS=5$' .env || printf 'RATE_LIMIT_GUARD_EVENTS=5\n' >>.env
docker compose up -d --wait --wait-timeout 120 web >/dev/null
guard_codes="$(for attempt in 1 2 3 4 5 6 7 8; do
  printf '%s' '{"password":"wrong-password"}' | curl_internal /chronicle/v3/auth/dashboard-login \
    -H 'Content-Type: application/json' --data-binary @- -o /dev/null -w '%{http_code}\n'
  if [[ "$MONITORING" == true && "$attempt" == 1 ]]; then
    # The alert's increase() needs a scraped baseline before the rest of the failure burst.
    wait_monitoring_target chronicle-backend 60 "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  fi
done)"
grep -qx 429 <<<"$guard_codes" || fail "repeated wrong passwords were never rate-limited: $(tr '\n' ' ' <<<"$guard_codes")"
# Caddy writes the 429 itself; it must still carry the security headers and hide the server.
limited_headers="$(printf '%s' '{"password":"wrong-password"}' | curl_internal /chronicle/v3/auth/dashboard-login \
  -H 'Content-Type: application/json' --data-binary @- -o /dev/null -D -)"
grep -q '^HTTP/[0-9.]* 429' <<<"$limited_headers" || fail "the rate-limited login was not answered with 429: $limited_headers"
grep -qi '^Content-Security-Policy:' <<<"$limited_headers" || fail "the Caddy 429 lacks Content-Security-Policy"
grep -qi '^X-Content-Type-Options: nosniff' <<<"$limited_headers" || fail "the Caddy 429 lacks X-Content-Type-Options"
! grep -qi '^Server: Caddy' <<<"$limited_headers" || fail "the Caddy 429 names the server"
if [[ "$MONITORING" == true ]]; then
  login_query_url="$(python3 - "$BUNDLE/monitoring/grafana-alerting/rules.yml" <<'PY_LOGIN_QUERY'
import json
import sys
from urllib.parse import urlencode

with open(sys.argv[1]) as source:
    rules = json.load(source)
rule = next(rule for group in rules["groups"] for rule in group["rules"] if rule["uid"] == "failed-login-spike")
# The alert is a VictoriaMetrics query, so the smoke asks VictoriaMetrics the same question.
print("http://victoriametrics:8428/api/v1/query?" + urlencode({"query": rule["data"][0]["model"]["expr"]}))
PY_LOGIN_QUERY
)"
  login_deadline=$((SECONDS + 60))
  login_failures_visible=false
  while (( SECONDS < login_deadline )); do
    if docker compose exec -T grafana wget -T 10 -qO- "$login_query_url" >"${RUN_DIR}/login-failures.json" &&
        jq -e '(.data.result[0].value[1] // "0" | tonumber) > 0' "${RUN_DIR}/login-failures.json" >/dev/null; then
      login_failures_visible=true
      break
    fi
    sleep 2
  done
  [[ "$login_failures_visible" == true ]] || fail "the password alert query did not observe Caddy guard refusals"
fi

drill_monitoring

}

drill_monitoring() {
if [[ "$MONITORING" == true ]]; then
  printf 'Proving the supported cAdvisor -> VictoriaMetrics -> Grafana path.\n'
  bounded_curl -fsS --cacert "$monitoring_ca" "https://127.0.0.1:${grafana_port}/api/health" | jq -e '.database == "ok"' >/dev/null
  wait_monitoring_target chronicle-containers 60

  # `up` is emitted by the VictoriaMetrics scraper for this exact cAdvisor job and is
  # stable across cAdvisor releases. Component-specific informational metric names are not.
  monitoring_deadline=$((SECONDS + 60))
  monitoring_sample_ready=false
  while (( SECONDS < monitoring_deadline )); do
    if docker compose exec -T grafana wget -T 10 -qO- \
      'http://victoriametrics:8428/api/v1/query?query=up%7Bjob%3D%22chronicle-containers%22%7D%20%3D%3D%201' \
      >"${RUN_DIR}/vm-query.json" &&
      jq -e '.status == "success" and (.data.result | length >= 1)' "${RUN_DIR}/vm-query.json" >/dev/null; then
      monitoring_sample_ready=true
      break
    fi
    sleep 2
  done
  [[ "$monitoring_sample_ready" == true ]] || fail "VictoriaMetrics did not ingest the cAdvisor scrape result"
  local log_marker
  log_marker="chronicle-smoke-$(openssl rand -hex 12)"
  printf '{"_msg":"%s","stream":"operational"}\n' "$log_marker" |
    docker compose exec -T grafana curl -fsS --max-time 10 -H 'Content-Type: application/stream+json' \
      --data-binary @- 'http://victorialogs:9428/insert/jsonline?_stream_fields=stream'
  LOG_MARKER="$log_marker" BUNDLE="$BUNDLE" MONITORING_CA_FILE="$monitoring_ca" GRAFANA_PORT="$grafana_port" python3 - <<'PY'
from base64 import b64encode
import json
import os
from pathlib import Path
import time
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

password = ""
for line in (Path(os.environ["BUNDLE"]) / ".env").read_text(encoding="utf-8").splitlines():
    if line.startswith("GRAFANA_ADMIN_PASSWORD="):
        password = line.split("=", 1)[1]
        break
if not password:
    raise SystemExit("generated Grafana password is unavailable")
authorization = b64encode(f"admin:{password}".encode()).decode()
tls = ssl.create_default_context(cafile=os.environ["MONITORING_CA_FILE"])
# The self-signed monitoring certificate has no keyUsage; Python 3.13+ strict mode rejects it
# while browsers and curl accept it. Chain and hostname still verify.
tls.verify_flags &= ~ssl.VERIFY_X509_STRICT
base = f"https://127.0.0.1:{os.environ['GRAFANA_PORT']}"
checks = {
    "/api/datasources/uid/chronicle-victoriametrics": ("uid", "chronicle-victoriametrics"),
}
# Every dashboard the bundle ships, not one sample: a dashboard Grafana cannot load stays missing.
# BUNDLE is already the release's selfhost/ directory (tests/quality/test_smoke_bundle_paths.py).
shipped = sorted((Path(os.environ["BUNDLE"]) / "monitoring/grafana-dashboards").glob("*.json"))
if len(shipped) < 6:
    raise SystemExit(f"the bundle ships {len(shipped)} Grafana dashboards, expected at least 6")
for dashboard in shipped:
    uid = json.loads(dashboard.read_text(encoding="utf-8"))["uid"]
    checks[f"/api/dashboards/uid/{uid}"] = ("dashboard", uid)
deadline = time.monotonic() + 60
pending = set(checks)
while pending and time.monotonic() < deadline:
    for endpoint in list(pending):
        request = Request(endpoint if endpoint.startswith("http") else base + endpoint)
        request.add_header("Authorization", f"Basic {authorization}")
        try:
            with urlopen(request, timeout=5, context=tls) as response:
                payload = json.load(response)
            key, expected = checks[endpoint]
            if key == "uid" and payload.get(key) == expected:
                pending.remove(endpoint)
            elif key == "dashboard" and payload.get("dashboard", {}).get("uid") == expected:
                pending.remove(endpoint)
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
            pass
    if pending:
        time.sleep(2)
if pending:
    raise SystemExit(f"Grafana provisioning did not become ready: {sorted(pending)}")
rules = json.loads((Path(os.environ["BUNDLE"]) / "monitoring/grafana-alerting/rules.yml").read_text())
login_rule = next(rule for group in rules["groups"] for rule in group["rules"] if rule["uid"] == "failed-login-spike")

def grafana_query(model):
    request = Request(base + "/api/ds/query", data=json.dumps({
        "queries": [model], "from": "now-15m", "to": "now"
    }).encode(), headers={"Authorization": f"Basic {authorization}", "Content-Type": "application/json"})
    with urlopen(request, timeout=10, context=tls) as response:
        return json.load(response)["results"][model["refId"]]

result = grafana_query(login_rule["data"][0]["model"])
if result.get("error") or not any(field["type"] == "number" for frame in result.get("frames", [])
                                  for field in frame["schema"]["fields"]):
    raise SystemExit("Grafana password alert query did not return a numeric failure count")
# Provisioning succeeds even when Grafana has rejected the signed log plugin.
logs = Path(os.environ["BUNDLE"]) / "monitoring/grafana-dashboards/operational-logs.json"
target = next(t for panel in json.loads(logs.read_text())["panels"] for t in panel["targets"]
              if t["expr"].startswith("stream:operational"))
# Filter before the panel's row limit, even when the fixture has already logged hundreds of events.
target["expr"] = '_msg:="' + os.environ["LOG_MARKER"] + '" AND ' + target["expr"]
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    result = grafana_query(dict(target, intervalMs=1000, maxDataPoints=500))
    if result.get("error") or result.get("status") != 200:
        raise SystemExit("Grafana could not query VictoriaLogs")
    if any(os.environ["LOG_MARKER"] in values for frame in result.get("frames", [])
           for values in frame["data"]["values"]):
        print("Grafana read the test event through the operational logs dashboard")
        break
    time.sleep(2)
else:
    raise SystemExit("Grafana did not return the test event from VictoriaLogs")
PY
fi


}

drill_k6() {
printf 'Qualifying every k6 benchmark against the enrolled disposable backend.\n'
# Latency budgets gate only when the backend runs on the host's own CPU architecture; an emulated
# backend (the linux/amd64 release images on an arm64 host) measures the emulator, so its latency is
# recorded as unqualified while every functional threshold still gates (tests/load/latency-budgets.js).
source "$ROOT_DIR/tests/load/latency-budget-mode.sh"
benchmark_latency_mode="$(k6_latency_budget_mode "$(docker compose -p "$PROJECT" ps -q backend)")" ||
  fail 'could not read the backend and Docker host platforms'
read -r BENCHMARK_LATENCY_BUDGETS benchmark_image_platform benchmark_host_platform <<<"$benchmark_latency_mode"
if [[ "$BENCHMARK_LATENCY_BUDGETS" == gate ]]; then
  k6_latency_budgets=gated
else
  k6_latency_budgets="unqualified-emulated-${benchmark_image_platform}-on-${benchmark_host_platform}"
  printf 'Backend image is %s on a %s host: latency budgets are recorded, not qualified.\n' \
    "$benchmark_image_platform" "$benchmark_host_platform"
fi
# Read the peak from the actual benchmark options; its inventory must contain one real
# credential per VU. The initial entry is only for inspect, which performs no requests.
python3 - "$RUN_DIR/enrollment-credentials.json" "$RUN_DIR/benchmark-inspect-devices.json" <<'BENCHMARK_INSPECT'
import json
import os
from pathlib import Path
import sys

credentials = json.loads(Path(sys.argv[1]).read_text())
with open(sys.argv[2], 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
    json.dump([{'participant_id': credentials['TEST_PARTICIPANT_ID'],
                'random_device_id': credentials['TEST_RANDOM_DEVICE_ID'], 'api_key': credentials['API_KEY']}], output)
BENCHMARK_INSPECT
(
  # Generated by the fixture client with shell-quoted values and mode 0600.
  # shellcheck source=/dev/null
  source "$RUN_DIR/upload-security.env.sh"
  STUDY_ID="$TEST_STUDY_ID" DEVICE_FIXTURES_FILE="$RUN_DIR/benchmark-inspect-devices.json" \
    k6 inspect --include-system-env-vars --execution-requirements "$ROOT_DIR/tests/load/chronicle-load-test.js" \
      >"$RUN_DIR/benchmark-options.json"
)
benchmark_vus="$(jq -er '.maxVUs | select(type == "number" and . > 0 and floor == .)' "$RUN_DIR/benchmark-options.json")"
printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" \
  --public "https://$SMOKE_PUBLIC_HOST" --management "https://127.0.0.1:$internal_port" \
  --ca "$RUN_DIR/client-candidate-ca.crt" --resolve-public "127.0.0.1:$proxy_port" \
  --records "$RUN_DIR/client-candidate.json" --benchmark-device-count "$benchmark_vus" \
  --benchmark-device-fixtures "$RUN_DIR/benchmark-devices.json" \
  --enrollment-credentials "$RUN_DIR/benchmark-credentials.json"
# Rotations above deliberately revoked earlier JWTs; issue a current session and keep
# its credential-bearing environment private rather than placing headers in argv.
printf '%s\n' "$SMOKE_PASSWORD" | "${candidate_client[@]}" --records "$RUN_DIR/client-candidate.json" \
  --enrollment-credentials "$RUN_DIR/benchmark-credentials.json" \
  --upload-security-environment "$RUN_DIR/benchmark.env.sh"

# Public Caddy intentionally denies direct researcher routes. A task-only loopback
# listener exercises their backend contracts without edge throttling. Its upstream
# still verifies the backend certificate, and only researcher paths receive the
# internal-web marker. Derive every network/volume/secret from this owned project.
python3 - "$PROJECT" "$RUN_DIR" <<'BENCHMARK_LISTENER'
import json
import os
from pathlib import Path
import subprocess
import sys

project, folder = sys.argv[1], Path(sys.argv[2])
services = {}
for service in ('backend', 'web'):
    identifier = subprocess.check_output(['docker', 'compose', '-p', project, 'ps', '-q', service], text=True).strip()
    value = json.loads(subprocess.check_output(['docker', 'inspect', identifier], text=True))[0]
    labels = value['Config']['Labels']
    if labels.get('com.docker.compose.project') != project or labels.get('com.docker.compose.service') != service:
        raise RuntimeError('benchmark fixture container ownership mismatch')
    services[service] = value
networks = set(services['backend']['NetworkSettings']['Networks']) & set(services['web']['NetworkSettings']['Networks'])
if len(networks) != 1:
    raise RuntimeError('benchmark requires one shared backend/web network')
trust = [mount for mount in services['web']['Mounts']
         if mount['Destination'] == '/etc/caddy/backend-tls' and mount['Type'] == 'volume']
if len(trust) != 1:
    raise RuntimeError('benchmark backend trust volume is unavailable')
environment = dict(item.split('=', 1) for item in services['backend']['Config']['Env'])
secret = environment.get('CHRONICLE_INTERNAL_WEB_SECRET')
if secret is None:
    # 2026.11.12 and later: the backend reads it from CHRONICLE_SECRETS_DIR (backend-entrypoint.sh).
    secret = subprocess.check_output(
        ['docker', 'exec', services['backend']['Id'], 'cat',
         environment.get('CHRONICLE_SECRETS_DIR', '/run/secrets/chronicle') + '/internal-web-secret'],
        text=True).rstrip('\n')
if not secret or '\n' in secret or '\r' in secret:
    raise RuntimeError('benchmark internal-web capability is invalid')
with open(folder / 'benchmark-listener.env', 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
    output.write('CHRONICLE_INTERNAL_WEB_SECRET=' + secret + '\n')
(folder / 'benchmark-listener.json').write_text(json.dumps({'network': next(iter(networks)), 'trust': trust[0]['Name']}))
(folder / 'benchmark.Caddyfile').write_text('''{
    admin off
    auto_https off
}
:8080 {
    @researcher path /chronicle/v3/*
    request_header @researcher X-Chronicle-Internal-Web {$CHRONICLE_INTERNAL_WEB_SECRET}
    reverse_proxy https://backend:8443 {
        # Jetty answers the oversized-URI probe with 414 and closes while caddy is still sending the request
        # line. When caddy sees its failed write before the answer, the round trip fails ("write: broken
        # pipe", EOF) and caddy answers 502 itself: 10 of 3,000 such requests on 2026-11-16, and one of 38
        # in a smoke of 2026.11.16, which failed on it. A GET whose round trip failed without an answer is
        # sent again; an answer from the backend, a 5xx included, is passed on and never retried.
        lb_retries 2
        transport http {
            # HTTP/1.1: over h2 the Go client refuses a request line above Jetty's advertised header bound and
            # caddy answers 502, so the oversized-URI probe would never reach Jetty's 414.
            versions 1.1
            tls_trust_pool file /etc/caddy/backend-tls/backend.crt
        }
    }
}
''')
BENCHMARK_LISTENER
# The backend/web network is internal (since b335e2d2, "containers cannot send data out"), and Docker
# publishes no port for a container whose only network is internal ("no public port '8080/tcp'
# published"). Create the listener on its own routed bridge, which carries the loopback-published
# port, join it to the backend's network, then start it.
BENCHMARK_EDGE_NETWORK="${PROJECT}-k6-edge"
# Its subnet is chosen here, not taken from Docker's default address pools: the stack with monitoring
# already takes seven networks from those pools, and a host that runs other projects may have no eighth
# (2026-11-12: 7 of 30 free on the release Mac).
docker network create --subnet "$benchmark_edge_subnet" --label "chronicle.sat-r1.fixture=$PROJECT" "$BENCHMARK_EDGE_NETWORK" --label "com.docker.compose.project=$PROJECT" >/dev/null ||
  fail 'could not create the benchmark listener network'
# The release caddy binary carries cap_net_bind_service=ep; the kernel refuses to exec it
# when that capability is outside the bounding set, so keep it as the web service does.
BENCHMARK_LISTENER_CONTAINER="$(docker create --name "chronicle-sat-r1-k6-${PROJECT#chronicle-release-smoke-}" \
  --label "chronicle.sat-r1.fixture=$PROJECT" --label "com.docker.compose.project=$PROJECT" --read-only --user "$(id -u):$(id -g)" \
  --cap-drop ALL --cap-add NET_BIND_SERVICE --security-opt no-new-privileges --memory 128m --pids-limit 64 \
  --network "$BENCHMARK_EDGE_NETWORK" --publish "127.0.0.1:$benchmark_port:8080" \
  --env-file "$RUN_DIR/benchmark-listener.env" \
  --mount "type=volume,source=$(jq -er .trust "$RUN_DIR/benchmark-listener.json"),target=/etc/caddy/backend-tls,readonly" \
  --mount "type=bind,source=$RUN_DIR/benchmark.Caddyfile,target=/etc/caddy/Caddyfile,readonly" "$CADDY_IMAGE")"
docker network connect "$(jq -er .network "$RUN_DIR/benchmark-listener.json")" "$BENCHMARK_LISTENER_CONTAINER" ||
  fail 'could not join the benchmark listener to the backend network'
docker start "$BENCHMARK_LISTENER_CONTAINER" >/dev/null || fail 'the benchmark listener did not start'
benchmark_endpoint="$(docker port "$BENCHMARK_LISTENER_CONTAINER" 8080/tcp)"
[[ "$benchmark_endpoint" =~ ^127\.0\.0\.1:[0-9]+$ ]] || fail 'benchmark listener is not loopback-only'
(
  # Generated benchmark settings are available only during the smoke.
  # shellcheck source=/dev/null
  source "$RUN_DIR/benchmark.env.sh"
  export BASE_URL="http://$benchmark_endpoint" DEVICE_FIXTURES_FILE="$RUN_DIR/benchmark-devices.json"
  export K6_LATENCY_BUDGETS="$BENCHMARK_LATENCY_BUDGETS"
  unset MANAGEMENT_URL UPLOAD_CONNECT_TO
  python3 - <<'BENCHMARK_READY'
import json
import os
import time
import urllib.error
import urllib.request

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
request = urllib.request.Request(os.environ['BASE_URL'] + '/chronicle/v3/study/' + os.environ['TEST_STUDY_ID'],
                                 headers={'Authorization': 'Bearer ' + os.environ['AUTH_TOKEN']})
deadline = time.monotonic() + 30
while True:
    try:
        with opener.open(request, timeout=5) as response:
            if response.status != 200 or json.load(response).get('id') != os.environ['TEST_STUDY_ID']:
                raise RuntimeError('benchmark listener did not read its real fixture study')
        break
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError:
        if time.monotonic() >= deadline:
            raise
        time.sleep(0.2)
BENCHMARK_READY
  bash "$ROOT_DIR/scripts/local-ci.sh" k6-benchmarks
) >"$RUN_DIR/k6-benchmarks.log" 2>&1 || fail 'k6 benchmark job failed'

}

drill_fresh_volume() {
  # Reuse the existing real fresh-volume assertion, with ownership labels for cancellation cleanup.
  source "$ROOT_DIR/tests/security/lib/selfhost-python.sh"
  SELFHOST_PYTHON_PACKAGE="$BUNDLE" selfhost_python "$ROOT_DIR/tests/smoke/fresh_volume_restore.py" "$PROJECT" \
    "$postgres_image" \
    >"$RUN_DIR/fresh-volume-restore.log" 2>&1 || fail 'fresh-volume restore failed'
}

drill_topology() {
  export SELFHOST_TOPOLOGY_SOURCE="$BUNDLE"
  export TOPOLOGY_SOURCE_PRESERVING TOPOLOGY_FORWARD_CLIENT
  export TOPOLOGY_POOL_PORT TOPOLOGY_INTERNAL_PORT
  export TOPOLOGY_SUBNET TOPOLOGY_PUBLIC_PREFIX TOPOLOGY_POOL_PREFIX TOPOLOGY_VPN_PREFIX TOPOLOGY_PEER_PREFIX
  export SELFHOST_SMOKE_OWNED_PROJECTS="$RUN_DIR/owned-projects"
  bash "$ROOT_DIR/tests/security/run-all-security.sh" selfhost-topology "$RUN_DIR/topology"
}

configure_resources() {
  # The restore and guard drills call Compose directly. Use the signed bundle's view of
  # this host for the base and each clone, just as ./chronicle up does.
  CHRONICLE_CADVISOR_VIEW="$(PYTHONPATH="$BUNDLE" python3 -B -c 'from chronicle_ops.services import cadvisor_view; print(cadvisor_view())')"
  export CHRONICLE_CADVISOR_VIEW
  # Names and loopback ports change; certificate DNS names and loopback SANs stay valid.
  # Use the shipped environment writer, retaining the installed keys and password hashes.
  PYTHONPATH="$BUNDLE" python3 "$ROOT_DIR/tests/smoke/snapshot_settings.py" \
    "$BUNDLE" "$PROJECT" "$http_port" "$internal_port" "$grafana_port" "$smoke_edge" "$smoke_core" "$fluent_port"
}

prepare_networks() {
  # Reserve all Compose networks, including the monitoring networks Docker otherwise auto-allocates.
  python3 "$SMOKE_DRIVER" networks "$BUNDLE" "$PROJECT" "$smoke_networks"
}

create_disk_volume() {
  disk_volume="$1"
  docker volume create --label "com.docker.compose.project=$PROJECT" \
    --label com.docker.compose.volume=postgres_data --driver local --opt type=tmpfs \
    --opt device=tmpfs --opt "o=size=$DISK_SMOKE_VOLUME_BYTES,nr_inodes=$DISK_SMOKE_VOLUME_INODES,mode=0700" "$disk_volume" >/dev/null
  DISK_VOLUME_KEEPER=$(timeout "$DISK_DRILL_MAX_SECONDS" docker run --rm -d --user postgres \
    --label "com.docker.compose.project=$PROJECT" --read-only --cap-drop ALL --security-opt no-new-privileges --network none \
    --memory 8m --pids-limit 8 --entrypoint /bin/sleep \
    --mount "type=volume,source=$disk_volume,target=/hold" "$postgres_image" infinity)
}

copy_snapshot() {
  local key="$1" kind="$2" from="$3" to="$4"
  docker run --rm --name "${PROJECT}-clone-${key//_/-}" --label "com.docker.compose.project=$PROJECT" \
    --user 0 --read-only --network none --memory 256m --entrypoint /bin/cp \
    --mount "type=$kind,source=$from,target=/from,readonly" \
    --mount "type=$kind,source=$to,target=/to" "$postgres_image" -a /from/. /to/
}

clone_snapshot() {
  # The enrolled server copy is root-only. Keep its ownership and mode in the worker installation.
  mkdir -m 700 "$RUN_DIR/install"
  copy_snapshot install bind "$BASE_INSTALL" "$RUN_DIR/install"
  BUNDLE="$RUN_DIR/install/selfhost"
  configure_resources
  local key source_volume target data_volume keyring_volume provisioning
  python3 "$SMOKE_DRIVER" clone-volumes "$BUNDLE" "$PROJECT" "$BASE_RUN_DIR/volumes.tsv" >"$RUN_DIR/clones.tsv"
  while IFS=$'\t' read -r key source_volume target provisioning; do
    case "$key" in
      postgres_data) data_volume="$target" ;;
      postgres_tde_keyring) keyring_volume="$target" ;;
    esac
    if [[ -n "$provisioning" ]]; then
      [[ "$key" == postgres_tde_keyring && "$provisioning" == reserved ]] || fail 'unknown snapshot provisioning'
    elif [[ "$key" == postgres_data && "$BOUNDED_POSTGRES_VOLUME" == true ]]; then
      create_disk_volume "$target"
    else
      docker volume create --label "com.docker.compose.project=$PROJECT" \
        --label "com.docker.compose.volume=$key" "$target" >/dev/null
    fi
    copy_snapshot "$key" volume "$source_volume" "$target"
  done <"$RUN_DIR/clones.tsv"
  # Client fixtures are private and are only consumed by this run's assertions.
  local fixture
  for fixture in client.json persistent-study.json enrollment-credentials.json upload-security.env.sh; do
    cp "$BASE_RUN_DIR/$fixture" "$RUN_DIR/$fixture"
  done
  cd "$BUNDLE"
  prepare_networks
  start_proxy
  write_client_ca
  START_WAIT_TIMEOUT_SECONDS=300 ./chronicle up
  docker inspect "$(service_container postgres)" | jq -e --arg data "$data_volume" --arg keys "$keyring_volume" '
    .[0].Mounts | any(.Destination == "/data/db" and .Name == $data) and
      any(.Destination == "/var/lib/postgresql/tde-keyring" and .Name == $keys)' >/dev/null ||
    fail "PostgreSQL did not mount the cloned data and keyring"
}

run_worker() {
  DRILL="$2"
  BASE_RUN_DIR="$3"
  # The parent writes only shell-quoted run metadata, never installed credentials.
  # shellcheck source=/dev/null
  source "$BASE_RUN_DIR/runtime.sh"
  RUN_DIR="$BASE_RUN_DIR/$DRILL"
  # The allocator writes shell-quoted worker resources during the smoke.
  # shellcheck source=/dev/null
  source "$RUN_DIR/resources.sh"
  SMOKE_WORKER=true
  SMOKE_PASSED=false
  BUNDLE=""
  REDIRECT_SERVER_PID="" TLS_PROXY_CONTAINER="" BENCHMARK_LISTENER_CONTAINER="" BENCHMARK_EDGE_NETWORK=""
  DISK_VOLUME_KEEPER="" DOCKER_EVENT_PIDS=""
  mkdir -p "$RUN_DIR/tmp"
  export TMPDIR="$RUN_DIR/tmp"
  operator_crontab >"$RUN_DIR/crontab-before"
  trap cleanup EXIT
  trap 'exit 143' TERM INT
  if [[ "$NEEDS_SNAPSHOT" == false ]]; then
    BUNDLE="$BASE_INSTALL/selfhost"
    # Fresh drills never operate on the stopped base stack; they have their own cleanup owners.
    "$DRILL_FUNCTION"
    BUNDLE=""
  else
    clone_snapshot
    load_monitoring_ca
    candidate_client=(python3 "$ROOT_DIR/tests/deployment/selfhost-client.py"
      --public "https://$SMOKE_PUBLIC_HOST" --management "https://127.0.0.1:$internal_port"
      --ca "$RUN_DIR/client-candidate-ca.crt" --resolve-public "127.0.0.1:$proxy_port"
      --enrollment-credentials "$RUN_DIR/enrollment-credentials.json")
    "$DRILL_FUNCTION"
    if [[ "$DRILL" == container-audit ]]; then
      [[ "$container_security_audit" == pass ]] || fail "container audit did not pass"
    fi
  fi
  python3 "$SMOKE_DRIVER" evidence "$BASE_RUN_DIR" "$DRILL" "${k6_latency_budgets:-}"
  SMOKE_PASSED=true
}

main() {
export CHRONICLE_RECONCILE_ENABLED="${CHRONICLE_RECONCILE_ENABLED:-false}"
# The isolated 256 MiB PostgreSQL volume deliberately exercises ENOSPC. Image/download
# reserves still apply on Docker/state storage; platform qualification tests the default floor.
export MIN_FREE_DISK_GIB=0
BACKUP_ENCRYPTION_WAIVER=synthetic-release-smoke-fixture-no-study-data

# End-to-end proof for the artifact a self-hoster actually receives. The test builds and
# verifies a release archive, extracts it without source-build access, installs it fresh,
# checks the public/internal boundary, forces dependency-order restart recovery, restores a
# generated SQL dump, and optionally proves the monitoring data path.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
SMOKE_SCRIPT="$ROOT_DIR/tests/smoke/selfhost-release-smoke.sh"
SMOKE_DRIVER="$ROOT_DIR/tests/smoke/selfhost_smoke.py"
BUILDER="${ROOT_DIR}/scripts/build-selfhost-release.py"
proxy_port="" redirect_port="" fluent_port="" benchmark_port="" benchmark_edge_subnet="" smoke_edge="" smoke_core="" smoke_networks=""
RUN_PARENT="${SELFHOST_SMOKE_ROOT:-${ROOT_DIR}/build/operator-test-runs/selfhost-release-smoke}"
BACKEND_IMAGE="${SELFHOST_SMOKE_BACKEND_IMAGE:-}"
FRONTEND_IMAGE="${SELFHOST_SMOKE_FRONTEND_IMAGE:-}"
CADDY_IMAGE="${SELFHOST_SMOKE_CADDY_IMAGE:-}"
# Candidate backup sidecar pin, checked against the signed archive.
BACKUP_IMAGE="${SELFHOST_SMOKE_BACKUP_IMAGE:-}"
RELEASE_ARCHIVE="${SELFHOST_SMOKE_RELEASE_ARCHIVE:-}"
RELEASE_SHA256_FILE="${SELFHOST_SMOKE_RELEASE_SHA256_FILE:-${RELEASE_ARCHIVE}.sha256}"
RELEASE_SIGNATURE_FILE="${SELFHOST_SMOKE_RELEASE_SIGNATURE_FILE:-${RELEASE_SHA256_FILE}.sig}"
RELEASE_ARCHIVE_SHA256=""
android_download=""
MONITORING="${SELFHOST_SMOKE_MONITORING:-true}"
SMOKE_PASSWORD='chronicle-smoke-only-password'
# Only the disk drill uses this bounded tmpfs; benchmarks use a normal isolated volume.
# The drill fills the whole tmpfs inside the postgres container, so it must stay well under POSTGRES_MEM_LIMIT (2g).
DISK_SMOKE_VOLUME_BYTES=268435456
DISK_SMOKE_VOLUME_INODES=65536
DISK_DRILL_MAX_SECONDS=60


if [[ "${1:-}" == --drill ]]; then
  run_worker "$@"
  exit
fi

# A direct k6-only selection uses the same logged, capped entry point as the nightly timer.
if [[ "${SELFHOST_SMOKE_DRILLS:-}" == k6 && "${SELFHOST_SMOKE_NIGHTLY_ACTIVE:-false}" != true ]]; then
  exec bash "$ROOT_DIR/scripts/nightly-k6.sh" "$RELEASE_ARCHIVE"
fi

# Every release and nightly invocation shares the host's subnet allocator.
if [[ "${SELFHOST_SMOKE_LOCK_ACTIVE:-false}" != true ]]; then
  mkdir -p "$HOME/.cache"
  export SELFHOST_SMOKE_LOCK_ACTIVE=true
  exec flock -o "$HOME/.cache/chronicle-selfhost-smoke.lock" bash "$SMOKE_SCRIPT" "$@"
fi

[[ -n "$RELEASE_ARCHIVE" ]] || fail "set SELFHOST_SMOKE_RELEASE_ARCHIVE and its signed checksum"

for command in docker jq python3 sha256sum tar ssh-keygen; do
  command -v "$command" >/dev/null 2>&1 || fail "required command is unavailable: $command"
done
require_smoke_python
[[ -x "$BUILDER" ]] || fail "release builder is missing or not executable"
[[ -n "$BACKEND_IMAGE" ]] || fail "set SELFHOST_SMOKE_BACKEND_IMAGE"
[[ -n "$FRONTEND_IMAGE" ]] || fail "set SELFHOST_SMOKE_FRONTEND_IMAGE"
[[ -n "$CADDY_IMAGE" ]] || fail "set SELFHOST_SMOKE_CADDY_IMAGE"
[[ -n "$BACKUP_IMAGE" ]] || fail "set SELFHOST_SMOKE_BACKUP_IMAGE to the candidate backup pin"
[[ "$MONITORING" == true ]] || fail "release evidence requires SELFHOST_SMOKE_MONITORING=true"
[[ "$RUN_PARENT" == /* ]] || fail "SELFHOST_SMOKE_ROOT must be absolute"
case "$RUN_PARENT" in
  /tmp|/tmp/*|/private/tmp|/private/tmp/*|/var/folders|/var/folders/*)
    fail "SELFHOST_SMOKE_ROOT must not use a system temporary directory"
    ;;
esac

docker info >/dev/null 2>&1 || fail "Docker is unavailable"
docker compose version >/dev/null 2>&1 || fail "the Docker Compose plugin is unavailable"
[[ -r /proc/meminfo ]] || fail "the parallel scheduler requires Linux /proc/meminfo to enforce the drill memory budget"

umask 077
# The stack is started with plain `docker compose up` below to keep --wait semantics; the
# `./chronicle` wrapper exports these so db-backup runs as the operator (overlays/backups.yml),
# and `./chronicle verify` fails on root-owned dumps without them.
CHRONICLE_HOST_UID="$(id -u)"
CHRONICLE_HOST_GID="$(id -g)"
export CHRONICLE_HOST_UID CHRONICLE_HOST_GID
/bin/mkdir -p "$RUN_PARENT"
smoke_started=$SECONDS
RUN_DIR="$(/usr/bin/mktemp -d "${RUN_PARENT}/run.XXXXXX")"
/bin/chmod 0700 "$RUN_DIR"
BUNDLE=""
PROJECT=""
SMOKE_PASSED=false
REDIRECT_SERVER_PID=""
TLS_PROXY_CONTAINER=""
BENCHMARK_LISTENER_CONTAINER=""
BENCHMARK_EDGE_NETWORK=""
DISK_VOLUME_KEEPER=""
DOCKER_EVENT_PIDS=""
operator_crontab >"${RUN_DIR}/crontab-before" || fail "could not snapshot the operator crontab"

trap cleanup EXIT
trap 'exit 143' TERM INT

# The release builder and `up` both refuse mutable tags, so every image is a digest
# reference: CI passes registry digests; local runs push to a loopback registry first.
for image in "$BACKEND_IMAGE" "$FRONTEND_IMAGE" "$CADDY_IMAGE" ${BACKUP_IMAGE:+"$BACKUP_IMAGE"}; do
  is_immutable_image "$image" ||
    fail "$image is not a digest reference; push it to a registry (e.g. localhost:5000) and pass name@sha256:..."
done

SMOKE_ARCHIVE_HASH_FIELD="$(verify_release_signature "$RELEASE_SHA256_FILE" "$RELEASE_SIGNATURE_FILE" \
  "${CHRONICLE_RELEASE_VERIFY_KEY:-$ROOT_DIR/selfhost/release-signing.pub}" "$RELEASE_SHA256_FILE.slh-dsa" \
  "${CHRONICLE_RELEASE_SLH_VERIFY_KEY:-$ROOT_DIR/selfhost/release-signing-slh-dsa.pub}")" ||
  fail "candidate release signature verification failed"
release_metadata="$(python3 - "$BUILDER" "$RELEASE_ARCHIVE" "$RELEASE_SHA256_FILE" <<'PY_ARCHIVE'
from pathlib import Path
import runpy
import sys
helpers = runpy.run_path(sys.argv[1])
manifest = helpers['inspect_release_archive'](Path(sys.argv[2]), Path(sys.argv[3]))
print(manifest['release_version'], manifest['source_revision'], helpers['sha256'](Path(sys.argv[2])),
      helpers['ANDROID_APK_SHA256'], helpers['ANDROID_APK_VERSION'], helpers['ANDROID_APK_CODE'], sep="\t")
PY_ARCHIVE
)" || fail "release archive failed checksum or source-free inventory verification"
IFS=$'\t' read -r RELEASE_VERSION REVISION RELEASE_ARCHIVE_SHA256 expected_apk_sha expected_apk_version expected_apk_code <<<"$release_metadata"
mkdir "$RUN_DIR/extracted"
tar -xzpf "$RELEASE_ARCHIVE" -C "$RUN_DIR/extracted"
BUNDLE="$RUN_DIR/extracted/chronicle-selfhost-${RELEASE_VERSION}/selfhost"
RUN_DIR="$RUN_DIR" BUNDLE="$BUNDLE" RELEASE_BUILDER="$BUILDER" \
RUNTIME_BACKEND_IMAGE="$BACKEND_IMAGE" RUNTIME_FRONTEND_IMAGE="$FRONTEND_IMAGE" \
RUNTIME_CADDY_IMAGE="$CADDY_IMAGE" RUNTIME_BACKUP_IMAGE="$BACKUP_IMAGE" python3 - <<'PY'
from pathlib import Path
import os
import runpy
import secrets

bundle = Path(os.environ["BUNDLE"])
helpers = runpy.run_path(os.environ["RELEASE_BUILDER"])
helpers["require_smoke_images"](
    bundle.parent,
    {name: os.environ[key] for name, key in
     (("backend", "RUNTIME_BACKEND_IMAGE"), ("frontend", "RUNTIME_FRONTEND_IMAGE"), ("caddy", "RUNTIME_CADDY_IMAGE"))},
    os.environ["RUNTIME_BACKUP_IMAGE"])
project = f"chronicle-release-smoke-{os.getpid()}-{secrets.token_hex(3)}"
(Path(os.environ["RUN_DIR"]) / "smoke-metadata.txt").write_text(
    f"project={project}\n"
    f"same_build_restore_field={helpers['SMOKE_SAME_BUILD_RESTORE_FIELD']}\n")
PY

# The metadata contains no secrets and uses shell-safe generated values.
project=""
http_port=""
internal_port=""
grafana_port=""
same_build_restore_field=""
# Generated shell-safe metadata is available only during the smoke.
# shellcheck source=/dev/null
source "${RUN_DIR}/smoke-metadata.txt"
[[ -n "$project" && -n "$same_build_restore_field" ]] ||
  fail "generated smoke metadata is incomplete"
PROJECT="$project"
BASE_RUN_DIR="$RUN_DIR"
BASE_INSTALL="$(dirname "$BUNDLE")"
SMOKE_DRIVER="$ROOT_DIR/tests/smoke/selfhost_smoke.py"
SMOKE_PUBLIC_HOST=selfhost.study-host.org
python3 "$SMOKE_DRIVER" plan "$RUN_DIR" "$ROOT_DIR" "$PROJECT"
# The allocator writes shell-quoted base resources during the smoke.
# shellcheck source=/dev/null
source "$RUN_DIR/base/resources.sh"
if [[ "$BASE_BROWSER_UPLOAD_PROBES" == true ]]; then require_smoke_browser; fi
exec > >(tee "$RUN_DIR/base/drill.log") 2>&1
# The daemon keeps only recent events; record this project's and every network change for diagnosis.
docker events --filter "label=com.docker.compose.project=$PROJECT" --format '{{json .}}' >"${RUN_DIR}/docker-events.jsonl" 2>&1 &
DOCKER_EVENT_PIDS="$!"
docker events --filter type=network --format '{{json .}}' >"${RUN_DIR}/docker-network-events.jsonl" 2>&1 &
DOCKER_EVENT_PIDS+=" $!"
start_proxy
printf 'Installing the signed candidate in a fresh deployment.\n'
setup_release_bundle "$BUNDLE" --register-fixture-backups --backup-storage-encryption-waiver "$BACKUP_ENCRYPTION_WAIVER"
# The isolated ENOSPC fixture needs a smaller WAL reserve than a production deployment.
PYTHONPATH="$BUNDLE" python3 - "$BUNDLE" <<'PY_WAL'
from pathlib import Path
import sys
from chronicle_ops.envfile import set_env_values
from chronicle_ops.receipts import write_text
settings = Path(sys.argv[1]) / ".env"
write_text(settings, set_env_values(settings.read_text(),
           {"POSTGRES_MIN_WAL_SIZE": "32MB", "POSTGRES_MAX_WAL_SIZE": "64MB"}, require_existing=False))
PY_WAL

configure_resources
(
  cd "$BUNDLE"
  config_report="$(./verify-config.sh 2>&1)" ||
    { grep -F FAIL <<<"$config_report" >&2; fail "verify-config failed: $BUNDLE"; }
  compose_args=()
  if [[ ! -f .env ]]; then
    compose_args=(--env-file .env.example)
    # Setup writes the core network's prefix; the template leaves it to setup.
    CHRONICLE_CORE_PREFIX="$(python3 ./network-subnet.py default-core)"
    export CHRONICLE_CORE_PREFIX
  fi
  docker compose "${compose_args[@]}" config --quiet
  if docker compose "${compose_args[@]}" config --format json | jq -e 'any(.services[]; has("build"))' >/dev/null; then
    fail "extracted release Compose contains a source build: $BUNDLE"
  fi
)

cd "$BUNDLE"
./chronicle check
docker compose config --format json |
  python3 "$ROOT_DIR/tests/security/healthcheck-executables.py" --work-dir "$RUN_DIR"
postgres_image=$(docker compose config --format json | jq -er '.services.postgres.image')
prepare_networks
printf 'Starting isolated fresh-install project %s (bounded wait: 300s).\n' "$PROJECT"
START_WAIT_TIMEOUT_SECONDS=300 ./chronicle up
# The installed startup must activate consent before serving the first phone.
test -s "$BUNDLE/.chronicle-consent/head.json" || fail "missing consent history after fresh startup"
# What the backend validates at start (the upload routes) is mapped without a deprecated form.
require_no_validator_warnings "$(service_container backend)"
wait_encrypted_backup "$(service_container db-backup)"
verify_with_dashboard_password
database_encoding="$(docker compose exec -T postgres /bin/bash -ceu \
  'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -qAt -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW server_encoding;"')"
[[ "$database_encoding" == UTF8 ]] || fail "fresh database encoding is ${database_encoding}, expected UTF8"

id_range_state="$({
  docker compose exec -T postgres /bin/bash -ceu \
    'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAqc "SELECT count(*) || '\''|'\'' || count(*) FILTER (WHERE msb <> 0) || '\''|'\'' || bool_and(lsb < 0) FROM public.id_gen"'
} | tr -d '[:space:]')"
[[ "$id_range_state" == '65536|0|true' ]] ||
  fail "ID generation ranges are incomplete or do not preserve the initial Range cursor: ${id_range_state}"
printf 'Verified 65,536 partition-safe ID generation ranges.\n'

printf 'Checking the public Android download against the signed bundle.\n'
download_url="https://$SMOKE_PUBLIC_HOST/download-app"
apk="$BUNDLE/caddy/download-app/chronicle.apk"
apk_sha="$(sha256sum "$apk" | cut -d ' ' -f1)"
bounded_curl -fsSL --proto '=https' "$download_url" -o /dev/null
apk_headers="$(bounded_curl -fsSI "$download_url/chronicle.apk" | tr -d '\r')"
if [[ "$apk_sha" != "$expected_apk_sha" ]] ||
   ! grep -Fiqx "X-Chronicle-SHA256: $apk_sha" <<<"$apk_headers" ||
   ! grep -Fiqx 'Content-Type: application/vnd.android.package-archive' <<<"$apk_headers" ||
   ! grep -Fiqx "Content-Length: $(wc -c < "$apk" | tr -d ' ')" <<<"$apk_headers" ||
   ! grep -Fiqx 'Content-Disposition: attachment; filename=chronicle.apk' <<<"$apk_headers" ||
   ! grep -Fiqx 'Cache-Control: no-store' <<<"$apk_headers" ||
   ! grep -Fiqx "X-Chronicle-Android-Build: $expected_apk_code" <<<"$apk_headers" ||
   ! grep -Fiqx "X-Chronicle-Version: $expected_apk_version" <<<"$apk_headers"; then
  fail "Android download metadata is missing or incorrect"
fi
bounded_curl -fsS "$download_url/chronicle.apk" | cmp - "$apk" || fail "Android download differs from the release"
android_download=pass

printf 'Enrolling a real Android client and writing every upload type on the fresh installation.\n'
# selfhost-client.py also sends a sensor sample with -0.0 through the exact-receipt route and requires that the
# first upload and its identical retry are accepted; assert_upload_rows then checks that only one reading persisted.
# --server-release: the status poll and every upload reply must name this bundle's release in
# X-Chronicle-Server-Release, which Android 95 reads to send refused rows once more per new release.
write_client_ca
printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" \
  --public "https://$SMOKE_PUBLIC_HOST" --management "https://127.0.0.1:$internal_port" \
  --ca "$RUN_DIR/client-ca.crt" --resolve-public "127.0.0.1:$proxy_port" --records "$RUN_DIR/client.json" \
  --seed-only --server-release "$RELEASE_VERSION"
assert_upload_rows
# Enrollment, a settings write and every upload type have now gone through validation once.
require_no_validator_warnings "$(service_container backend)"
if [[ "$BASE_BROWSER_UPLOAD_PROBES" == true ]]; then
CHRONICLE_PROXY_BASE_URL="https://127.0.0.1:$internal_port" \
  CHRONICLE_E2E_PUBLIC_BASE_URL="https://127.0.0.1:$proxy_port" \
  CHRONICLE_E2E_DASHBOARD_PASSWORD="$SMOKE_PASSWORD" \
  "$ROOT_DIR/scripts/local-ci.sh" selfhost-browser
fi
# Include aged data in the same-build backup and restore.
docker compose exec -T postgres /bin/bash -ceu \
  'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL_AGED'
CREATE TABLE release_smoke_aged_data AS
SELECT id, now() - interval '6 months' AS collected_at, repeat(md5(id::text), 1024) AS payload
FROM generate_series(1,1024) AS id;
SQL_AGED

printf 'Writing a database sentinel before backup and restore.\n'
docker compose exec -T postgres /bin/bash -ceu \
  'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q' <<'SQL'
CREATE TABLE IF NOT EXISTS release_smoke_sentinel (
  id integer PRIMARY KEY,
  marker text NOT NULL
);
INSERT INTO release_smoke_sentinel (id, marker)
VALUES (1, 'before-backup')
ON CONFLICT (id) DO UPDATE SET marker = EXCLUDED.marker;
SQL

[[ "$(sentinel_marker)" == before-backup ]] || fail "pre-backup database sentinel is missing"

printf 'Exercising the full device client against the fresh installation.\n'
candidate_client=(python3 "$ROOT_DIR/tests/deployment/selfhost-client.py"
  --public "https://$SMOKE_PUBLIC_HOST" --management "https://127.0.0.1:$internal_port"
  --ca "$RUN_DIR/client-candidate-ca.crt" --resolve-public "127.0.0.1:$proxy_port"
  --enrollment-credentials "$RUN_DIR/enrollment-credentials.json")
printf '%s\n' "$SMOKE_PASSWORD" | "${candidate_client[@]}" --records "$RUN_DIR/client-candidate.json"
python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" --assert-db --project "$PROJECT" --records "$RUN_DIR/client-candidate.json"
# The upload probes add rows for the same participant, so they run after its receipt is asserted.
printf '%s\n' "$SMOKE_PASSWORD" | "${candidate_client[@]}" --records "$RUN_DIR/client-candidate.json" \
  --upload-security-environment "$RUN_DIR/upload-security.env.sh"
if [[ "$BASE_BROWSER_UPLOAD_PROBES" == true ]]; then
(
  # Generated by the fixture client with shell-quoted values and mode 0600.
  # shellcheck source=/dev/null
  source "$RUN_DIR/upload-security.env.sh"
  bash "$ROOT_DIR/tests/security/run-all-security.sh" upload "$RUN_DIR/upload-security"
)

fi
printf '%s\n' "$SMOKE_PASSWORD" | python3 "$ROOT_DIR/tests/deployment/selfhost-client.py" \
  --create-study --management "https://127.0.0.1:$internal_port" \
  --ca "$RUN_DIR/client-ca.crt" --records "$RUN_DIR/persistent-study.json"

printf 'Stopping the seeded base stack before snapshot cloning.\n'
docker compose stop >/dev/null
python3 "$SMOKE_DRIVER" snapshot-volumes "$BUNDLE" "$RUN_DIR/volumes.tsv"
printf '%s\n' "$((SECONDS - smoke_started))" >"$RUN_DIR/base/duration-seconds"
export ROOT_DIR SMOKE_DRIVER BASE_INSTALL BASE_RUN_DIR RUN_PARENT RELEASE_VERSION RELEASE_ARCHIVE_SHA256 postgres_image MONITORING \
  BACKEND_IMAGE FRONTEND_IMAGE CADDY_IMAGE BACKUP_IMAGE SMOKE_PUBLIC_HOST CHRONICLE_HOST_UID CHRONICLE_HOST_GID
python3 - "$RUN_DIR/runtime.sh" <<'RUNTIME'
import os, shlex, sys
names = ('ROOT_DIR', 'SMOKE_DRIVER', 'BASE_INSTALL', 'BASE_RUN_DIR', 'RUN_PARENT',
         'RELEASE_VERSION', 'RELEASE_ARCHIVE_SHA256', 'postgres_image', 'MONITORING', 'BACKEND_IMAGE', 'FRONTEND_IMAGE', 'CADDY_IMAGE',
         'BACKUP_IMAGE', 'SMOKE_PUBLIC_HOST', 'CHRONICLE_HOST_UID', 'CHRONICLE_HOST_GID')
# Passed explicitly below; inherited environment contains no installed secrets.
with open(sys.argv[1], 'w') as output:
    for name in names:
        output.write(name + '=' + shlex.quote(os.environ[name]) + '\n')
RUNTIME
python3 "$SMOKE_DRIVER" reserve "$BUNDLE" "$PROJECT" "$smoke_networks" "$RUN_DIR/plan.json"
[[ "$android_download" == pass ]] || fail "Android download was not verified"
python3 "$SMOKE_DRIVER" evidence "$RUN_DIR" base
python3 "$SMOKE_DRIVER" run "$RUN_DIR" "$SMOKE_SCRIPT" &
driver_pid=$!
wait "$driver_pid"
driver_pid=""
python3 "$SMOKE_DRIVER" result "$RUN_DIR" "$REVISION" "$RELEASE_VERSION" "$SMOKE_ARCHIVE_HASH_FIELD" "$RELEASE_ARCHIVE_SHA256"
SMOKE_PASSED=true

}

require_smoke_python() {
  local floor
  floor="$(sed -nE 's/^python: "([0-9]+\.[0-9]+)".*/\1/p' "$ROOT_DIR/toolchain-manifest.yaml")"
  [[ -n "$floor" ]] || fail "missing Python version in toolchain-manifest.yaml"
  python3 -c 'import sys; sys.exit(sys.version_info[:2] < tuple(map(int, sys.argv[1].split("."))))' "$floor" ||
    fail "release smoke requires Python $floor+ on PATH, found $(python3 --version)"
}

require_smoke_browser() (
  # Match local-ci.sh selfhost-browser. Bun's fallback cannot parse this Playwright spec.
  export PATH="${CHRONICLE_LOCAL_BIN_DIR:-$ROOT_DIR/.local/bin}:$PATH"
  for command in node bunx; do
    command -v "$command" >/dev/null || fail "release browser tests require $command on PATH"
  done
  cd "$ROOT_DIR/chronicle-web" || fail "missing chronicle-web checkout"
  node --input-type=module <<'JS' || fail "check Playwright, Chromium and its system libraries"
import { chromium } from '@playwright/test';
const browser = await chromium.launch();
try {
  await browser.newPage();
} finally {
  await browser.close();
}
JS
)

[[ "${BASH_SOURCE[0]}" != "$0" ]] || main "$@"
