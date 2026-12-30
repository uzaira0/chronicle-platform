# Backup & Restore

PostgreSQL 19 uses encrypted restic sets. On a new installation run
`./chronicle passwords setup` before the first start. Save both passwords
separately and protect the repository. Each password can open the backup.

Keep backups made before 2026.12.20 with their original installation.
This includes earlier PostgreSQL 19 trials. Restore those backups with the
matching version of Chronicle. Start the separated data types with a new
project, empty volumes and a new keyring. See [upgrade and rollback](UPGRADE-ROLLBACK.md).

Use the SQL restore procedure only with a compatible, release-stamped
PostgreSQL 19 SQL dump. Use the original PostgreSQL 18 release for a V17 dump.
**The dumps contain unencrypted study data.** PostgreSQL decrypts data for
`pg_dump` before compression. Protect `${CHRONICLE_STATE_DIR:-.}/backups`
(mode `0700`, owned by the deploying account) and every copy. Before restoring onto empty storage, check the
[consent history limits](#recover-onto-a-fresh-host).

Run `./chronicle doctor` to check for loose database dumps beside each
configured repository. With the backup service running, it also looks
inside the repository, verifies that an incorrect password is rejected
and runs `restic check`. It compares the encrypted keyring at each
reachable location with the active keyring. If the check finds no matching
keyring at either location, preserve the active keyring and verify the
destination before restarting. Both doctor and verify report failure.
Primary integrity checks and test restores wait up to 60 seconds for
the backup lock. If a check cannot run, for example during a backup,
the primary check fails and the optional one warns. Retry after the
backup finishes.

On fresh PG19, a scheduled backup closes earlier sensor receipt weeks
at Sunday 00:00 UTC before taking its snapshot. Closure alone does not
confirm backup coverage. If doctor reports that the clock is behind the
last closed week, check UTC time and synchronization. Keep readings queued.
Uploads return 503 with a 60-second retry delay until the database clock
reaches an open week. Run `./chronicle partitions status` and
`./chronicle doctor` again. Never lower the cutoff or drop future weeks.

If the database and a backup share a physical disk, doctor warns that
one disk failure could destroy both. If separation cannot be verified,
inspect the mount paths with `./chronicle storage` before relying on the
copy for recovery.

Same-major PG19 updates require the repository
checks before stopping the running service. If a backup holds the lock,
let it finish and repeat the check. Reconnect an unavailable second disk
to verify that copy.

If a possible dump is reported, restrict access and secure the file before
sharing the folder. The scan reads common names and headers without
modifying files. Renamed compressed dumps can go undetected. A clean
result cannot establish that every file is encrypted or replace a test
restore with each password.

Setup creates two private directories under the state directory.
Keep an independent protected copy of the signing bundle in
`.chronicle-receipts/signing.json` and preserve the current
`.chronicle-consent` history separately from the repository. Neither
backup password replaces these files. Keep both directories private to
the deploying account. Do not regenerate a lost key or replace a missing
history with an empty folder. The launcher checks the history after
migration and before starting writers. If that check fails, preserve
the state directory and repository before retrying `./chronicle up`.

On PG19 the backend requests the active signing bundle over a private
socket for each collection acknowledgment. Only the backup service reads
the repository passwords. Password verification and an unrelated queued
withdrawal can coexist with signing. A withdrawal remains pending until
the recovery copy is durable. Key rotation waits for that copy.
Up to eight queued requests can share one generation check. The service
checks each database identity separately and verifies the generation
again for the next batch.

If a consent writer is publishing, the receipt service waits up to ten seconds
for the lock before checking the active generation. A timeout or failed
verification returns HTTP 503. Keep the decision queued
and retry after synchronization. The consent worker checks for interrupted
publication one second after each check finishes, even when no events are queued.
Check the db-backup logs and the
required repository if this persists. Do not copy a key into the backend.

For a fresh PG19 installation, the private signing bundle also holds an
independent 256-bit recovery key. Rotation carries that key forward to
open earlier phone receipts. Keep it with the encrypted signing history.
A retired public signing key alone cannot open a receipt. Test bundles that
lack this key cannot recover earlier receipts.
Do not add a key to an existing bundle by hand.

Phones requesting `X-Chronicle-Decision-Receipt: v1` receive an opaque
receipt for the original acknowledgment. Keep receipts private. A saved
receipt does not prove backup coverage or override a withdrawal. The
original signed decision queues a SHA-256 digest of its signature in
the same transaction. Recovery needs the matching digest in the pinned
history of the required encrypted repository and the exact published
revision. An undrained decision provides no independent approval.
The server uses the verified envelope’s event, study and participant IDs
to request the digest over the private receipt socket. A missing or
ambiguous match keeps the decision on hold. The recovery test
restores one missing decline after key rotation.
Restoring it cannot create another approval.
An enrolled Android or iOS client can present a saved receipt to its
platform’s collection-ack endpoint with `X-Chronicle-Decision-Receipt: restore-v1`.
The client sends exactly the original `settingsVersion`, `decisionSeq` and
opaque `receipt`. There is no operator endpoint for this step. Never use
the phone envelope as its own independent approval. A successful response
does not establish backup coverage or authorize activation of the replacement.
Keep the replacement isolated until reconciliation is complete.

An active enrollment can receive `retryReceiptSha256` when its complete
signed history agrees with the independent record. A matching digest of
the original token permits an ordinary retry for that destination only.
If the digest is missing, the phone keeps the data and may present the
proof on a later upload pass. A new refusal cancels that permission.
An earlier acceptance cannot clear the hold. Normal cleanup requires a
fresh acceptance position and verified backup coverage for that position.
Do not log the proof or its digest.

### Recover a missing server copy of Backup password 1

On the original PostgreSQL 19 installation, mount the original disks and connect
every registered backup location, including the optional copy. In a private
terminal run `./chronicle passwords restore 1` and enter the original Backup
password 1 from your saved file at the hidden prompt. Leave the password out
of command arguments, environment variables and shell history.

Chronicle checks each repository identity, both key IDs and the entry selected
by the saved password. It checks the independent consent record even when
the server is stopped. During first startup, PostgreSQL may already have a
reservation or a numeric database ID before Chronicle creates that record.
Repair can proceed without the record only if the original signing bundle
matches enrollment, the private consent directory is empty and every
registered repository has zero snapshots. An interrupted consent publication
or a lost record on an established installation requires administrator review.
Preserve the consent directory and all snapshots.

The command fills only missing files in the existing private
`.chronicle-passwords` directories in the state folder and, when configured,
on the database disk. It preserves existing files and refuses a conflicting,
linked or incorrectly protected copy. Preserve those files for administrator
review. Before recording a new repair, Chronicle checks the existing files
without changing them. If a file conflicts, keep it in place and have an
administrator check the original disks, ownership and permissions. Do not
restart services to clear the alarm. The backup service may still detect
an unencrypted dump using its cached password, even after local file loss.

After checking each repository with the service copy, Chronicle checks
all configured server copies again. If interrupted, keep
`.chronicle-passwords/restore-1.json` and run `./chronicle passwords restore 1`
again with the original settings and disks. Startup and storage moves remain
blocked until the repair finishes.

This command keeps both repository keys and the existing password unchanged.
It cannot recover from Backup password 2 alone, rotate credentials or rebuild a
lost registration or consent record. If only password 2 survives, preserve that
file, all backup repositories and the independent consent history. Do not
initialize a repository or change its keys by hand.

Run `./chronicle doctor` and follow the saved-password tests below. Recovering
a password file does not restore the study or confirm a recent backup.

The service restores into a scratch database before it records success.
Run `./chronicle passwords check 1` and `./chronicle passwords check 2`
separately. Each location reports the test restore and consent check separately.
Only the required repository can confirm a match with both the independent
consent history and the running study. This check compares the consent
tables in one snapshot of the running database. A pending withdrawal,
a new decision or changed study settings can prevent confirmation even
when both withdrawal logs agree. The check also compares the entire API
key record, including usage counters and expiry. Routine phone activity
can therefore produce an unconfirmed result. Keep any replacement
isolated until you reconcile the differences. A successful check applies at test time.
A phone must still wait for coverage of its own upload before discarding data.

Keep every `required-head` snapshot. The service follows the links between
snapshots to find the current consent history even if the system clock moved
backwards. A fork, missing link or stale local reference blocks verification.
Do not choose a snapshot by date or edit `.chronicle-consent/head.json`.

If `.chronicle-consent/publishing.json` remains after an interruption,
preserve it together with the rest of that directory. For an interrupted
withdrawal, let the original server finish synchronization. If that server
is lost with a pending consent write, recovery stops before
creating a replacement. This build cannot reconcile that missing write.
Preserve the original storage, repository and independent history.
A pending signing-key rotation alone changes no consent records.
On an empty replacement, recovery checks the required repository.
It keeps the last verified key if publication never occurred, or verifies
the decided successor before resuming. A backup that predates verified
events is eligible only for offline quarantine.
For an interrupted replacement, repeat the original recovery
request against the unchanged target. A different database or changed
contents block completion. Never delete the pending file to force a start.

The recovery rehearsal checks whether a stale copy can reproduce
later withdrawals and key revocations in an isolated database. It verifies the
subject, original request time and collection state before the first withdrawal.
If the participant was still enrolled, the cutoff must match that request time.
A pause after the backup can mean collection stopped earlier. A mismatch or
missing evidence blocks replay, including for older withdrawal records. A second
phone’s request cannot move it. The rehearsal counts any additional devices
that need to be blocked, rolls back and discards the database.
A matching rehearsal cannot make an older copy current. Missing original times,
new enrollments, signed decisions, cancellations and erasures require further recovery work.

### Replace a lost Backup password 1 using Backup password 2

Use this maintenance procedure on a fresh PG19 installation that still has
its original PostgreSQL container, registration, signing material and
independent consent record. Connect **every registered backup location**.
If you still have the original password 1 and need to repair a missing copy,
use `./chronicle passwords restore 1` instead.

1. Schedule downtime. Let the current backup finish. In the active installation,
   run `./chronicle compose stop`. Keep the containers and volumes.
2. Run `./chronicle passwords replace 1` from a private terminal. The command
   can start the existing PostgreSQL container after checking its identity.
   Enter the saved second password at the hidden prompt.
3. Save the replacement file off the server, check its code and press **S**
   only after saving. Keep the original files until the command succeeds.
   Password 2 stays unchanged.
4. Wait while Chronicle verifies the new password against each repository,
   makes and restores a trial backup at each location and checks the installed
   copies. It then removes the original first key. Trial backups do not
   release data held on phones.
5. After success, run `./chronicle up`, then `./chronicle passwords check 1`
   and `./chronicle passwords check 2` separately. Confirm a scheduled backup
   before relying on phone coverage.

If interrupted, keep both password files, the original disks, all snapshots,
`.chronicle-passwords/replace-1.json`, `.chronicle-password-replacement/`
and the consent directory private and intact. Run the same replacement
command again. If other services restarted, stop them first. A retry checks
the original transaction and uses the same staged password after display.
Do not run `down`, initialize another repository or delete keys manually.

### Installed replacement commands for a disposable rehearsal

**Never run these commands against a study server.** Sealing permanently
closes the source database. Use two separate projects of the same signed
release with one enrolled repository at its registered absolute path and
both saved passwords. Preserve the original registration, signing material
and independent consent history. Keep both projects isolated from traffic.
Stop writers first, then stop the backup service normally without an explicit
timeout. The scheduler waits for any active backup. The service then waits for
consent and receipt operations to release their Restic locks. Compose allows
up to four backup verification intervals for the two hooks and two copies,
plus five minutes for probes and shutdown. An idle service exits immediately.
If a forced stop leaves a repository lock, keep the
replacement offline and investigate the holder before proceeding. Never
remove a lock to make verification pass. Leave only the original
PostgreSQL container running. On the replacement use an unused setup with
fresh data and keyring storage.

Use the project name of the installation where you run each command.
Record SOURCE_ID from the original state's `.chronicle-database/system-id`.
Keep the latest verified receipt, `.chronicle-restic-verified.json` in the
required backup directory, with the recovery records. Its `system_identifier`
must match SOURCE_ID. Never use the replacement's ID as SOURCE_ID.

Before preparation, attach the existing enrollment to the unused target.
Do not run `passwords setup` or copy the source `.env`.

1. Keep the target’s project name, state directory, database and keyring
   settings. The paired rehearsal used default storage on both projects.
   Make the enrolled repository available at its original absolute
   path. Check the location for `/backups/restic` in the original registration.
   For the default folder, leave `CHRONICLE_BACKUP_DIR` and
   `CHRONICLE_BACKUP_FS_ID` empty. The target’s default backup folder must
   have the same absolute path on its isolated host. For external storage,
   preserve both settings from the verified source configuration. Confirm
   that the registered disk is mounted and the folder ends in
   `/chronicle/backups`. Leave the optional backup location empty.
2. Under the target state directory, restore the original private files
   `.chronicle-passwords/setup.json`, `.chronicle-passwords/backup-password-1`
   and `.chronicle-receipts/signing.json` with their ownership and permissions.
   If the target uses a separate database disk, verify its mount first.
   Restore the matching private copy of `backup-password-1` in the
   `.chronicle-passwords` folder beside the `postgres` directory on that disk.
   Keep it outside the empty database and keyring directories.
   Create an empty private `.chronicle-consent` directory (mode 0700).
   Do not copy the active consent history into it during preparation.
3. In the target `.env`, keep encryption enabled and set
   `CHRONICLE_BACKUP_ENGINE=restic`. Preserve the target’s mode overlays.
   Include `overlays/backups.yml`, then `overlays/restic.yml`, then
   `overlays/restic-consent.yml` once each in the colon-separated
   `COMPOSE_FILE`. Copy the enrolled `BACKUP_SCHEDULE` value.
4. Set `CHRONICLE_CONSENT_AUTHORITY_DIR` and
   `CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE` to the target paths. For
   `CHRONICLE_STATE_DIR=.`, use the following values. For an absolute state
   directory, prefix each value with that directory and a slash.

   ```dotenv
   CHRONICLE_CONSENT_AUTHORITY_DIR=.chronicle-consent
   CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=.chronicle-receipts/signing.json
   ```

On the first restore or offline request, enter both saved passwords at the
target’s hidden prompts. Verification runs before database replacement.

On the empty target run `./chronicle replacement prepare PROJECT SOURCE_ID`.
Record the printed PostgreSQL system ID as TARGET_ID. Choose one path below.

If the first restore or offline request cannot verify backup password 1,
keep the target isolated. Ask the administrator to restore the original
server copy at each location in step 2 as a regular file owned by root
with mode 0600, without links. Retry the same request. During preview,
Chronicle rechecks the files against the original registration before it
refreshes the cached password and retries the preview once. It still
requires both saved passwords. Do not edit the registration or journal.

**Planned transfer**

1. On the original project run `./chronicle replacement seal PROJECT SOURCE_ID TARGET_ID`.
   Verify both saved passwords at the hidden prompts. Record the printed
   manifest ID as MANIFEST_SHA256.
2. Keep the source closed. Transfer sole custody of its independent history
   to the prepared target. Never operate two copies of that authority.
3. On the target run `./chronicle replacement restore PROJECT SOURCE_ID TARGET_ID MANIFEST_SHA256`.
   Only a verified replacement backup and consent activation can authorize
   a grant. The command leaves services stopped.

**Source lost**

Skip sealing. Use the full `manifest_id` from the source's last verified
scheduled receipt as MANIFEST_SHA256. The receipt must include
`phone_coverage_published`. A false value allows only offline quarantine
when the backup is a verified prefix of newer consent history. An exact
match still requires published coverage. Never select an older receipt or edit
the history to force recovery. Before running offline, transfer sole custody of
the complete independent consent directory to the configured target
location (normally `.chronicle-consent/`). Preserve the original `head.json`
and any `publishing.json`, `initializing.json` or `handoff.json` alongside
it. Omitting a pending file can hide an unfinished consent change.
If `initializing.json` remains, recovery stops before preview, including
on retry. Preserve the directory and keep the target isolated. Do not
delete the file or create a new consent history to bypass the refusal.
Keep the original server isolated if it reappears. On the target
run `./chronicle replacement offline PROJECT SOURCE_ID TARGET_ID MANIFEST_SHA256`.

Both outcomes require verification with each saved password before
preserving the empty database. Preview and password checks leave an
interrupted signing rotation intact. Recovery retries after approval use
the recorded selection without prompting again. The replacement stays
offline. Unsynchronized restrictions may be missing. There is no automatic
path to reopen it.

- If the consent cursor matches the independent history exactly, the
  replacement can make and verify its first backup.
- If both saved passwords verify a backup whose consent history is an
  authenticated prefix of the newer independent history, the command reports
  **Quarantined offline**. The restored database lacks later events. Keep it
  isolated and preserve the independent history and both journals,
  `.chronicle-replacement/journal.json` and
  `.chronicle-consent/replacement-TARGET_ID.json` under the state directory.
  A retry checks the consent pin, authority, database contents and access
  restrictions again. It cannot apply the missing events,
  transfer authority, grant access, create a backup or release data on phones.
  A divergent or unverifiable history stops recovery.

Repeat an interrupted command with the identical inputs. Preserve the
containers, disks, passwords and journals. A missing container after
initialization requires investigation. Never delete a journal to force startup.

### Recovery rehearsal on an empty PostgreSQL 19 target

The backup image provides `python3 /restic_set.py recover-empty MANIFEST_ID TARGET_SYSTEM_ID`
inside the isolated rehearsal. Use the full scheduled manifest ID and the
replacement server’s own PostgreSQL system identifier. The application
database must be absent. Preserve any existing database and its keys.
A pre-existing database is never a destination for this command.

The rehearsal requires the latest same-release set from a fresh PG19 schema,
a single required repository, the independent consent record and the original
signing material. It verifies the restored contents, invalidates sessions and
records the isolated database before renaming it. If interrupted, repeat
the same request with the same IDs. Keep the journal until the first
replacement backup has a verified receipt. If that backup was interrupted,
retry the backup with application connections still disabled.

This operation changes the independent consent record. Use only the
disposable rehearsal environment. Application logins stay disabled even
after the replacement has a verified backup. The independent record cannot
prove that a lost server had no unsynchronized requests. In particular,
a later collection decision or settings revision can leave the withdrawal
cursor unchanged. The replacement can take a backup, but the transferred
history blocks application startup, receipt signing and key rotation.
Keep a replacement recovered after source loss isolated. A backup alone
cannot authorize signing. Preserve all independent records for reconciliation.

### Planned handoff between disposable PG19 databases

Only use the `tests/security/storage-postgres19.sh --planned-handoff`
fixture with a test distribution and its matching images. It uses two separate
clusters without external connectivity. **Sealing disables connections to
the source database.** Never use this drill on a running study.

1. Stop writes, revoke ordinary database access and drain existing sessions.
   The fixture calls `seal-source` with the latest scheduled manifest and the
   empty target's system ID. The source, restored backup and independent
   consent record must agree. Any pending local withdrawal stops the drill.
2. Preserve the source closure and its journal. An interrupted seal must resume
   for the same manifest and target. Do not reopen the source or clear a journal.
3. Run `recover-empty` on the selected empty target and verify its own first
   backup. Keep application logins closed. The source backup cannot prove
   coverage for the replacement.
4. The fixture calls `activate-replacement` with the **replacement** manifest
   and target system ID. Only a matching sealed handoff can authorize
   consent checks and receipt signing. Retry interrupted publication with
   the same inputs. This step grants no database access and opens no ingress.
5. Keep traffic, writers and the scheduler stopped. In the isolated drill only,
   run `grant-replacement` with the same replacement manifest and system ID
   after confirming activation. Use the registered server copy of password 1.
   The command rechecks the sealed handoff, consent, inventory, encryption,
   roles and coverage before granting only `chronicle_app` permission to connect.
   A lost reply permits a retry of that exact grant before any writes.
   Never run this step after unplanned source loss. A grant does not start
   services or verify participant access.

Keep existing SQL backups through the upgrade. Safety dumps can contain
unencrypted data even when scheduled backups use restic. Never pass a
restic repository to the SQL restore command. A scratch verification does
not activate a replacement database or establish current consent. Recovery
of a running deployment from encrypted sets is still under development.
Use the original PostgreSQL 18 release for a V17 dump. A standalone SQL
restore on PostgreSQL 19 refuses an unconverted V17 schema.

Dumps leave out the withdrawal checkpoint and the TDE key-generation record. Restore keeps
the live copies: the key record describes this host's keyring, not the backup's study data.
A dump that still contains the key record restores; its copy is discarded inside the restore
transaction. `chronicle_ops/dump.py` owns the restore policy: application objects in
`public` come from the dump; continuity, key-generation evidence and installed `pg_tde`,
`pgcrypto`, `pg_stat_statements` and `plpgsql` extension members stay live and are excluded from
dumps. Restore creates each of `pgcrypto` and `pg_stat_statements` before replay when the database
lacks it (a fresh volume), and keeps `pg_stat_statements_reset` from the runtime roles as V17 does; the backup
self-check restores into scratch the same way, so a dump that needs a missing extension fails
there. V17 SQL restores use `--no-owner` and restore ACLs. PG19 encrypted
sets preserve object ownership. Empty recovery creates or checks the
restricted `chronicle_maintenance` partition owner before replay. The PG19
SQL smoke restore uses a separate `--no-owner` dump. Before committing,
it assigns the sensor partition tree (including existing weeks) and both
partition maintenance functions to that restricted role. A role with login,
elevated privileges or memberships stops replay.

Backup, rollback, pre-rotation backup and restore check the database catalogs against this
policy. An unknown schema, extension, owner or unsupported object class stops the operation.
Restore checks again inside its transaction, including after replay, so an older dump cannot
silently introduce an unclassified object. Review the policy when adding database objects.

Two links are not encrypted, as an **accepted residual risk** for a single-host install:

- **Dumps at rest.** Plain SQL on the host disk, in a `0700` directory; each dump is set to
  `0600` after every backup run. The control for the disk itself is **host full-disk
  encryption** (LUKS or your provider's encrypted volumes): use it whenever the disk may
  leave your control. `./chronicle check`, `doctor` and `verify` fail when backing-device
  encryption cannot be confirmed (Linux LUKS or macOS FileVault). For provider-managed encryption or another
  unavailable probe, obtain a reviewed waiver in the controlled operations register, with
  approver, scope, encryption evidence or compensating controls, expiry and review date.
  Set `BACKUP_STORAGE_ENCRYPTION_WAIVER` to that register reference in the protected
  `.env`; remove it when the waiver expires. Setup asks once for this reference when it cannot
  confirm storage encryption; an empty answer stops setup. Startup, checks, doctor and verify fail
  until storage encryption is confirmed or a reviewed waiver is recorded.
  The stack does not encrypt dumps itself, because a lost dump key
  would make the backups unrestorable. Encrypt dumps before they leave the host (below).
- **Service traffic.** JDBC requires verified PostgreSQL TLS, and PostgreSQL rejects
  plaintext TCP connections. Grafana and the authenticated backend metrics scrape use
  HTTPS with the bundled service certificate as their trust anchor, and so do every
  Caddy-to-backend request and the backup sidecar's readiness probe. The backend's plain
  HTTP port is used only by its own in-container healthcheck. Keep Grafana on a private
  management address and trust `tls/monitoring.crt` when opening it through an SSH tunnel.

A copy of the encryption keyring is kept at `backups/keyring/chronicle-keyring.per` under
that state directory so the backup set can also remount the data volume itself. **Back up
the whole state-directory `backups/` tree as one unit**,
and keep it somewhere other than the disk holding the data volume.

A dump becomes `last/<active-db>-latest.sql.gz` only after its scratch restore and
cleanup succeed. The adjacent verified marker binds the active database, timestamp,
and SHA-256; `verify` and `doctor` require it even when TDE is disabled. Verification
requires twice the larger live-database or uncompressed-dump size additionally free
on PostgreSQL storage. Doctor projects the retained gzip footprint separately against
backup storage. Startup/dependency/verification deadlines default to 3600 seconds.
Backup readiness (`BACKUP_STARTUP_TIMEOUT_SECONDS`), restore startup
(`RESTORE_START_WAIT_TIMEOUT_SECONDS`, falling back to `START_WAIT_TIMEOUT_SECONDS`) and
update startup (`UPGRADE_WAIT_TIMEOUT_SECONDS`, falling back to `START_WAIT_TIMEOUT_SECONDS`)
accept positive integer seconds above that default without a maximum. Startup uses one
cumulative budget for PostgreSQL, initialization, migration, writers and backup launch.
Allow time for all stages together. Backup readiness has its own limit.
When another operation holds the backup lock, the consent startup check,
the encrypted backup before a TDE key change and the keyring copy each wait
up to `BACKUP_VERIFY_TIMEOUT_SECONDS` (default 3600 seconds) for that lock.
A timeout stops the operation. Chronicle never skips the lock.
A successful `restore --no-start` writes a durable stop marker, so cron and reboot
reconciliation leave writers stopped until an explicit `up`. When
`CHRONICLE_RECONCILE_ENABLED=false`, `up` starts the services but leaves
the schedule off and the marker in place. To resume automatic restarts,
enable reconciliation in `.env` on a host with cron and run `./chronicle up`.
Never remove the marker by hand.

## Recover a missing PG19 keyring

Keep PostgreSQL running. Its cached keys may be the only reason the data is
still readable. If the file exists, preserve it. Do not rename or delete it
to make this command run.

If a backup cannot confirm that the database and WAL keys use the configured
keyring, keep the server running and preserve the key files. Run
`./chronicle doctor` and check that both providers point to the same
`chronicle-keyring.per` file. A provider mismatch does not establish that
a file is missing. Do not start a missing-file recovery on that basis.

When `./chronicle doctor` reports an expected database or WAL generation,
the name comes from the running server. Two different keys can share
the same name. Even a working key can use a different provider from the
one the backup contains. Preserve both files and check the backup on an
isolated copy before attempting a restart.

For a missing file on a running installation with one enrolled restic
repository, run `./chronicle keys restore-from-backup` from the installed
directory. Expect a service interruption after the candidate passes its
checks. The command requires a verified scheduled backup that proves the
same cluster, database, timeline, key generations and file contents. A
backup made before a key rotation cannot supply the new key.

Both release bundles and pinned source builds can run this command.
Count every enrolled repository, including disconnected disks. A verified
backup can restore the key even if consent changed before phone coverage
was published. Restoring the key grants no additional phone coverage.

If the command refuses the backup, keep the original server running and
preserve its disks and backups. If interrupted during recovery, retry the
same command in the same directory. Keep the journal intact. Check
`./chronicle doctor` and make a new verified backup after recovery.
For a lost server, check the [fresh-host recovery limits](#recover-onto-a-fresh-host) first.

## Move an existing installation to another disk

These commands are for the development bundle on Linux. They require a running
database and backup service, local Docker, rsync with ACL support, and administrator
access. Keep an independent backup. Moving backups to the database disk means that
one disk failure could destroy both copies.

PostgreSQL needs per-file ownership. Chronicle refuses exFAT and VFAT
for the database even when the mount presents every file as owned by
PostgreSQL. These filesystems can hold encrypted restic backups if their
write, sync and locking checks pass. Hard-link rotation requires a
filesystem that supports hard links.

1. Mount the new disk. Run `./chronicle storage` to see the current locations.
   Ask your administrator to confirm disk encryption and arrange for the disk to
   mount before Docker starts. Run `sudo -v` in the same terminal before
   moving, recovering or cleaning up storage. While working, Chronicle asks
   sudo once a minute to refresh that authorization without prompting. It
   pauses these requests while waiting for you to confirm a move or deletion.
   If authorization expires, run `sudo -v` again and follow step 4 for an
   interrupted move.
2. Replace `/mnt/study` with an existing absolute folder on the new **local**
   disk. Run `./chronicle storage probe database /mnt/study` and then
   `./chronicle storage move database /mnt/study`. Review the paths before
   typing `yes`. Enter cancels. Chronicle creates subfolders under
   `/mnt/study/chronicle` for the database, its disk marker and key store.
   Uploads pause while Chronicle copies and verifies the stopped database.
3. To move the main backups instead, use `./chronicle storage probe backups /mnt/archive`
   and `./chronicle storage move backups /mnt/archive`. The database stays up.
   The new copy must pass a restore test. Encrypted repositories also need
   independent proof that the restored consent history is current. If that proof
   is unavailable, the existing repository remains authoritative.
4. After an interruption, keep both copies. From the same release directory, run
   `sudo -v` and `./chronicle storage recover`. Before commit this restores
   the original settings and verifies the original database. After commit it
   keeps the new copy because it may already contain newer records. Leave the
   journal in place if recovery fails. Run `./chronicle storage` to see retained copies.
5. Run `./chronicle verify`. After the move, the inactive copy is stale. To
   remove it permanently, run `./chronicle storage cleanup` for database storage
   or `./chronicle storage cleanup --backups` for backups. Check every path and
   type `delete` only if all listed copies can be removed. Enter cancels.
   Cleanup requires a completed move and another restore test. It does not
   remove failed copies or authorize deletion after an unrelated restore.
6. To return to an earlier disk, move the **current** data to a new folder on it,
   or use its previous folder after verified cleanup. Restoring an old settings
   file would lose access to writes accepted after the move.

## If PostgreSQL identity verification fails

Keep the state directory, including `.chronicle-database/system-id`, with its deployment.
A missing, empty or different database volume can mean that Docker is looking at the wrong
host or Compose project. Check `docker context show`, the project in `.env` and
`docker volume inspect VOLUME_NAME` for the original PostgreSQL volume. Preserve the
backups and keyring. Never create or edit the identity file to make startup proceed.

If the original storage is available, reconnect it and retry startup. After an interrupted
first setup, run `./chronicle up` from the same directory with the same configuration.
If the container disappeared, Chronicle checks for empty storage or the original
initialization proof before accepting another container. Preserve any volume it cannot verify.

### Replacing lost storage

If the original volume or identity is lost, first confirm the Docker context, project,
destination, study and backup provenance independently. Preserve all surviving files and
volumes. Stop if any of those checks is uncertain. Empty storage has the same
[consent history limits as a fresh host](#recover-onto-a-fresh-host), even with
`--replace-database`. A dump can predate a participant withdrawal. When the current database is
unavailable, reconcile withdrawals and other protected changes from independent records
before exposing the replacement to participants or researchers.

On the installed deployment, `--replace-database` authorizes restoring the reviewed dump
over a replacement cluster or initializing missing storage. The target must be either a
verified existing database with its own keyring or empty data and keyring storage. Keep
an orphaned keyring aside with its original data. Never combine it with a blank data volume.
Follow the [digest review](#restore) below. Confirm the destination Compose project
against the installation record. Use the full option names. For empty or missing data
and keyring volumes, replace `PROJECT` with the confirmed name.

```bash
./chronicle restore --replace-database --target-project PROJECT --target-system-id empty --no-start "--trusted-sha256=${TRUSTED_SHA256}" /backups/reviewed-recovery.sql.gz
```

For a populated destination, replace `empty` with its independently recorded PostgreSQL
system identifier. Encrypted storage also requires `--target-keyring-sha256 SHA256`.
Obtain that digest from a trusted copy of **the destination's** `backups/keyring/chronicle-keyring.per`
preserved after its last key rotation. The digest of the SQL dump belongs in
`--trusted-sha256`. A file from the suspect volume cannot independently establish the
pairing. If the destination records are unavailable, preserve both volumes and recover
onto independently verified empty storage.

The command can replace existing data. It verifies the target before stopping writers,
records the intended replacement, then binds the new system ID only after successful
replay. Keep the deployment isolated through verification. Follow [interrupted restore
recovery](#interrupted-restore-recovery) if interrupted. After verifying protected changes,
run `./chronicle up` and `./chronicle verify`. Follow [Secure the restore files](#secure-the-restore-files)
through the final doctor check. Take and verify a new backup before retiring the old recovery set.

### What the identity checks assume

Restrict Docker and host administration to trusted operators. A host administrator can
fabricate the pre-upgrade source record, retag a local image, change a marker while a dump
is being checked or invoke internal hooks directly. The checks assume these inputs remain
under trusted control. Keep storage and mounts stable throughout an operation and while
containers can restart automatically. Docker restart policies do not run the launcher.
A volume swap between verification and a new connection can escape the checks.
Keep each installation's state and identity directories separate and free of symlinks.
Keep the previous release pointed at the original state directory until an interrupted handoff finishes.

## Automated backups (recommended)

Enable the overlay:

```ini
# .env — retain the existing mode overlay and append backups.yml
COMPOSE_FILE=docker-compose.yml:overlays/mode-behind-proxy-internal.yml:overlays/backups.yml
```

```bash
./chronicle check
./chronicle up
```

Dumps land in `${CHRONICLE_STATE_DIR:-.}/backups/` on the host, rotated
daily/weekly/monthly. `./chronicle setup` asks how long to keep each tier
(`BACKUP_KEEP_DAYS`, `BACKUP_KEEP_WEEKS`, `BACKUP_KEEP_MONTHS`): a number, or `all` to never
delete that tier. It suggests the backup image's own defaults (7 days, 4 weeks, 6 months);
answer from the institution's approved retention schedule.
A setup that reads its answers from a pipe gets no suggestion and must answer. Compose refuses
to start the backup sidecar until the values are set; nothing is pruned on a Chronicle-chosen clock.
`0` is not "no limit": it keeps only the newest dump of that tier.
The sidecar stages a run under `backups/.backup-stage/` and checks each dump by restoring
it into a temporary database. A failed run blocks retention and discards unpublished dumps.
The next run clears interrupted staging files. A lock conflict or timeout is a failed backup.
Inspect the backup logs before retrying. Keep capacity for the full run and its restore checks.
Before replacing tier links or deleting expired copies, it checks that every database has
a verified dump from this run with the expected PostgreSQL cluster identifier, filename
and digest. A failed identity check or low disk space leaves existing copies in place.
If the host clock repeats a second, both scheduled snapshots
get distinct files under `last/`. Tier links and the verification marker advance to the new copy.

The sidecar records UTC and kernel uptime in `.backup-retention-clock.json`. When these readings
prove a clock step of more than five minutes, it logs the change and starts a full retention period
for existing history. New calendar-tier files get a distinct suffix to protect earlier snapshots
of a repeated day, week, or month. Across restarts the sidecar keeps the uptime it already measured
and adds the uptime of the new boot. It leaves the unmeasured interval between boots out of pruning
calculations. Check host UTC if the log reports a discontinuity. On the first run after an upgrade,
existing history starts a full retention period if its clock record is missing. A fresh installation
starts with its ordinary calendar filenames.

The running sidecar also compares the wall clock with kernel uptime every minute. A difference of
more than five minutes tells go-cron to finish any active dump and exit. Docker restarts the
sidecar, which checks its dependencies, takes a startup dump through the normal verification path,
and rearms the configured schedule.

The default `BACKUP_SCHEDULE='TZ=UTC @daily'` takes a dump at 00:00 UTC every day.
The previous default, `@daily`, also runs at 00:00 UTC even if the backup container uses
another time zone. The interval stays at 24 hours through daylight-saving changes.
To choose a different time, set `BACKUP_SCHEDULE` in `.env`. It accepts what the
sidecar's scheduler (go-cron, robfig/cron v3) accepts: a cron line of five fields (`0 3 * * 1-5`)
or six with leading seconds, with `*`, lists, ranges, steps and month or weekday names, optionally
prefixed by `TZ=<zone>`; `@hourly`, `@daily`, `@midnight`, `@weekly`, `@monthly`, `@yearly`,
`@annually`; or `@every <duration>` (`@every 6h`, `@every 1h30m`, `@every 1.5h`). When both the
day-of-month and the weekday field are restricted, the dump runs on days matching either one.
`./chronicle check` and `up` refuse a value the scheduler would reject or that never runs (such
as `0 3 30 2 *`), since the sidecar would otherwise sit idle. A backup is overdue once it is older
than the schedule's longest gap between runs plus 12 hours (36 hours for `@daily`, 3.5 days for
`0 3 * * 1-5`, 7.5 days for `@weekly`). `./chronicle verify`, `doctor` and the `backup-stale`
alert all use that window. Other unprefixed schedules use the container’s time zone (UTC in
the shipped configuration). With an explicit zone, the window
follows that zone's daylight-saving changes: a run at a wall time the change skips does not happen
(`TZ=America/Santiago @daily` waits 47 hours across the September change, so it is overdue after
59 hours), and a run in a repeated hour happens twice. To avoid that gap on an installed
server, set `BACKUP_SCHEDULE='TZ=UTC @daily'` and run `./chronicle up` to apply it.
Run `./chronicle backup` for an immediate recovery point.

Setup, `./chronicle check` and `./chronicle doctor` warn when the backup filesystem cannot hold
the chosen retention (the newest dump size times the number of dumps kept) and still keep
`MIN_FREE_DISK_GIB` free. A backup run that starts with less free space than `MIN_FREE_DISK_GIB`
fails without pruning history. Increase the backup volume's capacity or free unrelated
space, then run `./chronicle backup` and `./chronicle verify`. Keep your recovery
copies intact. Shortening retention cannot free space before the next verified run.
The `backup-stale` alert warns when a verified backup becomes overdue.
For a fresh installation, choose its backup directory explicitly. Copy reviewed compatible
backups there before running the guarded restore.
Copy encrypted backups to a separate host or storage account so a failed database disk
does not destroy the recovery copy.
Encrypt the complete backup directory, including the keyring, into a staging directory and
sync only that directory.

Generate the AES-256 archive passphrase once on a trusted offline workstation. Mount the
custodian's encrypted removable medium at `/media/chronicle-backup-key`. The command writes
32 random bytes as 64 hex characters directly to a new file and refuses to overwrite it.

```bash
(
  set -euo pipefail
  umask 077
  mountpoint -q /media/chronicle-backup-key
  set -o noclobber
  openssl rand -hex 32 > /media/chronicle-backup-key/chronicle.passphrase
)
```

Keep a second offline copy under separate custody and test recovery with it. Store both
apart from the dumps, the staging directory and the off-host account. Keep the old private
decryption key for any retained archives encrypted to a GPG recipient. Record custodians,
authorized access, the approved off-host recipient and the international-transfer assessment.

For each copy, mount the key medium read-only at the same path on the trusted backup host.
Run the block as an account permitted to unmount the medium. It publishes the encrypted
archive and unmounts the key before the sync. Disconnect and secure the medium afterward,
including after a failed run.

```bash
(
  set -euo pipefail
  umask 077
  install -d -m 0700 /absolute/chronicle-state/backups-encrypted
  archive_tmp=/absolute/chronicle-state/backups-encrypted/chronicle-backups.tar.gz.gpg.partial
  trap 'rm -f -- "$archive_tmp"' EXIT
  tar -C /absolute/chronicle-state/backups -czf - . |
    gpg --symmetric --cipher-algo AES256 --batch --pinentry-mode loopback --no-symkey-cache \
      --passphrase-file /media/chronicle-backup-key/chronicle.passphrase >"$archive_tmp"
  mv -f "$archive_tmp" /absolute/chronicle-state/backups-encrypted/chronicle-backups.tar.gz.gpg
  trap - EXIT
  umount /media/chronicle-backup-key
  rclone sync /absolute/chronicle-state/backups-encrypted remote:chronicle-backups
)
```

The sidecar takes one dump immediately after PostgreSQL is accepting connections and the
backend has completed Flyway migrations. It performs those checks inside its own startup
wrapper because Docker restart policies do not re-run Compose `depends_on` conditions
after a host or daemon restart. The default 3600-second (60-minute) bound is controlled by
`BACKUP_STARTUP_TIMEOUT_SECONDS`; a timeout leaves the scheduler stopped and the restart
policy tries the readiness sequence again instead of recording a failed initial backup.

> The stack requires `scram-sha-256` for *all* connections, including the local socket inside
> the container. The command below consumes the password already present in the PostgreSQL
> container; it does not export the host `.env` or put a password in Docker argv.

## Trigger one backup now

```bash
./chronicle backup
```

`backup` checks the active deployment owner and incomplete-operation interlocks under the
shared operation lock. It recreates only the configured backup sidecar as the operator uid
and waits for a new restore-verified dump and healthy scheduler. A failed run returns nonzero;
inspect `./chronicle logs db-backup` and `./chronicle doctor` before maintenance.

The restart-safe wrapper waits for PostgreSQL and the migrated backend, then the pinned
backup image's `BACKUP_ON_START` path writes an ordinary `.sql.gz` into the same rotated
backup tree used by `./chronicle restore`. A custom-format `pg_dump` written elsewhere is
not accepted by the guarded restore command; keep one backup format and one tested path.

## Restore

Before restoring, independently review the dump's source and record the expected SHA-256
digest through a trusted operator record. A `.sha256` file distributed beside the dump is
not independent provenance. Set `TRUSTED_SHA256` to that reviewed, lowercase 64-character
digest; `./chronicle restore` checks it and gzip integrity before acquiring the restore lock
or stopping writers. For a locally generated backup, review its source and operation record
before accepting that backup's digest for a manual restore.
Signed release installations require a Chronicle-stamped dump from the same release or
an older supported post-reset release. The release header is inside the hashed compressed
dump. A reviewed SHA-256 does not waive a missing header, a pre-reset version, or a newer
producing release; these inputs are rejected before writers stop.

```bash
TRUSTED_SHA256='<reviewed lowercase 64-character SHA-256>'
```

```bash
./chronicle restore "--trusted-sha256=${TRUSTED_SHA256}"
```

That restores the newest dump the backups overlay wrote
(`backups/last/chronicle-latest.sql.gz`). To pick a different one:

```bash
./chronicle restore "--trusted-sha256=${TRUSTED_SHA256}" /backups/daily/chronicle-20260809.sql.gz
```

The command resolves the selected container path below the host's configured `backups/`
directory and checks its gzip integrity before causing downtime. It then acquires
`${CHRONICLE_STATE_DIR}/.chronicle-restore.lock`, refuses to overlap an upgrade or secret
rotation, and stops the backend, dashboard proxy, database-initialization job, and backup
sidecar. It verifies those services are no longer running before invoking the destructive
one-shot restore service. If stopping or verification fails before that invocation, the
database is unchanged; the command restarts exactly the application services that were
running beforehand and releases the restore lock. A failed compensating restart is reported
separately so the operator can repair Compose and run `./chronicle up`.
Running the `restore` service directly with Compose is rejected because it cannot prove that
application writers are stopped.

Before the restore service drops anything, it writes the current database to
`backups/pre-restore-<timestamp>.sql.gz`, so restoring the wrong dump is recoverable. It
stops on the first error rather than continuing, and prints how many tables and rows landed
and whether they are encrypted. It also checkpoints current withdrawal receipts, revoked
mobile-key identifiers, withdrawn participants, deletion operations and
deletion tombstones in an owner-only schema that the selected dump cannot overwrite. Secret
hashes and credential values are never copied into this checkpoint.

The command also writes a mode-`0600` companion next to the safety dump, named
`pre-restore-<timestamp>.<suffix>.continuity.sql.gz`. Keep the safety dump and companion
together in the same protected backup set until reconciliation succeeds.

An update keeps an **unencrypted** recovery copy at the top of backup location 1.
Keep that directory owner-only (0700) and the file owner-only (0600). Share only
the encrypted repository. Starting with 2026.12.23, `./chronicle doctor` warns about
an update copy whose path, file identity, size and modification time match its local record in
`.chronicle-database/`. Scheduled repair can continue. The record is for detection
only. It does not verify the contents. Restore still requires independent verification of the digest.

A loose dump without a matching record still fails the check. This includes copies
from older updates, moved files, unfinished dumps and the pre-restore copies
(`pre-restore-*.sql.gz`) left by a full rollback. Check for any
active recovery operation and verify the copy against its trusted digest. Preserve
any needed recovery files together in separate protected storage before removing
them from the backup location. Apply the approved retention schedule there too.

These safety dumps in the `backups/` root are outside the daily/weekly/monthly rotation.
The post-backup hook reclaims expired safety copies only after the sidecar verifies
every database in the current run and checks the retention clock. A previous backup
from another PostgreSQL cluster cannot authorize deletion. Copies expire only under the operator-selected
`PRE_OP_BACKUP_KEEP_DAYS`, which `./chronicle setup` asks for (days, or `all` to keep every
safety dump). Answer from the approved retention schedule and record
any incident hold and its review. The hook keeps the safety dump named by each active
upgrade, rollback or restore journal and its continuity companion, even when a backup
runs during verification. Symlinks protect the resolved backup and its companion.
Once the journal retires, normal retention resumes. A crash during cleanup can leave
a hold behind. The low-disk diagnostic lists outstanding holds. Run `./chronicle verify`
to take the operation lock and clear orphan holds. Active journals retain their holds. Preserve
any copy needed longer before scheduled pruning. The companion is
the recovery copy of the owner-only checkpoint if the database volume is lost before the
current backend records its reconciliation receipt; it is not an ordinary application dump
and must never be restored into a running or previous-release backend.

After the dump lands, the restore service revokes every checkpointed mobile key and reapplies
`NOT_ENROLLED` before an application process can start. The current backend then blocks its
own startup while it validates the checkpoint digest and row counts, replays immutable
withdrawal receipts, and verifies any exact completed operation/tombstone proof already
present in the restored snapshot. For every completed proof the snapshot does not already
contain exactly, it rebuilds deletion steps from the current canonical asset registry and
physically re-erases the rows. It appends an immutable
`restore_continuity_reconciliations` receipt and drops the transient checkpoint in the same
transaction. An erasure an owner had started but not finished returns as `FAILED` and resumes on the
scheduler's next pass; a request nobody started stays pending. A conflict, missing relation,
changed digest, or incomplete erasure proof leaves the backend unhealthy and stopped with the checkpoint
preserved for diagnosis. Do not remove `chronicle_restore_continuity` manually.

**Restore time.** The command prints `Restore took N seconds.`, and every operation receipt
under `operator-receipts/operations/` records `durationSeconds`. Rehearse on a copy of your own
data and write down that figure as your recovery-time estimate; it grows with database size.
For reference: 61 s for a fixture database of 91 tables and
65,705 rows, including the bounded restart to a healthy stack.

On success, the command starts the complete stack with a bounded health wait; `db-init`
encrypts anything that arrived on plain heap. Confirm the restore receipt before reopening
external access:

```sql
SELECT checkpoint_id, source_schema_version, checkpoint_sha256,
       withdrawal_receipt_count, already_protected_deletion_count,
       replayed_completed_deletion_count, reconciled_at
FROM restore_continuity_reconciliations
ORDER BY reconciled_at DESC
LIMIT 1;
```

For release updates, use [upgrade and rollback](UPGRADE-ROLLBACK.md) and `./chronicle update`.
For recovery, use `./chronicle restore "--trusted-sha256=${TRUSTED_SHA256}"` with a reviewed
backup from the same release or an older post-reset release. The release version is included
inside the hashed compressed dump. A backup from a newer release is refused before services
stop or database mutation. Startup applies the target release's pending Flyway migrations.
Unheadered dumps and dumps from PostgreSQL 18 and earlier are refused even with a
reviewed digest. Schema and continuity checks are additional requirements after admission. Tooling
stamps every dump, including pre-restore and pre-rotation safety dumps and continuity
companions, with its producing release version. Keep the encryption state and credentials
listed below with your recovery materials.

## Recover onto a fresh host

**Stop before setup if the study has recorded or pending consent events, or if
you cannot confirm its history.** A SQL dump alone cannot show whether someone
withdrew after the backup. A fresh server cannot recreate the independent
consent history from that dump. Keep the target offline. Preserve the original
encrypted repository, registration, signing keys, both backup passwords and
the entire `.chronicle-consent/` directory, including any pending files.
Do not initialize a new repository, edit the cursor or discard a consent record
to make startup succeed. Even a dump with no events can predate an enrollment.

For an encrypted backup, review the
[replacement procedure and its limits](#installed-replacement-commands-for-a-disposable-rehearsal)
with the recovery owner. Those commands are for disposable rehearsals only.
If the source is lost, keep the recovered copy offline. A verified backup alone
does not authorize reopening the study. Do not pass a restic repository to the
SQL restore command.

Use the steps below only for a reviewed, release-stamped PostgreSQL 19 SQL dump
from the same Chronicle release **before the first consent event**. The restore
checks for the initial consent cursor and an empty consent outbox inside its
transaction. If the check fails, Chronicle rolls back the database changes.
Keep the safety copy and the reviewed dump private. Do not run `up` after a
refusal. Use the original PostgreSQL 18 release for a V17 dump.

Install and verify the same signed release on an isolated replacement host with fresh
volumes. Follow Quick start only through extraction: **do not run `up` before restore**.
Setup's ordinary "Next: up" message is for a new study installation. The first setup on a
host leaves the boot and 15-minute reconciliation paused, so nothing starts the stack before
the restore. The explicit `up` after it resumes reconciliation only if enabled.

Restore the approved configuration and TLS material and select the intended
state directory. Use a new, empty backup folder. Keep all original backups.

```bash
./chronicle setup
```

If setup asks you to save backup passwords, run `./chronicle passwords setup`
in a private terminal and finish registration before staging the dump. Skip
this step on releases without encrypted backups. Do not run `up` yet.

Copy the reviewed dump into the protected primary backup folder as
`reviewed-recovery.sql.gz` (mode `0600`). Keep the original in secure storage.
Recover any outstanding continuity companion under the recovery owner's
review before reopening access. Use the original dump's independently
recorded digest as `TRUSTED_SHA256`.

```bash
(
  set -euo pipefail
  ./chronicle restore --no-start "--trusted-sha256=${TRUSTED_SHA256}" /backups/reviewed-recovery.sql.gz
  ./chronicle up
  ./chronicle verify
)
```

The guarded restore starts only its PostgreSQL and `db-init` dependencies before loading
the dump. It leaves `migrate`, backend and other writers stopped until the explicit `up`.
This ordering restores the original participant-token key before any fresh migration can
generate a competing key. `up` then runs migrations and continuity reconciliation. Preserve
the original backup set until the recovery owner has checked counts, credentials, the
continuity receipt and later corrections. An existing initialized installation still enforces
token-key continuity. If a replacement was already initialized with `up`, retain it for
diagnosis and repeat on isolated fresh volumes; do not disable the key check or overwrite
the protected checkpoint.

### Secure the restore files

Keep the host isolated. Continue only after restore, startup and verification
succeed, the recovery owner has checked continuity, and no recovery is in
progress. If a command failed, leave the files in place and follow
[interrupted restore recovery](#interrupted-restore-recovery).

The staged SQL dump and the safety copy contain unencrypted data. With
encrypted backups configured, `doctor` fails if either remains beside the
repository. Keep the original backup set. Move only this restore's files
together to private encrypted storage before the final check.

Set three variables in the same terminal before running the commands below.

- `BACKUP_DIR` is the absolute host path of backup location 1, normally
  the state directory's `backups` folder. Use the configured folder if different.
- `SAFETY_FILE` is the exact `pre-restore-…sql.gz` filename printed by this
  restore, without `/backups/`. If the restore printed a withdrawal record,
  confirm its matching `.continuity.sql.gz` file is present before proceeding.
  An empty target may have no companion.
- `RECOVERY_DIR` is a **new** absolute folder name under a private, encrypted
  directory outside both backup locations. Keep it under the same retention
  policy as the original backup.

```bash
(
  set -euo pipefail
  [[ "$BACKUP_DIR" == /* && "$RECOVERY_DIR" == /* ]]
  [[ "$SAFETY_FILE" =~ ^pre-restore-[0-9]{8}T[0-9]{6}Z[.][[:alnum:]]{6}[.]sql[.]gz$ ]]
  safety="$BACKUP_DIR/$SAFETY_FILE"
  companion="${safety%.sql.gz}.continuity.sql.gz"
  files=("$BACKUP_DIR/reviewed-recovery.sql.gz" "$safety")
  if [[ -f "$companion" ]]; then files+=("$companion"); fi
  for file in "${files[@]}"; do [[ -f "$file" && ! -L "$file" ]]; done
  mkdir -m 700 -- "$RECOVERY_DIR"
  mv -- "${files[@]}" "$RECOVERY_DIR/"
  ./chronicle doctor --json
)
```

If the move fails, check both locations before retrying. If `doctor` still
reports a loose dump, investigate it separately. Do not delete recovery files
or move the encrypted repository or keyring.

## Interrupted restore recovery

Keep external access closed. Correct the reported disk, certificate, port or runtime
failure first. Preserve the failed command's output, operation receipt, Compose logs,
`${CHRONICLE_STATE_DIR}/.chronicle-restore.lock/` (owner PID, phase, file and target ID), the
safety dump and its continuity companion. Never remove the lock, mutation marker or
`chronicle_restore_continuity` schema to make ordinary startup proceed.

One rule decides what recovery may do, for `restore --recover` and for rollback alike. A
`database-restored`, `starting-services` or `verified` phase means the database was replaced.
An earlier phase (`prepared`, `stopping-services`, `restoring`) without
`backups/.chronicle-restore-mutation-started` means the restore stopped before changing the
database: restore writes that marker before its replacement transaction begins. An earlier
phase with the marker is uncertain. Rollback skips its replay for a replaced database and
replays its reviewed dump otherwise. An interrupted rollback also checks its release,
dump, SHA-256 and target against the original operation. If those records are missing or
disagree, preserve both journals and have the recovery owner review them before proceeding.

For a replaced database, or one the restore never changed, run from the active release:

```bash
(
  set -euo pipefail
  ./chronicle restore --recover
  ./chronicle verify
)
```

After a successful recovery and verification, check continuity before moving
any files. If the database was replaced, follow [Secure the restore files](#secure-the-restore-files)
before the final health check. Use the actual reviewed dump name if it differs
from the example. If the database was unchanged, keep any files needed for a
retry. Once recovery is complete, secure any remaining unencrypted dumps in
private encrypted storage and run `./chronicle doctor --json`.

Recovery holds the same operation lock and checks the active release owner. It requires
the recorded restore PID to have exited and no running restore container (including
one-offs). For a replaced database it checks the live database catalog, then retries startup
and its health/continuity checks without replaying the dump. Only a successful startup
retires that exact restore lock. Another startup failure keeps it. For an unchanged database
it retires the lock and restarts the application services (with `--no-start`, it leaves
them stopped behind a stop marker).
Use `./chronicle restore --recover --no-start` to stop and verify every application writer,
retire a proven completed restore and leave a durable stop marker; only an explicit
`./chronicle up` resumes writers. Failure to stop a writer preserves the restore lock.

For an interrupted fresh or replacement restore, initialization alone does not establish
that the dump was applied. When Chronicle reports that replay never occurred, run
`./chronicle restore --recover --no-start` and retry the original reviewed restore with
the same digest, project and destination options. Keep `--target-system-id empty` on a
retry of an originally empty destination even if PostgreSQL now has a system identifier.
The `.chronicle-database/restore-required` record blocks startup and backups until replay
succeeds. Keep it and the reservation intact.

If Chronicle reported **dump rejection confirmed**, the restore script either rejected
the dump before mutation or confirmed that PostgreSQL rolled back the transaction.
For example, the dump may have failed the participant-token key check. Keep services
stopped and run `./chronicle restore --recover --no-start`. Investigate the mismatch
and independently verify the corrected backup, including its study, key history and
SHA-256. Never disable the continuity checks.

To approve the corrected backup, repeat the [replacement command](#replacing-lost-storage)
with the original project, destination and any required destination keyring digest.
Use `--replace-database` even if the first attempt was a fresh installation. Add
`--supersede-sha256 OLD` with the **rejected** dump's digest. Supply the **corrected**
dump's digest in `--trusted-sha256 NEW` and its path under `/backups`. Chronicle checks
the recorded rejection and the actual PostgreSQL system identifier, including for a
destination originally approved as `empty`. A missing mutation marker alone cannot
authorize this change.

If interrupted during this change, use the recovery procedure above. After an unchanged
recovery, check the `digest` field in `.chronicle-database/restore-required`. If it still
holds the rejected digest, retry with `--supersede-sha256 OLD`. If it holds the corrected
digest, retry the corrected dump without that option. Startup remains blocked throughout.

If initialization stopped before PostgreSQL recorded its proof or before the keyring
could be verified, preserve the incomplete data and keyring together. With the same
project and reviewed dump, make separate empty storage available for **both** volumes.
After retiring an unchanged restore lock as above, repeat the empty replacement command
with `--abandon-reservation`. This permits a new initialization only after Chronicle
verifies that both volumes are missing or empty. It never erases an incomplete cluster.
The approved digest must stay the same through abandonment. `--abandon-reservation`
cannot be combined with `--supersede-sha256`.

After a committed replay, `--recover` can
start PostgreSQL alone to verify the recorded target before restarting dependents.

For an uncertain phase or missing/corrupt metadata, the outcome is not proven and recovery
refuses to retire either marker. Confirm the recorded PID and all restore containers have stopped;
have the recovery owner review PostgreSQL transaction logs and the database state. If the
outcome cannot be established, preserve the entire installation and check the
[fresh-host recovery limits](#recover-onto-a-fresh-host) with the recovery owner. Do not start writers against an
uncertain database. This also avoids destroying the evidence or accepting an incomplete
continuity checkpoint. If an update owns the outer recovery journal, use
`./chronicle update` from its recorded recovery owner, following
[upgrade and rollback](UPGRADE-ROLLBACK.md#failed-or-interrupted-updates). Standalone
`restore --recover` refuses that outer lock: the updater owns retrying its recorded dump
or reusing a proven completed restore, and shares the process/container checks above.
Its journal must remain intact.


## What to back up besides the database

- Protect the entire independent consent directory (`.chronicle-consent/` by
  default), registration in `.chronicle-passwords/` and signing material in
  `.chronicle-receipts/`. Keep them current and separate from the encrypted
  repository. Keep the two backup passwords separately. Never run two active
  copies of the same consent authority.
- `.env` — your secrets (store in a password manager, **not** next to the dumps).
- The configured `${CHRONICLE_STATE_DIR:-.}/tls/` directory. Own-TLS mode stores the
  supplied production certificate and key there; internal-dashboard modes also store the
  internal-listener certificate pair. Production TLS uses supplied files; Chronicle does not
  obtain or reissue production certificates. Keep an encrypted copy for rebuilds.

## Verify off-host copies

After each sync, compare the remote copy and test decryption. Record the approved copy
schedule and review frequency in the recovery plan below. Each parenthesized block runs in a subshell and
stops at its first failed command, so it prints its success line only when every step succeeded.

1. On the host, check that the encrypted staging directory matches the remote copy, file by
   file (size and checksum):

```bash
(
  set -euo pipefail
  rclone check /absolute/chronicle-state/backups-encrypted remote:chronicle-backups
  echo "remote copy matches the staging directory"
)
```

   Without rclone, compare checksum manifests from both sides. On the host:

```bash
(
  set -euo pipefail
  ( cd /absolute/chronicle-state/backups-encrypted && find . -type f -exec sha256sum {} + | sort -k2 ) >host.sha256
)
```

2. On the trusted recovery host, mount the offline recovery copy of the passphrase read-only
   at `/media/chronicle-backup-key`. Check that the off-host archive decrypts and contains a
   complete gzip tar stream. Unmount and secure the key medium after the check. A failed copy
   stops the block before it can verify an archive left in `./check/` by an earlier exercise.

```bash
(
  set -euo pipefail
  rclone copy remote:chronicle-backups/chronicle-backups.tar.gz.gpg ./check/
  gpg --decrypt --batch --pinentry-mode loopback --no-symkey-cache \
    --passphrase-file /media/chronicle-backup-key/chronicle.passphrase \
    ./check/chronicle-backups.tar.gz.gpg | tar -tzf - >/dev/null
  echo "decrypts and is intact"
)
```

## Recovery plan and exercise record

Keep a tested recovery capability and evaluate it regularly. The institution chooses its recovery
objectives and exercise frequency from its risks. Keep a recovery copy separate from the
database disk and verify host/storage encryption as well as off-host encryption.

| Recovery plan field | Approved value / evidence |
|---|---|
| Recovery owner / alternate / authority to reopen access | ___ |
| Maximum acceptable data loss (recovery point objective) | ___ |
| Maximum acceptable interruption (recovery time objective) | ___ |
| Backup and encrypted off-host copy schedule / destination / custodian | ___ |
| Host/storage encryption evidence / key custody and recovery evidence | ___ |
| Retention schedule rows for scheduled, pre-operation and off-host copies | ___ |
| Restore exercise frequency / next exercise / plan reviewer | ___ |

The scheduled backup's scratch restore is a database check. Exercise the full recovery
path on an isolated release and controlled data copy too. Use the guarded restore
procedure above, with an independently reviewed digest. Check the continuity
reconciliation receipt and deletion proofs. Reapply and verify later
rectifications before reopening restored data.
Record failed checks and have the recovery owner approve resumption only after they are
resolved.

| Exercise record field | Result / evidence |
|---|---|
| Date / scenario / executor / reviewer / isolated destination | ___ |
| Backup source, age and reviewed digest / encrypted copy used | ___ |
| Off-host retrieval and decryption / key recovery result | ___ |
| Restore operation receipt / observed data loss and interruption | ___ |
| Continuity receipt / verified deletion proof / correction replay checks | ___ |
| Application access and collection checks / verification and doctor results | ___ |
| Objectives met / failures / remediation owner and due date | ___ |
| Reopening approval / cleanup evidence / next exercise | ___ |

## Check that backups restore

Use the automatic database check and the periodic recovery exercise together.

- **Every scheduled backup.** The sidecar restores each dump into a scratch database the
  same way `./chronicle restore` does (same extensions, table access method and
  stop-on-first-error replay) and compares the schema version, public tables and study and
  participant counts with the dump's source snapshot before publishing it. `./chronicle verify`
  prints `active database has a fresh restore-verified dump` and `./chronicle doctor` shows
  its `backup` row as `ok` only while the newest checked dump is fresh. A failed check
  publishes no new verified dump. A hard stop or a cluster change may leave a scratch
  database named with the prefix `chronicle_restore_selfcheck_`. It may contain study data.
  Preserve it for the database administrator to check on the original cluster. A later run
  uses a new name and cannot clean up a previous run's database.
  Once the newest checked dump is overdue (the window in
  [Automated backups](#automated-backups-recommended)), `verify` and `doctor` fail, and with
  monitoring enabled `backup-stale` fires after its
  overdue condition holds for 900 seconds. `./chronicle logs db-backup` follows the last 100
  log lines and new output; look for `Restore self-check FAIL` and the preceding errors.
- **The full recovery path.** Off-host retrieval, decryption, guarded restore, continuity
  receipt and application checks are the periodic exercise in
  [Recovery plan and exercise record](#recovery-plan-and-exercise-record), on an isolated
  host at the frequency the plan sets.

Do not replay a dump by hand into another PostgreSQL. Dumps leave out `pgcrypto`,
`pg_stat_statements` and `pg_tde`, so such a replay can miss tables and functions even when its row
counts match.
