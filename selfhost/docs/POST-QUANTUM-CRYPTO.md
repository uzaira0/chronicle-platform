# Post-quantum key exchange and signing keys

Traffic recorded today can be decrypted later by whoever breaks its key exchange, so every TLS
listener Chronicle configures speaks TLS 1.3 and offers an ML-KEM hybrid group first:
X25519MLKEM768 (ML-KEM-768 with X25519), then SecP384r1MLKEM1024 and SecP256r1MLKEM768. A hop
whose two ends both ship with Chronicle offers nothing else; a listener that phones, browsers or a
load balancer reach keeps X25519 after the hybrids for clients that have none.

Signatures are a smaller problem: a forged signature needs a quantum computer at the time of the
forgery, not later. Where Chronicle both signs and checks, it uses a shared secret (HMAC-SHA-512,
AES-256), which a quantum computer does not break. Where something else verifies, Chronicle uses
the strongest key that verifier accepts.

`tests/selfhost-py/test_pq_tls_runtime.py` proves the negotiated groups against the images built
from the checkout, and `tests/quality/test_pq_crypto_policy.py` keeps a later edit from dropping a
setting. To check a running listener yourself, from any host with OpenSSL 3.5 or later:

```bash
openssl s_client -connect HOST:PORT -servername NAME -tls1_3 -brief </dev/null 2>&1 | grep 'group'
# Negotiated TLS1.3 group: X25519MLKEM768
```

## Inventory

"Chronicle both ends" means both peers run code or configuration shipped in this repository.

### Key exchange (TLS)

| Endpoint | File | Before | Now | Who verifies the server | Chronicle both ends |
|---|---|---|---|---|---|
| Pool listener `:8080` (load balancer to stack) | `selfhost/caddy/snippets.caddy` `chronicle_pool_tls_true` | TLS 1.2+, Caddy default groups | TLS 1.3 (TLS 1.2 only with `POOL_LISTENER_MIN_TLS=tls1.2`), hybrids then X25519 | Load balancer, against `tls/internal-ca.crt` | No |
| Public site `:443`, own-TLS and local-HTTPS modes | `selfhost/Caddyfile.split.tls`, `Caddyfile.split.local` | TLS 1.2+, Caddy defaults | TLS 1.3, hybrids then X25519 | Phones, browsers | No |
| Dashboard `:8081` | `selfhost/Caddyfile.split*` | TLS 1.2+, Caddy defaults | TLS 1.3, hybrids then X25519 | Researchers' browsers, against `tls/dashboard-ca.crt` | No |
| web to backend Jetty `:8443` | `snippets.caddy` `chronicle_backend` | Go default groups | X25519MLKEM768 or SecP384r1MLKEM1024 only | web (Caddy), pinned backend certificate | Yes |
| VictoriaMetrics to backend metrics | `selfhost/monitoring/backend-metrics.caddy` | Go defaults | TLS 1.3, hybrids only toward the backend | Caddy | Yes |
| Backend Jetty as server | `selfhost/config/jetty.yaml.template` (JDK 25.0.5 defaults) | JDK 25.0.5 has X25519MLKEM768 (no NIST-curve hybrid); offered an X25519 key share too, it picks X25519 | unchanged; web offers it hybrids only, so the hop negotiates X25519MLKEM768 | web | Yes |
| PostgreSQL, self-host bundle | `selfhost/docker-compose.yml` | TLS 1.2+, `ssl_groups` default `X25519:prime256v1` | TLS 1.3, `ssl_groups` hybrids only | libpq (backup, restore, db-init), pgjdbc (backend, migrate) | Yes |
| libpq and OpenSSL clients in the PostgreSQL and backup images (db-init, restore, backups, operational probe) | `selfhost/Dockerfile.postgres`, `selfhost/Dockerfile.backup` | RHEL 9 DEFAULT crypto policy: X25519 and NIST curves, no hybrid | X25519MLKEM768 and X25519 key shares, then SecP384r1MLKEM1024, SecP256r1MLKEM768 and the classical groups | PostgreSQL's certificate, verify-full | Yes |
| Grafana `:3000` (monitoring overlay) | `selfhost/overlays/monitoring.yml` | TLS 1.2+ | TLS 1.3, Go defaults (X25519MLKEM768 first) | Researchers' browsers | No |
| PostgreSQL, docker, Hetzner and k8s stacks | `docker/docker-compose*.yml`, `docker/postgres-ssl/postgresql-ssl.conf`, `docker/init-postgres-ssl.sh`, `docker/hetzner/compose.yml`, `k8s/base/postgres.yaml` | TLS 1.2+ | TLS 1.3, hybrids then X25519 | Backend, tools | Yes, kept X25519 for operator tools older than OpenSSL 3.5 |
| nginx frontend (docker) | `docker/nginx.prod.conf` | TLS 1.2+ | TLS 1.3, hybrids then X25519 | Browsers | No |
| Traefik (docker) | `docker/traefik-tls.yml` | TLS 1.2+, cipher list | TLS 1.3, hybrids then X25519 | Browsers, phones | No |
| Android uploads | `chronicle/app/.../upload/UploadTransport.kt` | offers X25519MLKEM768, X25519, P-256, P-384 | unchanged: the classical groups stay so uploads reach a server or load balancer without a hybrid | App, against Android or invitation trust | Client only |
| iOS uploads | URLSession, deployment target iOS 26.4 | iOS 26 offers X25519MLKEM768 by default | unchanged; no app-level TLS minimum, because a load balancer in front of a deployment may still be TLS 1.2 only | App | Client only |
| A load balancer's public virtual server | the institution's load balancer, not in this repository | whatever it is configured for | needs its operator: [Load balancer settings](#load-balancer-settings) | Phones, browsers | No |
| Docker/Traefik production path | `docker/docker-compose.traefik.yml` | F5 to Traefik `:80` and Traefik to backend `:40320` in plain HTTP | unchanged; the self-host bundle's pool listener is the encrypted replacement for this hop | none | Yes |
| k8s Gateway | `k8s/` (Cilium Gateway) | HTTP only inside the cluster | unchanged; TLS ends at the cluster's ingress outside this repository | none | Yes |
| Hetzner test host | `docker/hetzner/` | Tailscale Funnel terminates TLS | unchanged (Tailscale's TLS) | Browsers | No |

### Certificates and signing keys

| Key | File | Before | Now | Verifier | Chronicle both ends |
|---|---|---|---|---|---|
| Pool listener CA and leaf | `selfhost/cert-init.sh` | RSA-2048, SHA-256 | P-384, SHA-384; an existing CA is kept (the load balancer trusts it) and warned about, its leaf is reissued P-384 | Load balancer | No |
| Dashboard CA and leaf | `selfhost/cert-init.sh` | RSA-2048 | P-384, SHA-384; existing CA kept and warned about, leaf reissued | Browsers | No |
| Backend, PostgreSQL and monitoring service pairs | `selfhost/cert-init.sh` | RSA-2048 | P-384; a pair below RSA-3072/P-384 is replaced on the next start | Caddy, libpq, pgjdbc, browsers (Grafana) | Mostly |
| Operator-supplied certificates (`cert.pem`, `internal-cert.pem`, `dashboard-cert.pem`) | operator | issuer's choice | kept; cert-init warns below RSA-3072/P-384 | Browsers, load balancer | No |
| Local-HTTPS public leaf | `selfhost/Caddyfile.split.local` | Caddy internal CA, P-256 | leaf P-384 (`key_type p384`); Caddy's root stays P-256 because enrolled phones pin it | Phones | No |
| CI smoke PKI | `scripts/local-ci.sh` | RSA-2048 | P-384 | Test clients | Yes |
| docker/Hetzner PostgreSQL keys | `docker/init-postgres-ssl.sh`, `docker/hetzner/generate-postgres-tls.sh`, `docker/init-ssl.sh` | RSA-4096, RSA-3072 | unchanged (at or above RSA-3072) | Backend, tools | Yes |
| Dashboard session tokens | `chronicle-server` `ConfiguredUserListingService`, `ChronicleServerSecurityPod` | HS256, or RS256 with a local RSA key and a public JWKS endpoint | HS512 with a key of 64 bytes or more; a shorter key from 2026.12.7 or earlier signs HS256 until `./chronicle rotate-secret jwt` writes a 128-character key; the RS256 mode and `/.well-known/jwks.json` are removed; with `JWT_ALGORITHM=RS256` still set the backend signs with HMAC, warns, and RS256 sessions sign in again (the self-host bundle never passed the setting) | The server that issued it | Yes |
| Keycloak realm keys | `docker/keycloak/realm-chronicle.json.template`, `k8s/base/keycloak/realm-chronicle.json.template` | Keycloak defaults: RSA-2048 RS256, RSA-OAEP-2048, HS512, AES-128 | RSA-4096 RS256, HS512 64 bytes, AES-256; no RSA-OAEP key | Chronicle server via JWKS | Yes, but Keycloak 26.7.3 signs only classical algorithms |
| An institution's SAML identity provider | the institution | its key (commonly RSA with SHA-256) | unchanged | Keycloak | No |
| Release manifests | `selfhost/release-signing.pub`, `selfhost/release-signing-slh-dsa.pub` | Ed25519 and SLH-DSA-SHAKE-256s | unchanged; SLH-DSA is post-quantum | `./chronicle update` | Yes |
| Image signatures (cosign) | `selfhost/image-signing.pub` | ECDSA P-256 | unchanged; the image digests are also pinned in the SLH-DSA-signed manifest | `./chronicle update`, anyone with cosign | Yes |
| Android app signing | Play upload key, outside the repository | Google Play App Signing | unchanged; Android verifies | Android | No |
| iOS app signing | Apple | Apple's | unchanged | iOS | No |
| RKE2 cluster CAs | `deploy/ansible` (RKE2 generates them) | ECDSA P-256 | unchanged; RKE2 owns them | Kubernetes components | No |
| Twilio webhook signatures | Twilio | HMAC-SHA1 | Twilio's scheme | Server | No |
| PostgreSQL TDE (`pg_tde.cipher`) | `selfhost/docker-compose.yml`, docker, Hetzner, k8s | AES-128 | AES-256 for keys created from now on; existing keys keep AES-128 until rotated | PostgreSQL | Yes |

## Load balancer settings

When a load balancer terminates TLS in front of Chronicle (the behind-proxy mode), the hop from
phones and browsers to it is its operator's to configure, and so is its side of the hop to the
pool listener. For F5 BIG-IP:

Phone and browser side (client SSL profile of the virtual server):

1. BIG-IP 17.5.1 or later, which adds X25519MLKEM768 as a DH group.
2. Enable TLS 1.3 on the client SSL profile: TLS 1.3 is disabled by default ("No TLSv1.3" in the
   profile's options); clear it.
3. A cipher rule whose DH groups list X25519MLKEM768 first, then X25519 and P-384, in a cipher
   group the client SSL profile uses.
4. At the next certificate renewal, a P-384 or RSA-3072 key. Chrome and Edge stop trusting
   P-256 CA keys from 15 March 2027, so the issuing chain matters too.

Load balancer to pool listener (server SSL profile of the pool):

1. Enable TLS 1.3 on the server SSL profile (also off by default).
2. A cipher rule with X25519MLKEM768 as a DH group in the server SSL profile's cipher group. On
   21.1 or later, P384rMLKEM1024 (SecP384r1MLKEM1024) is also accepted by the pool listener.
3. Trust the stack's `tls/internal-ca.crt` as the pool's CA. After replacing an RSA-2048 CA
   (selfhost/docs/SECRET-ROTATION.md, Pool listener CA) it is a P-384 CA.

Until the server SSL profile speaks TLS 1.3, the pool listener must accept TLS 1.2:
`POOL_LISTENER_MIN_TLS=tls1.2` in `.env`. An update from 2026.12.7 or earlier behind a load
balancer writes that setting itself, and config-guard warns about it at every start. Once the
load balancer speaks TLS 1.3 to the pool, set `POOL_LISTENER_MIN_TLS=tls1.3` and run
`./chronicle up`. The pool listener then refuses anything but TLS 1.3 and negotiates
X25519MLKEM768 with the load balancer.

## What still uses RSA or elliptic curves, and why

- **Keycloak token signing, RS256 with RSA-4096.** Keycloak 26.7.3, the pinned version, has no
  ML-DSA key provider. ML-DSA signing for tokens (RFC 9964 defines ML-DSA for JOSE) is targeted
  at Keycloak 27.0. Existing realms keep the RSA-2048 key Keycloak generated; add an
  `rsa-generated` key provider with `keySize` 4096 and a higher priority in the admin console,
  then disable the old key once its tokens have expired.
- **An institution's SAML identity provider and its load balancer's certificate**: the institution's keys.
- **Certificates browsers and load balancers verify** (dashboard, Grafana, pool listener, public
  site): P-384. Browsers, JSSE and BIG-IP do not verify ML-DSA certificates, so ML-DSA is not
  possible on these yet. The backend's own certificate is verified only by Caddy, but the JVM
  that serves it (JDK 25.0.5) cannot present an ML-DSA certificate in TLS, so it is P-384 too.
- **CAs from 2026.12.7 or earlier (RSA-2048)**: kept, because the load balancer or researcher
  machines trust them; cert-init warns at every start until they are replaced.
- **Caddy's local-HTTPS root (P-256)**: Caddy generates it and enrolled phones pin it.
- **Image signatures (ECDSA P-256)**: cosign's key; the SLH-DSA release signature covers the same
  digests.
- **Android and iOS code signing, RKE2 cluster CAs, Twilio's HMAC-SHA1**: owned by Google, Apple,
  RKE2 and Twilio.
- **X25519 fallback** on listeners that phones, browsers and load balancers reach, and the
  classical groups the Android app offers: clients and load balancers without a hybrid still connect.
