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
report_weak_ca() { # <CA certificate> <what> <rotation section>
  weak_key "$1" || return 0
  echo "  warn ${1#"$TLS_DIR"/} ($2) has a key below RSA-3072/P-384. It is kept so existing trust does not" >&2
  echo "       break; replace it as in docs/SECRET-ROTATION.md ($3). New CAs are P-384." >&2
}
report_weak_operator_certificate() { # <certificate>: one the operator supplied, renewed by its issuer
  weak_key "$1" || return 0
  echo "  warn ${1#"$TLS_DIR"/} has a key below RSA-3072/P-384; at its next renewal ask the issuer for a P-384 or RSA-3072 key" >&2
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
      echo "FATAL: could not generate $name service certificate" >&2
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
      echo "FATAL: ./tls/cert.pem and ./tls/key.pem are not a matching certificate and unencrypted private key" >&2
      exit 1
    }
    protect "$TLS_DIR/cert.pem" 644
    protect "$TLS_DIR/key.pem" 640
    report_weak_operator_certificate "$TLS_DIR/cert.pem"
    if valid_now "$TLS_DIR/cert.pem"; then
      echo "  ok   ./tls/cert.pem and ./tls/key.pem prepared for Caddy"
    else
      echo "  warn ./tls/cert.pem is not currently valid; check the host clock and the certificate dates before participant uploads" >&2
    fi
  else
    echo "FATAL: TLS_MODE=own-tls but ./tls/cert.pem or ./tls/key.pem is missing or empty" >&2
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
  [[ ! -s "$CA_CRT" ]] || report_weak_ca "$CA_CRT" 'the load balancer trusts it' 'Pool listener CA'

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
          echo "FATAL: operator internal certificate does not cover management identity: $REQUIRED_SAN" >&2
          exit 1
        }
      fi
      if [[ ( "$expiring" == false && "$local_sans_match" == true ) ||
        "$(openssl x509 -noout -subject -nameopt RFC2253 -in "$CRT" 2>/dev/null)" != 'subject=CN=chronicle-dashboard' ]]; then
        [[ "$expiring" != true ]] ||
          echo "  warn ./tls/internal-cert.pem is outside its validity period or expires within 30 days; check the host clock and certificate dates" >&2
        report_weak_operator_certificate "$CRT"
        protect "$CRT" 644
        protect "$KEY" 640
        echo "  ok   pool listener certificate already present (./tls/internal-cert.pem)"
        exit 0
      fi
      if [[ -s "$CA_CRT" && "$local_sans_match" == true ]] && ! pool_ca_can_sign; then
        echo '  warn pool listener CA signing is unavailable; check the host clock, CA dates and signing key. Existing pool listener pair preserved; its clients still enforce TLS validity.' >&2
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
    echo 'FATAL: check the host clock and pool listener CA validity and signing key before replacing the pool listener certificate' >&2
    exit 1
  fi
  printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' "$SAN" >"$TMP_EXT"
  { openssl req -new "${NEW_KEY[@]}" -sha384 -nodes -keyout "$TMP_KEY" -out "$TMP_CSR" \
      -subj '/CN=chronicle-dashboard' >/dev/null 2>&1 &&
    openssl x509 -req -in "$TMP_CSR" -CA "$CA_CRT" -CAkey "$CA_KEY" -CAcreateserial \
      -days 825 -sha384 -extfile "$TMP_EXT" -out "$TMP_CRT" >/dev/null 2>&1 && valid_pair "$TMP_CRT" "$TMP_KEY"; } || {
    echo 'FATAL: could not generate the pool listener certificate' >&2; exit 1;
  }

  protect "$TMP_CRT" 644
  protect "$TMP_KEY" 640
  # -CAcreateserial leaves the CA's serial file root-owned in the operator's directory.
  protect "$TLS_DIR/internal-ca.srl" 644
  if [[ -n "$preserve_as" ]]; then
    ln -f "$CRT" "$CRT.$preserve_as"
    ln -f "$KEY" "$KEY.$preserve_as"
    echo "  warn previous pool listener certificate and key archived as *.$preserve_as"
  fi
  mv -f "$TMP_KEY" "$KEY"
  mv -f "$TMP_CRT" "$CRT"

  echo "  ok   generated a CA-signed certificate for the pool listener (./tls/internal-cert.pem)"
  echo "       SANs: ${SAN}"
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
    dashboard_ca_limited && { report_weak_ca "$CA_CRT" 'researchers trust it' 'Dashboard CA'; return 0; }
    if [[ -L "$CA_CRT" || -L "$CA_KEY" ]] || ! valid_pair "$CA_CRT" "$CA_KEY" || [[ "$(subject_of "$CA_CRT")" != "$OURS" ]]; then
      echo "  warn ./tls/dashboard-ca.crt is not limited to this dashboard's names ($SAN); do not trust it on a workstation." >&2
      echo '       cert-init replaces only a CA it generated whose key is in ./tls. Replace this one as in' >&2
      echo '       docs/SECRET-ROTATION.md (Dashboard CA).' >&2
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
    echo "  ok   your own ./tls/internal-cert.pem now also serves the dashboard, as ./tls/dashboard-cert.pem"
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
          echo "FATAL: operator dashboard certificate does not cover management identity: $REQUIRED_SAN" >&2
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
          echo "  warn ./tls/dashboard-cert.pem is outside its validity period or expires within 30 days; check the host clock and certificate dates" >&2
        [[ "$operator_leaf" == false ]] || report_weak_operator_certificate "$CRT"
        protect "$CRT" 644
        protect "$KEY" 640
        echo "  ok   dashboard certificate already present (./tls/dashboard-cert.pem)"
        exit 0
      fi
      if [[ -s "$CA_CRT" && "$local_sans_match" == true && "$replace_ca" == false ]] && ! dashboard_ca_can_sign; then
        echo '  warn dashboard CA signing is unavailable; check the host clock, CA dates and signing key. Existing dashboard pair preserved; dashboard clients still enforce TLS validity.' >&2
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
      echo 'FATAL: could not generate the dashboard CA' >&2; exit 1;
    }
    signer_crt="$TMP_CA_CRT" signer_key="$TMP_CA_KEY" new_ca=true
  elif ! dashboard_ca_can_sign; then
    echo 'FATAL: check the host clock and dashboard CA validity and signing key before replacing the dashboard certificate' >&2
    exit 1
  fi
  printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' "$SAN" >"$TMP_EXT"
  { openssl req -new "${NEW_KEY[@]}" -sha384 -nodes -keyout "$TMP_KEY" -out "$TMP_CSR" \
      -subj '/CN=chronicle-dashboard' >/dev/null 2>&1 &&
    openssl x509 -req -in "$TMP_CSR" -CA "$signer_crt" -CAkey "$signer_key" -set_serial "0x$(openssl rand -hex 16)" \
      -days 825 -sha384 -extfile "$TMP_EXT" -out "$TMP_CRT" >/dev/null 2>&1 && valid_pair "$TMP_CRT" "$TMP_KEY"; } || {
    echo 'FATAL: could not generate the dashboard certificate' >&2; exit 1;
  }
  # Every name in the leaf must be one the CA may sign for.
  if ! verdict="$(openssl verify -CAfile "$signer_crt" "$TMP_CRT" 2>&1)"; then
    echo "FATAL: a dashboard certificate for $SAN does not verify against its CA:" >&2
    while IFS= read -r line; do printf '       %s\n' "$line"; done <<<"$verdict" >&2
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
    echo "  warn previous dashboard certificate and key archived as *.$preserve_as"
  fi
  mv -f "$TMP_KEY" "$KEY"
  mv -f "$TMP_CRT" "$CRT"

  [[ "$replace_ca" == false ]] ||
    echo "  ok   replaced ./tls/dashboard-ca.crt with a CA limited to the names below (the old one is dashboard-ca.crt.replaced); trust the new one on researcher machines"
  echo "  ok   generated a CA-signed certificate for the dashboard (./tls/dashboard-cert.pem)"
  echo "       SANs: ${SAN}"
  echo "       Browsers will warn until you trust ./tls/dashboard-ca.crt; replace dashboard-cert.pem and dashboard-key.pem to use a real cert."
)

# A pool listener or dashboard error must be reported before replacing service certificates in use.
prepare_pool_pair
prepare_dashboard_pair
prepare_service_certificates
