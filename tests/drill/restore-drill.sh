#!/usr/bin/env bash
# The Chronicle full-stack restore drill: the restore command scripts/deploy.sh prints after a
# failed migration really recovers a production-shaped deployment.
#
# Usage: restore-drill.sh [all]        prepare, run and clean up one drill (the default)
#        restore-drill.sh cleanup <id> clean up a run a killed shell left (build/drill-runs/<id>)
#
# What it does, in a run directory <checkout>/build/drill-runs/<id>/ (build/ is gitignored):
#  prepare  A copy of the checkout (tracked files, COPYFILE_DISABLE=1, `#!/bin/bash` shebangs
#           rewritten to `#!/usr/bin/env bash` because macOS /bin/bash is 3.2), whose
#           chronicle-server migration directory is the V10 image's corpus (docker create + docker
#           cp of its chronicle-server jar), synthetic TLS material, secrets, backup key and env
#           file (0600), and the drill's Compose pair (tests/drill/make-stack.py). A local registry
#           (registry:2.8.3) on an ephemeral loopback port holds the V8 backend image as
#           chronicle-backend:v8, the V10 fault image as chronicle-backend:v10 and a stand-in
#           static frontend as chronicle-frontend:v8 and :v10, so every image has a repository
#           digest as on ghcr.io. Pinned images the stack needs and this host lacks are pulled
#           (bounded attempts) and recorded, so cleanup removes only those.
#  run      1. The full production stack (every service of docker-compose.traefik.yml +
#              docker-compose.production.yml without a profile) as Compose project rdrill-<id>,
#              database study_a, role study_admin, migrated to V8 by the V8 image's migrate
#              service, every serving service healthy. A marker row goes into study_a, and a decoy
#              database named chronicle (Chronicle's default name) sits in the same cluster.
#           2. The records the published release writes (<checkout>/.deploy-state/current-*) are
#              adopted by deploy.sh --adopt-legacy-records into a drill-owned
#              CHRONICLE_DEPLOY_STATE_ROOT.
#           3. deploy.sh deploys V10: it takes its verified pre-migration backup, migrates V9 and V10,
#              the fault backend never becomes healthy, deploy.sh fails closed and prints the
#              restore command.
#           4. A row is written after the backup (the restore must lose it).
#           5. The printed command runs as printed, prompts answered "y". Added environment, and
#              only because the command needs it on this macOS host: CHRONICLE_RESTORE_STATE_DIR in
#              the run directory when the default /var/lib/chronicle/restore is not writable, and
#              PATH with GNU coreutils first (deploy.sh, backup and restore use GNU mv -T,
#              sha256sum, date -I).
#           6. The verdict (one line per check, then DRILL PASSED or DRILL FAILED: <first failing
#              check>; exit 0 or 1).
#  cleanup  From the EXIT trap, pass or fail: remove_compose_project of the project
#           (tests/security/lib/selfhost-python.sh: down with its volumes and orphans, the anonymous
#           volumes of recreated containers, containers attached from outside Compose and the
#           chronicle-deploy-state-root-<project> marker; anything left fails the run), the registry
#           container and its volume, the images the drill built or tagged, the pinned images it
#           pulled, and the run directory. The log is this script's output.
#
# The V10 fault image is built FROM ghcr.io/uzaira0/chronicle-backend:2026.12.4 (V10 migrations)
# with /opt/java/openjdk/bin/java replaced by a wrapper that hangs (exec sleep infinity) when its
# arguments contain com.openlattice.chronicle.ChronicleServer and otherwise execs java.real (the
# original binary). Migrations run unchanged; only the server never becomes healthy. Its user,
# entrypoint and command are the base image's (checked after the build).
#
# The decoy database: the cluster's default_table_access_method is tde_heap, and a database without
# the pg_tde extension has no such access method, so a table created there with the cluster default
# fails ("access method tde_heap does not exist"; drill attempt 4). The drill gives the decoy its own
# pg_tde key provider and principal key (decoy-principal-key in decoy-keyring.per in the shared
# keyring directory) and creates its table with the cluster default, as another encrypted database
# of the same cluster would. Untouched means: the same database oid and the same row afterwards.
#
# Deviations of the generated Compose file from the shipped stack (all made by make-stack.py; no
# service's image, command or healthcheck changes, and none for postgres, postgres-replica or
# chronicle-backend beyond its bind sources):
#   - bind and secret sources point at the run's copy of the checkout;
#   - network names carry the drill's prefix; `traefik-apps` (external) is the drill's own;
#   - every network gets an explicit /27 of the subnet selfhost/network-subnet.py selected:
#     this host's predefined Docker address pools are exhausted (drill run 1: "all predefined
#     address pools have been fully subnetted" creating the drill's traefik network);
#   - Traefik publishes an ephemeral loopback port instead of 80 (held by another stack);
#   - chronicle-frontend (by FRONTEND_IMAGE) and chronicle-preprocessing-frontend run the stand-in
#     static image; their healthchecks, read-only roots and tmpfs mounts are the shipped ones.
# The env file leaves BACKEND_XMS/BACKEND_XMX unset, so the backend runs on the Compose defaults
# (drill run 2 found them quoted: java exited with Could not find or load main class "-Xms1g").
#
# Needs Docker, GNU coreutils (/opt/homebrew/opt/coreutils/libexec/gnubin), flock, jq, openssl,
# python3 and the images named above. Run it under cap: `cap bash tests/drill/restore-drill.sh all`.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export PATH="/opt/homebrew/opt/coreutils/libexec/gnubin:${PATH}"
# macOS tar writes an AppleDouble "._" entry per file with extended attributes, which the restore's
# archive checks refuse; the Linux deployment hosts' tar writes none.
export COPYFILE_DISABLE=1
RUNS="${ROOT}/build/drill-runs"

V8_IMAGE=chronicle-image-gate-backend:7f16803948385409   # V1..V8 migrations, built 2026-12-02
V10_BASE=ghcr.io/uzaira0/chronicle-backend:2026.12.4      # V1..V10 migrations
REGISTRY_IMAGE=registry:2.8.3
ALPINE_PINNED=alpine:3.24@sha256:3f4d6b32e26703c6082839234f43769d5046b3ac7c910033911d1e71d8cd630a
BUSYBOX_PINNED=busybox:1.37.0-musl@sha256:5cec3fc171c87218698e85a52af7087de727372aae264a787b8112901a5b0092
# restore-chronicle.sh's audit helper (AUDIT_HELPER_IMAGE); it never pulls it.
AUDIT_HELPER=docker.io/library/alpine:3.20.10@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc
DATABASE=study_a
ROLE=study_admin
SUBNET_BASE=10.251.7.0/24
FLOOR_GIB=30

# shellcheck source=tests/security/lib/fixture-pki.sh
source "${ROOT}/tests/security/lib/fixture-pki.sh"
ROOT_DIR="${ROOT}"
# shellcheck source=tests/security/lib/selfhost-python.sh
source "${ROOT}/tests/security/lib/selfhost-python.sh"

# ─── helpers ────────────────────────────────────────────────────────────────────────────────────
say() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
stage() { printf '\n=== %s ===\n' "$*"; }
die() { printf 'DRILL FAILED: %s\n' "$*"; exit 1; }

disk_check() { # <stage>: df -h ~ and the 30 GiB floor
  local avail
  df -h ~ | tail -n 1 | sed "s/^/df before $1: /"
  avail=$(( $(df -k ~ | awk 'NR==2 {print $4}') / 1048576 ))
  (( avail >= FLOOR_GIB )) || die "only ${avail} GiB free before $1 (floor ${FLOOR_GIB} GiB); starting nothing"
}

state_set() { printf '%s=%s\n' "$1" "$2" >>"${RUN}/state"; }
state_get() { [[ -f "${RUN}/state" ]] && awk -F= -v k="$1" '$1 == k { v = substr($0, length(k) + 2) } END { print v }' "${RUN}/state"; }

# Compose for the drill's project: its env file and generated Compose pair.
dc() {
  docker compose -p "${PROJECT}" --env-file "${ENV_FILE}" \
    -f "${CK}/docker/docker-compose.traefik.yml" -f "${CK}/docker/docker-compose.production.yml" "$@"
}

# A container of the drill's project by its fixed name, or nothing.
ours() { # <container name>
  [[ "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$1" 2>/dev/null)" == "${PROJECT}" ]]
}

sql() { # <database> <sql>: psql in chronicle-postgres as POSTGRES_USER, after checking it is ours
  ours chronicle-postgres || { echo "chronicle-postgres is not a container of ${PROJECT}" >&2; return 1; }
  # shellcheck disable=SC2016 # expanded by the container's shell
  docker exec -i chronicle-postgres sh -euc \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -v ON_ERROR_STOP=1 -qAt -h 127.0.0.1 -U "$POSTGRES_USER" -d "$1" -f -' \
    drill-sql "$1" <<<"$2"
}

SCHEMA_SQL="SELECT coalesce(max(version::int) FILTER (WHERE success AND version ~ '^[0-9]+\$'), 0) || '|' || count(*) || '|' || coalesce(max(installed_rank), 0) FROM public.flyway_schema_history"
TDE_SQL="SELECT count(*) FILTER (WHERE am.amname = 'tde_heap') || '/' || count(*) FROM pg_class c JOIN pg_am am ON c.relam = am.oid WHERE c.relkind = 'r' AND c.relnamespace = 'public'::regnamespace"

# Every serving service (restart policy other than "no") of the selected configuration: does it have
# a container that runs, a healthcheck, and Docker reporting it healthy? Prints one problem per line;
# nothing when all hold. The same inventory deploy.sh's verify_deployment reads.
SERVING_PY='
import json, sys
services = json.loads(sys.argv[1])["services"]
serving = {n: s for n, s in services.items() if str(s.get("restart", "no")) != "no"}
text = sys.stdin.read().strip()
rows = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.strip()]
by = {}
for r in rows:
    by.setdefault(r.get("Service"), []).append(r)
if not serving:
    print("no serving services in the configuration")
for name in sorted(serving):
    hc = serving[name].get("healthcheck")
    if not hc or hc.get("disable"):
        print("%s: no healthcheck" % name)
    found = by.get(name)
    if not found:
        print("%s: no container" % name)
        continue
    for r in found:
        if r.get("State") != "running":
            print("%s: %s" % (name, r.get("State")))
        elif r.get("Health") != "healthy":
            print("%s: %s" % (name, r.get("Health") or "no health reported"))
'
serving_problems() {
  local config inventory
  config="$(dc config --format json 2>/dev/null)" || { echo "docker compose config failed"; return 0; }
  inventory="$(dc ps --all --format json 2>/dev/null)" || { echo "docker compose ps failed"; return 0; }
  python3 -I -c "${SERVING_PY}" "${config}" <<<"${inventory}" 2>&1
}
serving_count() {
  dc config --format json 2>/dev/null | python3 -I -c 'import json,sys; print(sum(1 for s in json.load(sys.stdin)["services"].values() if str(s.get("restart","no")) != "no"))'
}

wait_stack_healthy() { # <timeout seconds>
  local deadline=$((SECONDS + $1)) problems next_report=0
  while :; do
    problems="$(serving_problems)"
    [[ -z "${problems}" ]] && { say "every serving service runs and is healthy"; return 0; }
    if (( SECONDS >= deadline )); then
      say "still not healthy after $1s:"; sed 's/^/  /' <<<"${problems}"
      return 1
    fi
    if (( SECONDS >= next_report )); then
      say "waiting: $(paste -sd';' <<<"${problems}")"
      next_report=$((SECONDS + 60))
    fi
    sleep 10
  done
}

# Masks every synthetic secret of the run (env file values named like secrets, the secret files,
# the backup key) in whatever the drill prints. The files appear during prepare, so they are reread
# whenever one changes.
REDACT_PY='
import os, sys
run = sys.argv[1]
env = os.path.join(run, "checkout/docker/.env.staging")
sec = os.path.join(run, "checkout/docker/secrets")
key = os.path.join(run, "backup-key")
seen, values = None, []
def stamp():
    out = []
    for p in [env, key] + ([os.path.join(sec, f) for f in sorted(os.listdir(sec))] if os.path.isdir(sec) else []):
        try:
            out.append((p, os.stat(p).st_mtime_ns))
        except OSError:
            pass
    return out
def load():
    vals = set()
    try:
        for line in open(env, encoding="utf-8", errors="replace"):
            k, _, v = line.rstrip("\n").partition("=")
            if any(w in k for w in ("PASSWORD", "SECRET", "KEY", "TOKEN")) and len(v) >= 8:
                vals.add(v)
    except OSError:
        pass
    for p in [key] + ([os.path.join(sec, f) for f in os.listdir(sec)] if os.path.isdir(sec) else []):
        try:
            for v in open(p, encoding="utf-8", errors="replace").read().split():
                if len(v) >= 8:
                    vals.add(v)
        except OSError:
            pass
    return sorted(vals, key=len, reverse=True)
for raw in sys.stdin.buffer:
    now = stamp()
    if now != seen:
        seen, values = now, load()
    line = raw.decode("utf-8", "replace")
    for v in values:
        if v in line:
            line = line.replace(v, "[REDACTED]")
    sys.stdout.write(line)
    sys.stdout.flush()
'

# What Docker last saw of each named container of the project: state, its last healthcheck
# results, and the last lines of its log (the secrets in them are masked by the output filter).
diagnose_containers() { # <container name>...
  local name
  for name in "$@"; do
    ours "${name}" || continue
    say "${name}: $(docker inspect --format '{{.State.Status}} exit {{.State.ExitCode}}, health {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}, started {{.State.StartedAt}}, finished {{.State.FinishedAt}}' "${name}")"
    docker inspect --format '{{if .State.Health}}{{range .State.Health.Log}}{{.Start}} exit {{.ExitCode}}: {{.Output}}{{println}}{{end}}{{end}}' "${name}" |
      awk 'NF' | sed 's/^/    health: /'
    docker logs --tail 40 "${name}" 2>&1 | sed 's/^/    log: /'
  done
}

# ─── prepare ────────────────────────────────────────────────────────────────────────────────────
pull_pinned() { # <image>: bounded attempts, a per-attempt timeout, backoff, an overall deadline
  local attempt deadline=$((SECONDS + 2400))
  for attempt in 1 2 3 4; do
    say "pull $1 (attempt ${attempt})"
    if timeout 900 docker pull -q "$1" >/dev/null && docker image inspect "$1" >/dev/null 2>&1; then
      return 0
    fi
    (( SECONDS + attempt * 20 < deadline )) || break
    sleep $((attempt * 20))
  done
  return 1
}

repo_digest() { # <local image> <repository>: the sha256 hex of the first <repository>@sha256:..., or nothing
  docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$1" 2>/dev/null |
    awk -v r="$2@sha256:" 'index($0, r) == 1 && !found {
      d = substr($0, length(r) + 1)
      if (d ~ /^[0-9a-f]+$/ && length(d) == 64) { print d; found = 1 }
    }'
}

push_image() { # <local image> <registry reference>
  local attempt
  docker tag "$1" "$2" || return 1
  for attempt in 1 2 3; do
    timeout 600 docker push -q "$2" >/dev/null && return 0
    sleep $((attempt * 5))
  done
  return 1
}

prepare() {
  local name image line services count
  stage "prepare ${PROJECT} in ${RUN}"
  disk_check prepare

  # Fixed container names: none may exist before the drill starts.
  docker compose -f "${ROOT}/docker/docker-compose.traefik.yml" -f "${ROOT}/docker/docker-compose.production.yml" \
    config --no-interpolate --format json >"${RUN}/merged.json" || die "docker compose config of the checkout failed"
  services="$(python3 -I -c 'import json,sys; c=json.load(open(sys.argv[1])); print("\n".join(s["container_name"] for s in c["services"].values() if not s.get("profiles") and s.get("container_name")))' "${RUN}/merged.json")"
  for name in ${services} "${PROJECT}-registry"; do
    [[ -z "$(docker ps -aq --filter "name=^/${name}\$")" ]] || die "a container named ${name} already exists (another stack's); starting nothing"
  done
  say "no container of the stack's fixed names exists: $(paste -sd' ' <<<"${services}")"

  # Images: the local ones the brief names must be present; pinned stack images this host lacks are
  # pulled and recorded for cleanup.
  for image in "${V8_IMAGE}" "${V10_BASE}" "${REGISTRY_IMAGE}" "${AUDIT_HELPER}" "${ALPINE_PINNED}" "${BUSYBOX_PINNED}"; do
    docker image inspect "${image}" >/dev/null 2>&1 || die "required local image ${image} is missing"
  done
  while IFS= read -r image; do
    if docker image inspect "${image}" >/dev/null 2>&1; then
      say "present: ${image}"
    else
      state_set PULLED "${image}"
      pull_pinned "${image}" || die "could not pull ${image}"
      say "pulled: ${image}"
    fi
  done < <(python3 -I -c 'import json,sys; c=json.load(open(sys.argv[1])); print("\n".join(sorted({s["image"] for s in c["services"].values() if not s.get("profiles") and "$" not in s["image"] and s.get("container_name") != "chronicle-preprocessing-frontend"})))' "${RUN}/merged.json")
  disk_check "the copy"

  # The checkout copy: tracked files only.
  mkdir -p "${CK}"
  git -C "${ROOT}" ls-files -z | tar --null -T - -C "${ROOT}" -cf - | tar -xf - -C "${CK}" || die "copying the checkout failed"
  count=0
  while IFS= read -r -d '' line; do
    if [[ "$(head -n 1 "${line}" | tr -d '\000')" == '#!/bin/bash' ]]; then
      perl -pi -e 's{^#!/bin/bash$}{#!/usr/bin/env bash} if $. == 1' "${line}"
      count=$((count + 1))
    fi
  done < <(find "${CK}/docker" "${CK}/scripts" "${CK}/selfhost" -type f -print0)
  say "copied the checkout's tracked files; ${count} #!/bin/bash shebangs rewritten to #!/usr/bin/env bash"

  # The V10 image's migration corpus, where scripts/verify-schema-postconditions.sh reads it.
  local corpus="${CK}/chronicle-server/src/main/resources/db/migration" cid
  mkdir -p "${corpus}" "${RUN}/corpus"
  cid="$(docker create --platform linux/amd64 --name "${PROJECT}-corpus" \
    --label "chronicle.drill=${PROJECT}" "${V10_BASE}")" || die "docker create ${V10_BASE} failed"
  docker cp "${cid}:/server/lib/chronicle-server-0.0.0.jar" "${RUN}/corpus/chronicle-server.jar" >/dev/null
  docker rm -v "${cid}" >/dev/null
  python3 -I -c '
import sys, zipfile, os
jar, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(jar) as z:
    for n in z.namelist():
        base = os.path.basename(n)
        if n.startswith("db/migration/") and base.endswith(".sql") and base.startswith("V"):
            open(os.path.join(out, base), "wb").write(z.read(n))
' "${RUN}/corpus/chronicle-server.jar" "${corpus}" || die "extracting the V10 corpus failed"
  say "V10 corpus: $(find "${corpus}" -name 'V*.sql' -exec basename {} \; | sort -V | paste -sd' ' -)"

  # Synthetic TLS: a CA (its key stays in the run directory, outside the checkout) and the
  # server certificate the backend verifies as host "postgres" (verify-full).
  local ssl="${CK}/docker/postgres-ssl"
  rm -f "${ssl:?}/ca/ca.srl" "${ssl:?}/client/client.crt" "${ssl:?}/server/server.crt" "${ssl:?}/ca/ca.crt"
  mkdir -p "${RUN}/tls" "${ssl}/ca" "${ssl}/server"
  # The CA (fixture_ca) carries a subjectKeyIdentifier and the server leaf (fixture_leaf_ext) a
  # subjectKeyIdentifier and an authorityKeyIdentifier, as selfhost/cert-init.sh issues them.
  fixture_ca "${RUN}/tls" "${PROJECT}-ca" || die "CA generation failed"
  cp "${RUN}/tls/ca.crt" "${ssl}/ca/ca.crt"
  openssl req -new -newkey rsa:2048 -nodes -subj "/CN=postgres" -keyout "${ssl}/server/server.key" \
    -out "${RUN}/tls/server.csr" >/dev/null 2>&1 || die "server key generation failed"
  fixture_leaf_ext "${RUN}/tls" server postgres
  openssl x509 -req -in "${RUN}/tls/server.csr" -CA "${RUN}/tls/ca.crt" -CAkey "${RUN}/tls/ca.key" \
    -CAcreateserial -CAserial "${RUN}/tls/ca.srl" -days 7 -extfile "${RUN}/tls/server.ext" \
    -out "${ssl}/server/server.crt" >/dev/null 2>&1 || die "server certificate generation failed"
  chmod 0600 "${ssl}/server/server.key"

  # Synthetic secrets, backup key and env file (0600). POSTGRES_DB and POSTGRES_USER are not
  # Chronicle's defaults.
  secret() { openssl rand -hex 24; }
  mkdir -p "${CK}/docker/secrets"
  for name in postgres_password jwt_secret hazelcast_server_password hazelcast_client_password chronicle_security_metrics_password; do
    secret | tr -d '\n' >"${CK}/docker/secrets/${name}"
  done
  chmod 0600 "${CK}/docker/secrets/"*
  {
    printf 'COMPOSE_PROJECT_NAME=%s\n' "${PROJECT}"
    printf 'DOMAIN=drill.chronicle-restore.internal\n'
    printf 'POSTGRES_USER=%s\nPOSTGRES_DB=%s\n' "${ROLE}" "${DATABASE}"
    printf 'POSTGRES_PASSWORD=%s\n' "$(cat "${CK}/docker/secrets/postgres_password")"
    printf 'POSTGRES_APP_PASSWORD=%s\n' "$(secret)"
    printf 'JWT_SECRET=%s\n' "$(cat "${CK}/docker/secrets/jwt_secret")"
    printf 'HAZELCAST_SERVER_PASSWORD=%s\n' "$(cat "${CK}/docker/secrets/hazelcast_server_password")"
    printf 'HAZELCAST_CLIENT_PASSWORD=%s\n' "$(cat "${CK}/docker/secrets/hazelcast_client_password")"
    printf 'CHRONICLE_INTERNAL_WEB_SECRET=%s\n' "$(secret)"
    printf 'CHRONICLE_SECURITY_COOKIE_SECURE=true\n'
    printf 'CHRONICLE_SECURITY_REQUIRE_MFA=true\nCHRONICLE_SECURITY_MFA_IDP_PROOF_VERIFIED=true\n'
    printf 'PG_TDE_KEY_PROVIDER=file\n'
    printf 'CROWDSEC_BOUNCER_API_KEY=%s\n' "$(secret)"
    printf 'GRAFANA_ADMIN_PASSWORD=%s\n' "$(secret)"
  } >"${ENV_FILE}"
  chmod 0600 "${ENV_FILE}"
  # backup-chronicle.sh archives the two rendered server config files; synthetic copies of the
  # templates (nothing secret in them).
  cp "${CK}/docker/rhizome-docker.yaml.template" "${CK}/docker/rhizome-docker.yaml"
  cp "${CK}/docker/chronicle-auth.yaml.template" "${CK}/docker/chronicle-auth.yaml"
  openssl rand -base64 64 >"${RUN}/backup-key"
  chmod 0600 "${RUN}/backup-key"
  # Bind sources the stack mounts that the checkout does not track: the APK download folder and
  # the preprocessing site (make-stack.py points it here).
  mkdir -p "${CK}/dist" "${CK}/preprocessing-web/dist"
  say "synthetic TLS material, secrets, backup key and env file written (0600)"

  # The drill's Compose pair.
  SUBNET="$(python3 -I "${CK}/selfhost/network-subnet.py" select "${SUBNET_BASE}" "${PROJECT}")" || die "no free subnet"
  state_set SUBNET "${SUBNET}"
  python3 -I "${ROOT}/tests/drill/make-stack.py" "${RUN}/merged.json" "${ROOT}" "${CK}" "${PROJECT}" "${SUBNET}" \
    "${PROJECT}-frontend:drill" || die "make-stack.py failed"
  say "subnet ${SUBNET}"
  disk_check "the registry and image builds"

  # The local registry, with a named volume of its own.
  state_set REGISTRY_CONTAINER "${PROJECT}-registry"
  state_set REGISTRY_VOLUME "${PROJECT}-registry"
  docker volume create --label "chronicle.drill=${PROJECT}" "${PROJECT}-registry" >/dev/null || die "registry volume"
  docker run -d --pull=never --name "${PROJECT}-registry" --label "chronicle.drill=${PROJECT}" \
    -p 127.0.0.1::5000 -v "${PROJECT}-registry:/var/lib/registry" "${REGISTRY_IMAGE}" >/dev/null || die "registry did not start"
  REGISTRY="127.0.0.1:$(docker port "${PROJECT}-registry" 5000/tcp | sed -n '1s/.*://p')"
  state_set REGISTRY "${REGISTRY}"
  # Ready when it answers inside its container; the pushes below go through the Docker daemon.
  for _ in $(seq 1 60); do
    docker exec "${PROJECT}-registry" wget -q -O /dev/null -T 3 http://127.0.0.1:5000/v2/ 2>/dev/null && break
    sleep 1
  done
  if ! docker exec "${PROJECT}-registry" wget -q -O /dev/null -T 3 http://127.0.0.1:5000/v2/; then
    docker ps -a --filter "name=^/${PROJECT}-registry\$" --format '{{.Names}} {{.Status}} {{.Ports}}'
    docker logs --tail 20 "${PROJECT}-registry" 2>&1 | sed 's/^/    /'
    die "registry ${REGISTRY} does not answer"
  fi
  say "registry ${REGISTRY}"

  # The V10 fault image.
  mkdir -p "${RUN}/v10fault"
  cat >"${RUN}/v10fault/java" <<'WRAPPER'
#!/bin/sh
# Drill fault: the server never starts (so never becomes healthy); every other java run (the owner
# migration) is the original binary's.
for arg in "$@"; do
  if [ "$arg" = com.openlattice.chronicle.ChronicleServer ]; then
    exec sleep infinity
  fi
done
exec /opt/java/openjdk/bin/java.real "$@"
WRAPPER
  cat >"${RUN}/v10fault/Dockerfile" <<DOCKERFILE
FROM ${V10_BASE}
USER root
RUN mv /opt/java/openjdk/bin/java /opt/java/openjdk/bin/java.real
COPY --chmod=0755 java /opt/java/openjdk/bin/java
# sleep infinity must hang, not exit.
RUN sleep infinity & pid=\$!; sleep 2; kill -0 "\$pid"; kill "\$pid"
USER chronicle
DOCKERFILE
  state_set BUILT "${PROJECT}-v10fault:drill"
  docker build -q --platform linux/amd64 -t "${PROJECT}-v10fault:drill" "${RUN}/v10fault" >/dev/null || die "the V10 fault image did not build"
  local base_cfg fault_cfg
  base_cfg="$(docker image inspect --format '{{json .Config.User}} {{json .Config.Entrypoint}} {{json .Config.Cmd}} {{.Config.WorkingDir}}' "${V10_BASE}")"
  fault_cfg="$(docker image inspect --format '{{json .Config.User}} {{json .Config.Entrypoint}} {{json .Config.Cmd}} {{.Config.WorkingDir}}' "${PROJECT}-v10fault:drill")"
  [[ "${base_cfg}" == "${fault_cfg}" ]] || die "the V10 fault image changed user/entrypoint/command (${base_cfg} -> ${fault_cfg})"
  say "V10 fault image built; user, entrypoint, command and workdir as the base: ${fault_cfg}"

  # The stand-in frontend: alpine with a static busybox (alpine's busybox has no httpd) serving
  # /health on 8080 as the real frontends do, as their unprivileged user.
  mkdir -p "${RUN}/frontend"
  cat >"${RUN}/frontend/Dockerfile" <<DOCKERFILE
FROM ${BUSYBOX_PINNED} AS busybox
FROM ${ALPINE_PINNED}
COPY --from=busybox /bin/busybox /usr/local/bin/busybox-static
RUN mkdir -p /www && echo ok >/www/health
USER 100:101
CMD ["/usr/local/bin/busybox-static", "httpd", "-f", "-p", "8080", "-h", "/www"]
DOCKERFILE
  state_set BUILT "${PROJECT}-frontend:drill"
  docker build -q -t "${PROJECT}-frontend:drill" "${RUN}/frontend" >/dev/null || die "the stand-in frontend did not build"
  say "stand-in frontend built"

  push_image "${V8_IMAGE}" "${REGISTRY}/chronicle-backend:v8" || die "push of the V8 backend failed"
  push_image "${PROJECT}-v10fault:drill" "${REGISTRY}/chronicle-backend:v10" || die "push of the V10 fault backend failed"
  push_image "${PROJECT}-frontend:drill" "${REGISTRY}/chronicle-frontend:v8" || die "push of the frontend failed"
  push_image "${PROJECT}-frontend:drill" "${REGISTRY}/chronicle-frontend:v10" || die "push of the frontend failed"
  V8_BACKEND="$(repo_digest "${REGISTRY}/chronicle-backend:v8" "${REGISTRY}/chronicle-backend")"
  V10_BACKEND="$(repo_digest "${REGISTRY}/chronicle-backend:v10" "${REGISTRY}/chronicle-backend")"
  V8_FRONTEND="$(repo_digest "${REGISTRY}/chronicle-frontend:v8" "${REGISTRY}/chronicle-frontend")"
  [[ -n "${V8_BACKEND}" && -n "${V10_BACKEND}" && -n "${V8_FRONTEND}" ]] || die "the pushed images have no repository digest"
  say "registry digests: backend v8 ${V8_BACKEND}, backend v10 ${V10_BACKEND}, frontend ${V8_FRONTEND}"
}

# ─── run ────────────────────────────────────────────────────────────────────────────────────────
run_drill() {
  local status deploy_status restore_status command line name problems decoy_oid decoy_rows v8_schema record
  BACKEND_IMAGE="${REGISTRY}/chronicle-backend"
  FRONTEND_IMAGE="${REGISTRY}/chronicle-frontend"
  export BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST="${V8_BACKEND}" FRONTEND_DIGEST="${V8_FRONTEND}"

  stage "1. verified V8 deployment: project ${PROJECT}, database ${DATABASE}, role ${ROLE}"
  disk_check "the V8 stack"
  say "serving services in the drill stack: $(serving_count)"
  dc up -d 2>&1 | grep -v -e ' Waiting$' -e ' Healthy$' || true
  ours chronicle-postgres || die "chronicle-postgres is not a container of ${PROJECT}"
  if ! wait_stack_healthy 1200; then
    while IFS= read -r line; do
      name="${line%%:*}"
      say "last log lines of ${name}:"
      dc logs --no-color --tail 25 "${name}" 2>&1 | sed 's/^/    /'
    done <<<"$(serving_problems)"
    die "the V8 stack did not become healthy"
  fi
  v8_schema="$(sql "${DATABASE}" "${SCHEMA_SQL}")" || die "schema read"
  [[ "${v8_schema}" == 8\|* ]] || die "the V8 migrate service left ${DATABASE} on ${v8_schema}, not V8"
  say "${DATABASE} schema after the V8 migrate service: ${v8_schema}"
  sql "${DATABASE}" "CREATE TABLE drill_marker (note text); INSERT INTO drill_marker VALUES ('before-backup')" ||
    die "marker table"
  # The decoy: see the header. Its table is created with the cluster default (tde_heap).
  sql postgres "CREATE DATABASE chronicle" || die "decoy database"
  sql chronicle "CREATE EXTENSION pg_tde;
SELECT pg_tde_add_database_key_provider_file('decoy-file-vault', '/var/lib/postgresql/tde-keyring/decoy-keyring.per');
SELECT pg_tde_create_key_using_database_key_provider('decoy-principal-key', 'decoy-file-vault');
SELECT pg_tde_set_key_using_database_key_provider('decoy-principal-key', 'decoy-file-vault');
CREATE TABLE decoy_sentinel (note text);
INSERT INTO decoy_sentinel VALUES ('decoy, must survive the restore');" >/dev/null || die "decoy table"
  decoy_oid="$(sql postgres "SELECT oid FROM pg_database WHERE datname = 'chronicle'")"
  decoy_rows="$(sql chronicle "SELECT string_agg(note, ',') FROM decoy_sentinel")"
  say "decoy database chronicle: oid ${decoy_oid}, decoy_sentinel on $(sql chronicle "SELECT am.amname FROM pg_class c JOIN pg_am am ON c.relam = am.oid WHERE c.relname = 'decoy_sentinel'"), rows: ${decoy_rows}"
  say "${DATABASE} public tables on tde_heap: $(sql "${DATABASE}" "${TDE_SQL}")"

  stage "2. the published release's flat records, adopted by deploy.sh --adopt-legacy-records"
  mkdir -p "${CK}/.deploy-state"
  printf '%s\n' v8 >"${CK}/.deploy-state/current-tag"
  printf '%s\n' "${BACKEND_IMAGE}" >"${CK}/.deploy-state/current-backend-image"
  printf '%s\n' "${V8_BACKEND}" >"${CK}/.deploy-state/current-backend-digest"
  printf '%s\n' "${FRONTEND_IMAGE}" >"${CK}/.deploy-state/current-frontend-image"
  printf '%s\n' "${V8_FRONTEND}" >"${CK}/.deploy-state/current-frontend-digest"
  (
    unset BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST FRONTEND_DIGEST
    cd "${CK}" && CHRONICLE_DEPLOY_STATE_ROOT="${RUN}/deploy-state" \
      bash scripts/deploy.sh --environment staging --env-file "${ENV_FILE}" --adopt-legacy-records
  ) 2>&1
  status=$?
  say "deploy.sh --adopt-legacy-records exit ${status}"
  (( status == 0 )) || die "the flat records were not adopted"
  while IFS= read -r -d '' record; do
    say "verified record ${record}:"
    sed 's/^/  /' "${record}"
  done < <(find "${RUN}/deploy-state" -name verified -print0)

  stage "3. deploy.sh deploys the V10 fault image"
  disk_check "the V10 deploy"
  (
    unset BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST FRONTEND_DIGEST
    cd "${CK}" && CHRONICLE_DEPLOY_STATE_ROOT="${RUN}/deploy-state" CHRONICLE_BACKUP_ROOT="${RUN}/backups" \
      CHRONICLE_BACKUP_KEY="${RUN}/backup-key" \
      bash scripts/deploy.sh --environment staging --env-file "${ENV_FILE}" --tag v10 \
        --backend-image "${REGISTRY}/chronicle-backend" --frontend-image "${REGISTRY}/chronicle-frontend"
  ) >"${RUN}/deploy.log" 2>&1
  deploy_status=$?
  cat "${RUN}/deploy.log"
  say "deploy.sh exit ${deploy_status}"
  say "${DATABASE} schema after the failed deploy: $(sql "${DATABASE}" "${SCHEMA_SQL}")"

  stage "4. a write accepted after the backup"
  sql "${DATABASE}" "INSERT INTO drill_marker VALUES ('after-backup')" || die "post-backup write"
  say "drill_marker now: $(sql "${DATABASE}" "SELECT string_agg(note, ',' ORDER BY note) FROM drill_marker")"

  stage "5. the printed restore command, as printed"
  command="$(grep -A1 'To restore database and images together, run:' "${RUN}/deploy.log" | tail -n 1 | sed 's/^.*\[ERROR\] *//')"
  local printed=false added=""
  [[ "${command}" == *restore-chronicle.sh* ]] && printed=true
  restore_status=none
  if [[ "${printed}" == true ]]; then
    printf 'printed command:\n  %s\n' "${command}"
    if [[ -w /var/lib/chronicle/restore || -w /var/lib/chronicle ]]; then
      added="PATH (GNU coreutils first)"
    else
      added="CHRONICLE_RESTORE_STATE_DIR=${RUN}/restore-state (the default /var/lib/chronicle/restore is not writable here) and PATH (GNU coreutils first)"
    fi
    say "added environment: ${added}"
    disk_check "the restore"
    (
      unset BACKEND_IMAGE FRONTEND_IMAGE BACKEND_DIGEST FRONTEND_DIGEST COMPOSE_PROJECT_NAME POSTGRES_DB POSTGRES_USER \
        CHRONICLE_DEPLOY_STATE_ROOT CHRONICLE_BACKUP_ROOT CHRONICLE_BACKUP_KEY
      [[ "${added}" == CHRONICLE_RESTORE_STATE_DIR* ]] && export CHRONICLE_RESTORE_STATE_DIR="${RUN}/restore-state"
      cd /
      # An endless "y" on stdin, not a file of answers: the restore's `docker compose run` steps
      # (preflight_migration_runner) attach stdin and drain a file (drill run 6: "Recovery
      # cancelled" at step 3). Process substitution, so the exit status is the restore's alone.
      eval "${command}" < <(yes y)
    ) >"${RUN}/restore.log" 2>&1
    restore_status=$?
    cat "${RUN}/restore.log"
    say "restore-chronicle.sh exit ${restore_status}"
    if [[ "${restore_status}" != 0 ]]; then
      diagnose_containers chronicle-backend chronicle-frontend chronicle-preprocessing-frontend edge-traefik
    fi
  fi

  stage "6. verdict"
  FIRST_FAIL=""
  check() { # <name> <0|1 result> <detail>
    if [[ "$2" == 0 ]]; then
      printf 'CHECK %-34s PASS  %s\n' "$1" "$3"
    else
      printf 'CHECK %-34s FAIL  %s\n' "$1" "$3"
      [[ -n "${FIRST_FAIL}" ]] || FIRST_FAIL="$1 ($3)"
    fi
  }
  local ok
  ok=1; [[ "${deploy_status}" != 0 && "${printed}" == true ]] && ok=0
  check "deploy failed closed with command" "${ok}" "deploy.sh exit ${deploy_status}, restore command printed: ${printed}"
  ok=1; [[ "${restore_status}" == 0 ]] && grep -q 'Recovery Complete' "${RUN}/restore.log" 2>/dev/null && ok=0
  check "restore completed" "${ok}" "restore-chronicle.sh exit ${restore_status}, Recovery Complete: $(grep -c 'Recovery Complete' "${RUN}/restore.log" 2>/dev/null || true)"
  problems="$(serving_problems)"
  ok=1; [[ -z "${problems}" ]] && ok=0
  check "every serving service healthy" "${ok}" "$(serving_count) serving services${problems:+; $(paste -sd';' <<<"${problems}")}"
  local backend_image frontend_image
  backend_image="$(ours chronicle-backend && docker inspect --format '{{.Config.Image}}' chronicle-backend 2>/dev/null)"
  frontend_image="$(ours chronicle-frontend && docker inspect --format '{{.Config.Image}}' chronicle-frontend 2>/dev/null)"
  ok=1; [[ "${backend_image}" == "${REGISTRY}/chronicle-backend@sha256:${V8_BACKEND}" ]] && ok=0
  check "backend runs the V8 image" "${ok}" "${backend_image:-no container}"
  ok=1; [[ "${frontend_image}" == "${REGISTRY}/chronicle-frontend@sha256:${V8_FRONTEND}" ]] && ok=0
  check "frontend runs the V8 image" "${ok}" "${frontend_image:-no container}"
  local now_schema now_markers now_decoy_oid now_decoy_rows now_tde
  now_schema="$(sql "${DATABASE}" "${SCHEMA_SQL}" 2>&1)"
  ok=1; [[ "${now_schema}" == "${v8_schema}" ]] && ok=0
  check "${DATABASE} on the V8 schema" "${ok}" "${now_schema} (V8 deployment: ${v8_schema})"
  now_markers="$(sql "${DATABASE}" "SELECT string_agg(note, ',' ORDER BY note) FROM drill_marker" 2>&1)"
  ok=1; [[ "${now_markers}" == before-backup ]] && ok=0
  check "${DATABASE} holds only pre-backup rows" "${ok}" "drill_marker: ${now_markers}"
  now_decoy_oid="$(sql postgres "SELECT oid FROM pg_database WHERE datname = 'chronicle'" 2>&1)"
  now_decoy_rows="$(sql chronicle "SELECT string_agg(note, ',') FROM decoy_sentinel" 2>&1)"
  ok=1; [[ "${now_decoy_oid}" == "${decoy_oid}" && "${now_decoy_rows}" == "${decoy_rows}" ]] && ok=0
  check "decoy database untouched" "${ok}" "oid ${now_decoy_oid} (was ${decoy_oid}), rows: ${now_decoy_rows}"
  now_tde="$(sql "${DATABASE}" "${TDE_SQL}" 2>&1)"
  ok=1; [[ "${now_tde}" =~ ^([1-9][0-9]*)/([0-9]+)$ && "${BASH_REMATCH[1]}" == "${BASH_REMATCH[2]}" ]] && ok=0
  check "every ${DATABASE} table on tde_heap" "${ok}" "${now_tde} public tables"
  echo
  if [[ -z "${FIRST_FAIL}" ]]; then
    echo "DRILL PASSED"
    return 0
  fi
  echo "DRILL FAILED: ${FIRST_FAIL}"
  return 1
}

# ─── cleanup ────────────────────────────────────────────────────────────────────────────────────
cleanup_run() { # <run directory>
  local run="$1" project registry image leftover=0 ref env_file compose container
  RUN="${run}"
  project="$(state_get PROJECT)"
  [[ -n "${project}" ]] || project="rdrill-$(basename "${run}")"
  registry="$(state_get REGISTRY)"
  stage "cleanup ${project}"
  env_file="${run}/checkout/docker/.env.staging"
  compose="${run}/checkout/docker/docker-compose.traefik.yml"
  # remove_compose_project (tests/security/lib/selfhost-python.sh): `down --volumes
  # --remove-orphans`, the anonymous volumes of recreated containers, containers attached to the
  # project's networks from outside Compose, and the chronicle-deploy-state-root-<project> marker;
  # anything of the project left fails the run. Before the env file and Compose pair exist the
  # project has started nothing, and the check alone runs.
  if [[ -f "${env_file}" && -f "${compose}" ]]; then
    BACKEND_IMAGE=x BACKEND_DIGEST=0 FRONTEND_IMAGE=x FRONTEND_DIGEST=0 remove_compose_project "${project}" \
      --env-file "${env_file}" -f "${compose}" -f "${run}/checkout/docker/docker-compose.production.yml" \
      >"${RUNS}/${project}-down.log" 2>&1 || leftover=1
    grep -v -e ' Removing$' -e ' Removed$' -e ' Stopping$' -e ' Stopped$' "${RUNS}/${project}-down.log"
    rm -f -- "${RUNS:?}/${project}-down.log"
  elif [[ -n "$(docker ps -aq --filter "label=com.docker.compose.project=${project}")" ]]; then
    echo "  containers of ${project} exist but its Compose files are gone"
    leftover=1
  fi
  for container in "${project}-registry" "${project}-corpus"; do
    if [[ "$(docker inspect --format '{{index .Config.Labels "chronicle.drill"}}' "${container}" 2>/dev/null)" == "${project}" ]]; then
      docker rm -f -v "${container}" >/dev/null || leftover=1
    fi
  done
  if [[ "$(docker volume inspect --format '{{index .Labels "chronicle.drill"}}' "${project}-registry" 2>/dev/null)" == "${project}" ]]; then
    docker volume rm "${project}-registry" >/dev/null
  fi
  # Images: every reference into the drill's registry (tags and the digests deploy.sh pulled), the
  # images it built, and the pinned images it pulled.
  if [[ -n "${registry}" ]]; then
    while IFS= read -r ref; do
      docker rmi "${ref}" >/dev/null 2>&1 || true
    done < <(docker image ls --digests --format '{{.Repository}}|{{.Tag}}|{{.Digest}}' |
      awk -F'|' -v r="${registry}/" 'index($1, r) == 1 { if ($2 != "<none>") print $1 ":" $2; if ($3 != "<none>") print $1 "@" $3 }')
  fi
  while IFS= read -r image; do
    [[ -n "${image}" ]] && docker rmi "${image}" >/dev/null 2>&1
  done < <(awk -F= '$1 == "BUILT" || $1 == "PULLED" { print substr($0, index($0, "=") + 1) }' "${run}/state" 2>/dev/null)
  say "left on Docker for ${project}:"
  echo "  docker ps -a --filter label=com.docker.compose.project=${project}: $(docker ps -aq --filter "label=com.docker.compose.project=${project}" | wc -l)"
  echo "  docker ps -a --filter name=${project}: $(docker ps -aq --filter "name=${project}" | wc -l)"
  echo "  docker network ls --filter label=com.docker.compose.project=${project}: $(docker network ls -q --filter "label=com.docker.compose.project=${project}" | wc -l)"
  echo "  docker network ls --filter name=${project}: $(docker network ls -q --filter "name=${project}" | wc -l)"
  echo "  docker volume ls --filter label=com.docker.compose.project=${project}: $(docker volume ls -q --filter "label=com.docker.compose.project=${project}" | wc -l)"
  echo "  docker volume ls --filter name=${project}: $(docker volume ls -q --filter "name=${project}" | wc -l)"
  echo "  docker image ls, repositories ${registry:-(no registry)}/* and ${project}-*: $(docker image ls --format '{{.Repository}}' |
    awk -v r="${registry:-${project}}/" -v p="${project}-" 'index($0, r) == 1 || index($0, p) == 1' | wc -l)"
  while IFS= read -r image; do
    docker image inspect "${image}" >/dev/null 2>&1 && { echo "  pulled image still present: ${image}"; leftover=1; }
  done < <(awk -F= '$1 == "PULLED" { print substr($0, index($0, "=") + 1) }' "${run}/state" 2>/dev/null)
  rm -rf -- "${run:?}"
  [[ ! -e "${run}" ]] || { echo "  run directory ${run} still present"; leftover=1; }
  df -h ~ | tail -n 1 | sed 's/^/df after cleanup: /'
  return "${leftover}"
}

on_exit() {
  local status=$?
  trap - EXIT
  trap '' INT TERM HUP
  cleanup_run "${RUN}" || { echo "CLEANUP LEFT SOMETHING (above)"; (( status != 0 )) || status=1; }
  exit "${status}"
}

all() {
  PROJECT="rdrill-${ID}"
  RUN="${RUNS}/${ID}"
  CK="${RUN}/checkout"
  ENV_FILE="${CK}/docker/.env.staging"
  REGISTRY="" V8_BACKEND="" V10_BACKEND="" V8_FRONTEND=""
  [[ ! -e "${RUN}" ]] || die "${RUN} exists"
  mkdir -p "${RUNS}"
  ( umask 077 && mkdir "${RUN}" ) || die "cannot create ${RUN}"
  state_set PROJECT "${PROJECT}"
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  say "drill ${ID}: Compose project ${PROJECT}, run directory ${RUN} (cleanup of a killed run: $0 cleanup ${ID})"
  umask 077
  prepare
  run_drill
}

case "${1:-all}" in
  all)
    ID="$(date -u +%Y%m%d%H%M%S)"
    all 2>&1 | python3 -I -u -c "${REDACT_PY}" "${RUNS}/${ID}"
    exit "${PIPESTATUS[0]}"
    ;;
  cleanup)
    [[ "${2:-}" =~ ^[0-9]{14}$ ]] || { echo "usage: $0 cleanup <id>" >&2; exit 2; }
    [[ -d "${RUNS}/$2" ]] || { echo "no run directory ${RUNS}/$2" >&2; exit 2; }
    cleanup_run "${RUNS}/$2"
    ;;
  *) echo "usage: $0 [all] | cleanup <id>" >&2; exit 2 ;;
esac
