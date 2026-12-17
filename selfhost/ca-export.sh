#!/bin/sh
# Makes the local-https mode's certificate authority reachable by a human with a phone.
#
# In that mode Caddy signs the server certificate with a CA it generated itself, so every
# device rejects the server until that CA is installed on it. The CA is already downloadable
# at http://$DOMAIN/local-ca.crt (see the :80 block in Caddyfile.split.local); this only
# solves the last step, which is getting that URL into a phone without typing an IP address
# into a mobile browser.
#
# Runs once, after web is healthy, and only in overlays/mode-local-https.yml.
set -eu

CA_SRC=/data/caddy/pki/authorities/local/root.crt
CA_OUT=/out/local-ca.crt
bad() { printf '  ✖ %s\n    Details: %s\n' "$1" "$2" >&2; }
warn() { printf '  ▲ %s\n' "$1"; }
if [ "${LOCAL_HTTP_PORT:-80}" = 80 ]; then
  URL="http://${DOMAIN}/local-ca.crt"
else
  URL="http://${DOMAIN}:${LOCAL_HTTP_PORT}/local-ca.crt"
fi

# Caddy provisions the CA lazily, on the first certificate it issues. The healthcheck web
# waits for proves the listener answers, which is after that -- but the file is written by a
# background job, so allow a few seconds rather than racing it.
i=0
while [ ! -s "$CA_SRC" ] && [ "$i" -lt 30 ]; do
  i=$((i + 1))
  sleep 1
done

if [ ! -s "$CA_SRC" ]; then
  bad "Chronicle could not find the local trial certificate authority. Check that DOMAIN in .env is an address on this computer." \
    "DOMAIN=${DOMAIN}. Expected the certificate at ${CA_SRC}."
  exit 1
fi

# A copy beside the compose file, for the researcher's own laptop and for any device that
# is easier to load a file onto than to point at a URL.
cp "$CA_SRC" "$CA_OUT"
# This one-shot runs as root; leave the copy owned like the directory it lands in.
chown "$(stat -c '%u:%g' /out)" "$CA_OUT"
chmod 644 "$CA_OUT"

cat <<OPERATOR_TRIAL

Connect a test phone to the local trial
If you open an invitation in the phone's browser or type the server address into the app, you need to install the trial certificate authority on the test phone.

What to do now:
  1. Connect the test phone to the same network as this computer.

  2. Scan the QR code below or open this address on the test phone.

       ${URL}

  3. On Android, open Settings → Security → Encryption & credentials → Install a certificate → CA certificate. Select the downloaded certificate.

  4. On iOS, install the downloaded profile in Settings → General → VPN & Device Management. Then turn on trust in Settings → General → About → Certificate Trust Settings.

Why this matters:
  - Invitations: The invitation link gives the Chronicle app the certificate authority for this trial. Phone browsers need the certificate authority installed before opening an invitation page.
  - Study setup: Use this certificate authority with your own test phones. For a study, use a certificate that participant phones already trust.
OPERATOR_TRIAL

printf '\n'
qr_type=UTF8
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-}" != dumb ]; then
  qr_type=ANSIUTF8
fi
qrencode -t "$qr_type" -m 2 "$URL" || warn "Chronicle could not show a QR code. Open the address above."
printf '\n  You can also find the certificate at tls/local-ca.crt in the configured state folder.\n\n'
