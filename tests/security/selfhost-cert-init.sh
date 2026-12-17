#!/usr/bin/env bash
# cert-init.sh against a scratch ./tls: atomic internal-pair generation, rejection of unusable
# existing pairs, and operator-owned files that a plain cp can renew.
set -euo pipefail

ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
source "$ROOT_DIR/tests/security/lib/selfhost-python.sh"
command -v openssl >/dev/null || { echo "FAIL: missing tool: openssl" >&2; exit 1; }
CERT_INIT_SCRIPT="${SELFHOST_CERT_INIT_SCRIPT:-$ROOT_DIR/selfhost/cert-init.sh}"
RUN_PARENT="${TMPDIR:-${ROOT_DIR}/build/operator-test-runs}/selfhost-cert-init"
mkdir -p "$RUN_PARENT"
RUN_DIR=$(mktemp -d "${RUN_PARENT}/run.XXXXXX")
# The physical path, as chronicle_ops spells a path it is given: a TMPDIR ending in "/" (macOS) or reached
# through a symlink (/var -> /private/var) would otherwise make the same file compare unequal.
RUN_DIR=$(cd "$RUN_DIR" && pwd -P)
trap 'rm -rf -- "$RUN_DIR"' EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }

# The container runs as root; here chown only records what cert-init asked for.
mkdir -p "$RUN_DIR/bin"
cat >"$RUN_DIR/bin/chown" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$CERT_INIT_CHOWN_LOG"
EOF
chmod +x "$RUN_DIR/bin/chown"
export CERT_INIT_CHOWN_LOG="$RUN_DIR/chown.log"
TLS="$RUN_DIR/tls"

cert_init() { # <TLS_MODE>
  env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE="$1" DASHBOARD_EXPOSURE=internal \
    bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1
}
pair_matches() { # <cert> <key>
  [[ "$(openssl x509 -in "$1" -noout -pubkey)" == "$(openssl pkey -in "$2" -pubout)" ]]
}
mode() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"; }
key_is_p384() { # <certificate>: an ECDSA P-384 key, signed with SHA-384 or by an older RSA CA
  local text; text=$(openssl x509 -noout -text -in "$1")
  grep -Fq 'Public Key Algorithm: id-ecPublicKey' <<<"$text" && grep -Eq 'NIST CURVE: P-384|ASN1 OID: secp384r1' <<<"$text"
}

# Fresh generation publishes a matching pair, leaves no temporaries, and keeps the files
# owned by the owner of ./tls, group 0, key 0640.
mkdir "$TLS"
cert_init behind-proxy || { cat "$RUN_DIR/output" >&2; fail 'fresh generation failed'; }
pair_matches "$TLS/internal-cert.pem" "$TLS/internal-key.pem" || fail 'generated pair does not match'
[[ -z "$(find "$TLS" -name '.internal-*')" ]] || fail 'generation left temporary files'
[[ "$(mode "$TLS/internal-key.pem")" == 640 && "$(mode "$TLS/internal-cert.pem")" == 644 ]] \
  || fail 'unexpected generated modes'
grep -Eq "^$(id -u):0 $TLS/\.?internal-key" "$CERT_INIT_CHOWN_LOG" \
  || fail 'key was not left owned by the ./tls owner in group 0'
grep -Fxq "$(id -u):0 $TLS/internal-ca.srl" "$CERT_INIT_CHOWN_LOG" \
  || fail 'CA serial file was not left owned by the ./tls owner in group 0'
key_is_p384 "$TLS/internal-ca.crt" && key_is_p384 "$TLS/internal-cert.pem" || fail 'fresh pool CA or leaf is not P-384'
grep -Fq 'Signature Algorithm: ecdsa-with-SHA384' <<<"$(openssl x509 -noout -text -in "$TLS/internal-cert.pem")" ||
  fail 'fresh pool leaf is not signed with ECDSA SHA-384'
! grep -Fq 'Key Encipherment' <<<"$(openssl x509 -noout -text -in "$TLS/internal-cert.pem")" ||
  fail 'an ECDSA leaf claims key encipherment'
echo 'PASS: fresh internal pair generated atomically, operator-owned, group-readable by Caddy, P-384 throughout'
anchor=$(sha256sum "$TLS/internal-ca.crt")
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal \
  INTERNAL_BIND=100.64.25.1 INTERNAL_CERT_SANS=DNS:dashboard.mgmt.example.org \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1
openssl verify -CAfile "$TLS/internal-ca.crt" -verify_hostname dashboard.mgmt.example.org "$TLS/internal-cert.pem" >/dev/null || fail 'SAN change did not renew generated leaf'
[[ $(sha256sum "$TLS/internal-ca.crt") == "$anchor" ]] || fail 'SAN renewal replaced the trust anchor'
echo 'PASS: management SAN renewal preserves the trusted CA'
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal \
  INTERNAL_BIND=100.64.25.1 INTERNAL_CERT_SANS=DNS:dashboard.mgmt.example.org HTTP_BIND=10.20.0.5 POOL_LISTENER_TLS=true \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 || { cat "$RUN_DIR/output" >&2; fail 'pool listener SAN renewal failed'; }
openssl verify -CAfile "$TLS/internal-ca.crt" -verify_ip 10.20.0.5 "$TLS/internal-cert.pem" >/dev/null ||
  fail 'TLS pool listener address is not in the generated leaf'
openssl verify -CAfile "$TLS/internal-ca.crt" -verify_hostname dashboard.mgmt.example.org "$TLS/internal-cert.pem" >/dev/null ||
  fail 'pool listener SAN dropped the operator management SAN'
[[ $(sha256sum "$TLS/internal-ca.crt") == "$anchor" ]] || fail 'pool SAN renewal replaced the trust anchor'
echo 'PASS: a TLS pool listener address is added to the generated leaf under the same CA'

# The dashboard listener has its own CA, the one researchers trust. It can sign only for the
# dashboard's names: not the pool listener's, not `web`, not any other site.
constraints() { # <CA>: the names it permits, one per line
  openssl x509 -noout -text -in "$1" | sed -n '/X509v3 Name Constraints/,/Signature Algorithm/p' | grep -E '^ +(DNS|IP):' | sed 's/^ *//'
}
sign_leaf() { # <CA certificate> <CA key> <SAN> <out>: a leaf for SAN signed with that CA key
  openssl req -new -newkey rsa:2048 -nodes -keyout "$4.key" -subj /CN=chronicle-dashboard -out "$4.csr" >/dev/null 2>&1
  printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' \
    "$3" >"$4.ext"
  openssl x509 -req -in "$4.csr" -CA "$1" -CAkey "$2" -set_serial "0x$(openssl rand -hex 8)" \
    -days 90 -sha256 -extfile "$4.ext" -out "$4" >/dev/null 2>&1
}
DASH="$RUN_DIR/dashboard-tls"
mkdir "$DASH"
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$DASH" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal POOL_LISTENER_TLS=true \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 || { cat "$RUN_DIR/output" >&2; fail 'fresh dashboard pair failed'; }
pair_matches "$DASH/dashboard-cert.pem" "$DASH/dashboard-key.pem" || fail 'generated dashboard pair does not match'
[[ "$(mode "$DASH/dashboard-key.pem")" == 640 && "$(mode "$DASH/dashboard-ca.key")" == 600 ]] || fail 'unexpected dashboard key modes'
[[ -z "$(find "$DASH" -name '.dashboard-*')" ]] || fail 'dashboard generation left temporary files'
ca_text=$(openssl x509 -noout -text -in "$DASH/dashboard-ca.crt")
grep -Fq 'X509v3 Name Constraints: critical' <<<"$ca_text" || fail 'dashboard CA has no critical name constraint'
grep -Fq 'CA:TRUE, pathlen:0' <<<"$ca_text" || fail 'dashboard CA may delegate (no pathlen:0)'
[[ "$(constraints "$DASH/dashboard-ca.crt" | tr '\n' ' ')" == \
  'DNS:localhost IP:127.0.0.1/255.255.255.255 IP:0:0:0:0:0:0:0:1/FFFF:FFFF:FFFF:FFFF:FFFF:FFFF:FFFF:FFFF ' ]] ||
  { constraints "$DASH/dashboard-ca.crt" >&2; fail 'dashboard CA permits other names than the dashboard'\''s'; }
openssl verify -CAfile "$DASH/dashboard-ca.crt" -verify_hostname localhost "$DASH/dashboard-cert.pem" >/dev/null ||
  fail 'dashboard leaf does not verify against the dashboard CA'
! openssl verify -CAfile "$DASH/internal-ca.crt" "$DASH/dashboard-cert.pem" >/dev/null 2>&1 || fail 'the pool listener CA vouches for the dashboard'
! openssl verify -CAfile "$DASH/dashboard-ca.crt" "$DASH/internal-cert.pem" >/dev/null 2>&1 || fail 'the dashboard CA vouches for the pool listener'
sign_leaf "$DASH/dashboard-ca.crt" "$DASH/dashboard-ca.key" DNS:localhost,IP:::1 "$RUN_DIR/localhost.pem"
openssl verify -CAfile "$DASH/dashboard-ca.crt" "$RUN_DIR/localhost.pem" >/dev/null || fail 'a localhost leaf from the dashboard CA key does not verify'
for outside in DNS:example.com DNS:web IP:192.0.2.1; do
  sign_leaf "$DASH/dashboard-ca.crt" "$DASH/dashboard-ca.key" "$outside" "$RUN_DIR/outside.pem"
  ! openssl verify -CAfile "$DASH/dashboard-ca.crt" "$RUN_DIR/outside.pem" >"$RUN_DIR/verify" 2>&1 || fail "the dashboard CA vouches for $outside"
  grep -Eiq 'subtree|name constraint' "$RUN_DIR/verify" || { cat "$RUN_DIR/verify" >&2; fail "$outside refused for another reason than the name constraint"; }
done
dashboard_ca_digest=$(sha256sum <"$DASH/dashboard-ca.crt")
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$DASH" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal POOL_LISTENER_TLS=true \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 || { cat "$RUN_DIR/output" >&2; fail 'a rerun refused the dashboard pair'; }
[[ $(sha256sum <"$DASH/dashboard-ca.crt") == "$dashboard_ca_digest" ]] || fail 'a rerun with unchanged names replaced the dashboard CA'
echo 'PASS: the dashboard CA permits only localhost, 127.0.0.1 and ::1, and refuses example.com, web and 192.0.2.1'

# A dashboard name change replaces the dashboard CA and its leaf in every mode, behind a load
# balancer too, and leaves the pool listener's CA alone.
pool_ca_digest=$(sha256sum <"$DASH/internal-ca.crt")
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$DASH" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal POOL_LISTENER_TLS=true \
  INTERNAL_BIND=100.64.25.1 INTERNAL_CERT_SANS=DNS:dashboard.mgmt.example.org \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 || { cat "$RUN_DIR/output" >&2; fail 'dashboard name change failed'; }
openssl verify -CAfile "$DASH/dashboard-ca.crt" -verify_hostname dashboard.mgmt.example.org "$DASH/dashboard-cert.pem" >/dev/null ||
  fail 'dashboard name change did not renew the dashboard leaf'
openssl verify -CAfile "$DASH/dashboard-ca.crt" -verify_ip 100.64.25.1 "$DASH/dashboard-cert.pem" >/dev/null ||
  fail 'dashboard name change did not cover the internal bind address'
[[ $(sha256sum <"$DASH/dashboard-ca.crt.replaced") == "$dashboard_ca_digest" ]] || fail 'replaced dashboard CA was not archived'
[[ "$(mode "$DASH/dashboard-ca.key.replaced")" == 600 ]] || fail 'archived dashboard CA key is readable by others'
grep -Fxq 'DNS:dashboard.mgmt.example.org' <<<"$(constraints "$DASH/dashboard-ca.crt")" || fail 'new dashboard CA does not permit the new name'
[[ $(sha256sum <"$DASH/internal-ca.crt") == "$pool_ca_digest" ]] || fail 'a dashboard name change replaced the pool listener CA'
echo 'PASS: a dashboard name change replaces the dashboard CA with one limited to the new names, and keeps the pool listener CA'

# Upgrade behind a load balancer from the layout of 2026.12.3 and earlier: one unconstrained CA and one leaf
# that served both listeners. The load balancer's CA and the pool leaf stay byte for byte; the
# dashboard gets its own constrained CA and leaf.
UPGRADE="$RUN_DIR/upgrade-tls"
mkdir "$UPGRADE"
openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes -keyout "$UPGRADE/internal-ca.key" -out "$UPGRADE/internal-ca.crt" \
  -subj '/CN=Chronicle dashboard CA' -addext 'basicConstraints=critical,CA:TRUE' -addext 'subjectKeyIdentifier=hash' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign' >/dev/null 2>&1
chmod 600 "$UPGRADE/internal-ca.key"
sign_leaf "$UPGRADE/internal-ca.crt" "$UPGRADE/internal-ca.key" DNS:localhost,DNS:web,IP:127.0.0.1,IP:::1,IP:10.20.0.5 "$UPGRADE/internal-cert.pem"
mv "$UPGRADE/internal-cert.pem.key" "$UPGRADE/internal-key.pem"
mv "$UPGRADE/internal-cert.pem.csr" "$UPGRADE/internal-cert.pem.ext" "$RUN_DIR/"
before=$(cd "$UPGRADE" && sha256sum internal-ca.crt internal-ca.key)
old_leaf=$(sha256sum <"$UPGRADE/internal-cert.pem")
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$UPGRADE" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal POOL_LISTENER_TLS=true HTTP_BIND=10.20.0.5 \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 || { cat "$RUN_DIR/output" >&2; fail 'behind-proxy upgrade failed'; }
[[ "$(cd "$UPGRADE" && sha256sum internal-ca.crt internal-ca.key)" == "$before" ]] ||
  fail 'the upgrade changed the CA the load balancer relies on'
# The RSA-2048 leaf of those releases is reissued as P-384 under the same CA; the CA is only reported.
[[ $(sha256sum <"$UPGRADE/internal-cert.pem") != "$old_leaf" ]] || fail 'the upgrade kept the RSA-2048 pool leaf'
key_is_p384 "$UPGRADE/internal-cert.pem" || fail 'the reissued pool leaf is not P-384'
[[ -s "$UPGRADE/internal-cert.pem.expired" ]] || fail 'the RSA-2048 pool leaf was not kept aside'
grep -Fq "Details: $UPGRADE/internal-ca.crt uses a key below RSA-3072/P-384. Chronicle kept the key so existing trust on the load balancer can continue to work." "$RUN_DIR/output" ||
  { cat "$RUN_DIR/output" >&2; fail 'no warning for the RSA-2048 pool listener CA'; }
grep -Fq 'X509v3 Name Constraints: critical' <<<"$(openssl x509 -noout -text -in "$UPGRADE/dashboard-ca.crt")" ||
  fail 'the upgrade did not create a constrained dashboard CA'
openssl verify -CAfile "$UPGRADE/dashboard-ca.crt" -verify_hostname localhost "$UPGRADE/dashboard-cert.pem" >/dev/null ||
  fail 'the upgraded dashboard leaf does not verify against the dashboard CA'
! openssl verify -CAfile "$UPGRADE/internal-ca.crt" "$UPGRADE/dashboard-cert.pem" >/dev/null 2>&1 ||
  fail 'the upgraded dashboard leaf verifies against the load balancer CA'
# What the topology test's HAProxy checks: ssl verify required ca-file <internal-ca.crt> verifyhost localhost.
openssl verify -CAfile "$UPGRADE/internal-ca.crt" -verify_hostname localhost "$UPGRADE/internal-cert.pem" >/dev/null ||
  fail 'the load balancer can no longer verify the pool listener'
echo 'PASS: a behind-proxy upgrade keeps the load balancer CA byte for byte, reissues its RSA-2048 leaf as P-384 and adds a constrained dashboard CA'

# An operator's own certificate in internal-cert.pem (any subject but the generated one) keeps
# serving researchers: it is copied to the dashboard's files once.
CARRY="$RUN_DIR/carry-tls"
mkdir "$CARRY"
openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj /CN=management.example.org \
  -addext 'subjectAltName=DNS:management.example.org' \
  -keyout "$CARRY/internal-key.pem" -out "$CARRY/internal-cert.pem" >/dev/null 2>&1
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$CARRY" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal \
  DASHBOARD_BASE_URL=https://management.example.org:8443 \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 || { cat "$RUN_DIR/output" >&2; fail 'operator certificate carry-over failed'; }
if ! cmp -s "$CARRY/internal-cert.pem" "$CARRY/dashboard-cert.pem" || ! cmp -s "$CARRY/internal-key.pem" "$CARRY/dashboard-key.pem"; then
  fail 'the operator certificate does not serve the dashboard'
fi
[[ "$(mode "$CARRY/dashboard-key.pem")" == 640 ]] || fail 'carried operator key mode is not 0640'
echo 'PASS: an operator certificate in internal-cert.pem keeps serving the dashboard'

# Pool listener CA rotation (SECRET-ROTATION.md): move the CA pair and its leaf aside, rerun cert-init.
mkdir "$RUN_DIR/retired-ca"
mv "$TLS/internal-ca.crt" "$TLS/internal-ca.key" "$TLS/internal-cert.pem" "$TLS/internal-key.pem" "$RUN_DIR/retired-ca/"
cert_init behind-proxy || { cat "$RUN_DIR/output" >&2; fail 'cert-init did not recreate a moved-aside CA'; }
[[ $(sha256sum <"$TLS/internal-ca.crt") != $(sha256sum <"$RUN_DIR/retired-ca/internal-ca.crt") ]] || fail 'CA rotation kept the old CA'
[[ "$(openssl pkey -in "$TLS/internal-ca.key" -pubout)" != "$(openssl pkey -in "$RUN_DIR/retired-ca/internal-ca.key" -pubout)" ]] \
  || fail 'CA rotation reused the old CA key'
openssl verify -CAfile "$TLS/internal-ca.crt" "$TLS/internal-cert.pem" >/dev/null || fail 'new leaf is not signed by the new CA'
openssl verify -CAfile "$RUN_DIR/retired-ca/internal-ca.crt" "$TLS/internal-cert.pem" >/dev/null 2>&1 \
  && fail 'new leaf still verifies against the retired CA'
anchor=$(sha256sum "$TLS/internal-ca.crt")
echo 'PASS: moving the pool listener CA aside issues a new CA and a leaf only it signs'

# A nonempty but truncated certificate (an interrupted older write) is not accepted.
good_key=$(<"$TLS/internal-key.pem")
head -c 200 "$TLS/internal-cert.pem" >"$TLS/internal-cert.trunc" && mv "$TLS/internal-cert.trunc" "$TLS/internal-cert.pem"
chmod 0644 "$TLS/internal-key.pem"   # as a careless copy leaves it
cert_init behind-proxy || { cat "$RUN_DIR/output" >&2; fail 'truncated certificate was not regenerated'; }
pair_matches "$TLS/internal-cert.pem" "$TLS/internal-key.pem" || fail 'regenerated pair does not match'
[[ -s "$TLS/internal-cert.pem.invalid" && -s "$TLS/internal-key.pem.invalid" ]] || fail 'invalid pair not kept aside'
[[ "$(<"$TLS/internal-key.pem")" != "$good_key" ]] || fail 'stale key reused with a new certificate'
[[ "$(mode "$TLS/internal-key.pem.invalid")" == 600 ]] || fail 'key moved aside is readable by others'
echo 'PASS: truncated existing certificate is moved aside and regenerated'

# The generated pair is replaced in its last 30 days; an operator's own
# certificate near expiry is kept and only warned about.
rm -f "$TLS"/internal-*
openssl req -x509 -newkey rsa:2048 -nodes -days 5 -subj /CN=chronicle-dashboard \
  -keyout "$TLS/internal-key.pem" -out "$TLS/internal-cert.pem" >/dev/null 2>&1
expiring_cert=$(<"$TLS/internal-cert.pem")
cert_init behind-proxy || { cat "$RUN_DIR/output" >&2; fail 'expiring generated certificate was not renewed'; }
[[ "$(<"$TLS/internal-cert.pem.expired")" == "$expiring_cert" ]] || fail 'expiring pair not kept aside'
openssl x509 -checkend $((30 * 86400)) -noout -in "$TLS/internal-cert.pem" >/dev/null ||
  fail 'renewed certificate still expires within 30 days'
pair_matches "$TLS/internal-cert.pem" "$TLS/internal-key.pem" || fail 'renewed pair does not match'
openssl req -x509 -newkey rsa:2048 -nodes -days 5 -subj /CN=dashboard.example.org -addext "subjectAltName=DNS:localhost,DNS:web,IP:127.0.0.1,IP:::1" \
  -keyout "$TLS/internal-key.pem" -out "$TLS/internal-cert.pem" >/dev/null 2>&1
operator_cert=$(<"$TLS/internal-cert.pem")
cert_init behind-proxy || { cat "$RUN_DIR/output" >&2; fail 'expiring operator certificate refused'; }
[[ "$(<"$TLS/internal-cert.pem")" == "$operator_cert" ]] || fail 'operator certificate was replaced'
grep -Fq '▲ The certificate for the load balancer connection is outside the valid dates or expires within 30 days.' "$RUN_DIR/output" || fail 'no expiry warning for operator certificate'
echo 'PASS: expiring generated pair renewed; operator certificate kept with a warning'

# A failed generation publishes nothing at the final names.
rm -f "$TLS"/internal-*
cat >"$RUN_DIR/bin/openssl" <<'EOF'
#!/usr/bin/env bash
# Write a partial key, then die as on a full disk.
for ((i = 1; i <= $#; i++)); do [[ "${!i}" == -keyout ]] && { j=$((i + 1)); printf 'partial' >"${!j}"; }; done
exit 1
EOF
chmod +x "$RUN_DIR/bin/openssl"
! cert_init behind-proxy || fail 'failed generation reported success'
rm "$RUN_DIR/bin/openssl"
[[ ! -e "$TLS/internal-key.pem" && ! -e "$TLS/internal-cert.pem" ]] || fail 'failed generation left final files'
[[ -z "$(find "$TLS" -name '.internal-*')" ]] || fail 'failed generation left temporary files'
echo 'PASS: interrupted generation leaves nothing that a later start would accept'

# Own TLS: a mismatched operator pair is refused, never silently accepted.
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=a -keyout "$TLS/key.pem" -out "$TLS/cert.pem" >/dev/null 2>&1
openssl genpkey -algorithm RSA -out "$TLS/other-key.pem" >/dev/null 2>&1
cp "$TLS/key.pem" "$RUN_DIR/own-key.pem"
cp "$TLS/other-key.pem" "$TLS/key.pem"
chmod 0644 "$TLS/key.pem"
! cert_init own-tls || fail 'mismatched own-tls pair accepted'
[[ "$(mode "$TLS/key.pem")" == 600 ]] || fail 'rejected own-tls key left readable by others'
grep -Fq '✖ Supply a matching certificate and private key' "$RUN_DIR/output" || fail 'missing own-tls mismatch diagnostic'
cp "$RUN_DIR/own-key.pem" "$TLS/key.pem"   # renewal with a plain cp
cert_init own-tls || { cat "$RUN_DIR/output" >&2; fail 'matching own-tls pair refused'; }
grep -Fqx "$(id -u):0 $TLS/key.pem" "$CERT_INIT_CHOWN_LOG" || fail 'own key not left with the ./tls owner'
[[ "$(mode "$TLS/key.pem")" == 640 ]] || fail 'own key mode is not 0640'
grep -Fq '▲ Ask the certificate issuer for a P-384 or RSA-3072 key at the next renewal' "$RUN_DIR/output" ||
  fail 'no warning for an RSA-2048 operator certificate'
echo 'PASS: own-tls pair validated and left operator-owned'
echo 'PASS: selfhost-cert-init'

# Credential-bearing service endpoints get reusable, matching certificates and a Java store.
cat >"$RUN_DIR/bin/id" <<'EOF'
#!/usr/bin/env bash
if [[ "${2:-}" == postgres ]]; then printf '26\n'; else exec /usr/bin/id "$@"; fi
EOF
chmod +x "$RUN_DIR/bin/id"
mkdir -p "$RUN_DIR/postgres-tls" "$RUN_DIR/backend-tls"
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=public \
  POSTGRES_TLS_DIR="$RUN_DIR/postgres-tls" BACKEND_TLS_DIR="$RUN_DIR/backend-tls" \
  MONITORING_ENABLED=true GRAFANA_BIND=127.0.0.1 bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/service-output" 2>&1
generated_cert=$(sha256sum "$RUN_DIR/postgres-tls/postgres.crt")
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=public \
  POSTGRES_TLS_DIR="$RUN_DIR/postgres-tls" bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/service-output" 2>&1
[[ $(sha256sum "$RUN_DIR/postgres-tls/postgres.crt") == "$generated_cert" ]] || fail 'a rerun regenerated a valid certificate'
for pair in "$RUN_DIR/postgres-tls/postgres" "$RUN_DIR/backend-tls/backend" "$TLS/monitoring"; do
  pair_matches "$pair.crt" "$pair.key" || fail "service TLS pair is unusable"
  expected_mode=640
  [[ "$pair" == "$RUN_DIR/postgres-tls/postgres" ]] && expected_mode=600
  [[ "$(mode "$pair.key")" == "$expected_mode" ]] || fail "service key mode is incompatible with its reader"
done
openssl verify -CAfile "$TLS/monitoring.crt" -verify_ip 127.0.0.1 "$TLS/monitoring.crt" >/dev/null || fail "Grafana certificate cannot authenticate its private listener"
openssl pkcs12 -in "$RUN_DIR/backend-tls/backend.p12" -passin pass: -info -noout >/dev/null 2>&1 || fail "backend store is unusable"
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=public \
  MONITORING_ENABLED=true GRAFANA_BIND=192.168.25.1 bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/service-output" 2>&1
openssl verify -CAfile "$TLS/monitoring.crt" -verify_ip 192.168.25.1 "$TLS/monitoring.crt" >/dev/null || fail "changed Grafana binding did not renew its certificate"
for pair in "$RUN_DIR/postgres-tls/postgres" "$RUN_DIR/backend-tls/backend" "$TLS/monitoring"; do
  key_is_p384 "$pair.crt" || fail "service certificate $pair.crt is not P-384"
done
# A service pair from an older release (RSA-2048) is replaced on the next start, even when still valid.
openssl req -x509 -newkey rsa:2048 -sha256 -days 825 -nodes -subj /CN=postgres \
  -addext 'subjectAltName=DNS:postgres,DNS:localhost,IP:127.0.0.1' \
  -keyout "$RUN_DIR/postgres-tls/postgres.key" -out "$RUN_DIR/postgres-tls/postgres.crt" >/dev/null 2>&1
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=public \
  POSTGRES_TLS_DIR="$RUN_DIR/postgres-tls" bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/service-output" 2>&1
key_is_p384 "$RUN_DIR/postgres-tls/postgres.crt" || fail 'an RSA-2048 service pair from an older release was kept'
pair_matches "$RUN_DIR/postgres-tls/postgres.crt" "$RUN_DIR/postgres-tls/postgres.key" || fail 'replaced service pair does not match'
# RSA-3072 meets the policy and is left alone.
openssl req -x509 -newkey rsa:3072 -sha256 -days 825 -nodes -subj /CN=postgres \
  -addext 'subjectAltName=DNS:postgres,DNS:localhost,IP:127.0.0.1' \
  -keyout "$RUN_DIR/postgres-tls/postgres.key" -out "$RUN_DIR/postgres-tls/postgres.crt" >/dev/null 2>&1
rsa3072=$(sha256sum <"$RUN_DIR/postgres-tls/postgres.crt")
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=public \
  POSTGRES_TLS_DIR="$RUN_DIR/postgres-tls" bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/service-output" 2>&1
[[ $(sha256sum <"$RUN_DIR/postgres-tls/postgres.crt") == "$rsa3072" ]] || fail 'an RSA-3072 service pair was replaced'
echo 'PASS: PostgreSQL/backend/Grafana service TLS material generated as P-384 and validated; RSA-2048 pairs replaced, RSA-3072 kept'

# Institutional dashboard leaves only need the configured management identity.
TLS="$RUN_DIR/operator-tls"
mkdir "$TLS"
cert_init behind-proxy || { cat "$RUN_DIR/output" >&2; fail 'operator fixture CA generation failed'; }
openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj /CN=management.example.org \
  -addext 'subjectAltName=DNS:management.example.org' \
  -keyout "$TLS/dashboard-key.pem" -out "$TLS/dashboard-cert.pem" >/dev/null 2>&1
operator_digest=$(sha256sum "$TLS/dashboard-cert.pem")
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal \
  DASHBOARD_BASE_URL=https://management.example.org:8443 \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 ||
  { cat "$RUN_DIR/output" >&2; fail 'valid management-only operator certificate refused'; }
[[ $(sha256sum "$TLS/dashboard-cert.pem") == "$operator_digest" ]] || fail 'operator management certificate replaced'
selected_anchor=$(selfhost_python -c \
  'from chronicle_ops.common import dashboard_ca; import sys; print(dashboard_ca(sys.argv[1]))' "$TLS")
[[ "$selected_anchor" == "$TLS/dashboard-cert.pem" ]] || {
  openssl verify -no_check_time -CAfile "$TLS/dashboard-ca.crt" "$TLS/dashboard-cert.pem" >&2 || true
  fail "unrelated retained CA selected for the operator certificate (selected: ${selected_anchor:-nothing}; openssl $(command -v openssl))"
}
env PATH="$RUN_DIR/bin:$PATH" TLS_DIR="$TLS" TLS_MODE=behind-proxy DASHBOARD_EXPOSURE=internal \
  DASHBOARD_BASE_URL=https://wrong.example.org \
  bash "$CERT_INIT_SCRIPT" >"$RUN_DIR/output" 2>&1 && fail 'operator certificate accepted for wrong management identity'
echo 'PASS: operator certificate preserved and checked against the configured management identity'
