# Licenses of shipped components

The self-host scripts and configuration in this repository are under the GNU General Public
License v3.0 (`LICENSE`), the same license as the Chronicle submodules. Root files contributed
upstream by OpenLattice (methodic-labs) were published under the Apache License 2.0, which permits
their inclusion in a GPL-3.0 work. The container images a deployment runs carry their own licenses.

## Chronicle images

| Image | License | Source |
|---|---|---|
| `ghcr.io/uzaira0/chronicle-backend` | GPL-3.0 | https://github.com/uzaira0/chronicle-server |
| `ghcr.io/uzaira0/chronicle-selfhost-frontend` | GPL-3.0 | https://github.com/uzaira0/chronicle-web |
| `ghcr.io/uzaira0/chronicle-selfhost-caddy` | Apache-2.0 (Caddy and caddy-ratelimit); its Go module dependencies carry their own licenses (Apache-2.0, BSD and MIT), shipped in the image under `/usr/share/licenses/caddy-modules` | https://github.com/caddyserver/caddy and https://github.com/mholt/caddy-ratelimit, built by `selfhost/Dockerfile.caddy` |
| `ghcr.io/uzaira0/chronicle-selfhost-grafana` (monitoring overlay) | AGPL-3.0 (Grafana; server rebuilt from the 13.2.5 tag with go-jose 4.1.8, x/net 0.64.0 and klauspost/compress 1.20.5, and only the bundled Prometheus datasource kept) plus the Apache-2.0 victoriametrics-logs-datasource plugin 0.35.0 added at `/opt/chronicle-plugins` (its LICENSE ships beside it) | https://github.com/grafana/grafana (13.2.5) and https://github.com/VictoriaMetrics/victorialogs-datasource (v0.35.0), built by `selfhost/Dockerfile.grafana` |

Each Chronicle image is built from the commit recorded in `release-manifest.json` as
`public_revision`: a commit of https://github.com/uzaira0/chronicle-platform (the release tag points at
it) whose submodules pin the exact `chronicle-server` and `chronicle-web` source.

## Third-party images

Pulled unmodified by digest from their publishers. Licenses are the upstream projects'.

`ghcr.io/uzaira0/chronicle-selfhost-backup` (backups overlay) is built by this project from
https://github.com/prodrigestivill/docker-postgres-backup-local (MIT, commit d00896ab, scripts
vendored in `selfhost/backup-image/` and modified: `backup.sh` restore-checks each dump before it
publishes the daily/weekly/monthly links, keeps the newest verified dump out of rotation and
records a success marker; `env.sh` refuses non-numeric `BACKUP_KEEP_*`; `init.sh` clears the
success marker; `selfcheck.sh` and `selfcheck.py` are Chronicle additions) with go-cron (MIT) and
Debian run-parts (GPL-2.0, source:
https://deb.debian.org/debian/pool/main/d/debianutils/) on the pinned Percona image; licenses ship in
the image under /usr/share/doc.

`ghcr.io/uzaira0/chronicle-selfhost-postgres` (database and one-shot services) is built by this
project from the pinned Percona Distribution for PostgreSQL image (https://github.com/percona/postgres)
with unused packages removed.

`ghcr.io/uzaira0/chronicle-selfhost-fluentbit` (monitoring overlay) is the pinned Fluent Bit image
(Apache-2.0, https://github.com/fluent/fluent-bit) with a non-root default user and Debian's security
builds of libgssapi-krb5-2, libk5crypto3, libkrb5-3 and libkrb5support0 (MIT Kerberos license, including
BSD-2-Clause, BSD-3-Clause, MIT, ISC and OpenLDAP terms) in place of the shipped ones.

| Image | Used by | Upstream |
|---|---|---|
| `victoriametrics/victoria-metrics`, `victoriametrics/victoria-logs` | monitoring overlay | https://github.com/VictoriaMetrics/VictoriaMetrics |
| `ghcr.io/google/cadvisor` | monitoring overlay | https://github.com/google/cadvisor |
| `tecnativa/docker-socket-proxy` | monitoring overlay | https://github.com/Tecnativa/docker-socket-proxy |

## Dashboard design assets

| Component | Author | License | Source |
|---|---|---|---|
| Equal (`@eqds/tokens`, `@eqds/css`, `@eqds/react`, `@eqds/icons`) | Uzair Alam (project owner) | MIT | `chronicle-web/vendor/equal/`; provenance and LICENSE included there; private owner source, no upstream URL |

The bundled Atkinson Hyperlegible and IBM Plex Mono fonts retain their SIL OFL 1.1 licenses.

The self-host updater includes SLH-DSA 0.2.5 (LGPL-3.0-or-later) for offline
signature verification. The unmodified Python wheel includes the library's
source, COPYING and COPYING.LESSER. The adjacent requirements.txt records the
PyPI digest. [Upstream source and release history](https://github.com/colinxu2020/slhdsa)
