# Upgrade and rollback

## PostgreSQL 18 to 19

**Chronicle 2026.12.20 requires a fresh installation.** This also applies
to earlier PostgreSQL 19 trials such as `2026.12.15-pg19.private`. Those
databases store several data types together. The new app and server store
them separately.

Keep your existing server running. Preserve its data, keyring, settings and
backups. Do not point the new server at its volumes or use a historical
backup to initialize a new project.

For installations older than 2026.12.20, use a separate project and empty
storage. See the [setup guide](../README.md) and [encrypted recovery guide](BACKUP-RESTORE.md).
For 2026.12.20 or later, see [Upgrade a post-reset installation](#upgrade-a-post-reset-installation).

### Maintenance on an isolated copy

Keep the original backup until the restored data and every stored relation
pass the encryption checks. In Chronicle’s encrypted partition test,
`REPACK (CONCURRENTLY)` followed by rebuilding the TOAST index left that
index in plaintext. Do not use that sequence to reclaim space. A check
of the main table alone misses its out-of-line data and indexes.

For migration authors, setting `executeInTransaction=false` alone did
not prevent a concurrent index build from waiting on Flyway’s separate
schema-history transaction. The test timed out and left an invalid index.
Check index validity before retrying. Test any replacement on an isolated
copy using the release’s actual migration runner and lock settings.

## Upgrade a post-reset installation

These steps apply to installations running 2026.12.20 or later. Verify the
[encrypted backup](BACKUP-RESTORE.md) first. The target release must be at least
as new as the installed release and its signed manifest must allow updates
from the installed version. An available update shown by `--check` does
not establish that you can install it in place.

From the active release's `selfhost/` directory:

Check for a release first (exit 3 means one is available):

```bash
./chronicle update --check
```

Then run the update and its checks:

```bash
(
  set -euo pipefail
  ./chronicle verify
  ./chronicle update
  ./chronicle verify
  ./chronicle doctor --json
)
```

`update --check` reports the highest published stable release without downloading it
(exit 3 means an update is available). `update` downloads that release, verifies its
signature with the installed public key, checks every manifest digest, and preserves
`.env`, the Compose project, volumes and state directory. Use `./chronicle update <version>`
to select a published version explicitly. Selecting the installed version repairs it from
a new verified release directory. Downgrades are refused.

An update, a repair and a rollback remove the previous release's containers, and with each
container the anonymous volumes Docker made for it (one for every `VOLUME` path of the PostgreSQL
image that no named volume covers; they hold no data). The new containers get new ones. Named
volumes are never removed by these commands, apart from the ones a failed update itself created
(see "PostgreSQL major versions"), and neither is any other volume your Compose file mounts,
including one made with `docker volume create` and no name.
Releases before 2026.11.12 left those anonymous volumes behind;
[UNINSTALL-DATA-DELETION.md](UNINSTALL-DATA-DELETION.md) says how to list them, and which
anonymous volumes `./chronicle down` still leaves.

Files you edited inside the installed release (for example `docker-compose.yml`) do not stop
the update. The new release installs its own copy; your edited file and a diff against the new
release's copy are kept in `<state>/local-edits/<installed version>/`, and the update names
each one. Reapply what you still need; deployment settings belong in `.env`, which the update
always keeps.

Existing installations with `BACKUP_SCHEDULE=@daily` automatically take their daily
backup at midnight UTC after updating, including on days when local midnight is skipped.
An explicitly zoned schedule keeps its local time. If you use Santiago local midnight,
set `BACKUP_SCHEDULE='TZ=UTC @daily'` in `.env` and run `./chronicle up` to avoid
the September gap. This setting also works on 2026.11.28.

The update also migrates `.env` itself and names each change: a renamed key moves to its new
name (`POSTGRES_LOCK_TIMEOUT` → `POSTGRES_LOCK_TIMEOUT_MS`, and the statement and
idle-in-transaction timeouts likewise); an empty `JWT_SECRET`, `METRICS_PASSWORD`,
`CHRONICLE_INTERNAL_WEB_SECRET` or `GRAFANA_ADMIN_PASSWORD` is generated as setup would; a
cleartext password in `DASHBOARD_PASSWORD_HASH` is replaced by its bcrypt hash; empty or repeated
`COMPOSE_FILE` entries are dropped, and a Compose file the release does not ship is left out
with a copy kept in `<state>/local-edits/<installed version>/`. Files inside the release
keep their paths under `selfhost/`. External files keep their full paths under
`external-compose/` so files with the same name stay separate. Only a value the update cannot
derive stops it, before anything is stopped: an empty `POSTGRES_PASSWORD` or
`POSTGRES_APP_PASSWORD` (they must match the existing database), or no dashboard password at all.
A Compose file of your own is left out of the new release only: the running release is stopped,
dumped and (on a rollback) restarted with it, so a service it adds is stopped before the safety
dump like Chronicle's own. If that file moves PostgreSQL's data or keyring volume, starting the
new release without it would serve another database, so the update refuses before stopping
anything and names the file; move that volume selection out of it first.

Discovery and download are done by the release that is installed, before it hands over to the
new one, so what follows holds for updates run by 2026.11.12 or later. Release discovery and
downloads go through the proxy in `https_proxy`/`HTTPS_PROXY` (and honour `no_proxy`) when one is
set in the environment of `./chronicle update`; nothing else in the bundle uses a proxy. A failed
download is retried after 1, 2, 4 and 8 seconds within its transfer deadline. Discovery tries
`CHRONICLE_RELEASES_URL` (when set), then the GitHub API, then the GitHub releases feed, which is
not subject to the API's hourly limit for unauthenticated hosts; whichever answers, the signature
check is the same. The feed is read whatever name the repository has: GitHub redirects a renamed
repository's feed and downloads, and the links in the feed then carry the new name. A published release that is malformed or whose assets are still uploading is
skipped with a warning, so it never blocks an update to the newest complete release. The feed also
lists git tags that have no release; before a release found in the feed is selected its checksum is
asked for once, and a tag whose checksum GitHub answers with 404 is skipped the same way. Every source
offers the same releases: a published release whose tag is a stable version (no `-rc`-style
suffix), which is the version its signed manifest must carry.

### The first update from 2026.11.2

An update started on 2026.11.2 is discovered and downloaded by 2026.11.2's own code, which cannot
be changed: it ignores `HTTPS_PROXY` (every request bypasses proxies), does not retry, reads only
`CHRONICLE_RELEASES_URL` or the GitHub API, and requires `.env` to be mode 0600 (`chmod 600 .env`).
On a host that reaches GitHub directly this needs nothing. Before each release is published, every
supported installed release's own discovery is run on the catalog it will publish
(`scripts/check-release-discovery.py`), so no catalog row stops 2026.11.2 from finding it.

A host that reaches GitHub only through a proxy does this once, for the update to 2026.11.12 or
later; every update after it is run by the newer release and uses the proxy:

1. On any machine that can reach GitHub, download the archive and checksum with their detached signatures.
   A dual-signed release includes both `.sha256.sig` and `.sha256.slh-dsa`.
2. Put them on an HTTP or HTTPS server that the Chronicle host reaches directly, without the proxy
   (an internal web server; for HTTPS its certificate must be trusted by the host's `curl`), and
   beside them a `releases.json` that names them. Replace the example version `2099.1.2`
   and mirror URL throughout this file.

   ```json
   [{"tag_name": "2099.1.2", "draft": false, "prerelease": false, "assets": [
     {"name": "chronicle-selfhost-2099.1.2.tar.gz",
      "browser_download_url": "https://mirror.example.internal/chronicle/chronicle-selfhost-2099.1.2.tar.gz"},
     {"name": "chronicle-selfhost-2099.1.2.tar.gz.sha256",
      "browser_download_url": "https://mirror.example.internal/chronicle/chronicle-selfhost-2099.1.2.tar.gz.sha256"},
     {"name": "chronicle-selfhost-2099.1.2.tar.gz.sha256.sig",
      "browser_download_url": "https://mirror.example.internal/chronicle/chronicle-selfhost-2099.1.2.tar.gz.sha256.sig"},
     {"name": "chronicle-selfhost-2099.1.2.tar.gz.sha256.slh-dsa",
      "browser_download_url": "https://mirror.example.internal/chronicle/chronicle-selfhost-2099.1.2.tar.gz.sha256.slh-dsa"}]}]
   ```

3. Run the update with that file as the catalog:

   ```bash
   CHRONICLE_RELEASES_URL=https://mirror.example.internal/chronicle/releases.json ./chronicle update
   ```

The installed updater verifies the download with its own trusted keys before extraction.

Release downloads and image pulls each have a 600-second transfer deadline by default.
On a slow connection, set `CHRONICLE_TRANSFER_TIMEOUT_SECONDS` to a positive integer
number of seconds in the environment for `./chronicle update`. The same override applies
to archive downloads and candidate image pulls, and is inherited by the candidate launcher.
For example, after assigning your chosen duration to `transfer_seconds`:

```bash
CHRONICLE_TRANSFER_TIMEOUT_SECONDS="$transfer_seconds" ./chronicle update
```

This setting controls transfers. The update uses `UPGRADE_WAIT_TIMEOUT_SECONDS` or,
if unset, `START_WAIT_TIMEOUT_SECONDS` as one cumulative startup budget for
PostgreSQL, initialization, migration, writers and backup launch. The update
does not wait for the first scheduled dump to finish.

The signed manifest sets `upgrade_from_minimum` to `2026.12.20`. Installations
at or above that version can update in place with their existing volumes and keyring.
Earlier installations refuse the upgrade before handoff and require a separate
project with fresh volumes and a new keyring. PostgreSQL 18 dumps cannot initialize this release.
Keep required exports and independent recovery copies before retiring the old installation.
See [Quick start](../README.md#quick-start).

The installed release only downloads and verifies the signature, archive inventory,
digests and upgrade floor. It execs the candidate's own launcher under the inherited
operation lock; the candidate owns its service, image, file and overlay contracts.
The candidate validates PostgreSQL major compatibility, closes participant ingress,
stops all application writers and takes a verified safety dump. Chronicle's own images must be
pulled; a monitoring image the registry cannot serve is reported and the update continues
without it. It then stops the old project
and starts the candidate. Compose's one-shot `migrate` service applies pending Flyway
migrations before the backend starts. The updater runs `./chronicle verify` before reporting
success. It also runs the previous release's `./chronicle verify` before stopping anything; a
check that already failed there (for example a backup directory mode or an unconfirmed storage
encryption) is reported as a warning after the update and does not roll it back. Only a check
that passed before the update and fails after it rolls the update back, or one that got worse:
more tables on plain heap or more unwritable backup directories, or a backup directory mode that
gained a permission bit. The update records those pre-update results in its recovery journal, so
a resumed recovery or rollback judges the same way, including with an older release's verify.
Each verification allows `BACKUP_VERIFY_TIMEOUT_SECONDS` (default 3600 seconds)
for dump validation plus 600 seconds for other checks. If pre-update verification
times out or exits without naming a check, later failures are reported as warnings
because the update has no baseline. A post-start timeout stops acceptance and
leaves recovery to the update journal.
Keep running `./chronicle` from the directory you installed. After the first update, its
`chronicle` forwards every command to the release that owns the deployment (recorded in
`<state>/.chronicle-owner`), and runs its own release again after a rollback to it; the
original launcher is kept beside it as `chronicle.release`. The update records the new owner and
installs this forwarder before it commits, inside its recovery journal: if either cannot be
written the update rolls back, and an update interrupted after its commit is finished by the next
`./chronicle update` from the same directory. If the ownership record is missing or names a
release that no longer exists, the forwarder stops and lists the releases installed for the
deployment instead of running an older one. If you move the installed directory, the next update
makes the directory it runs from the front door. Updates install each release at
`chronicle-releases/<version>/` next to the installed bundle (a repair of the same version gets
`<version>.1`); the update from 2026.11.2 still stages in a `chronicle-update-*` directory,
because 2026.11.2's own updater chooses it.
The old directory, private settings and safety dump remain available for recovery.

After an update, settings are read from the `.env` in the new release directory, and the update's
last lines name that file. The `.env` in the directory you installed is kept only for a rollback to
that release, so change settings in the active file. `./chronicle` warns when the original `.env`
was changed after the active one.

## Failed or interrupted updates

A failed startup or verification automatically restores the safety dump through guarded
rollback before restarting and verifying the previous release. This also applies to repairs.
The failed command returns a failure status even when rollback succeeds. Application writes
are stopped before the safety dump; data accepted before that stop remains intact.
Caddy reads a durable status file in the mounted TLS directory on every request, including
after restart. Mobile ingest and participant forms receive 503 with Retry-After until
verification passes and the update commits. The researcher dashboard shows the same
update message. Operator verification uses the internal web credential in a private
request header, passed over stdin and stripped by Caddy before proxying. Do not remove
the fence or publish backend ports to bypass it.

After process death or a host restart, run `./chronicle update` from the previous or candidate
directory (use the previous directory once rollback has archived the candidate settings).
`up`, `setup`, `restore` and `doctor` print that exact command when they find the recovery record.
Update and rollback publish the marker directory only together with its complete record, so an
interruption or a full disk never leaves a marker that has to be removed by hand. An empty
marker left by an older release's interrupted setup, restore or rollback recorded no changes;
the next command that takes the operation lock (for example `./chronicle up`) removes it and
says so, and `doctor` reports it until then.
It reads the durable recovery record under the shared lock. Before commit it deliberately
rolls back, even if the candidate had started successfully; after commit it verifies the
committed release and completes cleanup without restoring an older dump. A pre-migration interruption restarts the old
release; after migrations may have started, recovery restores the safety dump first.
Once the previous release serves again, the same command runs the update again: one rerun
finishes an interrupted update and exits 0 when it succeeds. An update that had already failed
(its startup or verification) when it was interrupted is not retried: the rerun finishes its
rollback and exits non-zero.
Rollback resumes through database restore, project shutdown, settings archival, ownership
transfer, startup and verification. Ingress and automatic reconciliation stay fenced until
the selected release is verified. Preserve the journal until this command completes.

Startup, update and rollback wait only for Chronicle's own services. The optional monitoring
services (those `overlays/monitoring.yml` adds) start afterwards with a separate wait of at most
300 seconds; one that is unhealthy is named in a warning with the command to read its log (for example `./chronicle logs grafana`) and
never fails the command or triggers a rollback. When Docker Compose itself fails to start them, the
warning repeats Compose's error and lists the services it did not create; a start that did not finish
in time, or services whose state Compose could not list, are reported as that. `./chronicle doctor` reports each one.

Update and rollback also start `db-backup` without waiting for it. It is healthy only after a
fresh full dump has passed a restore check, which can take up to `BACKUP_VERIFY_TIMEOUT_SECONDS`;
the update has already taken its own safety dump, so waiting only held participant ingress
closed. After the commit the update says whether `db-backup` is still taking that first backup
or has failed; scheduled backups run as before. `./chronicle doctor` reports `service-db-backup`
(a first backup in progress is a warning) and `./chronicle verify` still checks the newest
restore-verified backup; a backup that was already missing or stale before the update is a
warning, not a reason to roll back. A crontab the update or rollback cannot write is a warning
too: the release still starts and serves, and the next `./chronicle up` installs the schedule.

During a PostgreSQL major upgrade, the previous cluster’s backup cannot verify the new
cluster. The update can finish with a warning while the new cluster’s first dump is
demonstrably in progress and the previous backup marker is unchanged. Keep the safety
dump until `./chronicle verify` confirms a restore-verified backup for the new cluster.

If the recovery itself fails, its journal stays and periodic reconciliation resumes: each run
refuses to start anything while the journal exists and logs the failure. Participant ingress
reopens on the data in place, as before the update, except while resuming would restore the
safety dump (the update failed after migrations started and the dump was not yet restored);
then it stays closed with 503, because the restore would discard uploads accepted meanwhile.

If rollback itself fails, keep services stopped and preserve
`CHRONICLE_STATE_DIR/.chronicle-upgrade.lock/recovery.json`, the restore lock (if present),
the previous directory, and the named dump and digest. Diagnose the reported failure;
never start the previous backend against a possibly newer schema. After resolving any
incomplete restore using [BACKUP-RESTORE.md](BACKUP-RESTORE.md), run from the candidate:

```bash
./chronicle rollback --from /path/to/previous/selfhost --trusted-sha256=... --yes /backups/pre-upgrade.sql.gz
```

Only select the previous release and dump recorded by this operation. Rollback restores
before restarting the previous backend, preserves current credential settings, and verifies
that release.

### Facts the previous release cannot hold

A rollback replays the dump the update took before it changed anything, and first proves that every
protected fact of the live database (withdrawals, erasures, collection decisions, enrollment receipts,
settings revisions) is in that dump. A migration that rewrote such a fact proves it through its own
rewrite: after the per-platform collection sources migration (V11), each collection decision,
enrollment receipt and published setting of the dump, rewritten the way V11 rewrote it in place, must
equal the live one. So an update that fails after V11 has committed rolls back to 2026.12.4 and opens
participant ingress again.

A fact that exists only in the newer form cannot be held by the previous release: a collection
decision or receipt naming a source the previous release does not have, a settings revision issued
after the update, or a row of a table the previous release does not have (for example the iOS source
tables `ios_motion_activity` and `ios_pedometer`). During an update participant
ingress and the dashboard are closed, so such facts are rare; when there are any, the update's
rollback does not refuse and does not drop them. It writes them to
`CHRONICLE_STATE_DIR/operator-receipts/rollback-kept-facts/<dump>.kept-facts.json` (one JSON object
per fact: `{"kind": table, "fact": row}`), names the file and its counts in the update's output, and
the update exits non-zero. Keep the file. Nothing applies it again automatically: a later update
cannot tell whether a researcher changed the study settings, or a participant withdrew or was erased,
on the previous release in the meantime, so each kept fact needs a decision (a settings revision is
issued again from the dashboard; kept rows can be read with `jq`).

Manual rollback refuses a dump that predates any protected fact. Use the full command above
with the newest eligible dump, or stay on the current release.

### PostgreSQL major versions

A release that moves to a new PostgreSQL major names new database and TDE keyring volumes in
its Compose file. `./chronicle update` then takes its usual safety dump, starts only the new
PostgreSQL on the empty new volumes, restores the dump into it, and starts the release, whose
migrations run on the restored data. The updater checks free space and refuses
existing destination volumes before stopping services. The PostgreSQL 18 to 19
restriction above remains in force. The original data and keyring stay
together. If the update fails before commit, automatic recovery restarts the previous
release on its untouched cluster while participant ingress remains closed.

**After commit, Chronicle refuses a manual rollback across PostgreSQL majors.** The older
cluster may lack recent withdrawals and credential changes. Keep the current release running
and use a forward fix. A pre-upgrade dump cannot establish the current withdrawal state.
Same-major rollback still checks protected changes.

#### Reviewing retained volumes

Both successful and failed major upgrades leave the inactive data and keyring pair in
place. Each attempt has a private inventory under
`CHRONICLE_STATE_DIR/.chronicle-database/volumes-from-VERSION-ATTEMPT.json`. VERSION
identifies the previous release and ATTEMPT distinguishes retries. Each inventory
lists the Compose project, release directories, both pairs, known system IDs and auxiliary
volume names. A missing candidate ID means initialization was never confirmed.
Rollback consults the separate `committed-from-VERSION.json` record for a completed
major upgrade. It follows the cluster identity and PostgreSQL major across release
directory repairs. Failed attempts leave their inventories for cleanup only. A retry
refuses an occupied destination. Never delete a volume on the strength of its name alone.

1. Finish recovery first. Confirm `./chronicle verify` and `./chronicle doctor --json` on the
   active deployment. Verify an independent backup by restoring it on an isolated host.
2. Compare the inventory with `docker context show`, the active `./chronicle compose config --volumes`,
   the active PostgreSQL container's mounts from `docker inspect`, and its enrolled system ID.
   On a successful upgrade the candidate is active. After automatic rollback the original is active.
3. For each inactive name check `docker volume inspect VOLUME_NAME` for the expected project
   and volume labels. Confirm `docker ps -a --filter volume=VOLUME_NAME` lists no containers.
   Preserve the volume if any name, label, mount, ownership or recovery status is uncertain.
4. Keep the inactive pair for the required retention period. Once authorized to retire it,
   remove only the individually reviewed, unused volumes with `docker volume rm VOLUME_NAME`.
   Review retained auxiliary volumes the same way. Chronicle checks Compose ownership
   before reuse. Never use a project-wide volume deletion or prune to make an update retry pass.

### Release signatures and key rotation

The enrolled SLH-DSA public key is `selfhost/release-signing-slh-dsa.pub`.
The encrypted private key is kept on the signing machine at
`~/.config/chronicle/release-signing-slh-dsa.key`. On macOS, the publisher
reads the passphrase from the login Keychain generic-password item with service
`chronicle-release-slh-dsa-passphrase` and account `id -un`. The Keychain
must be unlocked and allow the signing account to read the item unattended.
Override the service or account with `CHRONICLE_RELEASE_SLH_KEYCHAIN_SERVICE`
or `CHRONICLE_RELEASE_SLH_KEYCHAIN_ACCOUNT`. An already-open descriptor in
`CHRONICLE_RELEASE_SLH_PASSPHRASE_FD` takes precedence and also works on
other systems. Only its number goes in the environment. Unattended signing with
an encrypted key stops if neither source can supply its passphrase. The publisher accepts
`CHRONICLE_RELEASE_SLH_SIGNING_KEY` and `CHRONICLE_RELEASE_SLH_VERIFY_KEY`
to select the private key and its independently trusted public PEM.

The publisher signs the exact bytes of the archive's checksum file twice. The
`.sha256.sig` signature uses Ed25519 in the `chronicle-release` SSH namespace.
The `.sha256.slh-dsa` signature uses SLH-DSA-SHAKE-256s, the compact SHAKE parameter set at
FIPS 205 security category 5. Its detached signature adds 29,792 bytes per release. The
authenticated archive contains the manifest with each container image's digest.

Installations running 2026.11.2, 2026.11.12, 2026.11.16 or 2026.11.28 use
their installed Ed25519 key to authenticate the first dual-signed release during
`./chronicle update`. That first update establishes the SLH-DSA public key for
subsequent updates. From then on both signatures must verify. Guarded rollback
can still use the retained previous installation. Rolling back to one of those
four versions restores its Ed25519-only updater.

For a manual download, follow the [Quick start](../README.md#quick-start) to
check both signatures and the archive before extraction. If the installed release
already supports both signatures, its `selfhost/release-signing.pub` and
`selfhost/release-signing-slh-dsa.pub` are trusted public keys for that procedure.
For a first install, obtain both public keys independently.

A changed Ed25519 signing key needs no operator step on 2026.11.12 and later. A release signed by a new
key carries two extra assets: `release-signing.pub`, the new key, and `release-signing.pub.sig`,
the installed key's signature over it in the separate `chronicle-release-key` namespace.
`./chronicle update` accepts the new key only through that signature, verifies the checksum with
it, and refuses the release unless its bundle ships the same key as `selfhost/release-signing.pub`,
which then becomes the installed key. Anything else is refused before extraction. Updaters before
2026.11.12 cannot rotate, so the key stays unchanged until no server runs one. For a manual
verification across a rotation, verify `release-signing.pub.sig` with the old key and namespace
`chronicle-release-key`, then the checksum with the new key. Do not replace a trusted key with one
from an unverified download.

#### If the SLH-DSA key is lost, compromised, or being replaced

**Maintainer.** Loss of the passphrase also prevents signing. For accidental
loss, an independently protected backup of the same encrypted key and passphrase
can restore signing under the existing public key. Before resuming publication,
sign a test checksum and verify it against the enrolled public key. If recovery
is impossible, or compromise is suspected, retire the old key. Stop publishing
until the replacement is ready. An endorsement from a compromised key cannot
establish trust in its successor.

Generate a fresh key on a trusted signing machine with
`scripts/create-slh-signing-key.sh --key-dir NEW_PRIVATE_DIR --public-key NEW_PUBLIC_PEM`,
using fresh paths. Store its passphrase separately, enroll the replacement PEM
in the source, and use the existing Ed25519 key and the new SLH-DSA key to sign
the recovery release. Give operators the exact release version and SHA-256 of
the **replacement PEM file** through an independently authenticated channel,
such as an established institutional contact using a previously verified number.
Compute that fingerprint with `shasum -a 256 NEW_PUBLIC_PEM`. Keep a recoverable
offline backup of the encrypted signing key and separate access to its passphrase.

**Operator on a dual-signed installation.** Ordinary updates continue to reject
a different SLH-DSA key. Obtain the replacement PEM and independently confirm
its fingerprint and the recovery release version. A fingerprint supplied only
beside the release download cannot establish the new trust. From your usual
installation directory, substitute the confirmed values and run:

```bash
(
  set -euo pipefail
  read -rp 'Confirmed recovery release version: ' version
  read -rp 'Confirmed SHA-256 of the replacement public PEM: ' fingerprint
  read -rp 'Absolute path to the replacement public PEM: ' replacement
  ./chronicle update "$version" --recover-slh-key "$replacement" "$fingerprint"
  ./chronicle check
  ./chronicle status
)
```

This one update verifies the fingerprint, the checksum signatures under the
replacement SLH-DSA key and the **installed** Ed25519 key, the archive, and
both public keys inside the candidate. If another update is pending, recovery
stops so you can review its journal and candidate first. The running installation
keeps its original files. Once the recovery release owns the deployment, subsequent
updates use its new key automatically. A rollback to the old dual-signed
release restores its old pin. Repeat the manual recovery when updating from
that installation again.

If an untrusted release may already have executed, treat the host as
compromised and recover from a known-good installation and reviewed backup.
Changing the trust anchor cannot repair an already compromised deployment.

## Restore across post-reset releases

Use the [guarded restore](BACKUP-RESTORE.md#restore) with a reviewed backup from the same
release or an older post-reset release. Newer-release backups are refused before mutation.
The target release applies its pending migrations after restore.
An empty replacement database is supported after the database encryption initializer runs.
Every restore invalidates pre-restore researcher sessions before access reopens.

## Removing unused release downloads

`./chronicle cleanup --releases-dir /absolute/path/to/releases` previews unused bundles and images. Review that output before
using `--apply`. Active and retained bundle inventories protect all their runtime images,
including PostgreSQL, backups and monitoring sidecars.
