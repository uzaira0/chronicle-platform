#!/usr/bin/env bash
# Single-source-of-truth check for the self-host bundle.
#
#   ./verify-config.sh
#
# A configuration value in this bundle can appear in up to four places:
#
#   .env.example          what the operator is told to set
#   docker-compose.yml    what is passed into the backend container
#   backend-entrypoint.sh the default applied when it is unset
#   config/*.template     where it is actually consumed
#
# Nothing enforces that those agree, and the failure is silent: add ${FOO} to a template,
# forget the compose passthrough, and the entrypoint's default is used instead of the
# operator's value with no warning. This script makes that a hard error.
#
# It also checks that all three supported Caddyfile variants share one route definition,
# so their public-ingest and private-dashboard listeners cannot drift.
set -uo pipefail

cd "$(dirname "$0")" || exit 1
export CHRONICLE_HOST_UID="${CHRONICLE_HOST_UID:-$(id -u)}"
export CHRONICLE_HOST_GID="${CHRONICLE_HOST_GID:-$(id -g)}"

FAILED=0
# Rows in the operator style (chronicle_ops/ui.py): ✔ passed, ✖ failed, the technical text on a dim Details
# line. Colour only on a terminal, without NO_COLOR, and with a TERM other than dumb.
if [[ -t 1 && -z "${NO_COLOR:-}" && "${TERM:-}" != dumb ]]; then
  C_OK=$'\033[1;38;5;28m' C_FAIL=$'\033[1;31m' C_DIM=$'\033[2m' C_HEAD=$'\033[1m' C_END=$'\033[0m'
else
  C_OK='' C_FAIL='' C_DIM='' C_HEAD='' C_END=''
fi
row() { # <symbol colour> <symbol> <plain title> [technical detail]
  printf '  %s%s%s %s\n' "$1" "$2" "$C_END" "$3"
  [[ -z "${4:-}" ]] || printf '    %sDetails: %s%s\n' "$C_DIM" "$4" "$C_END"
}
fail() { row "$C_FAIL" ✖ "$1" "${2:-}"; FAILED=1; }
ok()   { row "$C_OK" ✔ "$1" "${2:-}"; }
note() { row "" • "$1" "${2:-}"; }
HEADINGS=0
heading() { ((HEADINGS++)) && printf '\n'; printf '%s%s%s\n' "$C_HEAD" "$1" "$C_END"; }

vars_in() { grep -ohE '\$\{[A-Z_][A-Z0-9_]*' "$@" 2>/dev/null | sed 's/\${//' | sort -u; }

TEMPLATE_VARS=$(vars_in config/*.template)
ENTRYPOINT_DEFAULTS=$(grep -oE '^: "\$\{[A-Z_][A-Z0-9_]*' backend-entrypoint.sh | sed 's/.*{//' | sort -u)
ENTRYPOINT_REQUIRED=$(sed -n 's/^for required in \(.*\); do/\1/p' backend-entrypoint.sh | tr ' ' '\n' | sort -u)
# A third way the entrypoint can guarantee a value: compute one. CHRONICLE_INTERNAL_WEB_SECRET
# is generated per boot rather than defaulted, so it never takes the `: "${VAR:=...}"` shape,
# but envsubst is just as certain to find it set.
ENTRYPOINT_GENERATED=$(grep -oE '^[[:space:]]*[A-Z_][A-Z0-9_]*="?\$\(' backend-entrypoint.sh |
  sed 's/=.*//; s/^[[:space:]]*//' | sort -u)
ENV_EXAMPLE_VARS=$(grep -oE '^#? *[A-Z_][A-Z0-9_]*=' .env.example | tr -d '# =' | sort -u)
# Only the backend service's environment block — a plain grep would also pick up
# postgres's POSTGRES_INITDB_ARGS and friends, which the backend never sees.
COMPOSE_PASSED=$(awk '
  /^  [a-z]/            { in_svc = ($0 ~ /^  backend:/); in_env = 0 }
  in_svc && /^    environment:/ { in_env = 1; next }
  in_svc && /^    [a-z]/       { in_env = 0 }
  in_env && /^      [A-Z_]/    { sub(/:.*/, ""); gsub(/ /, ""); print }
' docker-compose.yml | sort -u)
# Credentials reach the backend as files instead (secrets-init.sh writes them, the entrypoint's
# `for pair in VAR:file ...` list loads them), so their absence from the environment block
# above is not a missing passthrough.
SECRET_FILE_PAIRS=$(awk '/^  for pair in /,/; do$/' backend-entrypoint.sh | grep -oE '[A-Z_][A-Z0-9_]*:[a-z-]+')
FILE_PASSED=$(printf '%s\n' "$SECRET_FILE_PAIRS" | sed 's/:.*//' | sort -u)
COMPOSE_PASSED=$(sort -u <(printf '%s\n' "$COMPOSE_PASSED") <(printf '%s\n' "$FILE_PASSED") | sed '/^$/d')

heading "Settings that Chronicle passes to the services"

# 1. Every variable a template consumes must be either defaulted or required at boot.
#    Otherwise envsubst yields an empty string and the backend parses invalid YAML.
missing_default=$(comm -23 <(echo "$TEMPLATE_VARS") \
  <(sort -u <(echo "$ENTRYPOINT_DEFAULTS") <(echo "$ENTRYPOINT_REQUIRED") <(echo "$ENTRYPOINT_GENERATED")))
if [[ -n "$missing_default" ]]; then
  fail "Some settings that the server reads have no starting value" "template vars with no default, generator, or required-check in backend-entrypoint.sh:"
  echo "$missing_default" | sed 's/^/         /'
else
  ok "Every setting that the server reads has a starting value or is required" "$(echo "$TEMPLATE_VARS" | wc -l | tr -d ' ') settings in config/*.template"
fi

# 2. Every secret the entrypoint hard-requires must be documented for the operator.
undocumented=$(comm -23 <(echo "$ENTRYPOINT_REQUIRED") <(echo "$ENV_EXAMPLE_VARS"))
if [[ -n "$undocumented" ]]; then
  fail "Some required passwords are missing from the example settings file" "required secrets absent from .env.example: $(echo "$undocumented" | tr '\n' ' ')"
else
  ok "Every required password is in the example settings file" "required secrets are documented in .env.example"
fi

# 2b. Every credential file the backend loads is one secrets-init writes for it.
unwritten=""
for pair in $SECRET_FILE_PAIRS; do
  grep -qE "^write /out/backend \"\\\$backend\" ${pair#*:} " secrets-init.sh || unwritten+="${pair#*:} "
done
if [[ -n "$SECRET_FILE_PAIRS" && -z "$unwritten" ]]; then
  ok "Chronicle writes every password file that the server reads" "secrets-init.sh writes $(echo "$SECRET_FILE_PAIRS" | wc -l | tr -d ' ') backend credential files"
else
  fail "Chronicle does not write some password files that the server reads" "backend credential files that secrets-init.sh does not write: ${unwritten:-none listed in backend-entrypoint.sh}"
fi

# 3. Every required secret must actually reach the container.
not_passed=$(comm -23 <(echo "$ENTRYPOINT_REQUIRED") <(echo "$COMPOSE_PASSED"))
if [[ -n "$not_passed" ]]; then
  fail "Some required passwords do not reach the server" "required secrets not passed to backend in docker-compose.yml: $(echo "$not_passed" | tr '\n' ' ')"
else
  ok "Every required password reaches the server" "required secrets are passed through docker-compose.yml"
fi

# 4. A value passed by compose but never consumed is dead config the operator will
#    reasonably expect to do something.
for v in $COMPOSE_PASSED; do
  # These settings are consumed directly by Kotlin services rather than a rendered template:
  # security/session values bind to Spring, while the trusted proxy CIDRs are read by
  # ClientIpResolver.
  # CHRONICLE_SECURITY_* are bound by Spring relaxed binding inside the app, not by a template.
  # LOG_DIR is read by chronicle-server/src/main/resources/log4j2.xml
  # (${env:LOG_DIR:-/var/log/chronicle}), which is inside the image and not visible here.
  # LOG_FORMAT is read directly by log4j2.xml and does not pass through a rendered config
  # template. CHRONICLE_RECORD_STAFF_IP is read directly by ClientIpRecord. RELEASE_VERSION is read
  # directly by ServerReleaseHeaderFilter (SecurityFilterRegistrationsPod).
  # MobileCoverageAdvice reads CHRONICLE_PHONE_HOLD on the server.
  case "$v" in
    CHRONICLE_PHONE_HOLD|CHRONICLE_SERVER_*|CHRONICLE_SECURITY_*|CHRONICLE_RECORD_STAFF_IP|\
    CHRONICLE_SESSION_IDLE_MINUTES|CHRONICLE_TRUSTED_PROXY_CIDRS|\
    POSTGRES_HOST|POSTGRES_PORT|LOG_DIR|LOG_FORMAT|RELEASE_VERSION) continue ;;
  esac
  if ! grep -q "\${$v}" config/*.template 2>/dev/null && ! grep -q "\${$v:" backend-entrypoint.sh 2>/dev/null; then
    fail "A setting reaches the server, but the server does not use the setting" "docker-compose.yml passes $v to the backend but nothing consumes it"
  fi
done
[[ $FAILED -eq 0 ]] && ok "Every setting that reaches the server is used" "no dead variables passed to the backend"

# 4b. A value the operator is told to set, which a template consumes, but which never
#     reaches the container: the entrypoint default wins and the setting silently does
#     nothing. This is worse than an error -- TESTING_LOGIN_ENABLED=true looked applied.
silent=$(comm -12 <(echo "$TEMPLATE_VARS") <(echo "$ENV_EXAMPLE_VARS") | comm -23 - <(echo "$COMPOSE_PASSED"))
if [[ -n "$silent" ]]; then
  fail "Some documented settings do not reach the server" "documented in .env.example and used by a template, but not passed to the backend: $(echo "$silent" | tr '\n' ' ')"
else
  ok "Every documented setting that the server uses reaches the server" "every documented setting a template consumes actually reaches the backend"
fi

# The backend session-minting endpoint verifies the dashboard password against this hash;
# without the rendered field POST /chronicle/v3/auth/dashboard-login rejects every password.
if grep -Fq 'dashboardPasswordHash: "${DASHBOARD_PASSWORD_HASH}"' config/chronicle-auth.yaml.template; then
  ok "The dashboard password check reaches the sign-in settings of the server" "dashboard bcrypt hash is rendered into the backend auth configuration"
else
  fail "The dashboard password check is missing from the sign-in settings of the server" "config/chronicle-auth.yaml.template does not render DASHBOARD_PASSWORD_HASH for dashboard sessions"
fi

heading "Addresses that Chronicle serves and refuses"

# 5. Every supported listener must import the shared snippets rather than inlining routes,
#    or its public-ingest and private-dashboard lists can silently diverge.
CADDYFILES="Caddyfile.split Caddyfile.split.local Caddyfile.split.tls"
for f in $CADDYFILES; do
  if ! grep -q '^import snippets.caddy' "$f"; then
    fail "A web server settings file does not use the shared list of addresses" "$f does not import snippets.caddy"
  elif grep -qE '^[[:space:]]*reverse_proxy /chronicle' "$f"; then
    fail "A web server settings file lists addresses of the file's own instead of the shared list" "$f defines routes inline instead of importing them from caddy/snippets.caddy"
  else
    ok "A web server settings file uses the shared list of addresses" "$f imports the shared route definitions"
  fi
done
if ! grep -Fq 'respond /datastore/* 404' caddy/snippets.caddy; then
  fail "The shared list does not refuse the retired address /datastore" "shared Caddy deny rules do not block the retired top-level /datastore/* alias"
else
  ok "The shared list refuses the retired address /datastore" "shared Caddy deny rules block the retired top-level /datastore/* alias"
fi

for access_log_filter in \
  'format filter {' \
  'request>headers delete' \
  'request>uri delete' \
  'request>remote_ip ip_mask 16 32' \
  'request>client_ip ip_mask 16 32' \
  'wrap json'; do
  if ! grep -Fq "$access_log_filter" caddy/snippets.caddy; then
    fail "The shared list does not hide a private field in the request records" "caddy/snippets.caddy does not redact access-log field: ${access_log_filter}"
  fi
done

# 6. The direct backend/admin surfaces blocked by the hardened reference must be refused here on
#    every listener, including the internal one.
for f in $CADDYFILES; do
  if ! grep -q 'import chronicle_deny_direct' "$f"; then
    fail "A web server settings file does not refuse the internal server addresses" "$f does not deny the direct backend routes (/chronicle/datastore, /principal, ...)"
  else
    ok "A web server settings file refuses the internal server addresses" "$f denies direct backend/admin routes"
  fi
done

# 7. Anything reverse-proxied must not also be denied, and vice versa — a prefix appearing
#    in both lists means one of them is dead and the intent is ambiguous.
#    `handle <prefix> { … reverse_proxy … }` counts as proxying that prefix too — the web
#    API is served that way so its rewrite cannot un-match its own block.
proxied=$(grep -oE '(reverse_proxy|handle|route) (/chronicle|/prometheus)[^ ]*' caddy/snippets.caddy | awk '{print $2}' | sort -u)
denied=$(grep -oE 'respond (/chronicle|/prometheus)[^ ]* 404' caddy/snippets.caddy | awk '{print $2}' | sort -u)
overlap=$(comm -12 <(echo "$proxied") <(echo "$denied"))
# chronicle_deny_dashboard_api deliberately mirrors chronicle_dashboard_api for the split
# public listener, so those are expected; anything else is not.
unexpected=$(comm -23 <(echo "$overlap") <(printf '%s\n' '/chronicle/api/web/*' '/chronicle/limits/*' | sort))
if [[ -n "$unexpected" ]]; then
  fail "The shared list both serves and refuses some addresses" "prefixes both proxied and denied outside the split mirror: $(echo "$unexpected" | tr '\n' ' ')"
else
  ok "No address is both served and refused" "proxy and deny lists do not contradict each other"
fi

# Current mobile clients use v4 device operations and v3 generalized settings.
# /health reflects backend readiness; retired prefixes return 404 at the edge.
for route_contract in \
  'reverse_proxy /chronicle/v3/* https://backend:8443' \
  'import chronicle_mobile_v4' \
  'handle /health' \
  'rewrite * /chronicle/internal/health/ready' \
  'reverse_proxy https://backend:8443'; do
  if ! grep -Fq "$route_contract" caddy/snippets.caddy; then
    fail "An address that Android phones need is missing" "Android mobile contract is missing public route: $route_contract"
  else
    ok "An address that Android phones need is served" "Android mobile contract exposes: $route_contract"
  fi
done

mobile_v4=$(sed -n '/^(chronicle_mobile_v4) {$/,/^}$/p' caddy/snippets.caddy)
for route_contract in 'route /chronicle/v4/*' 'reverse_proxy @mobile_batches https://backend:8443' 'reverse_proxy https://backend:8443'; do
  if ! grep -Fq "$route_contract" <<<"$mobile_v4"; then
    fail "A mobile upload or enrollment route is missing" "The v4 block must include $route_contract"
  fi
done

if grep -Fq 'respond @chronicle_retired_api 404' caddy/snippets.caddy; then
  ok "Retired phone addresses are refused" "Retired mobile API prefixes are denied"
else
  fail "Retired phone addresses are not refused" "Retired mobile API prefixes must be denied"
fi

service_block() {
  awk -v service="$1" '
    $0 == "  " service ":" { in_service = 1; next }
    in_service && /^  [a-zA-Z0-9_-]+:$/ { exit }
    in_service { print }
  ' docker-compose.yml
}

heading "Checks of the public address"

public_host_validation_ok=true
for accepted_host in \
  'research.study-host.org' \
  '8.8.8.8' \
  '[2606:4700:4700::1111]'; do
  if ! ./guard-config.sh --validate-public-host "$accepted_host"; then
    fail "The settings check refuses a valid public address" "configuration guard rejects public host ${accepted_host}"
    public_host_validation_ok=false
  fi
done
for rejected_host in \
  '0.0.0.0' \
  '10.0.0.1' \
  '100.64.0.1' \
  '127.0.0.1' \
  '169.254.1.1' \
  '172.16.0.1' \
  '192.168.1.1' \
  '192.0.2.1' \
  '198.51.100.1' \
  '203.0.113.1' \
  '198.18.0.1' \
  '224.0.0.1' \
  '255.255.255.255' \
  'https://research.study-host.org' \
  'research.study-host.org/path' \
  'research.study-host.org:0' \
  'research.study-host.org:65536' \
  'https://localhost' \
  'https://reviewer.local' \
  'https://[::1]' \
  'https://[::ffff:192.0.2.1]' \
  'https://[2001:db8::1]' \
  'https://[fd00::1]' \
  'https://[fe80::1]' \
  'https://[ff02::1]' \
  '999.999.999.999' \
  'study.example.org' \
  'example.com' \
  'lab.internal' \
  'router.home.arpa' \
  'nas.lan'; do
  if ./guard-config.sh --validate-public-host "$rejected_host"; then
    fail "The settings check allows an address that is not public" "configuration guard accepts clearly non-public host ${rejected_host}"
    public_host_validation_ok=false
  fi
done
for accepted_origin in \
  'https://research.study-host.org' \
  'https://8.8.8.8' \
  'https://1.1.1.1:8443' \
  'https://[2606:4700:4700::1111]'; do
  if ! ./guard-config.sh --validate-public-origin "$accepted_origin"; then
    fail "The settings check refuses a valid public web address" "configuration guard rejects HTTPS root origin ${accepted_origin}"
    public_host_validation_ok=false
  fi
done
for rejected_origin in \
  'research.study-host.org' \
  'http://research.study-host.org' \
  'ftp://research.study-host.org' \
  'https://user@research.study-host.org' \
  'https://research.study-host.org/' \
  'https://research.study-host.org/path' \
  'https://research.study-host.org?query=1' \
  'https://research.study-host.org#fragment' \
  'https://research.study-host.org:0' \
  'https://research.study-host.org:65536'; do
  if ./guard-config.sh --validate-public-origin "$rejected_origin"; then
    fail "The settings check allows a wrong public web address" "configuration guard accepts invalid public root origin ${rejected_origin}"
    public_host_validation_ok=false
  fi
done
if ! grep -Fq 'local_trial_origin="https://${DOMAIN}"' guard-config.sh ||
   ! grep -Fq 'local_trial_origin+=":${local_https_port}"' guard-config.sh ||
   ! grep -Fq 'CHRONICLE_PUBLIC_BASE_URL must be empty or exactly ${local_trial_origin}' guard-config.sh; then
  fail "The local trial does not use the trial address and port that setup chose" "local trial mode does not bind its participant origin to DOMAIN and its selected HTTPS port"
else
  ok "The local trial uses the trial address and port that setup chose" "local trial mode binds its participant origin to DOMAIN and its selected HTTPS port"
fi
if [[ "$public_host_validation_ok" == true ]]; then
  ok "A study setup needs a valid public address" "public modes require valid public hosts and exact HTTPS root origins"
fi

config_guard_service=$(service_block config-guard)
if ! grep -Fq 'CHRONICLE_PUBLIC_BASE_URL:' <<<"$config_guard_service"; then
  fail "The settings check cannot see the setting CHRONICLE_PUBLIC_BASE_URL" "config-guard cannot validate an explicit CHRONICLE_PUBLIC_BASE_URL"
else
  ok "The settings check sees the setting CHRONICLE_PUBLIC_BASE_URL" "config-guard receives an explicit CHRONICLE_PUBLIC_BASE_URL"
fi

backend_service=$(service_block backend)
web_service=$(service_block web)
if ! grep -Fq '/chronicle/internal/health/ready' <<<"$backend_service"; then
  fail "The health check of the server does not wait for the services that the server needs" "backend healthcheck does not use dependency-aware readiness"
elif grep -Fq '/chronicle/v3/study' <<<"$backend_service"; then
  fail "The health check of the server counts any answer as healthy" "backend healthcheck still treats an arbitrary study API response as healthy"
else
  ok "The health check of the server waits for the services that the server needs" "backend healthcheck uses dependency-aware readiness"
fi
if ! grep -A2 -F 'backend:' <<<"$web_service" | grep -F 'condition: service_healthy' >/dev/null; then
  fail "The web service can start before the server is ready" "web starts before the backend is dependency-ready"
else
  ok "The web service waits until the server is ready" "web waits for dependency-aware backend health"
fi

if ! grep -Fq 'window.__CHRONICLE_RUNTIME_CONFIG__' caddy/snippets.caddy ||
   ! grep -Fq 'serverUrl: "{$CHRONICLE_PUBLIC_BASE_URL}"' caddy/snippets.caddy ||
   ! grep -Fq 'allowPrivateServerUrl: {$CHRONICLE_ALLOW_PRIVATE_ENROLLMENT_ORIGIN:false}' caddy/snippets.caddy ||
   ! grep -Fq 'CHRONICLE_PUBLIC_BASE_URL:' <<<"$web_service"; then
  fail "Dashboard invitations do not use the public address that participants use" "self-host dashboard does not use the canonical participant-facing public origin"
elif ! grep -Fq 'CHRONICLE_ALLOW_PRIVATE_ENROLLMENT_ORIGIN: "true"' overlays/mode-local-https.yml; then
  fail "The local trial does not allow joining from the trial network address" "local HTTPS trial does not explicitly permit its LAN enrollment origin"
elif grep -R -F -q \
  'CHRONICLE_ALLOW_PRIVATE_ENROLLMENT_ORIGIN: "true"' \
  overlays \
  --exclude='mode-local-https.yml'; then
  fail "A study setup allows joining from private network addresses" "a production-facing deployment mode enables private enrollment origins"
else
  ok "Dashboard invitations use the same public address as participant phones" "self-host dashboard uses the canonical participant-facing public origin"
fi

# Invitation links carry the CA root only where the bundle's own CA signs the certificate.
if ! sed '/^[[:space:]]*#/d' caddy/snippets.caddy | grep -F 'localCa: {$CHRONICLE_LOCAL_CA:false}' >/dev/null ||
   ! grep -Eq '^[[:space:]]+CHRONICLE_LOCAL_CA: "true"[[:space:]]*(#.*)?$' overlays/mode-local-https.yml ||
   ! awk '/^:8081 \{/,/^}/' Caddyfile.split.local | grep -E '^[[:space:]]*import local_ca_download[[:space:]]*(#.*)?$' >/dev/null; then
  fail "The local trial cannot add the trial certificate to invitation links" "local HTTPS trial dashboard cannot put its CA root in invitation links"
elif grep -R -E -q "^[[:space:]]+CHRONICLE_LOCAL_CA: [\"']?true[\"']?[[:space:]]*(#.*)?$" overlays --exclude='mode-local-https.yml'; then
  fail "A study setup adds a trial certificate to invitation links" "a deployment mode without the bundle's private CA puts a CA root in invitation links"
else
  ok "Only the local trial adds the trial certificate to invitation links" "only the local HTTPS trial puts its CA root in invitation links"
fi

if ! grep -Fq ': "${CHRONICLE_PUBLIC_BASE_URL:=https://${DOMAIN}}"' backend-entrypoint.sh ||
   ! grep -Fq 'public-base-url: "${CHRONICLE_PUBLIC_BASE_URL}"' config/mobile-security.yaml.template; then
  fail "The joining instructions for phones do not use the public address" "enrollment manifests do not use the configured canonical https://DOMAIN origin"
else
  ok "The joining instructions for phones use the public address" "enrollment manifests use the configured canonical public HTTPS origin"
fi

if awk '/^  [a-z-]+:$/ { in_web = ($1 == "web:") } in_web && /^    init: true$/ { found = 1 } END { exit !found }' docker-compose.yml
then
  ok "The web service cleans up the helper programs of the web service health check" "web runs an init that reaps its HTTPS healthcheck's helper processes"
else
  fail "The web service does not clean up the helper programs of the web service health check" "web has no init: zombie ssl_client processes from its healthcheck exhaust pids_limit"
fi

if grep -Fq 'SAN="${SAN},DNS:${DOMAIN}"' cert-init.sh; then
  fail "The dashboard certificate also names the public address" "internal dashboard certificate claims the participant-facing DOMAIN"
  printf '    %sDetails: That certificate can shadow the local-CA/public certificate on Caddy\047s HTTPS listener.%s\n' "$C_DIM" "$C_END"
elif ! grep -Fq 'SAN="DNS:localhost,DNS:web,IP:127.0.0.1,IP:::1"' cert-init.sh ||
     ! grep -Fq 'SAN="DNS:localhost,IP:127.0.0.1,IP:::1"' cert-init.sh ||
     ! grep -Fq 'INTERNAL_CERT_SANS' cert-init.sh; then
  fail "The dashboard certificate does not name every dashboard address" "internal dashboard certificate SAN ownership is incomplete"
else
  ok "The public certificate and the dashboard certificate cannot be mixed up" "public and internal TLS certificate names cannot shadow one another"
fi

if PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY_ORIGIN'
from chronicle_ops.env_migration import merge_env
from chronicle_ops.envfile import read_env, value
old = {"CHRONICLE_PUBLIC_BASE_URL": "'https://alias.example.org:8443'", "POSTGRES_DB": "custom"}
text = merge_env(old, open('.env.example').read(), None, '.', ['docker-compose.yml'], preserve_images=True)
import tempfile
from pathlib import Path
with tempfile.TemporaryDirectory() as folder:
    path = Path(folder) / 'settings'
    path.write_text(text)
    saved = read_env(path)
assert value(saved, 'CHRONICLE_PUBLIC_BASE_URL') == 'https://alias.example.org:8443'
assert value(saved, 'POSTGRES_DB') == 'custom'
PY_ORIGIN
then
  ok "A settings update keeps the saved public address and the saved data store settings" "environment merge preserves saved public origin and database settings (host acceptance remains separate)"
else
  fail "A settings update does not keep some saved settings" "environment merge loses saved operator settings"
fi

for reviewer_contract in \
  'reviewer-enrollment:' \
  'enabled: ${CHRONICLE_REVIEWER_ACCESS_ENABLED}' \
  'secret: "${CHRONICLE_REVIEWER_ACCESS_SECRET}"' \
  'study-id: "${CHRONICLE_REVIEWER_STUDY_ID}"' \
  'participant-id: "${CHRONICLE_REVIEWER_PARTICIPANT_ID}"'; do
  if ! grep -Fq "$reviewer_contract" config/mobile-security.yaml.template; then
    fail "A setting of the app store reviewer access is missing" "reviewer bootstrap config is missing: $reviewer_contract"
  fi
done
[[ $FAILED -eq 0 ]] && ok "The app store reviewer access is off until the person who runs Chronicle sets the access up" "reviewer bootstrap is fully operator-configured and disabled by default"

if ! grep -Fq 'doctor_note reviewer-scope' doctor.sh; then
  fail "The app store reviewer access can be turned on without a check of the reviewer test study" "reviewer setup can be enabled without verifying the live synthetic study/participant scope"
elif ! grep -Fq 'chronicle doctor' README.md ||
     ! grep -Fq 'reviewer-scope' docs/CONFIGURATION.md; then
  fail "The checks of the reviewer test study are not documented" "reviewer live-scope creation and reset checks are not documented"
else
  ok "The health check and the reviewer password change both check the reviewer test study" "doctor and reviewer rotation verify the live synthetic reviewer scope"
fi

for public_contract in \
  'redir /reviewer /chronicle/reviewer permanent' \
  'reverse_proxy /chronicle/v4/mobile/reviewer-enrollment https://backend:8443'; do
  if ! grep -Fq "$public_contract" caddy/snippets.caddy; then
    fail "An address that participants or reviewers need is missing" "public participant/reviewer route is missing: $public_contract"
  else
    ok "An address that participants or reviewers need is served" "public route is explicit: $public_contract"
  fi
done
for f in $CADDYFILES; do
  imports=$(grep -c 'import chronicle_public_entrypoints' "$f")
  if [[ "$imports" -lt 2 ]]; then
    fail "A web server settings file does not serve the policy and reviewer pages on both addresses" "$f does not expose policy/reviewer entrypoints on both listeners"
  elif ! awk '
      /^:8081 \{/ { inside = 1; entry = 0; gate = 0; next }
      inside && /import chronicle_public_entrypoints/ { entry = NR }
      inside && /import chronicle_dashboard_guard/ { gate = NR }
      inside && /^}/ { exit !(entry > 0 && gate > entry) }
      END { if (!inside) exit 1 }
    ' "$f"; then
    fail "A web server settings file asks for a dashboard sign-in before the policy and reviewer pages" "$f puts public policy/reviewer entrypoints behind dashboard authentication"
  else
    ok "A web server settings file serves the policy and reviewer pages without a sign-in" "$f serves public policy/reviewer entrypoints before dashboard authentication"
  fi
done

# 8. The rate limiter is a compiled-in plugin, not a built-in. Release Compose must use
#    the dedicated digest-pinned Caddy image and every variant must declare the handler
#    order -- stock Caddy cannot parse the config.
if grep -q 'rate_limit' caddy/snippets.caddy; then
  if grep -q 'image: ${CADDY_IMAGE:?' docker-compose.yml && ! grep -q '^[[:space:]]*build:' docker-compose.yml; then
    ok "The web service uses the web service program that the release ships" "proxy uses the required pre-built Caddy release image"
  else
    fail "The web service limits requests, but the settings do not require the program that the release ships" "caddy/snippets.caddy uses rate_limit but Compose does not require the pre-built CADDY_IMAGE"
  fi
  for f in $CADDYFILES; do
    grep -q 'order rate_limit' "$f" || fail "A web server settings file limits requests in the wrong order" "$f uses rate_limit but never declares 'order rate_limit before basic_auth'"
  done
fi

# A release bundle is installable on a clean Linux host precisely because Compose never
# references the source workspace or invokes a local build. Keep this assertion close to
# the config checks operators already run.
if grep -q '^[[:space:]]*build:' docker-compose.yml overlays/*.yml; then
  fail "The release settings build programs on this computer instead of using the programs that the release ships" "release Compose contains a local build: block — self-hosters must only pull pinned images"
else
  ok "The release settings use only the programs that the release ships" "release Compose contains no local source builds"
fi
if grep -qE 'context:[[:space:]]+\.\.|dockerfile:' docker-compose.yml overlays/*.yml; then
  fail "The release settings refer to source code folders" "release Compose references source-workspace build paths"
else
  ok "The release settings do not refer to source code folders" "release Compose has no source-workspace build paths"
fi

# The same operator command also supports the public source-clone path. Source images must
# be tied to the checked-out superproject revision; a fixed :source tag made `git pull`
# appear successful while the old backend/dashboard/proxy kept running indefinitely.
if PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 - <<'PY_SOURCE_IMAGES'
from chronicle_ops.images import SOURCE_IMAGES
from chronicle_ops.envfile import read_env, value
settings = read_env('.env.example')
variables = {image.variable for image in SOURCE_IMAGES}
if len(variables) != len(SOURCE_IMAGES):
    raise SystemExit('duplicate source-image owner')
for image in SOURCE_IMAGES:
    reference = value(settings, image.variable)
    if not reference:
        raise SystemExit('missing first-party image configuration')
    if reference.startswith('__CHRONICLE_') and reference != image.placeholder:
        raise SystemExit('image placeholder belongs to another build owner')
PY_SOURCE_IMAGES
then
  ok "The list of programs for a source checkout covers every program that the settings name" "source-clone image registry covers the configured first-party images"
else
  fail "The list of programs for a source checkout does not match the settings" "source-clone image registry does not match the configuration"
fi
grep -Fq 'submodule status --recursive -- "${SOURCE_SUBMODULES[@]}"' chronicle \
  || fail "A source checkout can build from source code that differs from the pinned version" "source-clone builds do not reject submodules that differ from the pinned revision"

for image_var in BACKEND_IMAGE CADDY_IMAGE POSTGRES_IMAGE; do
  grep -Fq "image: \${${image_var}:?" docker-compose.yml \
    || fail "The main settings file does not require a program setting" "docker-compose.yml does not require ${image_var}"
done
grep -Fq 'image: ${CADDY_IMAGE:?' overlays/mode-local-https.yml \
  || fail "The local trial settings do not require the web service program that the release ships" "local HTTPS overlay does not require the release CADDY_IMAGE"

duplicate_env_keys="$(
  awk -F= '/^[A-Z][A-Z0-9_]*=/{print $1}' .env.example | sort | uniq -d
)"
if [[ -n "$duplicate_env_keys" ]]; then
  fail "The example settings file assigns some settings more than once" ".env.example assigns the same key more than once: $(printf '%s' "$duplicate_env_keys" | tr '\n' ' ')"
else
  ok "The example settings file sets each setting once" ".env.example has one authority for every setting"
fi

if grep -REq -- '^[[:space:]]*-[[:space:]]+\./(backups|tls):' docker-compose.yml overlays/*.yml; then
  fail "The backup and certificate folders are outside the state folder that the settings name" "mutable backups/TLS bind mounts bypass CHRONICLE_STATE_DIR"
else
  ok "The backup and certificate folders are in the state folder that the settings name" "mutable backups/TLS bind mounts use the release-independent state directory"
fi

heading "Ways to run Chronicle"

# 9. Every Caddyfile variant must be reachable from some mode overlay, and every mode
#    overlay must agree with its own filename about what it deploys. This is the contract
#    that replaced the generated exposure.yml: the mode is now a static file the operator
#    names in COMPOSE_FILE, so nothing regenerates it and nothing else can correct it.
#    A drifting overlay is silent -- it mounts a real Caddyfile and starts a real stack,
#    just not the one the operator chose.
MODE_NAMES=(behind-proxy-internal own-tls-internal local-https)
MODE_CADDYFILES=(Caddyfile.split Caddyfile.split.tls Caddyfile.split.local)
seen_caddyfiles=""
for ((mode_index=0; mode_index<${#MODE_NAMES[@]}; mode_index++)); do
  mode="${MODE_NAMES[$mode_index]}"
  f="overlays/mode-${mode}.yml"
  want="${MODE_CADDYFILES[$mode_index]}"
  if [[ ! -f "$f" ]]; then
    fail "A settings file for one way to run Chronicle is missing" "$f is missing — .env.example and docker-compose.yml both offer this mode"
    continue
  fi
  # The filename encodes TLS_MODE-DASHBOARD_EXPOSURE; both must be set on config-guard (so
  # the guard checks the right combination) and on cert-init (so it generates the right
  # certificate). Splitting on the LAST hyphen: 'behind-proxy' itself contains one.
  if [[ "$mode" == local-https ]]; then
    # The only mode whose name is not "<tls>-<exposure>": there is no public variant of a
    # trial mode whose CA nobody else trusts, so its exposure is internal by definition.
    want_tls=local-https; want_exposure=internal
  else
    want_tls="${mode%-*}"; want_exposure="${mode##*-}"
  fi
  for svc in config-guard cert-init; do
    block=$(awk -v s="  ${svc}:" '$0 == s {f=1; next} /^  [a-z]/ {f=0} f' "$f")
    [[ "$block" == *"TLS_MODE: ${want_tls}"* ]] \
      || fail "A settings file for one way to run Chronicle does not set the encryption setting" "$f does not set TLS_MODE: ${want_tls} on ${svc}"
    [[ "$block" == *"DASHBOARD_EXPOSURE: ${want_exposure}"* ]] \
      || fail "A settings file for one way to run Chronicle does not set where the dashboard answers" "$f does not set DASHBOARD_EXPOSURE: ${want_exposure} on ${svc}"
  done
  if ! grep -q "\./${want}:/etc/caddy/Caddyfile:ro" "$f"; then
    fail "A settings file for one way to run Chronicle does not use the right web server settings" "$f does not mount ./${want} as the Caddyfile"
  else
    seen_caddyfiles="${seen_caddyfiles} ${want}"
    ok "A settings file for one way to run Chronicle uses the right web server settings" "overlays/mode-${mode}.yml deploys ${want}"
  fi
  # The internal listener and the own-tls listener both read certificates from the
  # release-independent state directory.
  if [[ "$want_exposure" == internal || "$want_tls" == own-tls ]]; then
    grep -Fq '${CHRONICLE_STATE_DIR:-.}/tls:/etc/caddy/certs:ro' "$f" \
      || fail "A settings file for one way to run Chronicle does not give the web service the certificates" "$f needs state-dir TLS mounted at /etc/caddy/certs — Caddy would fail to load its certificate"
  fi
done
for f in $CADDYFILES; do
  case " ${seen_caddyfiles} " in
    *" $f "*) ;;
    *) fail "No way to run Chronicle uses a web server settings file" "$f is not deployed by any overlays/mode-*.yml — it is dead config" ;;
  esac
done

# 10. The base compose file must NOT publish ports or mount a Caddyfile of its own. If it
#     did, a mode overlay could only add to it, so a stack composed with the internal mode
#     would still publish the public-mode listener alongside it.
if awk '/^  (web|web-forward):/{f=1;next} /^  [a-z]/{f=0} f' docker-compose.yml | grep -E '^\s+(ports:|- \./Caddyfile)' >/dev/null; then
  fail "The main settings file opens network ports that only the chosen way to run Chronicle may open" "docker-compose.yml publishes ports on 'web-forward' or 'web', or mounts a Caddyfile on 'web' — that belongs to the mode overlay, and cannot be overridden away by one"
else
  ok "The main settings file leaves the network ports to the chosen way to run Chronicle" "base compose leaves ports and the Caddyfile entirely to the mode overlay"
fi

# 11. Every setup step must exist as a service, or
#     `docker compose up -d` silently produces a stack with unencrypted tables, no
#     dashboard certificate and a world-readable ./backups.
for svc in config-guard cert-init db-init migrate; do
  grep -q "^  ${svc}:" docker-compose.yml \
    || fail "A service that Chronicle needs at start is missing from the main settings file" "docker-compose.yml has no ${svc} service — plain 'docker compose up -d' would skip what it does"
done
# .env.example leaves CHRONICLE_CORE_PREFIX to setup (network-subnet.py select-core); render with
# the range's first /24, the shell value taking precedence over --env-file.
CHRONICLE_CORE_PREFIX="${CHRONICLE_CORE_PREFIX:-$(python3 ./network-subnet.py default-core)}" \
  docker compose --env-file .env.example -f docker-compose.yml config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
sys.exit(not all(services[service]["depends_on"][dependency]["condition"] == "service_completed_successfully"
                 for service, dependency in (("backend", "migrate"), ("migrate", "db-init"))))
' ||
  fail "The server does not wait until the data store is ready and encrypted" "backend must wait for the migration service, which must wait for database encryption initialization"

ok "Every service that runs once at start is in the main settings file" "the one-shot services that make 'docker compose up -d' sufficient are all wired in"

# 12. The restore path. Piping a dump into a database that still has its schema skips every
#     CREATE and then appends every COPY, so a table without a primary key ends up holding
#     each row twice while psql exits 0 -- `audit` is such a table. The restore service drops
#     the schema first, which is the only reason that is not the documented procedure.
if ! grep -q '^  restore:' docker-compose.yml; then
  fail "The restore service is missing from the main settings file" "docker-compose.yml has no restore service — operators are left piping dumps into psql, which silently doubles rows in tables with no primary key"
elif ! grep -q 'profiles:' <(awk '/^  restore:/{f=1;next} /^  [a-z]/{f=0} f' docker-compose.yml); then
  # Without the profile it is an ordinary service, so `docker compose up -d` would run it
  # and every boot would drop the schema and restore over it.
  fail "The restore service would run at every start" "the restore service has no profiles: — 'docker compose up -d' would run it and wipe the database on every boot"
elif [[ ! -x restore.sh ]]; then
  fail "The restore program is missing or cannot run" "restore.sh is missing or not executable — the restore service cannot run"
else
  ok "The restore service runs only when a restore is asked for" "restore runs only when named, and drops the schema before restoring"
fi

# 13. A timestamped principal key selected by rotate-secret must survive every future
#     db-init run. Re-selecting the bootstrap key on `down`/`up` makes rotation appear to
#     succeed until the first restart. The copied keyring is also the only way the encrypted
#     data volume can be remounted after losing its live keyring volume.
if ! grep -Fq "IF (SELECT key_name FROM pg_tde_key_info()) IS NULL THEN" init-tde.sh; then
  fail "A start of the data store would replace a changed encryption key" "init-tde.sh does not preserve an already active rotated principal key"
elif grep -Fq "IS DISTINCT FROM '\${KEY_NAME}'" init-tde.sh; then
  fail "A start of the data store would bring the first encryption key into use again" "init-tde.sh still forces the bootstrap key after an online rotation"
else
  ok "A start of the data store keeps a changed encryption key" "db-init preserves an active rotated TDE principal key"
fi
if ! grep -Fq 'source_digest="$(sha256sum "$KEYRING_SRC")"' db-init.sh ||
    ! grep -Fq '"$source_digest" == "$destination_digest"' db-init.sh; then
  fail "A start of the data store does not check the copy of the encryption key" "db-init does not byte-verify the recoverable keyring copy"
else
  ok "A start of the data store checks the copy of the encryption key" "db-init byte-verifies the recoverable keyring copy"
fi

# 1. Every curl that probes THIS deployment must bypass HTTP_PROXY, or a proxied host lets
#    the university proxy answer for Caddy. Only the release download may egress, and it must
#    go through HTTPS_PROXY: cmd_update in ./chronicle and chronicle_ops/update.py's curl.
update_start=$(grep -nE '^cmd_update\(\) \{' chronicle | cut -d: -f1)
update_end=$(awk -v s="$update_start" 'NR>s && /^cmd_[a-z_]+\(\) \{/ {print NR; exit}' chronicle)
proxied=$(awk -v s="$update_start" -v e="$update_end" \
  'NR>=s && NR<e {next} /^[[:space:]]*#/ {next} /[[:space:]"(]curl[[:space:]]/ && !/--noproxy/ && !/external_origin/ {print NR": "$0}' chronicle)
if [[ -n "$proxied" ]]; then
  fail "Some checks of this server would go through a proxy server" "deployment probes honour HTTP_PROXY (add --noproxy '*'): ${proxied}"
else
  ok "Every check of this server goes straight to the server, without a proxy server" "every deployment probe in ./chronicle bypasses HTTP_PROXY"
fi
python_proxy=$(PYTHONPATH=. python3 -c 'from chronicle_ops.config_inventory import proxy_violations; print("; ".join(proxy_violations(".")))') ||
  fail "Chronicle could not inspect the network requests of the Chronicle programs" "could not inspect the Python curl calls"
if [[ -n "$python_proxy" ]]; then
  fail "A network request uses a proxy server where the request should not, or a release download ignores the proxy server" "proxy use outside the release download, or a release download that ignores HTTPS_PROXY: ${python_proxy}"
else
  ok "Checks go straight to this server, and release downloads use the proxy server when one is set" "Python deployment probes bypass the proxy; release discovery and download honour HTTPS_PROXY"
fi
# 2. macOS has no sha256sum; python3 is already required by both scripts.
if grep -q 'sha256sum' rotate-secret.sh; then
  fail "The password change program needs a tool that Mac computers do not have" "rotate-secret.sh depend on sha256sum (absent on macOS)"
else
  ok "The password change program works on Mac computers too" "rotate-secret.sh compute digests without sha256sum"
fi
# 3. upgrade-receipts/ is created 0700 by upgrade.sh and adopt; the readability guard must
#    skip it or every check/up after an upgrade fails, and the printed fix must not chmod it.
#    The same holds for local-edits/, where an update saves edited bundled files 0600
#    (chronicle_ops/release.py preserve_local_edits) before it can be refused or rolled back.
if grep -q -- "-path ./upgrade-receipts" chronicle &&
   grep -q -- "-path ./local-edits" chronicle &&
   grep -Fq 'unreadable=$(find . "${keep_private[@]}" -o' chronicle &&
   grep -Fq 'find . "${keep_private[@]}" -o -exec chmod' chronicle; then
  ok "The file access check keeps the update records and the saved edits private" "readability guard and its remediation leave upgrade-receipts/ and local-edits/ private"
else
  fail "The file access check does not keep the update records and the saved edits private" "readability guard does not prune upgrade-receipts/ and local-edits/ (check/up fail after an upgrade)"
fi
# 4. config-guard writes configuration.prom into the root-owned textfile volume.
if awk '/^  config-guard:/{f=1;next} f&&/^  [a-z]/{f=0} f' overlays/monitoring.yml | grep 'user: "0:0"' >/dev/null; then
  ok "The monitoring settings let the settings check write the monitoring file" "monitoring overlay runs config-guard as root for the textfile volume"
else
  fail "The monitoring settings stop the settings check from writing the monitoring file" "monitoring overlay config-guard is not user 0:0; configuration.prom can never be written"
fi
# 5. The internal listener is :8081 over the self-signed internal cert in every Caddyfile
#    variant; :80 matches by host in own-tls/local-https and answers an empty 200.
if grep -q 'DASHBOARD_BASE_URL: ${DASHBOARD_BASE_URL:-}' overlays/monitoring.yml &&
   grep -Fq "':web:8081'" monitoring/probe.sh &&
   grep -Fq 'curl --connect-to "$INTERNAL_CONNECT" --cacert "$internal_ca" -sS --max-time 8' monitoring/probe.sh &&
   grep -q '"https://127.0.0.1:8081/health"' docker-compose.yml; then
  ok "The web service health check uses the private address with encryption" "web healthcheck and monitoring probe hit the :8081 internal listener over TLS"
else
  fail "The web service health check does not use the private address with encryption" "web healthcheck/monitoring probe do not target https://…:8081/health (vacuous health)"
fi

heading "Safety limits in the settings"

# Every operator-tunable variable Compose reads is documented, and every documented
# setting is read. The internal names are set by ./chronicle or the image.
compose_internal_vars=$(PYTHONPATH=. python3 -c \
  'from chronicle_ops.config_inventory import COMPOSE_SUPPLIED; print("\n".join(sorted(COMPOSE_SUPPLIED)))') ||
  fail "Chronicle could not read the settings that the release supplies itself" "could not read the Compose variables the bundle supplies itself"
undocumented_compose=$(comm -23 \
  <(grep -ohE '\$\{[A-Z_][A-Z0-9_]*' docker-compose.yml overlays/*.yml | sed 's/\${//' | sort -u) \
  <(sort -u <(echo "$ENV_EXAMPLE_VARS") <(echo "$compose_internal_vars")))
if [[ -n "$undocumented_compose" ]]; then
  fail "The services read some settings missing from the example settings file" "Compose reads settings that .env.example does not document: $(echo "$undocumented_compose" | tr '\n' ' ')"
else
  ok "Every setting that the services read is in the example settings file" "every setting Compose reads is documented in .env.example"
fi
undocumented_runtime=$(PYTHONPATH=. python3 - "$ENV_EXAMPLE_VARS" <<'PY'
import sys
from chronicle_ops.config_inventory import undocumented_runtime_settings
print(' '.join(undocumented_runtime_settings('.', sys.argv[1].split())))
PY
) || fail "Chronicle could not inspect which settings the Chronicle programs read" "could not inspect Python and shell setting readers"
if [[ -n "$undocumented_runtime" ]]; then
  fail "Some settings that the Chronicle programs read are not in the example settings file" "Python or shell reads settings that .env.example does not document: $undocumented_runtime"
else
  ok "Every setting that the Chronicle programs read is documented" "every Python and shell override is documented or supplied internally"
fi
unread_example=""
for k in $ENV_EXAMPLE_VARS; do
  grep -rqw -- "$k" docker-compose.yml overlays chronicle ./*.sh \
    config monitoring chronicle_ops caddy \
    Caddyfile.split Caddyfile.split.local Caddyfile.split.tls || unread_example+="$k "
done
if [[ -n "$unread_example" ]]; then
  fail "The example settings file has settings that nothing reads" ".env.example documents settings nothing reads: ${unread_example}"
else
  ok "Every setting in the example settings file is read" "every .env.example setting is read by the bundle"
fi

# One default for ENABLE_ENCRYPTION everywhere, or the probe stops watching TDE health.
encryption_defaults=$(grep -ohE 'ENABLE_ENCRYPTION:-[a-z]+' docker-compose.yml overlays/*.yml | sort -u)
if [[ "$encryption_defaults" != 'ENABLE_ENCRYPTION:-true' ]] ||
   ! grep -Fq ': "${ENABLE_ENCRYPTION:=true}"' monitoring/probe.sh; then
  fail "The starting values for encryption do not all agree" "ENABLE_ENCRYPTION fallbacks disagree: $(echo "$encryption_defaults" | tr '\n' ' ') (probe.sh must default to true too)"
else
  ok "Every starting value of the encryption setting turns encryption on" "every ENABLE_ENCRYPTION fallback is true"
fi

# L4: a hung query, an idle open transaction, or a stuck lock cannot hold one of the backend's
# pooled connections forever; the one-shot jobs that rewrite or reload whole tables opt out.
postgres_service=$(service_block postgres)
for timeout_setting in statement_timeout idle_in_transaction_session_timeout lock_timeout; do
  grep -Fq -- "- ${timeout_setting}=" <<<"$postgres_service" \
    || fail "The data store has no time limit for a slow request" "postgres runs without a server-side ${timeout_setting}"
done
for long_job in db-init restore; do
  grep -Fq 'PGOPTIONS: "-c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0"' \
    <<<"$(service_block "$long_job")" || fail "A long task would stop at the time limit of the data store" "${long_job} would inherit the server statement/lock timeouts"
done
[[ $FAILED -eq 0 ]] && ok "The data store limits slow requests, and long tasks are exempt" "postgres bounds statements, idle transactions and lock waits; restore and db-init opt out"

# Per-service contract across the base file and every overlay: log caps and
# container hardening. A service that only overrides a base service is
# checked through the base definition.
service_contract_violations=$(python3 - docker-compose.yml overlays/*.yml <<'PY'
import sys
from chronicle_ops.verify import service_contract_violations
print(service_contract_violations(sys.argv[1:]))
PY
) || fail "Chronicle could not inspect the protection settings of the services" "could not inspect the service hardening contract"
if [[ "$service_contract_violations" == __NO_YAML__ ]]; then
  note "The protection settings of the services were not checked, because a Python part is missing" "per-service hardening/logging contract not checked (python3 PyYAML is not installed)"
elif [[ -n "$service_contract_violations" ]]; then
  fail "Some services miss protection settings" "service hardening/logging contract violations:"
  echo "$service_contract_violations" | sed 's/^/         /'
else
  ok "Every service has the protection settings, and only one documented service may control the other services" "every service meets hardening limits; only the documented isolated proxy holds the Docker socket"
fi

echo
# The closing screen comes from the operator text (chronicle_ops/text/verify.py); this script runs from the
# selfhost folder, where chronicle_ops is.
if [[ $FAILED -ne 0 ]]; then
  PYTHONDONTWRITEBYTECODE=1 python3 -m chronicle_ops.ui verify.config.failed "folder=$PWD" 2>/dev/null ||
    echo "Some Chronicle files of this release do not agree with each other."
  exit 1
fi
PYTHONDONTWRITEBYTECODE=1 python3 -m chronicle_ops.ui verify.config.passed 2>/dev/null ||
  echo "The Chronicle files of this release agree with each other."
