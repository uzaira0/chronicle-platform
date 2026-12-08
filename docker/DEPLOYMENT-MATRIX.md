# Chronicle Deployment Matrix

Use this matrix to choose the correct Docker Compose entrypoint. The compose files are not interchangeable.

| Scenario | Primary compose file(s) | When to use it | Notes |
|----------|-------------------------|----------------|-------|
| Local legacy all-in-one dev stack | `docker-compose.yml` | Quick local stack with bundled nginx | Uses the older local nginx flow documented in [README.md](README.md). |
| Source-checkout Traefik stack | `docker-compose.traefik.yml` | Developer-only stack built from this checkout behind an existing Traefik network | Its Chronicle image tags are local build outputs, not release pulls. The digest-pinned Traefik deployment uses `scripts/deploy.sh` with the production overlay; a study operator's install uses `selfhost/` ([DEPLOYMENT.md](DEPLOYMENT.md)). |
| Legacy standalone reverse proxy | `docker-compose.prod.yml` with `--profile legacy-standalone` | Historical nginx-based stack only; not the active production path | Prefer `docker-compose.traefik.yml` plus `docker-compose.production.yml` through `scripts/deploy.sh`. Every route migrates with the backend image's owner command (the `migrate` service) while the backend is stopped; `scripts/flyway-migrate.sh` only reports `info` and `validate`. |
| Monitoring/event overlays | Base compose + `docker-compose.loki.yml` or `docker-compose.opensearch.yml` or `docker-compose.kafka.yml` | Add SIEM, log search, or event-streaming components to an existing deployment | Do not treat these as standalone entrypoints. Kafka requires `KAFKA_CLUSTER_ID`, `KAFKA_USER`, and `KAFKA_PASSWORD` in an untracked env file. |
| Temporal workflows | Base compose + `docker-compose.temporal.yml` | Add durable workflow engine for notifications, upload pipelines, scheduled ops | Requires base PostgreSQL. Admin tools via `--profile tools`. |
| RHEL 9 dedicated server | `docker-compose.traefik.yml` + `docker-compose.production.yml` or `k8s/overlays/production` | Internal dedicated host migration | See [RHEL 9 and RKE2 provisioning](../deploy/ansible/README.md) for Kubernetes or [Traefik deployment](DEPLOYMENT.md) for Compose. Keep the full monitoring, SSO, and WAF stack off a 4-core/8 GB host. |

## Current Defaults

- The root [README.md](../README.md) assumes `docker-compose.traefik.yml`, which
  defines the CrowdSec WAF and router rate limits for the Traefik stack.
- The active web auth path uses `/chronicle/v3/auth/session` plus
  `/chronicle/v3/auth/testing-login` in test-friendly environments.
- `docker/chronicle-config.json` is only a manual-diagnostics artifact produced by
  `generate-jwt.sh`; it is not deployed by default and is not part of the active
  runtime contract.
- External-domain and SSO allowlists must now be configured explicitly; do not assume Auth0 defaults.

## Validation

```bash
docker compose -f docker/docker-compose.traefik.yml config -q
docker compose -f docker/docker-compose.yml config -q
docker compose -f docker/docker-compose.prod.yml --profile legacy-standalone config -q
docker compose -f docker/docker-compose.traefik.yml -f docker/docker-compose.temporal.yml config -q
```

## Immutable image inputs

Production Compose resolves the requested release tags once, records the resulting digests,
and runs the services by `repository@sha256:digest`; rollback uses the recorded digest too.
`scripts/deploy.sh` keeps, per Docker daemon and Compose project in
`${CHRONICLE_DEPLOY_STATE_ROOT:-/var/lib/chronicle/deploy-state}/<daemon id>/<project>/`, the last
deployment that passed every check (images, digests and the schema it ran on) apart from the
deploy in progress, and holds that folder's lock (`<project>.lock`, shared with
`docker/restore-chronicle.sh`) from its first schema read until it exits. Every checkout that
addresses the same daemon and project uses the same records and lock (`docker/deployment-state.sh`).

An installation upgraded from a `deploy.sh` that kept flat records in the checkout
(`.deploy-state/current-*`, up to f6fcad0d) has no record in that folder. Before its first deploy,
run `scripts/deploy.sh --adopt-legacy-records --environment <env>`: it adopts the flat `current-*`
record as the verified deployment only when the backend and frontend containers run exactly those
images and the deployment passes verification and the schema postconditions, on the schema it
reads then; `previous-*` becomes the rollback target when `previous-schema-state` names its schema.
When adoption refuses (the containers run other images, or a check fails), the next successful
deploy establishes the new verified baseline, and until then no rollback target or verified backup
exists for recovery by restore.
Before migrating it takes a backup with `docker/backup-chronicle.sh --full` and checks it with
`--verify`, for the deployment's own database. It restarts a stopped backend, or restores images
alone, only onto the schema those images were verified on. When a deploy fails after a migration
committed (or is interrupted, or fails a health check, the verification or a schema
postcondition), it stops the new backend, says whether Docker confirmed the stop, and prints the
schema version and the `docker/restore-chronicle.sh` command that restores that verified backup
with the verified images into the deployment's Compose project and database. Without a verified
deployment or backup it says that recovery by restore is unavailable and why. `--rollback`
refuses over a migrated database.
The Compose base file's locally built Chronicle images are for source-checkout development and
are not release inputs.

Optional Loki, Temporal, and OpenSearch overlays require one owner-approved digest per image
through their `*_IMAGE_DIGEST` variables. They keep their documented version tag and fail
Compose interpolation when a digest is missing. Never copy a digest from an unrelated image or
architecture.

For Kubernetes, supply `CHRONICLE_BACKEND_IMAGE_DIGEST`,
`CHRONICLE_FRONTEND_IMAGE_DIGEST`, and `CHRONICLE_KEYCLOAK_IMAGE_DIGEST` as 64-character
lowercase SHA-256 values, then render and apply the immutable manifest:

```bash
bash scripts/render-k8s-production.sh | kubectl apply -f -
```

The source Kustomize files contain nondeployable digest sentinels; use the renderer for every
production apply.
