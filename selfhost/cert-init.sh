#!/usr/bin/env bash
# Prepares ./tls so Caddy can actually read what it is asked to serve, as a one-shot compose
# service so `docker compose up -d` produces a working stack with no prior step. It has two
# jobs, and which ones apply is decided by the mode overlay that set TLS_MODE and
# DASHBOARD_EXPOSURE on this service.
#
# Both jobs exist because of the same constraint: Caddy runs as uid 10001, gid 0, with
# cap_drop: ALL. It can read a key only through the group-read bit, so a private key at 0600
# owned by anyone else is unreadable and the listener fails to start.
set -euo pipefail

: "${TLS_MODE:=behind-proxy}"
: "${DASHBOARD_EXPOSURE:=public}"
: "${DOMAIN:=localhost}"
: "${INTERNAL_BIND:=127.0.0.1}"
: "${INTERNAL_CERT_SANS:=}"
: "${TLS_DIR:=/tls}"

row() {
  printf '  %s %s\n' "$1" "$2"
  [[ -z "${3:-}" ]] || printf '    Details: %s\n' "$3"
}
ok()   { row ✔ "$@"; }
warn() { row ▲ "$@"; }
bad()  { row ✖ "$@"; }

# Docker creates a missing bind-mount source as 0755 root, which is already traversable.
# Set it anyway so a directory the operator created as 0700 does not silently deny Caddy.
chmod 755 "$TLS_DIR"

# Caddy runs as uid 10001, gid 0 with no capabilities: it reads a file through the owner bits
# only if it owns it, otherwise through the group bits for gid 0. So each file stays owned by
# whoever owns ./tls (the operator, who can then renew it with a plain cp), in group 0, and
# the key is 0640: readable by Caddy, never world-readable on the host. A root-owned ./tls,
# or an owner this container cannot map, falls back to root ownership.
TLS_OWNER="$(stat -c %u "$TLS_DIR" 2>/dev/null || stat -f %u "$TLS_DIR")"
protect() { # <path> <mode>
  chown "${TLS_OWNER}:0" "$1" 2>/dev/null || chown 0:0 "$1"
  chmod "$2" "$1"
}

# A nonempty file is not necessarily usable: accept only a certificate and private key that
# parse and belong together. -passin keeps an encrypted key from waiting for a passphrase.
valid_pair() { # <cert> <key>
  local cert_public key_public
  cert_public="$(openssl x509 -in "$1" -noout -pubkey 2>/dev/null)" &&
    key_public="$(openssl pkey -passin pass: -in "$2" -pubout 2>/dev/null)" &&
    [[ -n "$cert_public" && "$cert_public" == "$key_public" ]]
}

# The local certificate is the verification endpoint here. Client trust is checked separately.
valid_now() {
  openssl verify -partial_chain -trusted "$1" "$1" >/dev/null 2>&1
}

# Keys cert-init generates are ECDSA P-384, signed with SHA-384: the strongest key that every
# verifier of these certificates accepts. Browsers and the institution's load balancer verify the
# two CAs; the JVM, Go and OpenSSL verify the service pairs. None of them is ML-DSA: the backend's
# JVM cannot use an ML-DSA certificate in TLS and browsers do not verify one
# (docs/POST-QUANTUM-CRYPTO.md).
NEW_KEY=(-newkey ec -pkeyopt ec_paramgen_curve:P-384)
# A key weaker than that: RSA under 3072 bits, or EC under 384. A generated leaf or service pair with
# one is replaced like an expiring one; a CA with one is only reported, because replacing a CA
# changes what its clients trust.
weak_key() { # <certificate>
  local text bits
  text="$(openssl x509 -noout -text -in "$1" 2>/dev/null)" || return 1
  [[ "$text" =~ Public-Key:\ \(([0-9]+)\ bit\) ]] || return 1
  bits="${BASH_REMATCH[1]}"
  if [[ "$text" == *'Public Key Algorithm: rsaEncryption'* ]]; then ((bits < 3072)); else ((bits < 384)); fi
}
report_weak_ca() { # <CA certificate> <clients that may trust the CA> <rotation section>
  weak_key "$1" || return 0
  warn "The certificate authority uses an older key. Follow the $3 instructions in docs/SECRET-ROTATION.md to replace the key and update the computers that trust the certificate." \
    "$1 uses a key below RSA-3072/P-384. Chronicle kept the key so existing trust $2 can continue to work. Replacement keys use P-384." >&2
}
report_weak_operator_certificate() { # <certificate>: one the operator supplied, renewed by its issuer
  weak_key "$1" || return 0
  warn "Ask the certificate issuer for a P-384 or RSA-3072 key at the next renewal" "$1 has a key below RSA-3072/P-384" >&2
}

covers_sans() { # certificate SANs
  local identity check_option
  for identity in ${2//,/ }; do
    check_option=-checkhost
    [[ "$identity" != IP:* ]] || check_option=-checkip
    openssl x509 "$check_option" "${identity#*:}" -noout -in "$1" >/dev/null 2>&1 || return 1
  done
}

prepare_service_pair() { # directory name SAN owner [key mode]
  local directory="$1" name="$2" san="$3" owner="$4" key_mode="${5:-640}" crt key tmp_crt tmp_key
  local renew=false
  mkdir -p "$directory"
  crt="$directory/$name.crt"; key="$directory/$name.key"
  if ! valid_pair "$crt" "$key" || ! valid_now "$crt" || ! openssl x509 -checkend $((30 * 86400)) -noout -in "$crt" >/dev/null 2>&1; then
    renew=true
  else
    covers_sans "$crt" "$san" || renew=true
    ! weak_key "$crt" || renew=true
  fi
  if [[ "$renew" == true ]]; then
    tmp_crt="$(mktemp "$directory/.cert.XXXXXX")"
    tmp_key="$(mktemp "$directory/.key.XXXXXX")"
    if ! openssl req -x509 "${NEW_KEY[@]}" -sha384 -days 825 -nodes \
        -keyout "$tmp_key" -out "$tmp_crt" -subj "/CN=$name" \
        -addext "subjectAltName=$san" >/dev/null 2>&1 || ! valid_pair "$tmp_crt" "$tmp_key"; then
      rm -f "$tmp_crt" "$tmp_key"
      bad "Chronicle could not create a certificate for an internal service" "Service: $name. Certificate: $crt. Key: $key." >&2
      return 1
    fi
    mv -f "$tmp_crt" "$crt"; mv -f "$tmp_key" "$key"
  fi
  chown "$owner" "$directory" "$crt" "$key"
  chmod 755 "$directory"; chmod 644 "$crt"; chmod "$key_mode" "$key"
  service_certificates+=("$crt")
}

prepare_service_certificates() {
  service_certificates=()
  if [[ -n "${POSTGRES_TLS_DIR:-}" ]]; then
    prepare_service_pair "$POSTGRES_TLS_DIR" postgres 'DNS:postgres,DNS:localhost,IP:127.0.0.1' "$(id -u postgres):$(id -g postgres)" 600
  fi
  if [[ -n "${BACKEND_TLS_DIR:-}" ]]; then
    # cert-init and the optional monitoring-cert-init both prepare this pair. Neither waits on the
    # other in Compose (monitoring must never gate Chronicle), so they serialize on the volume.
    mkdir -p "$BACKEND_TLS_DIR"
    exec 9>"$BACKEND_TLS_DIR/.cert-init.lock"
    flock 9
    prepare_service_pair "$BACKEND_TLS_DIR" backend 'DNS:backend,DNS:localhost,IP:127.0.0.1' 100:101
    openssl pkcs12 -export -in "$BACKEND_TLS_DIR/backend.crt" -inkey "$BACKEND_TLS_DIR/backend.key" \
      -name rhizomessl -passout pass: -out "$BACKEND_TLS_DIR/.backend.p12.new"
    chown 100:101 "$BACKEND_TLS_DIR/.backend.p12.new"
    chmod 600 "$BACKEND_TLS_DIR/.backend.p12.new"
    mv -f "$BACKEND_TLS_DIR/.backend.p12.new" "$BACKEND_TLS_DIR/backend.p12"
    exec 9>&-
  fi
  if [[ "${MONITORING_ENABLED:-false}" == true ]]; then
    monitoring_directory=${MONITORING_TLS_DIR:-$TLS_DIR}
    prepare_service_pair "$monitoring_directory" monitoring "DNS:grafana,DNS:localhost,IP:127.0.0.1,IP:${GRAFANA_BIND:-127.0.0.1}" "${TLS_OWNER}:0"
    # Host-side health, rotation and viewer clients need only the public trust certificate.
    cp "$monitoring_directory/monitoring.crt" "$TLS_DIR/.monitoring.crt.new"
    protect "$TLS_DIR/.monitoring.crt.new" 644
    mv -f "$TLS_DIR/.monitoring.crt.new" "$TLS_DIR/monitoring.crt"
  fi

  if ((${#service_certificates[@]})); then
    service_digest_file="${SERVICE_CERTIFICATE_DIGEST_FILE:-$TLS_DIR/service-certificates.sha256}"
    sha256sum "${service_certificates[@]}" >"$service_digest_file"
    protect "$service_digest_file" 644
  fi
}

# ------------------------------------------------------------- the operator's certificate
if [[ "$TLS_MODE" == own-tls ]]; then
  if [[ -s "$TLS_DIR/cert.pem" && -s "$TLS_DIR/key.pem" ]]; then
    # Close a copied key to others first, so a key this check rejects is not left readable.
    chmod go-rwx "$TLS_DIR/key.pem"
    valid_pair "$TLS_DIR/cert.pem" "$TLS_DIR/key.pem" || {
      bad "Supply a matching certificate and private key that Chronicle can read without a password" "${TLS_DIR}/cert.pem and ${TLS_DIR}/key.pem are not a matching certificate and unencrypted private key" >&2
      exit 1
    }
    protect "$TLS_DIR/cert.pem" 644
    protect "$TLS_DIR/key.pem" 640
    report_weak_operator_certificate "$TLS_DIR/cert.pem"
    if valid_now "$TLS_DIR/cert.pem"; then
      ok "The web service can read the HTTPS certificate and key files" "${TLS_DIR}/cert.pem and ${TLS_DIR}/key.pem"
    else
      warn "The HTTPS certificate is outside the dates when the certificate can be used. Check this computer's clock and the certificate dates before accepting participant uploads." "${TLS_DIR}/cert.pem" >&2
    fi
  else
    bad "Add both the HTTPS certificate and the key file to the tls folder" "TLS_MODE=own-tls but ${TLS_DIR}/cert.pem or ${TLS_DIR}/key.pem is missing or empty" >&2
    exit 1
  fi
fi

# The researcher-facing management identity: the DASHBOARD_BASE_URL host, else INTERNAL_BIND.
management_san() {
  local host="${DASHBOARD_BASE_URL:-$INTERNAL_BIND}"
  host="${host#https://}"
  host="${host%%/*}"
  if [[ "$host" == '['* ]]; then
    host="${host#'['}"
    host="${host%%']'*}"
  elif [[ -n "${DASHBOARD_BASE_URL:-}" ]]; then
    host="${host%%:*}"
  fi
  if [[ "$host" != *:* && ! "$host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    printf 'DNS:%s' "$host"
  else
    printf 'IP:%s' "$host"
  fi
}

# ------------------------------------------------------------------ the pool listener
# ./tls/internal-ca.{crt,key} and ./tls/internal-{cert,key}.pem. Behind a proxy with
# POOL_LISTENER_TLS=true the pool listener serves this leaf and the load balancer verifies it
# against ./tls/internal-ca.crt (setup tells the operator so). Through 2026.12.3 the dashboard
# listener served it too; it now has its own pair below. This CA has no name constraint, and
# cert-init keeps it as long as it is valid, so the load balancer's trust never changes under it.
# Caddy's own `tls internal` cannot serve these listeners: the site blocks are bare :PORTs
# reached by IP, so the local CA has no name to issue for. A certificate with IP SANs does work.
prepare_pool_pair() (
  [[ "$DASHBOARD_EXPOSURE" == internal ]] || exit 0

  CRT="$TLS_DIR/internal-cert.pem"
  KEY="$TLS_DIR/internal-key.pem"
  CA_CRT="$TLS_DIR/internal-ca.crt"
  CA_KEY="$TLS_DIR/internal-ca.key"

  pool_ca_can_sign() {
    valid_pair "$CA_CRT" "$CA_KEY" && valid_now "$CA_CRT" &&
      openssl x509 -checkend $((30 * 86400)) -noout -in "$CA_CRT" >/dev/null 2>&1
  }

  # The participant-facing DOMAIN is deliberately NOT in this certificate or the dashboard's. The
  # public listener owns that name through either Caddy's local CA or the operator's real
  # certificate. Loading a second self-signed certificate for the same name lets Caddy select it
  # on the public listener and breaks the documented CA trust path for Android. These names are
  # the ones this leaf has always carried, so an existing pool leaf stays as it is.
  SAN="DNS:localhost,DNS:web,IP:127.0.0.1,IP:::1"
  [[ "$INTERNAL_BIND" != 127.0.0.1 && "$INTERNAL_BIND" != 0.0.0.0 ]] && SAN="${SAN},IP:${INTERNAL_BIND}"
  # With POOL_LISTENER_TLS the load balancer reaches the pool listener by HTTP_BIND.
  POOL_SAN=""
  [[ "${POOL_LISTENER_TLS:-true}" == true && "${HTTP_BIND:-127.0.0.1}" != 0.0.0.0 ]] && POOL_SAN="IP:${HTTP_BIND:-127.0.0.1}"
  EXTRA_SANS="${POOL_SAN}${INTERNAL_CERT_SANS:+${POOL_SAN:+,}$INTERNAL_CERT_SANS}"
  [[ -n "$EXTRA_SANS" ]] && SAN="${SAN},${EXTRA_SANS}"
  REQUIRED_SAN="$(management_san)"
  SAN="${SAN},${REQUIRED_SAN}"
  [[ ! -s "$CA_CRT" ]] || report_weak_ca "$CA_CRT" 'on the load balancer' 'Pool listener CA'

  # Idempotent, so replacing these two files with a real certificate survives every `up`.
  preserve_as=""
  if [[ -s "$CRT" && -s "$KEY" ]]; then
    # Close a copied key to others first, so a key moved aside below is not left readable.
    chmod go-rwx "$KEY"
    if valid_pair "$CRT" "$KEY"; then
      # The generated pair lasts 825 days and nothing else renews it: replace it in its last 30
      # days. An operator's own certificate (any other subject) is theirs to renew; only warn.
      if valid_now "$CRT" && openssl x509 -checkend $((30 * 86400)) -noout -in "$CRT" >/dev/null 2>&1; then
        expiring=false
      else
        expiring=true
      fi
      local_sans_match=false
      covers_sans "$CRT" "${REQUIRED_SAN}${EXTRA_SANS:+,$EXTRA_SANS}" && local_sans_match=true
      # A generated leaf with a weak key is reissued under the same CA, so the load balancer's trust holds.
      [[ "$expiring" == true ]] || ! weak_key "$CRT" || expiring=weak
      if [[ "$local_sans_match" == false && "$(openssl x509 -noout -subject -nameopt RFC2253 -in "$CRT" 2>/dev/null)" != 'subject=CN=chronicle-dashboard' ]]; then
        covers_sans "$CRT" "$REQUIRED_SAN" || {
          bad "Add the required address to the certificate for the load balancer connection" "${TLS_DIR}/internal-cert.pem must cover $REQUIRED_SAN" >&2
          exit 1
        }
      fi
      if [[ ( "$expiring" == false && "$local_sans_match" == true ) ||
        "$(openssl x509 -noout -subject -nameopt RFC2253 -in "$CRT" 2>/dev/null)" != 'subject=CN=chronicle-dashboard' ]]; then
        [[ "$expiring" != true ]] ||
          warn "The certificate for the load balancer connection is outside the valid dates or expires within 30 days. Check this computer's clock and the certificate dates." "${TLS_DIR}/internal-cert.pem" >&2
        report_weak_operator_certificate "$CRT"
        protect "$CRT" 644
        protect "$KEY" 640
        ok "Chronicle kept the certificate for the load balancer connection" "${TLS_DIR}/internal-cert.pem"
        exit 0
      fi
      if [[ -s "$CA_CRT" && "$local_sans_match" == true ]] && ! pool_ca_can_sign; then
        warn "Chronicle kept the current certificate for the load balancer connection. Check this computer's clock, the certificate authority dates, and the signing key before trying to renew the certificate." "A load balancer that verifies the certificate against ${TLS_DIR}/internal-ca.crt can still reject a certificate that is outside the valid dates." >&2
        protect "$CRT" 644
        protect "$KEY" 640
        exit 0
      fi
      preserve_as=expired
    else
      preserve_as=invalid
    fi
  fi

  # Generate beside the final names and rename only a complete, matching pair, so an
  # interruption or a full disk never leaves files that the check above would have to reject.
  TMP_KEY="$(mktemp "$TLS_DIR/.internal-key.XXXXXX")"
  TMP_CRT="$(mktemp "$TLS_DIR/.internal-cert.XXXXXX")"
  TMP_CSR="$TMP_CRT.csr"
  TMP_EXT="$TMP_CRT.ext"
  TMP_CA_KEY="$TMP_KEY.ca"
  TMP_CA_CRT="$TMP_CRT.ca"
  trap 'rm -f "$TMP_KEY" "$TMP_CRT" "$TMP_CSR" "$TMP_EXT" "$TMP_CA_KEY" "$TMP_CA_CRT"' EXIT
  if [[ ! -e "$CA_CRT" && ! -L "$CA_CRT" && ! -e "$CA_KEY" && ! -L "$CA_KEY" ]]; then
    openssl req -x509 "${NEW_KEY[@]}" -sha384 -days 3650 -nodes \
      -keyout "$TMP_CA_KEY" -out "$TMP_CA_CRT" -subj '/CN=Chronicle pool listener CA' \
      -addext 'basicConstraints=critical,CA:TRUE' \
      -addext 'subjectKeyIdentifier=hash' \
      -addext 'keyUsage=critical,keyCertSign,cRLSign' >/dev/null 2>&1
    valid_pair "$TMP_CA_CRT" "$TMP_CA_KEY"
    protect "$TMP_CA_CRT" 644
    protect "$TMP_CA_KEY" 600
    mv -f "$TMP_CA_KEY" "$CA_KEY"
    mv -f "$TMP_CA_CRT" "$CA_CRT"
  fi
  if ! pool_ca_can_sign; then
    bad "Chronicle could not use the certificate authority for the load balancer connection. Check this computer's clock, the certificate authority dates, and the signing key." "${TLS_DIR}/internal-ca.crt and ${TLS_DIR}/internal-ca.key" >&2
    exit 1
  fi
  printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' "$SAN" >"$TMP_EXT"
  { openssl req -new "${NEW_KEY[@]}" -sha384 -nodes -keyout "$TMP_KEY" -out "$TMP_CSR" \
      -subj '/CN=chronicle-dashboard' >/dev/null 2>&1 &&
    openssl x509 -req -in "$TMP_CSR" -CA "$CA_CRT" -CAkey "$CA_KEY" -CAcreateserial \
      -days 825 -sha384 -extfile "$TMP_EXT" -out "$TMP_CRT" >/dev/null 2>&1 && valid_pair "$TMP_CRT" "$TMP_KEY"; } || {
    bad "Chronicle could not create the certificate for the load balancer connection" "${TLS_DIR}/internal-cert.pem" >&2; exit 1;
  }

  protect "$TMP_CRT" 644
  protect "$TMP_KEY" 640
  # -CAcreateserial leaves the CA's serial file root-owned in the operator's directory.
  protect "$TLS_DIR/internal-ca.srl" 644
  if [[ -n "$preserve_as" ]]; then
    ln -f "$CRT" "$CRT.$preserve_as"
    ln -f "$KEY" "$KEY.$preserve_as"
    warn "Chronicle saved the previous certificate and key for the load balancer connection" "${TLS_DIR}/internal-cert.pem.$preserve_as and ${TLS_DIR}/internal-key.pem.$preserve_as"
  fi
  mv -f "$TMP_KEY" "$KEY"
  mv -f "$TMP_CRT" "$CRT"

  ok "Chronicle created a certificate for the load balancer connection" "${TLS_DIR}/internal-cert.pem. Certificate names and addresses: ${SAN}"
)

# ------------------------------------------------------------- the dashboard listener
# ./tls/dashboard-ca.{crt,key} and ./tls/dashboard-{cert,key}.pem. The dashboard listener runs
# TLS so the dashboard password never crosses the wire in clear, and researchers trust
# ./tls/dashboard-ca.crt in their browsers. That CA can sign only for the dashboard's names: a
# critical name constraint with one permitted subtree per name (a DNS subtree also covers the
# names under it, RFC 5280 4.2.1.10) and pathlen:0, so it cannot delegate. Only researchers trust
# it, so cert-init replaces it, with its leaf, whenever those names change.
prepare_dashboard_pair() (
  [[ "$DASHBOARD_EXPOSURE" == internal ]] || exit 0

  CRT="$TLS_DIR/dashboard-cert.pem"
  KEY="$TLS_DIR/dashboard-key.pem"
  CA_CRT="$TLS_DIR/dashboard-ca.crt"
  CA_KEY="$TLS_DIR/dashboard-ca.key"
  GENERATED='subject=CN=chronicle-dashboard'
  OURS='subject=CN=Chronicle dashboard CA'

  subject_of() { openssl x509 -noout -subject -nameopt RFC2253 -in "$1" 2>/dev/null; }
  dashboard_ca_can_sign() {
    valid_pair "$CA_CRT" "$CA_KEY" && valid_now "$CA_CRT" &&
      openssl x509 -checkend $((30 * 86400)) -noout -in "$CA_CRT" >/dev/null 2>&1
  }

  # The names researchers and the host tools use. Not DOMAIN (see prepare_pool_pair), and not the
  # Compose name `web`: nothing checks that name on this listener (the web healthcheck does not
  # verify, the operational probe checks the management name).
  SAN="DNS:localhost,IP:127.0.0.1,IP:::1"
  [[ "$INTERNAL_BIND" != 127.0.0.1 && "$INTERNAL_BIND" != 0.0.0.0 ]] && SAN="${SAN},IP:${INTERNAL_BIND}"
  [[ -n "$INTERNAL_CERT_SANS" ]] && SAN="${SAN},${INTERNAL_CERT_SANS}"
  REQUIRED_SAN="$(management_san)"
  SAN="${SAN},${REQUIRED_SAN}"

  NAME_CONSTRAINTS=critical
  IFS=, read -r -a identities <<<"$SAN"
  for identity in "${identities[@]}"; do
    case "$identity" in
      'DNS:*.'*) identity="DNS:${identity#DNS:\*.}" ;;
      IP:*:*) identity="$identity/ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff" ;;
      IP:*) identity="$identity/255.255.255.255" ;;
    esac
    [[ ",$NAME_CONSTRAINTS," == *",permitted;$identity,"* ]] || NAME_CONSTRAINTS+=",permitted;$identity"
  done
  new_dashboard_ca() { # <key> <certificate>
    openssl req -x509 "${NEW_KEY[@]}" -sha384 -days 3650 -nodes \
      -keyout "$1" -out "$2" -subj '/CN=Chronicle dashboard CA' \
      -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
      -addext 'subjectKeyIdentifier=hash' \
      -addext 'keyUsage=critical,keyCertSign,cRLSign' \
      -addext "nameConstraints=$NAME_CONSTRAINTS" >/dev/null 2>&1 && valid_pair "$2" "$1"
  }
  constraints_of() { # <certificate>: its basic and name constraints, as this openssl prints them
    local line keep=false
    while IFS= read -r line; do
      case "$line" in
        *'X509v3 Basic Constraints'* | *'X509v3 Name Constraints'*) keep=true ;;
        '                '*) ;;
        *) keep=false ;;
      esac
      [[ "$keep" == false ]] || printf '%s\n' "$line"
    done < <(openssl x509 -noout -text -in "$1" 2>/dev/null)
  }
  # Compared with a throwaway CA made now by the same openssl, which prints each address the
  # way it prints the existing CA's.
  dashboard_ca_limited() {
    local probe expected=''
    probe="$(mktemp "$TLS_DIR/.dashboard-ca-probe.XXXXXX")"
    new_dashboard_ca "$probe" "$probe.crt" && expected="$(constraints_of "$probe.crt")"
    rm -f "$probe" "$probe.crt"
    [[ -n "$expected" && "$(constraints_of "$CA_CRT")" == "$expected" ]]
  }
  ca_reviewed=false replace_ca=false
  review_dashboard_ca() { # sets replace_ca for a CA cert-init made that is not limited to SAN
    [[ "$ca_reviewed" == false ]] || return 0
    ca_reviewed=true
    [[ -e "$CA_CRT" || -L "$CA_CRT" ]] || return 0
    dashboard_ca_limited && { report_weak_ca "$CA_CRT" 'on researcher computers' 'Dashboard CA'; return 0; }
    if [[ -L "$CA_CRT" || -L "$CA_KEY" ]] || ! valid_pair "$CA_CRT" "$CA_KEY" || [[ "$(subject_of "$CA_CRT")" != "$OURS" ]]; then
      warn "The dashboard certificate authority can sign for addresses outside the dashboard. Follow the Dashboard CA instructions in docs/SECRET-ROTATION.md before trusting the certificate on a researcher computer." "${TLS_DIR}/dashboard-ca.crt should be limited to ${SAN}. Chronicle can replace only a certificate authority that Chronicle created and whose key is available." >&2
    else
      replace_ca=true
    fi
  }
  leaf_from_ca() { [[ ! -e "$CA_CRT" ]] || openssl verify -CAfile "$CA_CRT" "$CRT" >/dev/null 2>&1; }

  # Through 2026.12.3 the dashboard served ./tls/internal-cert.pem. An operator's own certificate
  # there (any subject but the generated one) also becomes the dashboard's, so researchers keep it.
  if [[ ! -e "$CRT" && ! -e "$KEY" && -s "$TLS_DIR/internal-cert.pem" && -s "$TLS_DIR/internal-key.pem" ]] &&
      valid_pair "$TLS_DIR/internal-cert.pem" "$TLS_DIR/internal-key.pem" &&
      [[ "$(subject_of "$TLS_DIR/internal-cert.pem")" != "$GENERATED" ]]; then
    cp "$TLS_DIR/internal-key.pem" "$KEY.carried"
    cp "$TLS_DIR/internal-cert.pem" "$CRT.carried"
    protect "$KEY.carried" 640
    protect "$CRT.carried" 644
    mv -f "$KEY.carried" "$KEY"
    mv -f "$CRT.carried" "$CRT"
    ok "The dashboard uses the certificate you supplied" "${TLS_DIR}/internal-cert.pem was copied to ${TLS_DIR}/dashboard-cert.pem"
  fi

  # Idempotent, so replacing these two files with a real certificate survives every `up`.
  preserve_as=""
  if [[ -s "$CRT" && -s "$KEY" ]]; then
    # Close a copied key to others first, so a key moved aside below is not left readable.
    chmod go-rwx "$KEY"
    if valid_pair "$CRT" "$KEY"; then
      # The generated pair lasts 825 days and nothing else renews it: replace it in its last 30
      # days. An operator's own certificate (any other subject) is theirs to renew; only warn.
      if valid_now "$CRT" && openssl x509 -checkend $((30 * 86400)) -noout -in "$CRT" >/dev/null 2>&1; then
        expiring=false
      else
        expiring=true
      fi
      local_sans_match=false
      covers_sans "$CRT" "$SAN" && local_sans_match=true
      operator_leaf=false
      [[ "$(subject_of "$CRT")" == "$GENERATED" ]] || operator_leaf=true
      if [[ "$local_sans_match" == false && "$operator_leaf" == true ]]; then
        covers_sans "$CRT" "$REQUIRED_SAN" || {
          bad "Add the required dashboard address to the certificate you supplied" "${TLS_DIR}/dashboard-cert.pem must cover $REQUIRED_SAN" >&2
          exit 1
        }
      fi
      # A generated leaf is kept while it is current, names SAN and comes from a CA that stays.
      keep_leaf=$operator_leaf
      if [[ "$operator_leaf" == false ]]; then
        review_dashboard_ca
        # A weak generated leaf is reissued under the same CA, so researchers' trust holds.
        [[ "$expiring" == false && "$local_sans_match" == true && "$replace_ca" == false ]] && leaf_from_ca &&
          ! weak_key "$CRT" && keep_leaf=true
      fi
      if [[ "$keep_leaf" == true ]]; then
        [[ "$expiring" == false ]] ||
          warn "The dashboard certificate is outside the valid dates or expires within 30 days. Check this computer's clock and the certificate dates." "${TLS_DIR}/dashboard-cert.pem" >&2
        [[ "$operator_leaf" == false ]] || report_weak_operator_certificate "$CRT"
        protect "$CRT" 644
        protect "$KEY" 640
        ok "Chronicle kept the existing dashboard certificate" "${TLS_DIR}/dashboard-cert.pem"
        exit 0
      fi
      if [[ -s "$CA_CRT" && "$local_sans_match" == true && "$replace_ca" == false ]] && ! dashboard_ca_can_sign; then
        warn "Chronicle kept the current dashboard certificate. Check this computer's clock, the certificate authority dates, and the signing key before trying to renew the certificate." "Browsers can still reject a certificate that is outside the valid dates." >&2
        protect "$CRT" 644
        protect "$KEY" 640
        exit 0
      fi
      preserve_as=expired
      [[ "$replace_ca" == false ]] || preserve_as=replaced
    else
      preserve_as=invalid
    fi
  fi
  review_dashboard_ca

  # Generate beside the final names and rename only a complete, matching set, so an
  # interruption or a full disk never leaves files that the checks above would have to reject.
  TMP_KEY="$(mktemp "$TLS_DIR/.dashboard-key.XXXXXX")"
  TMP_CRT="$(mktemp "$TLS_DIR/.dashboard-cert.XXXXXX")"
  TMP_CSR="$TMP_CRT.csr"
  TMP_EXT="$TMP_CRT.ext"
  TMP_CA_KEY="$TMP_KEY.ca"
  TMP_CA_CRT="$TMP_CRT.ca"
  trap 'rm -f "$TMP_KEY" "$TMP_CRT" "$TMP_CSR" "$TMP_EXT" "$TMP_CA_KEY" "$TMP_CA_CRT"' EXIT
  signer_crt="$CA_CRT" signer_key="$CA_KEY" new_ca=false
  if [[ "$replace_ca" == true || ( ! -e "$CA_CRT" && ! -L "$CA_CRT" && ! -e "$CA_KEY" && ! -L "$CA_KEY" ) ]]; then
    new_dashboard_ca "$TMP_CA_KEY" "$TMP_CA_CRT" || {
      bad "Chronicle could not create the dashboard certificate authority" "${TLS_DIR}/dashboard-ca.crt and ${TLS_DIR}/dashboard-ca.key" >&2; exit 1;
    }
    signer_crt="$TMP_CA_CRT" signer_key="$TMP_CA_KEY" new_ca=true
  elif ! dashboard_ca_can_sign; then
    bad "Chronicle could not use the dashboard certificate authority. Check this computer's clock, the certificate authority dates, and the signing key." "${TLS_DIR}/dashboard-ca.crt and ${TLS_DIR}/dashboard-ca.key" >&2
    exit 1
  fi
  printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' "$SAN" >"$TMP_EXT"
  { openssl req -new "${NEW_KEY[@]}" -sha384 -nodes -keyout "$TMP_KEY" -out "$TMP_CSR" \
      -subj '/CN=chronicle-dashboard' >/dev/null 2>&1 &&
    openssl x509 -req -in "$TMP_CSR" -CA "$signer_crt" -CAkey "$signer_key" -set_serial "0x$(openssl rand -hex 16)" \
      -days 825 -sha384 -extfile "$TMP_EXT" -out "$TMP_CRT" >/dev/null 2>&1 && valid_pair "$TMP_CRT" "$TMP_KEY"; } || {
    bad "Chronicle could not create the dashboard certificate" "${TLS_DIR}/dashboard-cert.pem" >&2; exit 1;
  }
  # Every name in the leaf must be one the CA may sign for.
  if ! verdict="$(openssl verify -CAfile "$signer_crt" "$TMP_CRT" 2>&1)"; then
    bad "Chronicle could not verify the new dashboard certificate" "Certificate names and addresses: ${SAN}" >&2
    while IFS= read -r line; do printf '    Details: %s\n' "$line"; done <<<"$verdict" >&2
    exit 1
  fi

  protect "$TMP_CRT" 644
  protect "$TMP_KEY" 640
  if [[ "$new_ca" == true ]]; then
    protect "$TMP_CA_CRT" 644
    protect "$TMP_CA_KEY" 600
    if [[ "$replace_ca" == true ]]; then
      ln -f "$CA_CRT" "$CA_CRT.replaced"
      ln -f "$CA_KEY" "$CA_KEY.replaced"
    fi
    mv -f "$TMP_CA_KEY" "$CA_KEY"
    mv -f "$TMP_CA_CRT" "$CA_CRT"
  fi
  if [[ -n "$preserve_as" ]]; then
    ln -f "$CRT" "$CRT.$preserve_as"
    ln -f "$KEY" "$KEY.$preserve_as"
    warn "Chronicle saved the previous dashboard certificate and key" "${TLS_DIR}/dashboard-cert.pem.$preserve_as and ${TLS_DIR}/dashboard-key.pem.$preserve_as"
  fi
  mv -f "$TMP_KEY" "$KEY"
  mv -f "$TMP_CRT" "$CRT"

  [[ "$replace_ca" == false ]] ||
    ok "Chronicle replaced the dashboard certificate authority and limited the addresses that the authority can sign for" "New: ${TLS_DIR}/dashboard-ca.crt. Previous: ${TLS_DIR}/dashboard-ca.crt.replaced."
  ok "Chronicle created a dashboard certificate" "${TLS_DIR}/dashboard-cert.pem. Certificate names and addresses: ${SAN}"
  warn "Before using the dashboard, install the certificate authority on the computers that will use the dashboard, or supply a certificate those computers already trust" "${TLS_DIR}/dashboard-ca.crt. For a certificate you supply, use ${TLS_DIR}/dashboard-cert.pem and ${TLS_DIR}/dashboard-key.pem."
)

# A pool listener or dashboard error must be reported before replacing service certificates in use.
prepare_pool_pair
prepare_dashboard_pair
prepare_service_certificates
