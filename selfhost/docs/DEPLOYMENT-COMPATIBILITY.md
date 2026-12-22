# Supported deployment combinations

**In-place updates start at 2026.12.20.** Verify the encrypted backup and
follow [upgrade and rollback](UPGRADE-ROLLBACK.md). For earlier versions,
preserve the original installation and its backups. Start a new project
with an independent state directory and empty data and keyring volumes.
This release cannot import backups from those versions.

## Components and status

| Component or family | Status in the self-host release | Meaning |
|---|---|---|
| Base PostgreSQL, backend, prebuilt dashboard, and Caddy | **Supported** | Digest-pinned, source-free base stack. |
| `mode-behind-proxy-internal.yml` | **Supported production mode** | An upstream proxy terminates TLS; mobile traffic is public and researcher routes use a private HTTPS listener. |
| `mode-own-tls-internal.yml` | **Supported production mode** | Caddy uses the supplied certificate; mobile traffic is public and researcher routes use a private HTTPS listener. |
| `mode-local-https.yml` | **Supported trial mode** | Caddy's private CA is for operator-owned test devices on one LAN, never study participants. |
| `backups.yml` | **Supported** | Required in every PostgreSQL 19 deployment. |
| `monitoring.yml` | **Supported optional overlay** | cAdvisor, VictoriaMetrics, VictoriaLogs, Fluent Bit, operational probes, and private Grafana. It is not required by the base stack and is rendered with every row below; rendering does not establish runtime acceptance. |

The supported release has no public researcher dashboard. Its dashboard password login requires explicit password entry against the setup bcrypt hash.
It mints a single admin session without an MFA claim, so it is accepted only with an internal mode,
`TESTING_LOGIN_ENABLED=false`, and `REQUIRE_MFA=false`. If no login method is configured,
startup fails instead of producing an apparently healthy but unusable dashboard.

## Researcher API keys on the public listener

The public listener forwards only the study-scoped read-only download routes accepted by
the backend researcher API-key table: Time Use Diary `/data` and `/participants/data`, and
survey questionnaire `/data`. These requests must use `X-Api-Key`; public bearer tokens and
browser cookies do not pass this boundary. The Caddy route is only an exposure filter: the
backend still validates the key, its READ_ONLY scope, the study, and the creator's current
access. Treat an API key as a bearer credential, keep it out of URLs and logs, and grant it
only the studies and lifetime its integration needs. The researcher dashboard and its other
API routes remain on the internal listener.

## Declared profiles

Test each profile with and without `overlays/monitoring.yml`. The six encrypted startup cases and eight unencrypted refusal cases
must complete the [VM acceptance procedures](../../tests/deployment/selfhost-platform.md)
for the release; the combination guard provides rendering evidence only.

| Profile ID | Mode overlay | `ENABLE_ENCRYPTION` | Backups overlay | Intended use |
|---|---|---:|---:|---|
| `proxy-encrypted` | `mode-behind-proxy-internal.yml` | `true` | required | Recommended production configuration. |
| `proxy-plain` | `mode-behind-proxy-internal.yml` | `false` | required | Refused before initialization on PostgreSQL 19. |
| `tls-encrypted` | `mode-own-tls-internal.yml` | `true` | required | Production with an operator-supplied certificate and TDE. |
| `tls-plain` | `mode-own-tls-internal.yml` | `false` | required | Refused before initialization on PostgreSQL 19. |
| `trial-encrypted` | `mode-local-https.yml` | `true` | required | LAN trial that exercises the production TDE and recovery path. |
| `trial-plain-backed-up` | `mode-local-https.yml` | `false` | present | Refused before initialization on PostgreSQL 19. |
| `trial-plain-no-backup` | `mode-local-https.yml` | `false` | absent | Refused before initialization on PostgreSQL 19. |

Use `ENABLE_ENCRYPTION=true` in every mode. Keep host storage encrypted as well.

## Container network and client IPs

The base Compose file creates four fixed-subnet networks (docs/NETWORK-EGRESS.md):

- the edge bridge on `CHRONICLE_SUBNET` (default `172.28.0.0/16`), which carries only the web
  proxy's published ports;
- three internal networks cut from `CHRONICLE_CORE_PREFIX.0/24`: `core` carries web and the
  backend, `ingress` the published ports' path into web, and `database` PostgreSQL, the backend
  and backups. Web holds `CHRONICLE_CORE_PREFIX.2`, outside the range Docker hands
  out, and the backend's `CHRONICLE_TRUSTED_PROXY_CIDRS` is that one address; Compose derives
  both from the prefix, so no other container can claim a forwarded client address. The startup
  guard accepts only a private /24 prefix, and `./chronicle verify` fails when the running core
  network or web's address on it differs from `.env` (`./chronicle up` recreates them).

`setup` chooses a free `CHRONICLE_CORE_PREFIX` and writes it to `.env`.
Compose refuses to start without it. `up` and `setup` warn when either
range overlaps a host route, a VPN, or another
project's Docker network (this deployment's own networks are recognised by their Compose
labels and are never reported). Docker refuses to create a network over another Docker
network, and containers cannot reach hosts behind an overlapping route, so set
`CHRONICLE_SUBNET` in `.env` to an unused RFC1918 subnet such as `192.168.240.0/24`, or
`CHRONICLE_CORE_PREFIX` to the first three octets of a free private /24.

Caddy separately trusts upstream load balancers through `CADDY_TRUSTED_PROXIES`, a
space-separated list of explicit CIDRs. Only a loopback proxy listener defaults to the Compose
gateway. Direct TLS listeners trust loopback only. A remote F5 must use explicit SNAT source
ranges; client XFF is optional.
All split modes process the forwarded chain
from right to left, so a forged leading X-Forwarded-For value does not replace the nearest
untrusted client address. Direct clients continue to use their socket address, regardless of
an X-Forwarded-For header they send themselves.

## Rejected combinations

The startup guard rejects these before any dependent service starts:

- no mode overlay, more than one mode overlay, or an unknown mode/exposure pair;
- either production mode without `overlays/backups.yml`;
- any encrypted mode without `overlays/backups.yml`;
- a public dashboard without a separately reviewed authentication overlay;
- the built-in login on a public dashboard;
- no dashboard login method at all;
- the built-in login with `REQUIRE_MFA=true`, or a public dashboard with MFA disabled;
- placeholder, missing, or undersized credentials;
- non-boolean values for the boolean controls;
- monitoring with a default/short Grafana password or wildcard Grafana bind;
- own-TLS mode without nonempty `tls/cert.pem` and `tls/key.pem`.

## Select a profile

The default encrypted/proxied profile is already in `.env.example`:

```ini
ENABLE_ENCRYPTION=true
COMPOSE_FILE=docker-compose.yml:overlays/mode-behind-proxy-internal.yml:overlays/backups.yml
```

Append monitoring without changing anything else:

```ini
COMPOSE_FILE=docker-compose.yml:overlays/mode-behind-proxy-internal.yml:overlays/backups.yml:overlays/monitoring.yml
```

Keep `overlays/backups.yml` for local trials too. On a fresh installation,
run `./chronicle passwords setup` to register both recovery passwords.
Preserve the generated backup and storage overlays when editing `COMPOSE_FILE`.

After editing `.env`, run `./chronicle check`; after startup, run
`./chronicle verify --dashboard-password` and supply the password on the prompt or stdin.

## Researcher session idle timeout

The backend expires researcher sessions after a bounded idle interval. Set
`CHRONICLE_SESSION_IDLE_MINUTES` in `.env` to a decimal integer from `1` through `120`;
the public example and Compose default are `15` minutes. The startup guard rejects a
malformed or out-of-range value before dependent services start.

Public TLS modes accept publicly delegated DNS names and globally routable IP addresses.
The setup wizard and `guard-config.sh` both reject reserved or private-use suffixes including
`.corp`, `.home`, `.mail`, `.internal`, `.home.arpa`, `.lan`, and `.local`. The `local-https`
trial remains available for a private LAN address; it does not require a public DNS suffix.

## Server and app versions

The dashboard is the frontend image of the same release; it is never mixed across releases.

| Server release | Android app | Dashboard | Install path |
|---|---|---|---|
| Separated data types | Minimum versionCode **106**, versionName `2026.12.20-internal.open.1`. The Play **internal** track is for testing. The server offers build **107** at `/download-app`. | The frontend image of the same release | In-place updates from 2026.12.20 and later. Earlier versions need a fresh PostgreSQL 19 installation. |

Android enrollment requires build **106** or newer. The server rejects earlier
builds before consuming the invitation.
Builds through 104 lack the separate upload paths for the new data types.
Keep older phones on their original server until their pending uploads are safe.
Build 102 can delete accepted records before the server has verified a backup.

Before enrolling anyone, [check the file your server offers](../README.md#check-the-android-file-your-server-offers).
Send participants to `https://your-server/download-app` on your own domain.
They do not need to join a Play testing track to use that download.

Android and iPhone currently require server `2026.12.20` or later. This is the
provisional minimum for the separated data types. Before distribution, check
that the minimum named by each app is a published release that accepts its
uploads. Keep the iPhone research profile separate from the App Store build.

For uploads that request row receipts with `X-Chronicle-Row-Receipt: 1`,
the phone keeps the batch queued if it receives only a count, a partial reply
or no backup acceptance mark. Preserve the app's data and check that the
proxy forwards Chronicle headers in both directions.

The approved download is Android build **107** (`2026.12.20-internal.open.2`).
The enrollment minimum remains build **106**.

| Value to check | SHA-256 |
|---|---|
| Universal APK file | `7a7b4c7bfe1da00cdc23ca810e16a3419147aa3c90dcb812b016f2f6aaf10fad` |
| Play signing certificate | `553861c98672fe2cb43bad3e806a8c3136a356f4faf93003729ac8c13ce93b90` |

Verify both values before sharing the download link. See
[Check the Android file your server offers](../README.md#check-the-android-file-your-server-offers).

For studies that require a phone copy until backup confirmation, keep
enrollment closed until a compatible signed build has demonstrated that
behavior. Keep the installed app and its data if an update fails. See
[mobile installation](../README.md#mobile-apps) and
[recovery from a fresh installation's backups](BACKUP-RESTORE.md).

Internal installs always use `TESTING_LOGIN_ENABLED=false` and `REQUIRE_MFA=false`.
Run `./chronicle setup` to configure the dashboard hash. Caddy retains network isolation and
pre-auth limits; researcher data requires the app session. Sign-out and idle lock require
password entry again, without a second Caddy Basic password prompt.
