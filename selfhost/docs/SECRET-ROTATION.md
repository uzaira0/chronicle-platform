# Secret Rotation and Interrupted-Operation Recovery

Run rotation commands from the `selfhost/` directory of the release that currently owns
the deployment. They update the existing mode-`0600` `.env`; they never accept a secret as
a command argument and never print a generated or chosen value.

```bash
(
  set -euo pipefail
  cd /absolute/path/to/chronicle-selfhost-<version>/selfhost
  chmod 600 .env
  ./chronicle rotate-secret --help
)
```

`--yes` skips the impact confirmation. It does not make a password appear in shell history:
the dashboard password is still read silently, and all other values are generated directly
into `.env`. Each service reconciliation has a bounded wait (300 seconds by default, set by
`SECRET_ROTATION_WAIT_TIMEOUT_SECONDS`).

Before the first rotation on a fresh installation, let the backend become healthy and run
`./chronicle verify`. Setup records generation dates (no credential values) in
`CHRONICLE_SECRET_GENERATED_AT` alongside the mode-0600 installation settings, and every
completed rotation writes a receipt under `operator-receipts/secret-rotations/`.
`./chronicle doctor` reports each secret's age in days from the newer of the two; the TDE key
uses its creation date until its first rotation. Doctor reports ages only: how old a secret
may get is your own policy.

Dashboard acceptance uses `DASHBOARD_BASE_URL` and the existing dashboard trust anchor,
with certificate verification and proxies bypassed. If a private management listener
deliberately excludes the operator host, a 403 retains the new credential and records
`dashboard_auth=operator_check_required`; complete sign-in from an allowed researcher
browser at the printed URL. A loopback listener returning 403 fails rotation, since that
would exclude the operator's SSH tunnel too. For recovery, use a reviewed backup from the same or an older post-reset release;
see [backup and restore](BACKUP-RESTORE.md).

## What each command changes

| Command | Effect | Expected interruption |
|---|---|---|
| `./chronicle rotate-secret dashboard` | Reads a new password twice, hashes it in the digest-pinned Caddy image over stdin, recreates `backend` and `web`, ends every dashboard session issued before the change, and proves the password opens the internal dashboard. Only the bcrypt hash is stored. | Every researcher signs in again with the new password. |
| `./chronicle rotate-secret jwt` | Generates a 256-bit signing value and recreates `backend`; retains the previous key for one `DASHBOARD_SESSION_MINUTES` window, including sessions without a key ID. | Existing sessions keep their own expiry. Another routine rotation waits until this overlap ends. |
| `./chronicle rotate-secret jwt --revoke-sessions` | Replaces the signing key and removes the previous key and its overlap. Use after a signing-key or `.env` leak. | All researcher sessions must sign in again. |
| `./chronicle rotate-secret internal-web` | Generates the Caddy-to-backend credential and recreates `backend` and `web` together. | API/dashboard requests may briefly retry. |
| `./chronicle rotate-secret reviewer` | Generates or rotates the reusable Play Console reviewer credential, enables its exact study-scoped route, and recreates `backend`. | The previous Console value immediately receives `401`; update Play Console in the same window. |
| `./chronicle rotate-secret metrics` | Generates the backend metrics credential. With `overlays/monitoring.yml`, refreshes its scraper secret and config, recreates `backend` and VictoriaMetrics, then verifies the backend target is up. | Update separately configured scrapers from the protected `.env`. |
| `./chronicle rotate-secret postgres` | Saves a generated password in `.env`, changes the PostgreSQL owner password over stdin, then refreshes the credential files and checks the dependent services. | PostgreSQL stays running. Other services may restart and briefly interrupt access. |
| `./chronicle rotate-secret postgres-app` | Rotates the independent `chronicle_app` login through the owner connection and recreates the backend. The owner credential and backup/restore connections retain their current password. | Brief backend restart; failed rotation restores the previous app credential and supports the same interrupted-operation recovery. |
| `./chronicle rotate-secret grafana` | Uses Grafana's authenticated password API, recreates Grafana, and verifies the new login. | Grafana only; requires `overlays/monitoring.yml`. The generated value remains only in `.env`. |
| `./chronicle rotate-secret tde` | Verifies an encrypted recovery set before rotation, activates a timestamped pg_tde principal key online, verifies all public tables remain encrypted, and atomically refreshes the backed-up keyring. | No PostgreSQL restart; requires encryption and the backups overlay. |

Rotation and recovery refresh the saved credential setup containers before
starting their consumers. This keeps the next scheduled repair from restoring
retired credentials. After rotating metrics, check that the backend scrape
target stays up through the next scheduled repair.

After any rotation, run:

```bash
./chronicle verify
# Internal-dashboard deployments can also prove the chosen password without shell history:
./chronicle verify --dashboard-password
```

Routine JWT rotation writes `JWT_SECRET_PREVIOUS_EXPIRES_AT` as absolute Unix seconds.
The running verifier checks it on every request; an expired key stays disabled across
restarts. Its protected value can remain in `.env` until the next rotation or be removed
with its expiry in a trusted editor after the overlap. Never copy either signing value
into a log, terminal output, or support ticket.

For Grafana, open `.env` only in a trusted local editor and move the new password directly
to the password manager used by the operators. Do not use `cat .env`, paste the value into a
chat, or put it in a command line.

The same rule applies to `CHRONICLE_REVIEWER_ACCESS_SECRET`: copy it from a trusted editor
directly into Play Console. It is deliberately not printed by the rotation command. Set the
synthetic study UUID and non-PII participant ID first; the command refuses to generate or
enable the credential without both, and it queries the live database to require an active
study plus a synthetic participant in `ENROLLED` state. Run
`./chronicle doctor` first and require the `reviewer-scope` check to be `ok`. Rotation
invalidates the previous reusable value
immediately and does not broaden it beyond the exact reviewer bootstrap endpoint.

## Dashboard CA

`tls/dashboard-ca.key` signs the dashboard listener's certificate `tls/dashboard-cert.pem`,
and researcher machines trust `tls/dashboard-ca.crt`. The CA carries a critical name
constraint listing exactly the dashboard's names (`localhost`, `127.0.0.1`, `::1`, plus
`INTERNAL_BIND`, `INTERNAL_CERT_SANS` and the `DASHBOARD_BASE_URL` host) and `pathlen:0`, so
it cannot vouch for any other site. Nothing else trusts it, so when those names change
cert-init replaces the CA and its leaf on the next `./chronicle up`, `update` or `setup`, and
keeps the old pair as `dashboard-ca.{crt,key}.replaced`; trust the new CA on researcher
machines. After a suspected key exposure, replace it the way the recipe below replaces the pool
listener CA, with `dashboard-ca.crt`, `dashboard-ca.key`, `dashboard-cert.pem` and
`dashboard-key.pem` as the four files. An operator-supplied `dashboard-cert.pem` is not signed
by this CA; renew it with its issuer.

After 2026.12.7 cert-init generates every CA and certificate with a P-384 key signed with
SHA-384. A dashboard CA from 2026.12.7 or earlier is RSA-2048; cert-init keeps it (researcher
machines trust it) and prints a warning at every start until it is replaced as above. The
leaf it signs is reissued as P-384 on the next start under the same CA, so nothing has to be
trusted again for that.

## Pool listener CA

`tls/internal-ca.key` signs `tls/internal-cert.pem`, which the pool listener serves when
`POOL_LISTENER_TLS=true`; the load balancer trusts `tls/internal-ca.crt`. Through 2026.12.3 the
same pair also served the dashboard. No `rotate-secret` command covers it. cert-init creates
this CA only when both `tls/internal-ca.crt` and `tls/internal-ca.key` are absent, never
replaces it on its own, and refuses to start once it is within 30 days of expiry. To replace
it after a suspected key exposure, or before that refusal:

Run from the active release's `selfhost/` directory. Resolve the mounted state directory
through the launcher; updates can leave it outside this release:

```bash
(
  set -euo pipefail
  state_dir="$(bash -c 'source ./chronicle; need_env; printf "%s" "$STATE_ROOT"')" || exit 1
  TLS_DIR="$state_dir/tls"
  ca_archive="$(mktemp -d "$TLS_DIR/retired-pool-ca.XXXXXX")" || exit 1
  ./chronicle compose stop web || exit 1
  mv -- "$TLS_DIR/internal-ca.crt" "$TLS_DIR/internal-ca.key" \
    "$TLS_DIR/internal-cert.pem" "$TLS_DIR/internal-key.pem" "$ca_archive/" || exit 1
  ./chronicle up || exit 1
)
```

The archive directory is mode `0700` inside `tls/`, which the startup readability check
leaves owner-only. Destroy the old key when your incident procedure allows; nothing deletes
it for you. cert-init issues a new CA and a leaf with the same SANs.
Resolve the state directory again as above for subsequent commands (the block's variables
are local to its subshell). With `POOL_LISTENER_TLS=true`, replace the CA the load balancer
trusts with `$TLS_DIR/internal-ca.crt` and remove trust in the old one there. Then run
`./chronicle verify`.

An operator-supplied `internal-cert.pem` is not signed by this CA; renew it with its issuer.

A pool listener CA from 2026.12.7 or earlier is RSA-2048. cert-init keeps it, because the
load balancer trusts it, reissues the leaf as P-384 under it on the next start, and warns at
every start until the CA is replaced with the recipe above, which issues a P-384 CA. Schedule
that with whoever runs the load balancer: the new `internal-ca.crt` has to be trusted there
before the pool comes back (docs/POST-QUANTUM-CRYPTO.md has the BIG-IP settings for this hop).

## TDE-specific recovery facts

For a fresh PG19 installation the rotation receipt identifies the encrypted
restic snapshot taken before rotation. The launcher verifies the new
keyring copy against the live digest after activation.

The scheduled and pre-rotation backups hold a shared PostgreSQL advisory
lock on `(83411, 0)` while building and verifying the recovery set. Partition
maintenance and principal key changes require the exclusive lock. If a
backup blocks rotation, wait for it to finish before retrying. If the
launcher reports an interrupted operation, follow the recovery instructions
below before starting another rotation.

For installations using the older SQL dump engine, the pre-rotation dump is written under:

```text
${CHRONICLE_STATE_DIR}/backups/secret-rotation/
```

It is ordinary compressed SQL and therefore as sensitive as the database. The completion
receipt records its path and SHA-256, not its contents. Rotation also runs the existing
`db-init` keyring-copy path after activating the key; that copy is atomic, byte-compared,
mode `0600`, and stored at `backups/keyring/chronicle-keyring.per`. Future `db-init` runs
preserve whichever principal key the database already reports as active instead of silently
returning to the bootstrap key.

Keep the whole `backups/` tree off-box as described in [BACKUP-RESTORE.md](BACKUP-RESTORE.md).
A valid SQL dump remains recoverable without pg_tde even if every keyring copy is lost.

## Automatic rollback

Before changing anything, the command creates this private transaction directory under the
resolved state directory:

```text
${CHRONICLE_STATE_DIR}/.chronicle-secret-rotation/
```

It contains the previous `.env` and non-secret operation metadata. PostgreSQL, Grafana, and
TDE rotations also know how to reverse the corresponding live external change. An ordinary
command failure triggers rollback automatically, reapplies the previous service
configuration, and removes the transaction only after rollback succeeds.

Do not run restore and rotation at the same time. Each command refuses the
other operation locks and rechecks after acquiring its own lock, closing the concurrent
start race. A completed operation writes a private, secret-free JSON receipt under:

```text
${CHRONICLE_STATE_DIR}/operator-receipts/secret-rotations/
```

The receipt records the release, operation, completion time, and verification result. It
does not contain old/new passwords, hashes, JWT/HMAC values, or keyring bytes.

## Recover after a host crash or `kill -9`

A hard interruption can prevent the EXIT trap from running. If
`.chronicle-secret-rotation` remains:

1. **Do not delete, rename, edit, or copy it.** `old.env` is the only saved prior credential
   set and is itself sensitive.
2. Confirm no `rotate-secret.sh` process is still running. Recovery also refuses a recorded
   owner PID that still exists.
3. Inspect only non-secret status first:

   ```bash
   ./chronicle compose ps --all
   ./chronicle compose logs --tail=100 backend web postgres grafana
   ```

4. Choose one direction:

   ```bash
   # Keep and finish the credential already published in the current .env:
   ./chronicle rotate-secret recover --forward

   # Restore old.env and reconcile services to the pre-rotation credential:
   ./chronicle rotate-secret recover --rollback
   ```

Recovery does not trust the last phase label alone. It compares the current `.env` with the
saved file; for PostgreSQL and Grafana it probes both candidate credentials without putting
either in argv; for TDE it accepts only the saved old/new key names and verifies the active
provider. If a new value had not yet been durably published, forward recovery refuses and
tells you to roll back before starting a new rotation. If neither external credential works,
or TDE reports an unrelated key, recovery stops and preserves all evidence rather than
guessing.

If PostgreSQL stopped during a database password or TDE rotation, recovery checks the
existing container's mounted volume against `.chronicle-database/system-id` before starting
that container alone. Recovery then checks the running database's identifier. If the owner
password changed before the credential files were refreshed, recovery tries the passwords
in `.env` and `old.env` over stdin. If verification fails, keep the transaction directory
and check that Docker is using the original container and volume.

For TDE, both candidate key files are individually atomically published and flushed to disk,
then a durable `tde-metadata-ready` phase marker is published before PostgreSQL key activation
is attempted. A transaction still at `prepared` is therefore pre-activation: only
`recover --rollback` is accepted, and it safely removes even partially written key metadata.
At or after `tde-metadata-ready`, recovery requires both private metadata files and reconciles
the live key instead of relying on the phase label to say whether the database transaction
committed.

The direction is restart-safe: if recovery itself is interrupted, run the same direction
again. Do not switch direction after a partial recovery without first diagnosing the
reported state. A successful recovery health-checks the affected services, writes a recovery
receipt, and only then removes the transaction directory. Dashboard forward recovery cannot
reconstruct the cleartext password from its hash, so it requires the follow-up
`./chronicle verify --dashboard-password` check.

If recovery still fails, preserve `.env`, the transaction directory, relevant container
logs, and the secret-free receipts. Do not paste either `.env` file into an issue or support
chat.

## Credentials not handled by this command

- **`CHRONICLE_ALERT_WEBHOOK_URL`:** issue a replacement webhook at the receiver, revoke
  the old webhook, update the URL in `.env` using a trusted local editor, and run
  `./chronicle up`. Send a Grafana contact-point test and confirm delivery. Application
  sessions stay active; alert delivery resumes with the replacement receiver credential.
- **TLS private keys and certificates:** use your institution/CA's issuance and revocation
  procedure. Replace the matching certificate/key pair atomically in the state-directory
  `tls/` path, preserve private-key mode `0600`, recreate `web`, and verify the served chain.
  `rotate-secret` does not generate or revoke certificates.
