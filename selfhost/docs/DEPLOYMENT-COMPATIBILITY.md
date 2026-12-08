# Supported deployment combinations

Install fresh with the reset baseline. Pre-reset releases, databases, app installs, and
backups cannot cross this reset. Starting with this release, `./chronicle update`
upgrades supported installations in place and preserves their data. A combination
is supported only when it appears below.

## Components and status

| Component or family | Status in the self-host release | Meaning |
|---|---|---|
| Base PostgreSQL, backend, prebuilt dashboard, and Caddy | **Supported** | Digest-pinned, source-free base stack. |
| `mode-behind-proxy-internal.yml` | **Supported production mode** | An upstream proxy terminates TLS; mobile traffic is public and researcher routes use a private HTTPS listener. |
| `mode-own-tls-internal.yml` | **Supported production mode** | Caddy uses the supplied certificate; mobile traffic is public and researcher routes use a private HTTPS listener. |
| `mode-local-https.yml` | **Supported trial mode** | Caddy's private CA is for operator-owned test devices on one LAN, never study participants. |
| `backups.yml` | **Supported** | Required in both production modes and whenever TDE encryption is enabled. Optional only for an unencrypted local trial. |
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

Each profile is declared with or without `overlays/monitoring.yml`. All 14 runtime cases
must complete the [VM acceptance procedures](../../tests/deployment/selfhost-platform.md)
for the release; the combination guard provides rendering evidence only.

| Profile ID | Mode overlay | `ENABLE_ENCRYPTION` | Backups overlay | Intended use |
|---|---|---:|---:|---|
| `proxy-encrypted` | `mode-behind-proxy-internal.yml` | `true` | required | Recommended production configuration. |
| `proxy-plain` | `mode-behind-proxy-internal.yml` | `false` | required | Production only when the host/storage layer supplies approved encryption at rest. |
| `tls-encrypted` | `mode-own-tls-internal.yml` | `true` | required | Production with an operator-supplied certificate and TDE. |
| `tls-plain` | `mode-own-tls-internal.yml` | `false` | required | Production with an operator-supplied certificate and approved host/storage encryption. |
| `trial-encrypted` | `mode-local-https.yml` | `true` | required | LAN trial that exercises the production TDE and recovery path. |
| `trial-plain-backed-up` | `mode-local-https.yml` | `false` | present | LAN trial without TDE, retaining scheduled logical dumps. |
| `trial-plain-no-backup` | `mode-local-https.yml` | `false` | absent | Disposable LAN evaluation only; Docker volumes still persist, but there is no recovery copy. |

`ENABLE_ENCRYPTION=false` disables database-level TDE; it does not prove that the host disk
is encrypted.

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

`setup` and `update` choose a free `CHRONICLE_CORE_PREFIX` themselves and write it to `.env`;
Compose refuses to start without it. `up`, `setup` and
`update` warn, and never stop, when either range overlaps a host route, a VPN, or another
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

For a production mode, do not remove `overlays/backups.yml`. For a disposable unencrypted
trial, use exactly:

```ini
ENABLE_ENCRYPTION=false
COMPOSE_FILE=docker-compose.yml:overlays/mode-local-https.yml
```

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
| Android usage identity V2 (this release) | Minimum versionCode **101**, versionName `2026.12.5-internal.open.5`, Play **internal** track. Usage uploads require a build that sends device-scoped usage identity V2. | The frontend image of the same release | `./chronicle update` in place from a supported post-reset release |
| Reset baseline (first release after 2026.10.9) through 2026.12.7 | Minimum versionCode **80**, versionName `2026.10.31-internal.open.1`, Play **internal** track. Use a build with the legacy usage upload contract. | The frontend image of the same release | Fresh install from 2026.10.9 or earlier and enroll every phone again. Upgrade in place between post-reset releases. |
| 2026.10.9 and earlier | The pre-reset builds of that release | The frontend image of the same release | No upgrade path to the reset baseline: fresh install, and pre-reset backups do not restore |

Update the server before distributing a build that sends usage identity V2, then update the enrolled
phones in the same rollout. The upgraded server requires V2 for new usage uploads from those phones.
Build 101 keeps its V2 usage rows queued when the older server rejects the request body. After upgrading
the server, confirm the existing queue drains from the same enrollment.

Use the app and server shipped with the reset baseline together. Restore backups into the
same or a newer post-reset release. A newer backup cannot restore into an older release.
See [upgrade and rollback](UPGRADE-ROLLBACK.md).

Internal installs always use `TESTING_LOGIN_ENABLED=false` and `REQUIRE_MFA=false`.
Run `./chronicle setup` to configure the dashboard hash. Caddy retains network isolation and
pre-auth limits; researcher data requires the app session. Sign-out and idle lock require
password entry again, without a second Caddy Basic password prompt.
