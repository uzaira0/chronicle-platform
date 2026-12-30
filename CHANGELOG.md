# Changelog

Use the actual build date in `YYYY.M.D` format for the release, archive,
image tags and changelog. If a candidate changes before publication, retire
its draft and verify the replacement by SHA-256. Keep published releases
immutable. Never borrow a future date for a rebuild.

## [Unreleased]

## [2026.12.30]

- Studies can offer the App Usage Survey on a shared iPhone. Enable it under
  Screen Time before the first enrollment and choose daily or hourly answers.
  Participants need a compatible iPhone app and Screen Time consent.
- The new 15-Minute Screen Time download compares fresh readings. Missing or
  stale readings leave the change blank. The server update does not schedule
  readings on the phone. Use the hourly download for totals.
- Large studies get faster compliance checks, Screen Time downloads and
  participant removal previews. If one study's count fails, the remaining
  studies still get their counts.
- Audit log rotation keeps separate archives when the log fills several times
  in one day. Restore recovery handles a refused restore and a paused schedule.
  Startup and database key rotation wait for a busy backup lock. The first
  backup allows more time for PostgreSQL to clean up its test database.
- A SQL dump can initialize empty PostgreSQL 19 storage only before the
  first consent event. Chronicle now rolls back a restore that would leave
  the new server unable to verify consent. Keep the original repository,
  signing keys and independent consent directory for recovery.
- The three forwarding services have more memory for emulated installations.
  The server download still includes the Play-signed Android app version 111.

## [2026.12.24]

- Custom storage setup, moves and backup password checks now keep the
  administrator authorization from your terminal. This also works when
  you choose a second backup folder.

- The signed server archive includes the Play-signed Android 111 app. The guided
  installer verifies the archive automatically. No separate app download is
  needed during server setup.

- The download page now offers Android 111. Turning off **This Is a Shared Device**
  hides the identification controls and clears any open prompt. Chronicle no longer
  asks who is using the device after unlock while sharing is off.

## [2026.12.23]

- The download page serves Play-signed Android 109. Shared Device Use lets you retry
  a failed save and distinguishes a swipe from an unanswered prompt.
- Credential rotation refreshes the setup containers used by scheduled repair
  so that repair cannot restore the previous metrics password.
- Scheduled repair can continue after an update leaves its owner-only SQL recovery
  copy. Chronicle warns that the copy is unencrypted. Unrecognized dumps still fail the check.
- The monitoring probe can measure the full VictoriaMetrics directory after a restart.
- Successful backup fingerprint reads finish with a commit so they no longer trigger
  a burst of reported database rollbacks.

- Inode alerts now ignore Docker’s one-inode masks under `/proc` and `/sys`.
- Grafana can load the signed VictoriaLogs plugin for the operational logs dashboard.

- Scheduled repairs can restart services after the first monitoring check.
  The alert history stays readable only by the account running Chronicle.
- Monitoring skips the legacy migration query on fresh PostgreSQL 19
  databases, avoiding a failed transaction on each poll.
- The Android download page explains Chrome’s APK warning in English and
  Spanish.

- Updates keep the consent history and signing key in the original state
  folder. If Docker cannot mount a required path, the backup check now
  identifies the missing mount without printing the host path.

- After an interrupted certificate renewal, startup retries the PostgreSQL
  identity check while the previous container shuts down. PostgreSQL now
  disconnects clients on shutdown and has 30 seconds to finish its checkpoint.

- Concurrent enrollments now wait for a consent decision being saved before
  checking the current signing key. A failed check still blocks signing.
- Container monitoring skips the protected Falcon service group on hosts
  where it is present.

- `./chronicle verify` now sends a supported Android build when checking
  that enrollment requires a one-time code.
- Servers running 2026.12.20 can update in place. Verify the encrypted backup
  before updating and retain the existing database, keyring and recovery files.
- Enrollment now tells the app when a study uses Original Chronicle.
- Scheduled storage checks use the operator’s user and group IDs. Setup repairs
  access to its reconciliation module while keeping runtime files private.
- Android 108 keeps upload problems visible in the app and limits upload
  alerts to one per enrollment in 24 hours, even if a problem clears and returns.
- Android 107 shows policy dates in the participant’s local time zone, preserves study titles,
  and clarifies who uses the device, how to withdraw and what Original Chronicle records.

## [2026.12.20]

**Fresh installations only.** Start with an empty project,
database and keyring. Leave existing servers and their backups untouched.

- The database and backup images both use Percona PostgreSQL 19. PostgreSQL
  compresses full-page WAL images with zstd. Chronicle stores sensor samples
  in compressed bursts and keeps Android usage text inline.
- Setup reserves the external encryption key store with Chronicle ownership
  labels. Compose volume removal leaves it intact. Never use volume removal
  on an earlier build, which can lose both the database and its keys.
- Startup verifies the PostgreSQL cluster before starting application services
  or automated backups. After an interrupted restart, it rechecks the cluster
  while PostgreSQL finishes stopping or starting. If the volume is missing, empty or belongs to another
  cluster, check the Docker context, project and original volume. Keep
  `.chronicle-database/system-id` with the deployment state.
- Encrypted recovery verifies the restored data against the backup and
  independent consent history. A recovered database remains isolated until
  outstanding consent and withdrawal decisions can be reconciled.
- Primary backup integrity checks and test restores wait up to 60 seconds
  for a consent write to finish. If the repository stays busy, the check
  stops without reporting success.
- A study can set an enrollment limit. Participants with a device count
  toward the limit while enrolled, paused or finished collecting. The
  dashboard shows how many places are taken. If two enrollments compete
  for the last place, only one can take it.
- If study webhooks are enabled, scheduling study deletion now records the
  event locally without queuing a webhook that quarantine would reject.
  Cancelling deletion still queues a status update for subscribed endpoints.
  Manual and automatic archiving now skip quarantined studies even if recovery
  restored their earlier lifecycle status. Automatic archiving records Chronicle
  as the actor so expired studies can be archived without a signed-in user.
- After database password rotation, the receipt signer reads the new password
  before checking consent so participants can finish enrollment.
- Android studies now collect and export App Usage, System Events, In-App
  Sections, Notifications and Shared Device Use separately. The combined
  download joins sections to the original app events and applies sharing
  answers to the time intervals they cover. A new study can choose the
  Original Chronicle layout before its first participant enrolls.
- The immediate Shared Device Use question offers Study Participant and
  Someone Else. The later daily survey also allows Study Participant With
  Someone Else and I Don't Know.
- Android and iPhone keep successive changes to the device sharing answer
  in order while offline. Android keeps a pending silence form answer
  until the server responds, even if another period of silence begins.
- On Android, Battery, Connection Status, Settings History and System Events
  can keep the collection notification visible even when the study does
  not ask who is using the device.
- iPhone studies can select Chronicle Diagnostics separately. The App Store
  build supports Screen Time and Shortcuts. Additional sensors require the
  research build.
- Android enrollment requires build 106 or later. Retire build 105
  test packages. The download requires a verified
  Play-signed package. Move study accounts off Internal before updating test
  devices. Promote to the study track only after verifying the published
  server and the study installation against the app.
- The apps retain queued records when a server reports that it needs an
  update. The dashboard shows refused uploads for the study and affected
  participants. Check these notices after installing or updating either app.

## [2026.12.12]

Self-host bundle and server: post-quantum key exchange on every TLS listener Chronicle
configures, no new RSA-2048 keys, one enrolled device per participant, and Android app usage kept
per device. Update in place with `./chronicle update`. The update runs six database migrations
(V12 to V17) while the application is stopped; they add and drop indexes, columns and database
rules and rewrite no stored row. Details of the TLS and key changes and the full key inventory:
selfhost/docs/POST-QUANTUM-CRYPTO.md.

### Changed

- Every TLS listener speaks TLS 1.3 and offers the ML-KEM hybrids X25519MLKEM768,
  SecP384r1MLKEM1024 and SecP256r1MLKEM768 first: the pool, public and dashboard listeners, Grafana,
  and PostgreSQL in every stack. Listeners that phones, browsers and load balancers reach keep X25519
  after the hybrids. The bundle's internal hops (web to backend, PostgreSQL) accept only the hybrids.
- Load balancers: the pool listener is TLS 1.3 only on a fresh setup. An update from 2026.12.7 or
  earlier behind a load balancer sets `POOL_LISTENER_MIN_TLS=tls1.2` so the load balancer keeps
  reaching the pool, and config-guard warns about it at every start. Enable TLS 1.3 and
  X25519MLKEM768 on the load balancer's server-side profile, then set `POOL_LISTENER_MIN_TLS=tls1.3`.
  BIG-IP needs 17.5.1 or later.
- cert-init generates P-384 keys signed with SHA-384 instead of RSA-2048. An existing RSA-2048 CA is
  kept, because the load balancer or researchers' machines trust it, and is warned about at every
  start; the certificates it signs are reissued as P-384 on the next start. Replace the CA when the
  trust can be updated (selfhost/docs/SECRET-ROTATION.md).
- Dashboard session tokens are HS512 when `JWT_SECRET` is 64 bytes or longer, which setup and
  `./chronicle rotate-secret jwt` now write. A shorter secret keeps signing HS256 until its next
  rotation; sessions survive the update and the rotation.
- PostgreSQL TDE creates new keys with AES-256.
- A participant has one enrolled device at a time (V15). While one device is enrolled, the server
  refuses a second device's enrollment for that participant ("Participant already has an enrolled
  device") until the first is revoked.
- Android app usage is stored per enrolled device (V13, V14), so identical events from two devices
  stay two rows. The Android usage download has two more columns, in CSV and in every JSON version:
  `random_device_id` and `uncertain_reread` (true or false; empty for rows stored before this
  release). Preprocessors must accept both.
- Every download has one fixed row order: diary and questionnaire downloads by submission, sensor
  rows by sample time and then sample id.
- The database image is Percona Distribution for PostgreSQL 18.7.1-2 (PostgreSQL 18.7, pg_tde
  2.2.2). It uses the data directory of 18.7.1-1 as it is.
- V16 drops the two single-column indexes on Android sensor rows (study and device); the study,
  participant and sample time index serves every export, erasure, purge and study count. V17
  indexes five foreign keys and installs `pg_stat_statements` in the application database, and a
  restore recreates it.
- The `./chronicle` preflight warns when the host clock is not synchronized or no time-wait service
  is enabled. Monitoring alerts when the host clock is unsynchronized or off by more than 0.05 s
  (selfhost/docs/MONITORING-RUNBOOK.md, Host time setup).

### Removed

- The server's RS256 token mode and its `/.well-known/jwks.json` endpoint. Only the server verified
  those tokens. A Docker deployment that still sets `JWT_ALGORITHM=RS256` keeps running: the
  backend signs with `JWT_SECRET`, logs a warning to remove the setting, and RS256 sessions sign in
  again. The self-host bundle never passed `JWT_ALGORITHM` to the backend.
- The server's comparison of its own clock with the database's (V12). It no longer answers uploads,
  status polls, the daily survey and deadline edits with 503 "The server clocks disagree", and no
  longer marks a pause or stop as disputed.

### Fixed

- The scheduled reconcile keeps every other line of the operator's crontab byte for byte, and
  writes the crontab only when its own entries change.

### Security

- Caddy, the forwarder, the backup scheduler and the rebuilt Grafana server are compiled with Go
  1.27.5 and golang.org/x/net 0.64.0, which fix GO-2026-7051, GO-2026-7052, GO-2026-7037,
  GO-2026-7039, GO-2026-7038 and GO-2026-7049 (CPU and memory exhaustion in net/http, ReverseProxy,
  mime/multipart and encoding/json, and an HTTPS-proxy HTTP/2 connection reused for the wrong host).
  Caddy also moves to go-chi/chi 5.5.0 (GO-2026-6824).
- The Fluent Bit image replaces libc6 with Debian 2.41-12+deb13u6 (CVE-2026-136270), and the
  database and backup images take Red Hat's glibc 2.34-290.el9_9.2 for the same advisory. Those
  two images also drop the unused D-Bus packages (CVE-2026-143951).
- The optional monitoring stack moves to VictoriaMetrics 1.157.0 and VictoriaLogs 1.55.0, whose
  klauspost/compress fixes a zstd decoding crash (CVE-2026-116591). Its Grafana image rebuilds the
  server with klauspost/compress 1.20.5 and moves the VictoriaLogs datasource plugin to 0.35.0 for
  the same advisory.
- Web build tools: minimatch 11.0.10 (GHSA-3924-r96c-gp9w). A development dependency, not part of
  the served dashboard.

## [2026.12.7]

Server and dashboard fix with two monitoring image updates, updated in place from 2026.12.6 with
`./chronicle update`. No database migrations and no operator step. The download fault of 2026.12.5 and
2026.12.6 left columns and rows out of the downloaded files only: stored data, uploads and consent
records were not affected, and a download made after this update is complete.

### Fixed

- The main Android app usage download includes `activity_class`, `username`, and device lifecycle rows again.
  Versions 2026.12.5 and 2026.12.6 omitted those columns and rows, which broke the Android usage preprocessors.
- Versions 2026.12.5 and 2026.12.6 added three subset usage downloads, split the Android sensor download into twelve,
  and sent a webhook event per source in usage and sensor uploads. This release removes all fifteen subset downloads,
  restores one `AndroidSensor` download with optional `sensorTypes`, and sends one event per usage or sensor upload.
- Data collection settings show “Recorded when it changes” for Android sensors that report events without a
  configured sampling rate or duty cycle.
- Self-host monitoring uses cAdvisor v0.61.1, which includes fixes for the zlib and Kerberos advisories in the previous image.
- The Fluent Bit monitoring image carries Debian's fixed Kerberos libraries (krb5 1.21.3-5+deb13u2) in
  place of the ones the Fluent Bit 5.2.0 image ships.

## [2026.12.6]

Server and dashboard fix, updated in place from 2026.12.5 with `./chronicle update`. No database
migrations and no operator step. Review each study's required sources before updating (see below).

### Changed

- A required source that a device cannot collect now prevents enrollment. The server refuses an
  enrollment that reports a required source as unavailable, whether the app build does not collect
  it or the device lacks the hardware. Until now such a device enrolled and its data left the
  source out. Optional sources a device cannot collect are still reported as unavailable, and
  collection continues without them. Participants who are already enrolled are not affected.
- Before updating, check which sources each study requires. Keep a source required only if every
  participant's app and device can collect it. The Google Play app does not collect accessibility
  interaction, audio activity, audio content, notification activity, sleep segments, activity
  recognition or Health Connect. The App Store app collects App & Web Usage only. Make any other
  source optional, or participants using those apps cannot enroll.
- The iPhone app 2026.12.6 and Android app versions after 97 tell the participant, before
  enrolling, that their device cannot join the study. An earlier app build can still register the
  device; the server then refuses its consent record and the device collects nothing.
- Dashboard: the confirmation shown when a study requires a source the store apps do not collect,
  the consent history description and the source details now state this rule.

## [2026.12.5]

Server, dashboard and self-host bundle. Update in place from 2026.12.4 with
`./chronicle update`. The server applies migration V11 during startup. Coordinate the
server upgrade with Android and iPhone app versions that support per-platform sources.

### Changed

- Studies configure Android and iPhone sources separately. The dashboard shows the
  source settings and collection status for each platform. Phones upload only sources
  covered by the participant’s recorded choices and use their own enrollment credentials.
- The Android app makes data choices easier to review and keeps usage readings during
  device clock changes. On iPhone, research collectors discard results that arrive
  after consent changes and respect the study’s collection windows.
- Monitoring overlay: the Docker socket proxy moves from `tecnativa/docker-socket-proxy`
  v0.5.0 to 3.4 (HAProxy 3.4.7), which carries the OpenSSL and PCRE2 fixes the old image
  lacked. Its configuration and the requests it allows are unchanged.

## [2026.12.4]

Server release, updated in place from 2026.12.3 or any release 2026.12.3 updates from, with
`./chronicle update`. Two database migrations (V9, V10) run during the update; no operator step.
Android participants get the sensor, consent and upload fixes with Android app version 95 (Play
internal track, 2 December 2026); iPhone participants with the iPhone app build 202612021058.

### Fixed

- Sensor uploads: a reading with a negative zero (-0.0) on any axis made the server refuse its whole
  batch, because the stored value read back as 0.0 and the receipt check compared them as different.
  While 2026.12.2 and 2026.12.3 ran, 22-36% of gyroscope time had holes. The server now compares
  stored floats numerically and, when it refuses rows, names each one and the reason.
- Phones learn the server's release from a new `X-Chronicle-Server-Release` response header. Android
  95 re-sends, once per release, the rows an earlier server refused and the phone set aside, so those
  readings reach the server after this update.
- iPhone Screen Time: the server accepts record schema 2 (device and category hour totals, V9). The
  iPhone app no longer holds those totals back.
- iPhone Screen Time: rows a schema-1 server stored without their device model and data-updated time
  are completed when the iPhone re-sends them, instead of being dropped as duplicates or stored a
  second time. Stored values, times and zones are never changed; the re-send gets the usual receipt.
- Enrollment: a code that another attempt already used gets its own 401 code, so the app can say so.
- Rate limiting: 429 log lines name a per-run client reference and the User-Agent.

### Added

- Sensor availability stores and exports exact screen pixels per inch (`screen_xdpi`,
  `screen_ydpi`, V10). Android 95 fills these and the screen size fields again.
- Study dashboard: an alert lists each device that set upload rows aside, with count, reason and
  latest time.

### Changed

- Dashboard certificate: the internal dashboard listener now has its own CA, `tls/dashboard-ca.crt`,
  which can sign only the dashboard's own names. Trust that file on researcher machines so the browser
  shows no certificate warning and offers to save the password. The load balancer keeps trusting
  `tls/internal-ca.crt` for the pool listener unchanged. The update creates the new CA itself.
- Release names: several releases may be cut on one day; a name may not be dated before the cut and
  must be newer than every published release.

## [2026.12.3]

Server fix, updated in place from 2026.12.2 or any release 2026.12.2 updates from, with
`./chronicle update`. No database migrations, no operator step and no new Android build. iPhone
participants need the iPhone app build from 2 December 2026 or later.

### Fixed

- iPhone enrollment: a study whose data collection settings require modules that only Android
  collects (for example device on/off events or battery telemetry) no longer refuses every
  iPhone. The iPhone app collects App & Web Usage and reports every other module as unavailable,
  and the server now accepts that from an iPhone. An Android device can still report only missing
  hardware sensors as unavailable.

## [2026.12.2]

Server, dashboard and self-host bundle, updated in place from 2026.12.1 or any release 2026.12.1
updates from, with `./chronicle update`. No database migrations, no operator step and no new
Android build.

### Fixed

- Survey and diary pages: "Check again" on the expired-session banner now renews the page's own
  session. Before, it could report the session as active while every submit then failed. A session
  reopened in another tab is taken over only when it is for the same form.
- Diary: submitting a day that was already submitted says so in the participant's language and
  keeps the answers. Before, the page showed the server's English sentence.
- Dashboard sign-in: a server without a dashboard password no longer shows a password form that
  cannot succeed. It offers institution sign-in, or says that no sign-in method is configured.
- Dashboard: dates follow the language chosen on screen, not the browser's language. Settings
  audit rows, module names and diary data types are shown translated instead of as internal ids.
  The settings audit refreshes after a settings change, and a study archived or paused by another
  researcher shows within a minute.
- Questionnaire editor: controls are locked while a save runs, so a second click no longer saves
  twice; Cancel asks before discarding changes.
- Self-host: a manual rollback checks the backup and asks for confirmation before it changes
  anything; a refused rollback leaves the deployment as it was. An update after a finished
  rollback no longer starts the rolled-back upgrade again. The alert webhook settings carry over
  on rollback, and the settings archive survives a move across file systems.
- Self-host: new `./chronicle compose ...` runs Docker Compose with the deployment's settings. The
  Compose commands in the README and runbooks failed when typed by hand, because the host user id
  was not set; they now use it. Operator advice from `doctor` and `restore` is corrected.

### Security

- Web build tools: minimatch 11.0.9 (GHSA-cf2h-pxjq-68xw) and ws 8.23.0 (GHSA-37g9-w4hg-h9qr).
  Both are development dependencies and are not part of the served dashboard.

## [2026.12.1]

Server, dashboard and self-host bundle, updated in place from 2026.11.28, 2026.11.16, 2026.11.12
or 2026.11.2 with `./chronicle update`. The new server applies six database migrations when it
starts. There is no operator step, except on a server that takes releases from its own mirror
(see Security), and no new Android build: the oldest supported Android version is unchanged.

### Fixed

- Dashboard: in the "QR enrollment" dialog, an ID that is not registered yet now offers "Register
  participant and issue link", which registers the participant and then shows the link. Before,
  the dialog asked for a link for an unknown participant and ended in an error. An ID that breaks
  the participant ID rule is refused in the dialog. An ID someone else registered meanwhile keeps
  the link already sent, and the participants page says the ID is already registered; before, the
  server answered that duplicate with "Internal Server Error".
- Invitation page (the link a participant opens on the device): an iPhone or iPad gets "Open
  Chronicle for iPhone or iPad" and a note that the app must already be installed from the link
  the study team provides; before, only the Android app was offered. The browser tab keeps the
  invitation, so a reload or a return after installing the app no longer ends in "This study
  invitation is incomplete or invalid". On Android the page says to come back after installing
  and tap "Open Chronicle for Android".
- Dashboard sign-in: browsers can offer to save the dashboard password.
- Self-host: after an update the deployment reads `.env` in the new release directory; the `.env`
  in the directory you installed is kept only for a rollback. `./chronicle` now warns when that
  older file was changed after the active one, and `./chronicle update` prints the `.env` it reads
  from then on. CONFIGURATION.md and UPGRADE-ROLLBACK.md say the same.
- Self-host backups across a host clock correction of more than five minutes:
  - The backup sidecar compares the clock with kernel uptime every minute. After a step it lets
    an active dump finish, restarts, takes a restore-checked dump and rearms its schedule.
  - Existing backups are kept for a full retention period counted from the correction, and new
    daily, weekly and monthly files get a distinct suffix instead of replacing a repeated day.
    Two dumps in the same second get distinct names under `last/`. The first run after this
    update counts retention for existing backups from that run.
  - A database's scheduled copies, and the pre-update and pre-restore safety dumps, are pruned
    only while its last restore-checked dump is intact.
  - The startup wait of the backup sidecar and the waits of `./chronicle rotate-secret` use
    kernel uptime, so a clock step does not shorten or lengthen them.
- Self-host monitoring: a probe, backup or command-failure time in the future (after the clock was
  set back) now raises the `probe-stale`, `backup-stale`, `public-probe-down` or `operation-failed`
  alert instead of hiding it. `backup-stale` uses the time the newest backup passed its restore
  check, not the file time. `operation-failed` is kept per command, and a later success of that
  command clears it. Syslog alert reminders resume after the clock is set back.
- Self-host certificates: `./chronicle up` also checks each certificate's start date. Generated
  internal certificates that are not yet valid are replaced. When the dashboard's own CA cannot
  sign (wrong host clock, CA dates or key), the existing dashboard certificate is kept with a
  warning to check the host clock.
- Self-host: rollback settings archives, rotation receipts and safety dumps get unique names, so
  two in the same second or after a clock rewind no longer collide. A rollback dump dated after
  the host clock is reported as "age unknown".
- Server: uploads waiting on the server are stored in the order they arrived, even when its
  clock moves back.
- Server: Android app-usage events that Android version 92 uploaded without a time zone take
  the participant's nearest recorded time zone, else the study time zone. Stored events are
  filled when the server starts.
- Server: iOS Screen Time keeps every revision of a reading and exports the newest one.
- Server: a study end date does not pause or archive a study while the server's clocks disagree;
  the database clock still enforces it. A collection stop or restart whose time is disputed is
  held until a study administrator reviews the recorded times; the device keeps its queued data
  and can retry after that.
- Server: missing uploads are checked every hour (before: twice a day). An old capture received
  recently counts as an upload; a receipt dated in the future does not.
- Server and dashboard: enrollment links get their 29-day expiry from the server's clock, not from
  the researcher's computer. Participant forms take the current day from the server's clock, in
  the study's time zone or, for a study without one, the participant's own: diaries show which
  date "today" and "yesterday" mean, ask which occurrence of a repeated time
  is meant and refuse a skipped one at a daylight-saving change; a questionnaire asks which day
  its answers are for when the date changed while it was open.
- Dashboard: Android uploads held on the device show the reason ("Original sharing permission
  unavailable", "Capture time uncertain", "Server refused upload"). Activity counts read
  "reported local days", and a participant shows the latest recorded activity and Screen Time
  readout. The missing-uploads page says whether researcher SMS alerts are off or what they still
  need.

### Security

- Self-host releases carry a second signature: SLH-DSA-SHAKE-256s (FIPS 205, category 5), file
  `chronicle-selfhost-<version>.tar.gz.sha256.slh-dsa`, next to the Ed25519 `.sha256.sig`.
  2026.11.2 to 2026.11.28 authenticate this update with their installed Ed25519 key, and the update
  installs the SLH-DSA public key. From then on `./chronicle update` refuses a release unless
  both signatures verify. The check runs offline with SLH-DSA 0.2.5 (LGPL-3.0-or-later), a
  digest-pinned Python wheel in the bundle, so it does not depend on the host's OpenSSL.
- A server that sets `CHRONICLE_RELEASES_URL` to its own mirror must serve, for each release it
  updates to after this one, the `.sha256.slh-dsa` file and list it in `releases.json`;
  UPGRADE-ROLLBACK.md shows the four files.
- A first installation needs both public keys from the study's Chronicle contact. The Quick
  start checks both signatures (`ssh-keygen`, and OpenSSL 3.5 or later) before extracting.
- New `./chronicle update VERSION --recover-slh-key ABSOLUTE_PEM TRUSTED_SHA256` accepts a
  replacement SLH-DSA key whose SHA-256 you confirmed through a separate channel. It still
  requires the installed Ed25519 key and refuses while another update is pending.
- Server: Android sensor uploads are refused above 50,000 rows at the point they enter the
  server.
- Guides: the participant-facing proxy must offer the TLS 1.3 hybrid group `X25519MLKEM768`, with
  an `openssl s_client` check (README). Off-site backup copies are encrypted with AES-256 and a
  passphrase kept on an offline medium instead of a GPG recipient (BACKUP-RESTORE.md).

### Changed

- Self-host: the default `BACKUP_SCHEDULE` is `TZ=UTC @daily`, a dump at 00:00 UTC every day,
  24 hours apart through daylight-saving changes. A bare `@daily`, which existing `.env` files
  keep, now runs as `TZ=UTC @daily`. A schedule with its own zone keeps that zone's local time; to
  avoid a skipped run at its clock change, set `BACKUP_SCHEDULE='TZ=UTC @daily'` and run
  `./chronicle up`.
- Self-host monitoring: new warning alert "Chronicle host clock synchronization is unconfirmed"
  (15 minutes) from the probe metric `chronicle_host_clock_synchronized`, with a runbook entry.
  The monitoring runbook explains an upload that appears under the wrong day.
- Database: migrations V2 to V7 add columns, indexes and an audit link for disputed collection
  times, drop one uniqueness rule, and replace the Screen Time capture rule and the view built on
  it; no stored row is deleted. As in every update,
  participant uploads get 503 with Retry-After until the new release is verified, and a failed
  start restores the pre-update safety dump and restarts the previous release. A later rollback
  restores that dump; data written after the update is then discarded.

## [2026.11.28]

Server, dashboard and self-host bundle, updated in place from 2026.11.16, 2026.11.12 or 2026.11.2
with `./chronicle update`. There is no operator step and no new Android build.

### Fixed

- Self-host: `./chronicle check`, `doctor`, `up` and the 15-minute reconcile failed with
  `[Errno 13] Permission denied` and "database storage does not meet encryption readiness" on a
  server where the account that runs Chronicle cannot enter Docker's data directory (on RHEL,
  `/var/lib/docker` is root-only) and Python is 3.13 or older. It began once the database volume
  existed, so setup and the first `up` had passed, and it ended the check before the recorded
  storage waiver was read. The running stack and its backups were not affected. The check now
  counts a directory it cannot enter as "encryption not confirmed" and goes on to the waiver.
  `./chronicle update` on an affected server installs this release: the installed updater does
  not run that check before it hands over to the new one.
- Self-host: the same permission error no longer ends `./chronicle check` inside the backup
  checks. An unreadable backup directory, keyring copy or rollback dump is reported as that
  check's own failure, and the backup disk estimate says that it could not be measured.

### Security

- Self-host: the database and backup images carry Red Hat's fixed krb5-libs 1.21.1-10.el9_9.2,
  the fix for the 14 MIT Kerberos advisories that 2026.11.16 carried with waivers, and Red Hat's
  fixed expat 2.5.0-9.el9_9.8 (CVE-2026-115506).
- Self-host: the log shipper (Fluent Bit) image is the vendor's 5.2.0 as rebuilt on 17 November
  2026. It carries Debian's current security builds of libpq5, zlib1g, libbrotli1 and
  libcurl4t64, which 2026.11.16 installed over 5.1.3 itself or, for libpq5, carried with waivers.
- Self-host: the backend, web edge (Caddy), frontend and Grafana images carry Alpine's zlib 1.4-r0
  and OpenSSL 3.5.9-r1.
- Still open, each with its reason, recheck date and expiry in `.trivyignore.yaml`:
  - zstd in the Fluent Bit image (CVE-2026-124851, entry ends 5 December). The vendor image does
    not have Debian's fixed libzstd1 yet, and no Fluent Bit release has a fixed copy of the
    decompressor that is built into the program. A zstd-compressed log message reaches that copy
    only through the log port, which is published on the server's loopback address and exists
    only with monitoring switched on.
  - Two OpenSSL QUIC flaws in the same image (CVE-2026-107494, CVE-2026-124709), which opens no
    QUIC connection.
  - cyrus-sasl in the database and backup images (CVE-2026-129483): the flaw is in the SRP
    plugin, which neither image contains.
  - MIT Kerberos, libcurl and libsystemd in the Fluent Bit image (Debian has no fixed build) and
    expat CVE-2026-76641 in the database and backup images (Red Hat has no fixed build).

### Changed

- The backend image installs `gettext-envsubst` alone, not all of gettext: eight packages fewer.
- The operator CLI's tests run under the oldest supported Python that is installed (3.9 to 3.13)
  and include a directory the test account cannot enter. Newer Pythons hide that permission
  error, which is how the storage-check fault passed every earlier test.

## [2026.11.16]

Server, dashboard and self-host bundle, updated in place from 2026.11.12 or from 2026.11.2 with
`./chronicle update`. The database moves one minor version and keeps its data directory; there is
no operator step. This release has no new Android build.

### Security

- Self-host: the database and backup images are built on Percona Distribution for PostgreSQL
  18.7.1-1, which is PostgreSQL 18.7, the security release of 12 November 2026 (2026.11.12 shipped
  18.6). Its fixes are in the server itself: memory-safety and type-confusion flaws that a
  session sending its own SQL could use to run code as the database. Only Chronicle's own
  containers can open such a session, and the image scan could not see these flaws (it has no
  data for Percona's builds), so the database image is now also checked against the vendor's
  newest build: local CI fails when it trails one by more than 10 days.
- Self-host: the new base already holds the expat and ca-certificates builds that 2026.11.12
  installed on top of the old one, and newer builds of Python 3.9, libxml2, util-linux and `gosu`
  (built with Go 1.26.10). The image scan no longer reports CVE-2026-19445 and CVE-2026-19553
  (Python), CVE-2026-53613 and CVE-2026-53615 (util-linux) or CVE-2026-111943 (`gosu`), which
  2026.11.12 carried with waivers that are now removed, or CVE-2026-74860 and CVE-2026-86140
  (libxml2), which Red Hat fixed on 11 November. zlib is the same build as before; the scan no
  longer reports CVE-2026-76844 for it, and no program in either image imports the function that
  flaw needs.
- Self-host: the database and backup images no longer contain the base's second Python (3.12),
  Patroni and its Python libraries, the compiler, linker and kernel headers, the BIND tools, RHEL's
  own libpq 13, or three PostgreSQL modules that need Python 3.12 (`hstore_plpython3`,
  `jsonb_plpython3`, `ltree_plpython3`). Those three are transforms for PL/Python, which the image
  has never contained, so nothing could use them. PostgreSQL's own programs and modules are checked
  at build time to still find every library they load.
- Self-host: the log shipper (Fluent Bit) image carries Debian's fixed zlib (DSA-6613-1,
  CVE-2026-76844 and CVE-2026-85091).
- Self-host: the web edge (Caddy) is built with OpenTelemetry Go 1.47.0 (CVE-2026-128085).
- Still open, each with its reason, recheck date and expiry in `.trivyignore.yaml`: MIT Kerberos
  libraries in four images (no Kerberos service, key table or ticket cache exists in any of them;
  Red Hat's fixed build was not yet in the UBI repositories on 16 November), expat in the database
  and backup images (no fixed build exists), and libpq in the Fluent Bit image (Debian's fixed
  build can be taken from 20 November under the 7-day rule).

### Changed

- The server is built with Kotlin 2.4.21, and the Temurin 25 JDK image it is built from is at its
  current upstream build.
- The helper that installs pinned Red Hat packages into the database and backup images uses
  `microdnf`, the only package manager the new base has. The images install no pinned Red Hat
  package at present.

## [2026.11.12]

Server, dashboard and self-host bundle, updated in place from 2026.11.2 with `./chronicle update`;
Android open flavor (versionCode 85) on Play internal testing.

### Security

- Self-host: containers that hold participant data or credentials can no longer send anything
  off the host: they sit only on internal networks, with no default route, and resolve no
  external name (every service carries `dns: 192.0.2.53`, which also covers Docker Engines
  before 25.0.5). Web and the backend move to an internal `core` network, and PostgreSQL with
  its users (backend, backups, the database jobs) to an internal `database` network that web is
  not on, so the TLS edge cannot open `postgres:5432` (both derived from `CHRONICLE_CORE_PREFIX`,
  chosen by setup and by `./chronicle update`, which needs no operator step). Published ports now belong to two small forwarders built into the
  Caddy image, `web-forward` and `monitoring-forward`, which hold no data, credential or volume;
  web-forward passes the client address to Caddy with the PROXY protocol, accepted only from its
  fixed address. Monitoring is internal; the public URL check moved into a new credential-free
  `public-probe`. The only container with a route out is a new `egress-proxy`, an allowlisting
  CONNECT proxy in the same binary that tunnels only to the public URL's host and an off-host
  alert webhook's host, both derived from `.env`, and refuses any other target before resolving
  it. public-probe, and Grafana when the alert webhook is off this host
  (`CHRONICLE_ALERT_EGRESS`, derived and kept in `.env`), reach the internet only through it. The backend trusts `X-Forwarded-For`
  only from web's fixed core address. A rollback restores the previous networks. See
  `selfhost/docs/NETWORK-EGRESS.md`, which also lists the hosts an update must reach;
  `./chronicle update --check` names the first one it cannot.
- Self-host: study webhooks are off. Registering one returns 409 with the reason, and no
  delivery is attempted. Other deployments are unchanged (`webhooks.enabled`, default true).
- Self-host: every container except the two one-shots that copy them from `.env` reads its
  credentials from files (a new one-shot `secrets-init` writes them, one volume per consumer,
  including web, config-guard, db-init, migrate and restore), so `docker inspect` of them shows
  none; web's entrypoint hands its secret to Caddy's process only. The Docker socket proxy blanks
  every container's environment in what it returns. A conftest rule refuses a credential
  substituted into any other service.
- Self-host: the one-shot jobs mount only the bundle files they read, read-only; none of them
  can read `.env`.
- Self-host: cAdvisor runs unprivileged (65532) and no longer mounts the host root or Docker's
  storage directory, so it cannot read container configurations or volumes. Per-container disk
  usage is no longer collected; host and backups filesystem usage, which the alerts use, are.
- Self-host: web has no route out in any mode, and Caddy staples no OCSP response (request a
  certificate without OCSP Must-Staple). Grafana's plugin preinstall and news feed are off.
- Self-host: every container has a CPU ceiling (a CFS quota, which Docker accepts on a host with
  fewer CPUs, unlike `cpus`), and thread pools follow it rather than the host: the JVM sees 4
  processors, Go services set `GOMAXPROCS` to their ceiling. Pid limits are at least twice the
  peak measured on a 32-CPU host under load; README "Container limits" lists both.
- Self-host: setup and `guard-config.sh` refuse a plain-HTTP alert webhook unless it points at
  this host's loopback.
- New conftest rules: published ports bind loopback unless set otherwise (web-forward's 443/80
  excepted), only edge services join a network with a way out, every other networked service
  uses the blackhole resolver, seccomp stays on, and a secret's substitution carries no literal
  default.
- Self-host: `./chronicle update` follows a release signing key rotation with no operator step. A
  release signed by a new key carries `release-signing.pub` and the installed key's signature over
  it (`release-signing.pub.sig`, namespace `chronicle-release-key`, made by
  `scripts/endorse-release-key.sh`); the updater accepts the new key only through that signature
  and only when the bundle ships the same key, which then becomes the installed one. Updaters before
  this release cannot rotate, so the key stays unchanged until no server runs 2026.11.2.
- Self-host: `./chronicle deletion-status` and doctor's reviewer-scope row pass the study and
  operation ids to `psql` as bound variables instead of splicing them into the SQL text.
- Release images are signed with cosign (the key beside the release-signing key; public key
  `selfhost/image-signing.pub`) and each carries a signed SLSA v0.2 provenance attestation from
  BuildKit. Both Sigstore bundles ship in the release under `selfhost/image-signatures/`, and
  `./chronicle update` checks them against the pinned key and the manifest's digests before it
  pulls anything. A release from before 2026.11.12 carries none and updates as before.
- Every image a release runs, built or third-party (cAdvisor, the socket proxy, VictoriaMetrics,
  VictoriaLogs, busybox), is checked before publishing for an SSH server, undeclared listeners, a
  root user, a missing HEALTHCHECK, setuid/setgid files and compilers, linkers or debuggers
  (`scripts/check-image-policy.py`, `config/image-policy.toml`; every exception has a written
  reason, and an unused one fails). Trivy scans for secrets as well as vulnerabilities. The
  frontend and Fluent Bit images run as non-root users, the backup image as `postgres` (26), and
  the database and backup images no longer contain make, binutils or setuid/setgid files.
- Every Trivy, OSV and Dependency-Check waiver names an owner and a recheck date, expires at most
  62 (Trivy) or 90 (Dependency-Check) days after it, and no more than a quarter of them share an
  expiry date. Publishing fails on a waiver that no longer matches anything in the scans or the
  locked dependencies; the stale Guava, Log4j, LatencyUtils and gRPC suppressions are removed.
- A release writes its version into every Compose file that reads `RELEASE_VERSION`, including
  the backup and monitoring overlays, so a `.env` value cannot turn off the image digest guard.
- The release manifest records the images' platform (`linux/amd64`); building a release from an
  image built for another platform fails.
- Dependency updates arrive automatically but only after a wait: 7 days for routine updates,
  14 for major versions, 3 for security fixes. Renovate (self-hosted, `scripts/renovate-run.sh`)
  proposes them on a `deps/auto` branch, and `scripts/dependency-gate-runner.py` admits each one
  only after the age gate, OSV (any malicious-package advisory fails), the local security jobs and
  a rebuild and scan of every affected image pass. Nothing reaches `main`, is tagged or published
  without the user. Policy and the exception process: `docs/SUPPLY-CHAIN.md`.
- `scripts/check-dependency-age.py` (local CI `dependency-age`, and the publish path) refuses any
  changed pin younger than its wait, any new package name without a reviewed entry in
  `dependency-additions.toml`, and any version with an OSV `MAL-` advisory.
- Bun installs never run package lifecycle scripts (`--ignore-scripts` everywhere, checked by the
  supply-chain guardrails, Dockerfiles included) and `chronicle-web/bunfig.toml` holds back npm
  versions younger than 7 days.
- Publishing runs dependency installs and scans in a container without credentials, logs in to
  GHCR only right before the first push and logs out after the last.
- The Caddy and backup images build Go code from committed `go.mod`/`go.sum` with `-mod=readonly`;
  the Caddy edge links golang.org/x/net 0.62.0 and klauspost/compress 1.20.2.
- The Go programs built for the Caddy, backup and Grafana images (Caddy, chronicle-forward, go-cron
  and the rebuilt Grafana server) are compiled with Go 1.27.4, which fixes CVE-2026-97054
  (GO-2026-6859): an HTTP/1 server that limits request size could crash when a handler read the
  request body while it wrote response headers.
- The dependency gate runner decides with its own checkout only: the candidate is cloned as data
  (with none of the checkout's other branches, so full-history scans see only its history), a
  candidate that changes `scripts/`, `tests/`, `renovate.json`, the exception, addition or scanner
  files fails before anything of it runs, and `deps/auto` is gated from the last commit the runner
  itself pushed rather than trusted as Renovate's token left it.
- No dependency code runs on the host during gating: verify-toolchain, every security job, the
  web job and Gradle's download run in the gate sandbox (`scripts/sandbox/Dockerfile.gate`), each on
  a fresh copy of the candidate; builds and tests have no network, installs and the database
  scanners reach only allowlisted registries through `scripts/sandbox/egress-proxy.py`, and the host
  steps run with an empty `HOME` and no credentials.
- The runner pushes `deps/auto` only to the URL it validated, from a repository of its own with no
  system or global Git configuration, no tags and no submodule recursion, so a `pushurl`,
  `pushInsteadOf` or `followTags` setting cannot send anything elsewhere. Failed candidates are
  gated again once the wait has run out or the base or gate inputs changed.
- Renovate runs no package manager and merges nothing (`skipArtifactsUpdate`, no
  `postUpdateOptions`, `automerge: false`); lockfiles, `go.sum` and checksums are regenerated in the
  sandbox by `scripts/deps-regenerate.py`.
- Dependency age gate: npm packages from git, github, tarball URLs, other registries or paths outside
  the repository are no longer skipped; each needs a reviewed `npm-source` row naming the exact source.
- Dependency age gate: a lockfile approval admits only the names the file held at its reviewed `revision`.
- Dependency age gate: Docker Hub tag time dates a pin only while the tag holds that digest; Go versions
  are dated by when proxy.golang.org first cached them (index.golang.org) instead of the commit time.
- Dependency age gate: OSV results are read to the last page; a malicious version being removed no longer
  blocks its replacement.
- The 7/14/3-day waits and the 30-day exception limit have one owner
  (`check-dependency-age.py --print-policy`), and a test fails when any copy disagrees.
- Release images install, upgrade and download OS packages (Alpine, Debian/Ubuntu, UBI RPM) only at
  exact versions older than the dependency wait, through the helpers in `selfhost/os-packages/`; the
  unpinned `apk upgrade` steps are gone. The age gate dates them from the APK index, snapshot.debian.org,
  Launchpad and the UBI repository metadata, and `scripts/os-package-pins.py` proposes the pins (run by
  `deps-regenerate.py` when a base image changes).
- A pinned Debian or Ubuntu package installs from the live mirror while its version is the current
  one and from the distribution's snapshot service (`snapshot.debian.org`, `snapshot.ubuntu.com`)
  once the mirror has replaced it, on arm64 as on amd64: Ubuntu's ports mirror, which serves arm64,
  is read at the same snapshot. Building the images from source on an arm64 host (Apple silicon, an
  arm64 server) therefore keeps working after a pinned version has left the mirror.
- `deps-freshness.sh`: a repository without GitHub releases is compared by its newest version tag
  again (the tag filter was an invalid jq expression and every such lookup failed).
- The engineering job passes where it actually runs: the gate runner's own tests no longer need a
  `docker` or `gh` CLI (the gate sandbox has neither), and the ast-grep proxy rule for operator
  Python now exempts the release download in `chronicle_ops/update.py`, which
  `config_inventory.proxy_violations` (verify-config.sh) requires to honour `HTTPS_PROXY`. Before,
  the two checks contradicted each other and no tree could pass both. The curl part is its own rule,
  `selfhost-curl-ignores-proxy-environment`.
- Traefik and Kubernetes deployments: the log forwarders (four Fluent Bit configurations and the
  Filebeat one under `docker/siem` and `k8s/observability`) also drop a top-level
  `randomDeviceId` or `random_device_id`, next to the `deviceId` and `device_id` they already
  dropped. The server and its API renamed the identifier on 2026-10-22 and the forwarders' lists
  had only the old name. Nothing that was forwarded changes: no record the server writes has
  the field at the top level under either name. An audit record's top-level keys are fixed, and
  the device appears in it only as a fingerprint under `data.randomDeviceId`, which these rules
  do not touch; the JSON application log has no device field. The lists remove a raw identifier
  should a line ever carry one. The self-host bundle does not use these files.

### Fixed

- Self-host incident runbook: the audit-table export failed (the postgres container has only
  `POSTGRES_PASSWORD_FILE`); it now reads the file, and the collect block runs in a subshell so a
  failing step stops it without closing the operator's shell.
- Self-host docs: study webhooks are described as off on self-host (CONFIGURATION,
  UNINSTALL-DATA-DELETION); `.env.example` and the README no longer say a host firewall
  restricts published ports (Docker's rules run before UFW and firewalld; the README gives the
  bind address, `POOL_ALLOWED_IPS` and `DOCKER-USER`); the MFA comment matches its default; the
  runbook's privilege table matches the Compose files; unused docker-socket-proxy settings are
  gone; NETWORK-EGRESS and the monitoring runbook name the unauthenticated loopback log forward
  input as a limit (Docker's fluentd driver cannot authenticate).
- Self-host: Grafana's own HEALTHCHECK probes HTTPS with the served certificate when the
  monitoring overlay serves HTTPS; it probed plain HTTP and failed. Every release image's
  HEALTHCHECK uses exec form.
- Self-host backups: every dump's restore self-check failed with "No such file or directory:
  '/.env.example'" because the backup container did not know its release; it now gets
  `RELEASE_VERSION`.
- Self-host update and rollback recognise their own recovery records when the installation
  path was reached through a symlink.
- Self-host: a scheduled `up` that finds reconciliation paused records success instead of a
  failure receipt.
- The self-host test runner stops with the command to run (`git submodule update --init
  --recursive`) when the submodule files it needs are missing, instead of failing dozens of tests.
- Local CI runs mypy with `--check-untyped-defs` over the operator package; the 27 errors it found
  are fixed.

### Changed

- Self-host: `setup`, `check`, `up`, `update` and `doctor` warn when Docker Engine is older than
  29.8.2, containerd older than 2.2.10, 2.3.7 or 2.4.2 (1.7 has no fix), runc older than 1.3.6 or
  1.4.3, or the kernel has no upstream fix for CVE-2026-31431 and CVE-2026-53362 (both on CISA's
  exploited list). Each warning names the CVEs and how to upgrade; none of them stops a command, so
  `./chronicle update` keeps working on an older host. The README lists the minimums.
- Spanish: the dashboard's notes-loading error, reviewer-secret length message, settings-audit
  "App version" column and unavailable study end date, and ten server error messages, now have
  Spanish; the diagnostics-history error has its full Spanish text. These drafts follow BAND's
  wording and are listed for BAND's review in `docs/i18n-provenance-es.tsv`.
- Translations record the English they were made from (`docs/i18n-source-es.tsv`). Local CI
  fails when English changes under an existing translation, and the translator workbook marks
  those rows "English changed since this was translated".
- The Play listing has a Spanish (Latin America) translation.
- The backend, web frontend and Grafana plugin stage now build on Alpine 3.24 (from 3.23), and
  the Temurin JDK, Caddy and Keycloak Postgres base images are pinned to their current upstream
  builds.
- Publishing refuses any Chronicle image that contains an SSH server (OpenSSH or Dropbear), or
  that listens on a TCP port it does not declare when started on `--network none` (which also
  catches a server compiled into a binary). None does; reach a container with `docker exec` from
  the host.
- The database and backup images carry Red Hat's fixed Python 3.9, expat and ca-certificates
  packages, and no longer contain the unused Python 3.12 stack, RPM build macros or
  vim-filesystem. The Fluent Bit image carries Debian's fixed libcurl; the Caddy edge is 2.11.9.
- Release images are published for linux/amd64 only, and `release-manifest.json` now says so
  (`"platform": "linux/amd64"`; 2026.11.2's updater, run from its tag in a test, still accepts the
  manifest). On another Docker daemon the launcher runs the bundled Caddy image with
  `--platform linux/amd64 --network none`: where it runs (Docker Desktop or OrbStack on Apple
  silicon, a Linux host with amd64 emulation) every command proceeds with a warning that
  performance is emulated. Only a daemon that cannot run amd64 images at all makes a fresh
  `./chronicle setup` refuse and `./chronicle check` fail; `up`, re-running `setup` and `update`
  only warn. The bundled `selfhost/README.md` states the rule under Requirements.
- Monitoring with no configuration now reaches the host: every 15 minutes the scheduled
  reconciliation's doctor reads the firing alerts from Grafana and writes each to the system log
  (`logger`, `user.crit`, again after 24 hours while it fires, `user.notice` when it resolves).
  `./chronicle doctor` and `./chronicle status` list firing alerts, and `./chronicle alerts` prints
  them. No container gains a route out. The webhook remains the way to reach a person
  (`docs/MONITORING-RUNBOOK.md`, "Where alerts go").
- `./chronicle doctor` and `./chronicle status` report running containers whose Compose
  configuration differs from the current `.env` and Compose files (an edit not yet applied by
  `./chronicle up`), naming them; `./chronicle config-drift` prints the same row.
- Monitoring: VictoriaMetrics stops writing while less than 8 GiB is free (was 2 GiB), so metrics
  alone cannot push the disk below the floor `up` and `update` need. Update moves the old shipped
  value to the new one and keeps any other value; config-guard warns when the reserve is below the
  update floor. `METRICS_MAX_DISK_BYTES` is renamed `METRICS_DISK_BUDGET_BYTES` (it is an alert
  budget, not a cap), and update renames it in `.env`.
- Each setting has one default across the shipped files (a test enforces it): the Compose default
  of `DASHBOARD_ALLOWED_IPS` now matches `.env.example`, and config-guard's
  `RATE_LIMIT_GUARD_WINDOW` default is 1m like the services'. The memory check sums the
  `mem_limit` of every long-running service Compose would start (web-forward and
  monitoring-forward included) instead of a fixed allowance, and `up` and `update` warn when the
  host has less.
- `./chronicle setup`: the monitoring and `.env` overwrite questions accept y/yes/n/no in any case
  and stop on any other answer; "no" no longer turns monitoring on.
- Reconcile and update-check receipts are pruned like the other routine receipts (one reconcile
  every 15 minutes left about 35,000 files a year), and release discovery stops after 20 catalog
  pages.
- Monitoring: Grafana is 13.2.5, and of Grafana's bundled datasource plugins the image keeps only
  Prometheus. The twelve others were already disabled and are now removed from the image.
- The directory the operator installed stays the one place to run `./chronicle`. After an update commits, its `chronicle` forwards to the release that owns the deployment (and runs its own release again after a rollback to it; the original launcher is kept as `chronicle.release`). Updates install each release at `chronicle-releases/<version>/` instead of a new random `chronicle-update-*` directory. The update from 2026.11.2 is staged by 2026.11.2's updater and gets the front door from this release's apply step; a test runs 2026.11.2's `update.py` from its tag for that handoff.
- Bun 1.4.4 (from 1.3.12) for chronicle-web, its Docker builds and CI.
- The public repository is `uzaira0/chronicle-platform` since 2026-11-10; it was `uzaira0/methodic`.
  `./chronicle update` in this release asks GitHub for releases under the new name, on the API and
  on the releases feed. From the feed it takes a release only from an entry's own link, under the
  repository name the feed itself gives, so a later rename does not empty the feed, and it skips a
  tag that has no release. A server on 2026.11.2 asks the API under the old name, which GitHub
  redirects for as long as no repository takes that name. Promoting a release now refuses unless
  that address still answers with this repository's published releases, and runs the downloaded
  bundle's own updater on the catalog and on the feed GitHub serves at that moment.

### Fixed

- Self-host: an unhealthy or slow monitoring container no longer fails `./chronicle up` or makes
  `./chronicle update` roll back. Chronicle's `cert-init` no longer waits on `monitoring-cert-init`
  (the two serialize their shared backend certificate on the volume instead), `./chronicle up`
  warns instead of stopping when `monitoring-cert-init` fails, and `./chronicle update` pulls
  Chronicle's images and the monitoring images separately: a monitoring image the registry cannot
  serve is reported and the update continues. Startup, update, rollback and restore wait only for Chronicle's
  own services, then start the monitoring overlay's services with a separate wait of at most
  300 seconds; each one still unhealthy is named in a warning with the command to read its log (for example `./chronicle logs grafana`).
  The monitoring services are the ones `overlays/monitoring.yml` adds, as Compose reports with and
  without that overlay, so a rollback to an older release is decoupled the same way. `./chronicle
  doctor` reports every monitoring service's health as a warning (it listed five, and only whether
  they ran), and `./chronicle monitoring status` lists them all.
- Self-host monitoring: Grafana's health check tests only Grafana. It also required every
  VictoriaMetrics scrape target to be up and VictoriaLogs to answer, so Grafana was reported
  unhealthy whenever another service was; those keep their own checks and `doctor` checks delivery.
- Self-host: a failed update recovery or rollback no longer leaves ingress closed (503) and
  reconciliation paused. Its journal stays for `./chronicle update`; reconciliation resumes and logs
  the refusal on every run; ingress reopens on the data in place, except while resuming would
  restore the safety dump, which would discard uploads accepted meanwhile.
- Self-host monitoring: Grafana no longer stays unhealthy on hosts with many CPUs. Its twelve
  unused bundled datasource plugins each ran a process with about one thread per CPU; on a
  32-CPU host they filled 509 of Grafana's 512 process slots and its health check could not
  run. They are now disabled (`GF_PLUGINS_DISABLE_PLUGINS`); Grafana uses about 105 slots there.
  The Docker API proxy and metrics exporter are capped at two threads for the same reason.
- Self-host: building the Grafana and Caddy images no longer fails at random when a build check's
  `grep -q` closes its pipe early.
- Self-host setup on the macOS trial (bash 3.2) accepts IPv6 addresses that start with `::`, such
  as `::1/128`, as researcher sources; it previously stopped with "invalid researcher source CIDRs".
- Self-host README: the battery steps name each Android version's own Settings path (Battery
  optimization > Don't optimize on Android 8–14; App battery usage > Allow background usage >
  Unrestricted on 15 and later).
- Self-host update: an update that failed and rolled back automatically now exits non-zero (it
  exited 0), including when a rerun finishes that rollback. An update interrupted before its commit
  (a killed process, a host restart) needs one rerun of `./chronicle update`: it restores the
  previous release with its data, then updates again and exits 0 when that update succeeds.
  A leftover handoff to a staged candidate
  that no longer exists is cleared and the update starts again, instead of failing on every run.
  An `.env` readable by other accounts is set to mode 0600 with a warning instead of refusing.
- A host without Linux cron (a macOS trial, a minimal image, a stopped `cron` service) no longer stops setup or update. A new install starts with `CHRONICLE_RECONCILE_ENABLED=false`; on a deployment that has it enabled, setup, update and `doctor` warn and name what is missing. A crontab the update cannot read or write warns after verification instead of rolling the update back. `./chronicle up` installs a missing schedule once cron is available.
- A `CHRONICLE_SUBNET` overlap with a host route, VPN or another project's Docker network warns instead of stopping `up`, `setup` or `update`, and so does a network table the check cannot read. This deployment's own network is recognised by its Compose labels under any name.
- `CHRONICLE_CORE_PREFIX` has one owner, `network-subnet.py`: setup and update write it to `.env`, Compose refuses to start without it (it fell back to `10.252.0` in four other places), and `.env.example` leaves it empty for setup. The config guard's check that the backend trusts web's core address compared two values Compose derives from the same prefix; it now checks only that the prefix is a private /24, and `./chronicle verify` compares the running core and ingress subnets, web's address on core and web-forward's on ingress with what `network-subnet.py` derives from `.env`'s prefix, so a network left on another range is reported instead of silently leaving the backend or Caddy trusting nobody.
- Post-start verification (update, rollback, recovery) reruns a verification whose failures are new for up to
  three minutes before it counts them, since a backend still warming up can fail a probe once; this covers a
  previous release's verify too, which a rollback runs and cannot change. This release's edge rate-limit probe
  also repeats its burst before it reports that nothing was rate limited.
- Rewriting the operator crontab on Alpine and Fedora (cronie 1.7) no longer prints
  `~/.cache/crontab: mkdir: No such file or directory`: the cache directory cronie keeps its backup of the
  previous schedule in is created first.
- `./chronicle doctor` and the daily update check warn when the state or Docker filesystem has room to start Chronicle but not for an update's safety dump and staged release, so the space can be freed before `./chronicle update` refuses for it. The startup floor stays a refusal.
- A file edited or removed inside the installed release no longer stops `./chronicle update` with a checksum mismatch. The update installs the new release's copy, keeps the edited file and a diff against the new copy in `<state>/local-edits/<version>/`, and names each one. Downloaded releases are still verified strictly.
- `./chronicle update` performs every settings migration it can derive instead of sending the operator to `setup`: renamed timeout keys move to their `_MS` names, an empty JWT, metrics, internal-web or Grafana secret is generated, a cleartext dashboard password is hashed with the release's Caddy image, and empty, repeated or unshipped `COMPOSE_FILE` entries are dropped (an unshipped file is copied to `<state>/local-edits/`). The running release is still stopped, dumped and, on a rollback, restarted with the operator's own Compose files, so a writer one adds is stopped before the safety dump; a file that moves PostgreSQL's volumes stops the update before anything stops, since the new release would start on another database. It refuses, before stopping anything, only on an empty database password or a missing dashboard password.
- A verification check that already failed before an update (a backup directory mode, unconfirmed storage encryption, an unreachable load balancer) no longer rolls the update back. The update runs the previous release's `./chronicle verify` first and passes those failures to the new release's verify as warnings; only a check the update breaks rolls it back. A check that got worse is a regression, not the old failure: more tables on plain heap, more unwritable backup directories, or a backup directory mode with a new permission bit. The pre-update results are kept in the recovery journal, so a resumed recovery and a rollback judge the previous release's own verify output the same way. When the pre-update verification cannot run (timeout, or an exit without a named check), the update no longer treats that as "nothing failed before": a check failing afterwards is reported and does not roll it back.
- `./chronicle update` reaches releases through an HTTPS proxy (`https_proxy`/`HTTPS_PROXY`, `no_proxy`); every probe of the deployment still bypasses proxies, and `verify-config.sh` now checks the Python curl calls for both rules. Downloads retry with backoff inside the transfer deadline. Discovery falls back from `CHRONICLE_RELEASES_URL` to the GitHub API to the GitHub releases feed (no API rate limit), and skips a malformed release or one whose assets are still uploading instead of failing (a release whose asset list holds a malformed row is now skipped too; it stopped discovery). The GitHub API and the releases feed now offer the same releases by one rule, the stable version tag; the API no longer also consults GitHub's pre-release flag, which the feed cannot see. A test checks that each supported installed release (from its git tag) discovers the release being published.
- A PostgreSQL major change no longer stops `./chronicle update`. A release on a new major names new database volumes; the update restores its safety dump into them before migrations run and keeps the old volumes, which a rollback starts the previous release on without a restore. It refuses, before stopping anything, only when the disk cannot hold a second copy of the database or the release reuses the old volumes. Publishing refuses a release whose database volumes do not follow its PostgreSQL major against every supported published release. An automatic rollback removes the volumes the failed attempt created (new-major database, new secrets volumes), so the retry starts clean; a guarded rollback after a committed major update restores the dump into the previous release's own volumes, which it starts on, instead of the new ones.
- `./chronicle update` records the new owning release and installs the front-door forwarder before its durable commit, inside the update's recovery journal. A failure writing either rolls the update back; an interruption after the commit leaves the original directory forwarding to the new release, and the rerun finishes the commit (it re-installs both) instead of leaving the original `./chronicle` refusing every command as "superseded". A failure after the commit is finished forward and reported as success, and the apply step never deletes the release that owns the deployment. A front door the operator moved or deleted is replaced by the directory the update runs from, and the record is rewritten. The forwarder no longer falls back to the old launcher when the ownership record is missing or names a release that is gone; it stops and lists the releases installed for the deployment. Release cleanup counts repeated stagings of one version (`<version>.1`, `.2`, left by interrupted downloads) once and removes the copies, so they no longer push the rollback release out.
- A rerun of `./chronicle update` after an interruption while it prepared the new release's settings (before anything stopped) derives those settings again instead of failing with "new release file inventory is not exact".
- An automatic rollback whose crontab cannot be read or written now finishes: it records the previous release as the owner (read back), starts and verifies it and reopens ingress, and only warns about the schedule. It stopped after the new release was down, with nothing serving. After an update or a rollback that could not write the crontab, the next `./chronicle up` installs the schedule, and `./chronicle doctor` warns until it does.
- Update and rollback no longer wait for `db-backup`'s first dump before reopening ingress. Its health needs a fresh full dump plus a restore check (up to `BACKUP_VERIFY_TIMEOUT_SECONDS`), so a slow dump kept participants out and could roll a good update back; the update has already taken its own safety dump. `db-backup` is started once the other services are healthy, and after the commit the update says whether it is still taking that backup or has failed. Scheduled backups run as before; `./chronicle doctor` reports `service-db-backup` (a first backup in progress is a warning) and `./chronicle verify` still checks the newest restore-verified backup, a backup already missing before the update remaining a warning.
- A deployment with no alert recipient (`CHRONICLE_ALERT_WEBHOOK_URL` unset, the default) no longer makes `./chronicle doctor` exit 1 and every scheduled reconciliation record a failure. `alert-route` is a warning that says to add the setting to `.env` and run `./chronicle up`.
- The first update from 2026.11.2 is discovered and downloaded by 2026.11.2's own code, which does not use a proxy or retry; `docs/UPGRADE-ROLLBACK.md` now says proxy support and retries apply to updates run by 2026.11.12 and later, and gives a host that reaches GitHub only through a proxy a one-time path: the release's three files and a one-row `releases.json` on a server it reaches directly, named by `CHRONICLE_RELEASES_URL`. Publishing a release now runs every supported installed release's own discovery, from its git tag, on the catalog as it will be published, and refuses if any of them would not select the release (2026.11.2 rejects the whole catalog for one row it cannot parse).
- `./chronicle verify` no longer fails its mobile enrollment rate-limit check on a host too slow or too
  busy to exceed the limit. A burst that drew no 429 now fails the check only when its requests were fast
  enough that the edge had to refuse some of them (more than `RATE_LIMIT_MOBILE_ABUSE_EVENTS` answered
  requests per `RATE_LIMIT_MOBILE_WINDOW` window over the burst); otherwise the check is a warning that
  names the rate the host reached. Each probe worker now sends its share of a burst over one connection,
  so the rate depends on the server, not on a new process and TLS handshake per request. A failed check
  in an update's verification rolls the update back, so a slow host could lose an update to it.
- Self-host monitoring: monitoring that Docker Compose cannot start at all no longer fails
  `./chronicle up` or makes `./chronicle update` roll back, for example when Docker has no address
  pool left for the monitoring networks ("all predefined address pools have been fully subnetted").
  The warning repeats Compose's own error (its last lines, without the progress output and the
  warnings Compose logs) and lists the services that have no container; neither it nor
  `./chronicle doctor` names `./chronicle logs` for a service that has none. A start that Compose
  did not finish in time is reported as a timeout with its seconds, and a state Compose could not
  list as unknown; a service is called "not created" only when Compose listed the services without
  it. `db-backup`, which update and rollback start after the other services, is reported the same
  way when it cannot be started.
- Self-host: `./chronicle down`, `update` and a rollback no longer leave anonymous Docker volumes
  behind. The PostgreSQL image declares six `VOLUME` paths, and Docker makes an empty
  anonymous volume for every one of them that no named volume covers, for every container made
  from that image: 35 in an installation, 59 with monitoring. Compose does not remove them with the
  container, so each of those commands left all of them (an update that failed and rolled back left
  70), and nothing in Docker ties such a volume to Chronicle afterwards. The operator commands now
  remove the anonymous volumes of the containers they removed. Only a volume Docker made by itself
  for a container is removed: one the container's own configuration does not name. A volume the
  Compose file mounts is never removed, whether it has a name or was made with
  `docker volume create` and no name (Docker labels those anonymous as well), nor a volume that
  any container still mounts; `postgres_data` and every other named volume keep their contents.
  Update, rollback, restore, secret rotation and the backup restart now recreate containers with
  new anonymous volumes (`--renew-anon-volumes`), so the old ones go with the old container. When
  Compose recreates a container by itself, after a changed setting, it gives the old anonymous
  volumes to the new container by name; those stay at the next `down`, which prints how many
  were left. With Docker Engine older than 23.0, which does not label anonymous volumes, none is
  removed. A Docker daemon that stops answering no longer holds the command: the removal gives up
  after 30 seconds in total and Ctrl-C ends it at once. Volumes left by earlier releases stay;
  `docs/UNINSTALL-DATA-DELETION.md` says how to list them. The Traefik deployment scripts do the
  same, for the project Compose resolves from the shell, the `--env-file` file or the Compose
  file, and so do the test harnesses.
- Self-host: `./chronicle check` and `up` no longer fail after an update that left the installed
  release in place (one that was refused, or that failed and rolled back) when a bundled file
  had been edited. The update saves the edited files under `<state>/local-edits`, readable by
  their owner only, before it changes anything, and the state directory is the installed
  directory unless `CHRONICLE_STATE_DIR` names another. The check for bundle paths the container
  users cannot read then reported `./local-edits` and refused to start, and the repair it printed
  would have made the saved copies readable by every user. The check and its repair now leave
  that directory alone, as they leave `upgrade-receipts`.
- Self-host: `./chronicle up`, `check` and `setup` no longer refuse an address the host has.
  The address checks piped the host's address list into `grep -q`, which stops reading at the
  first match. The command still writing the list was then ended by the system, and the launcher
  took that as "is not an address on this host". It happened at random and a second run passed:
  on an Alpine host with 23 addresses, 5 of 100 `check` runs and 2 of 20 `up` runs; on Debian and
  Ubuntu not at 184 addresses and in 96 of 100 runs at 736. `update`, its verification and its
  rollback never ran these checks. Every pipeline of this kind in the bundle's scripts, the image
  entrypoints, the Traefik deployment scripts and the tests now reads all of its input.

### Android (open flavor, versionCode 85)

- The battery and "Keep Chronicle Active" dialogs quote the Settings labels of the participant's
  Android version, in English and Spanish.
- The sensor and device-user notifications appear at once, including right after notifications
  are allowed in Chronicle or later in Android Settings.
- No false "Action needed" right after enrollment while the sensor service is starting.
- The device-user question is posted once per unlock, as a heads-up after unlock.
- Device state (battery, Battery Saver, network, low memory) is sampled at boot, when Chronicle
  opens and on each sync, without a foreground service; the ongoing notification runs only for
  user identification and sensors.
- The data-choice step fits on one screen and says each fact once; the "Share app usage data?"
  dialog and Usage Access screen use the same plain list.
- The privacy policy link is the same address in the app and in both store listings.

## [2026.11.2]

Reset release: install fresh. Server, dashboard and self-host bundle; Android open flavor
(versionCode 81) on Play internal and closed testing. Includes the 2026.10.23 notes below,
which were prepared but never published.

### Removed

- Asynchronous study export jobs, stored export files, download tokens, the export-completed webhook and the Excel (xlsx) format. Participant data downloads stream straight to the browser as CSV (dashboard) or CSV/JSON (API), one data type per download, for the participants you select.
- Self-host: the export storage volume, its `CHRONICLE_EXPORT_MIN_FREE_BYTES` setting, the export probe metric, dashboard panels and alert. An upgraded `.env` may keep that line; nothing reads it. An earlier install's `export_data` volume is no longer mounted; the export files in it stay until the operator removes the volume, so treat them as downloaded exports for retention.
- The study "Enable daily notifications" setting, and the "on disable" choice for a module that is turned off.
- The `collected_at` column of the usage export.

### Changed

- Spanish for the Android app (first time) and the web pages, from BAND's translation review. Text added or reworded after that review is drafted in BAND's wording and listed in `docs/i18n-provenance-es.tsv`; the consent, Usage Access and privacy-policy drafts are marked for BAND's review. A Spanish-language device or browser shows Spanish; any missing line falls back to English.
- Download dates are days in the study time zone, and the download dialog names the zone. New studies default to the researcher's time zone.
- Daily app-usage survey: days are calendar days in the study time zone, answerable once they have ended. The first day starts at enrollment; use across midnight counts on both days; apps used for 1 minute or more are listed. A date picker marks each day unanswered, answered or with new apps. Late uploads reopen only their own day, and only for the new apps. "I don't know" answers and days with nothing to review are stored. The export has one row per day, app and block, with `survey_date` and `answer_lag_seconds`.
- The survey runs only for shared devices: in studies with User Identification turned on, on phones whose shared-device switch is on. Reminders fire at 12:00 and 19:00 in the study time zone until every ended day is answered. A reminder missed while the phone was off is not posted late; the next one covers it.
- Paused, completed and archived participants can still answer the days they were enrolled. An answered day returns "already answered" instead of a server error.
- Withdrawal, declining a required data type and Mark not enrolled clear everything waiting to upload on the phone and stop collection at once. Data already on the server stays.
- After a pause, completion, archive or processing block, the phone uploads every row captured before it, whatever the phone's clock, and drops rows captured during it. Every upload, not only the periodic sync, checks the study status with the server first; a failed check retries.
- The phone measures the server's clock on every status check, after boot and after a manual clock change. Invitation expiry and the enrollment replay window are judged by the server, not the phone or browser clock.
- Cancelling a pending enrollment ends that attempt only: its key and binding are revoked and the participant is never withdrawn. The phone clears what it queued, says the study team cancelled it, and accepts a new invitation.
- Each enrollment draws its own random device ID. Enrolling after a local data recovery no longer fails.
- Consent survives study settings edits; only turning a data type off and on again asks the participant again. Turning a data type off uploads what the phone already collected. Upload authorization uses the settings version and a per-device decision number, never a clock.
- Optional fields the participant did not consent to are removed from usage events instead of holding the event.
- Usage is labelled only by an answer given in the same screen session; a clock change no longer lets an older answer win.
- The Android device-user choices and their stored, uploaded and exported values are now "Study participant" and "Someone else" (were "Target child" and "Other"). A phone holding an older value shows and uploads the new one from its next read; rows already queued keep the value they were captured with.
- Sensor availability reports every sensor the device has as one list; the separate unavailable list is gone.
- A request-level upload error keeps rows queued; only a defective row is set aside. Battery uploads report per-row receipts, and refused rows are not sent again.
- Diagnostics uploads no longer count as the device's last upload. Unknown diagnostic codes are kept as "unrecognized" instead of being refused.
- The QR dialog shows the link already sent; a new link is issued only by "Replace the sent link".
- The Participants page shows when a participant declined a required data type (collection stopped) or still has data types to review.
- The Change enrollment dialog explains Mark not enrolled before you confirm: the phone stops collecting and deletes data it has not uploaded yet; data already on the server stays. Pause stops only for a while.
- The privacy policy, the Usage Access disclosure, the App Usage Events consent and the Play Data Safety text name every Android usage event Chronicle records.
- The Android sensor export gains an `uploaded_at` column (server receipt time), like the other exports.
- API: `PATCH .../participant/{pid}/status` and `POST`/`DELETE .../participant/{pid}/processing-block` require `If-Match: "<statusRevision>"`; `POST /study/{id}/archive` and `/unarchive` require `If-Match` with the study ETag (428 when missing, 412 when stale). Participants carry `statusRevision`; archive and restore advance the study ETag.

### Fixed

- Self-host: the first `./chronicle up` on a host without the images no longer fails its storage check when Docker's data directory is not readable by the operator; the check pulls its digest-pinned PostgreSQL image first. (Rebuilt 2026.11.2 bundle, same images.)
- Self-host: `doctor`, `verify` and the disk-pressure alert apply one disk rule: under 15% free is a warning; only free space below `MIN_FREE_DISK_GIB` on the state, Docker data or database filesystem, where `./chronicle up` refuses to start, fails. `doctor` still shows free space when Docker is down, and reports a filesystem whose capacity cannot be read instead of failing.
- Self-host: re-running setup on a host behind an off-host load balancer turns pool listener TLS back on, unless a reviewed `POOL_PLAINTEXT_WAIVER` is kept. Before, `check` and `up` then failed.
- Self-host: `up` records the applied certificates as soon as services are healthy. A public origin that is not reachable yet no longer makes every 15-minute reconcile recreate the whole stack.
- Self-host: restoring to a fresh database volume creates the pgcrypto extension first, so participant block tokens work after recovery. The scheduled backup self-check fails when a restore would lack an extension.
- Self-host: `./chronicle restore --recover` releases a restore that was interrupted before it changed the database, and restarts the services. It also resumes a proven committed restore after a startup failure. Recover and rollback decide restore phases by the same rule.
- Self-host: a manual rollback states the dump's creation time and age, and says that data written since then is discarded.
- Self-host: a restore copies and rechecks the confirmed dump under the restore lock before stopping services, then restores that private copy. `--no-start` only leaves services stopped; manual and automatic update rollback run the rollback continuity proof.
- Self-host: `verify` fails a rate-limited (HTTP 429) check as unproven and names the retry wait and command to rerun. Retry-After seconds and HTTP dates are supported; an absent or invalid header asks the operator to wait for the rate-limit window.
- Self-host: `doctor` accepts VictoriaMetrics timestamps with any fraction width on Python 3.9 (RHEL 9).
- Self-host: an interrupted setup no longer leaves `.chronicle-upgrade.lock` behind. Update, rollback and restore create their in-progress marker only together with its recovery record, and an empty marker left by an earlier release is cleared by the next command that holds the operation lock, so no marker ever has to be deleted by hand.
- Self-host: `up`, `setup`, `update`, `restore`, `rotate-secret` and `doctor` print the exact recovery command for an incomplete operation.
- Self-host: backup verification, `doctor` and the stale-backup alert follow `BACKUP_SCHEDULE`: a backup is overdue after the schedule's longest gap between runs plus 12 hours (36 hours for the default daily schedule), measured in the schedule's time zone. Every schedule the backup sidecar runs is accepted, including cron lines such as `0 3 * * 1-5`; `./chronicle check` and `up` refuse one it would reject or never run (for example `0 3 30 2 *`), which previously left backups silently stopped.
- Self-host: setup says that a backup retention of 0 keeps only the newest backup of each kind.
- Server: upload compliance uses the time the server received research data, so a phone that catches up after being offline is not flagged.
- Dashboard: changing a participant's status, blocking or unblocking processing, or archiving or restoring a study from a stale tab or a retried request no longer undoes a newer change; the dashboard says the item changed and reloads it. Archive and Restore stay disabled until the study has loaded, and repeating a change already in force records nothing new.
- Server: each participation status change is audited once, with the old and new status.
- Server: a participant who cancels enrollment before the app finished setting up gets an immediate confirmation, and the cancelled attempt can no longer complete afterwards.
- Server: Leave study from a phone whose pending enrollment the study team cancelled, and an enrollment that races a dashboard cancel, are answered as "enrollment cancelled" like every other request from that phone.
- Server: a cancelled enrollment attempt no longer adds survey days before the real enrollment.
- Android: a pause the phone learns of from the survey-reminder check no longer races the status check; rows captured during the pause stay on the phone until the pause is applied, and are then dropped.
- Android: Leave study on a phone whose pending enrollment the study team cancelled ends that enrollment as cancelled and accepts a new invitation, instead of asking the participant to contact study support.
- Server: participant stats recalculation skips rows whose time zone the database does not know, so one such row no longer stops the stats of its study or of later studies. Unknown time zones are stored as sent.
- Server: a consent decision sent after a pause or completion is accepted whenever uploads are; after withdrawal or Mark not enrolled it is refused. A retried consent decision is stored once, a refused one no longer blocks later decisions, and settings syncs no longer record decisions the participant did not make.
- Server and Android: Guava updated to 33.7.2 (CVE-2026-102554, out-of-memory when reading crafted serialized collections), including the build tools.
- Dashboard: qs updated to 6.16.1 (CVE-2026-110816).
- Android: leaving the Chronicle app no longer records a "Low Memory" event; Low Memory now means the phone was short of memory (Android 14 and later do not report this, so those phones record none).
- Android: battery state is recorded as charging whenever the phone is plugged in, and is not recorded when Android does not report it, instead of showing "Battery Discharging". No more duplicate or phantom Charging/Discharging rows.
- Android: if the participant turns off "Alarms & reminders", survey reminders are re-armed the next time Chronicle starts, even offline, and may arrive a few minutes late instead of not at all. Android 8-11 reminders are exact.
- Android: a survey reminder is not shown twice for the same scheduled time. Reminders appear even while research storage is unavailable, and a reminder tapped before the app is ready stays and can be tried again.
- Android: after a study is paused and resumed, the "who is using the phone" prompts come back without opening Chronicle; when collection is marked completed, the ongoing monitoring notification goes away at once. The shared-device prompt survives storage blips.
- Android: turning off the in-app screen or device-user fields no longer removes them from usage recorded before the change; usage recorded after the change never carries them, even if the phone clock was changed meanwhile.
- Android: app names show in usage data on the Play build.
- Android: battery and diagnostic times sort in time order.
- Android: every enrollment recovery screen has a Try again button and retries when you return to it.
- Server: a required data type a participant declined stays declined when the researcher edits that data type's settings; collection stays stopped for that participant until they accept, and disabling the data type still clears the decline.
- Server: a participant who re-enrolls on a new phone or after a local reset is governed by their latest decision, so accepting everything on the new enrollment reopens surveys.
- Server: the phone settings endpoint no longer fails when stored settings and the settings history disagree; affected data types ask the participant to consent again and the server logs a warning.
- Server: survey code issuance and code exchange no longer deadlock against each other.
- Android: data captured while collection is paused is never uploaded, including Health Connect, app network usage and sleep records read after the pause ends.
- Android: stopping collection can no longer land between saving Health Connect records and marking them read, and two background jobs no longer cancel each other's Health Connect read.
- Android: turning Battery Saver on or off records one transition instead of two.
- Android: an enrollment the server rejected, or answered with another credential, ends cleanly so the participant can enter a new invitation on the same phone.
- Android: cancelling an enrollment whose outcome is unknown waits until the server answers or the replay window closes.
- Android: tapping a survey reminder twice opens one form with one working code; the request survives rotation and a failure to open is shown.
- Android: module review, consent-wizard progress, invitation verification, identification save and local-recovery completion survive screen rotation; stale policy reviews are rejected.
- Android: consent bullet points translate one by one, falling back to English per line.
- JSON downloads keep exact participant identifiers and text; spreadsheet formula neutralisation applies to CSV output only.
- Restore recovery tolerates reused process IDs while keeping the exclusive-operation and database safety checks.
- Scheduled reconciliation and update checks use the saved Compose project when recording outcomes and update warnings.
- Trial setup rejects IPv6 listener addresses before publishing settings that need an IPv4 phone origin.
- Release-download and image-pull deadlines can be extended with one validated setting (`CHRONICLE_TRANSFER_TIMEOUT_SECONDS`); the 600-second default is unchanged.
- Dashboard CA replacement and certificate-renewal instructions follow the relocated state directory after release updates.
- The pilot data guide describes the streamed downloads, every pilot dataset including the app-usage survey, labelled App Usage rows versus supplemental lifecycle rows, and the optional date bounds. The uninstall guide says the server keeps no export files.
- Unsaved study settings survive lifecycle actions and background refreshes; the Create study draft survives a catalog refresh, and the empty catalog opens the same editor.
- Reload and navigation warnings stay active for unsaved study and participant-note drafts while the dashboard is locked.
- Participant notes and tags are read-only while their save is pending.
- Clipboard copy failures are announced and point to copying the shown text by hand.
- Participants' Last upload reflects committed usage, battery and sensor-availability receipts; enrollment, diagnostics and delayed processing no longer invent recent uploads.
- Dashboard "Download data" sends the dashboard origin instead of a null origin and no longer returns 403.
- Valid dashboard sessions never consume or hit login quotas; failed sign-ins keep their limits.
- Downloads accept independently optional date bounds; download dates start blank.
- Authenticated dashboard and phone requests bypass endpoint quotas after credential validation.
- Study creation and editing preserve long titles, descriptions, groups and versions.
- Participant registration rejects `.` and `..` while preserving other dotted IDs.
- Fresh-host configuration checks use Docker Compose's parser without requiring host yq.
- `./chronicle backup` takes and verifies a backup under deployment ownership and operation-lock checks.
- Fresh-host recovery instructions restore the original token key before the first migration.
- `./chronicle restore --no-start` stops every application writer and preserves the stop marker.
- Doctor checks the same disk-byte and inode reserves that gate startup.
- Incident collection follows the configured state directory after release updates and reports missing receipts.
- Remote-load-balancer guidance requires explicit source CIDRs, including when client forwarding headers are unavailable.
- Play build guidance lists supported collectors and the manual battery-optimization grant flow.
- Edge quotas cover login, enrollment, credential exchange and public entry pages; authenticated phone and dashboard data requests rely on backend authentication checks without an edge quota.
- Backup, restore and update startup waits accept operator-selected positive seconds above the unchanged 3600-second default; backup readiness avoids shell deadline overflow.
- The monitoring release runbook uses supported in-place updates and guarded rollback.
- Monitoring notification guidance uses the preserved webhook setting without modifying signed provisioning files.
- Backup guidance explains pre-backup safety-dump pruning, including when the following backup fails.
- Restore guidance requires a Chronicle-stamped post-reset dump in addition to a reviewed digest.
- Installation requirements include Python, curl, OpenSSL, SSH signature support and Compose 2.17 or newer.
- Monitoring guidance explains that a missing alert destination fails doctor and scheduled reconciliation.
- Quick start identifies required retention choices, storage-encryption evidence and the shared password login.
- The operations index lists supported secret rotation and per-device phone credentials.
- Phones collect lifecycle broadcasts and restore survey alarms after reboot whether or not identification is allowed.
- Settings shows survey-notification, battery-optimization and background-start status after the prompts are dismissed.
- Interrupted enrollment acknowledgments replay after a restart; enrollment progress survives screen rotation. If the study changes during consent, the phone asks the participant to open the link again.
- App-usage survey exports record the submission instant, not the previous day in Santiago.
- Survey app lists include ongoing foreground use; surveys show their date and keep answers locked while submitting.
- Usage exports include client_event_id; Santiago skipped-midnight download bounds keep the right day.
- Study editing blocks edits while saving and keeps disabled-module cadence.
- Participants page has an explicit refresh for upload statistics, devices and consent.
- The API spec drops the removed export routes.

### Prepared as 2026.10.23 (never published)

### Breaking

- Full reset. 2026.10.9 and earlier need a fresh installation and a fresh enrollment of every
  phone; backups taken before the reset cannot be restored. From this release on,
  `./chronicle update` upgrades in place.
- Erasure runs only when a researcher or operator presses **Erase now**. No timer, quarantine
  period or retention hold remains.
- Phone-side payload encryption is removed.
- Phones need Android build 79 or later. Earlier builds cannot enroll against this server and
  their usage uploads are refused (no client event ID, no upload receipt). Update test phones
  from Play internal testing before they enroll.

### Changes

- `.env` no longer carries `SMTP_*` or `DASHBOARD_USER`: nothing read them. The backend
  entrypoint no longer accepts `OIDC_*`, `VAULT_*` or `HAZELCAST_*_PASSWORD`; OIDC and Vault
  stay disabled. The web container no longer receives the dashboard password hash.
- The backup sidecar's readiness probe reaches the backend over HTTPS and verifies its certificate.
- `./chronicle help COMMAND` prints that command's usage. `rotate-secret` help lists the real
  forms; it no longer accepts an action argument.
- config-guard also checks `BACKEND_XMS`, and its failure footer points at `./chronicle up`.
- `POSTGRES_STATEMENT_TIMEOUT`, `POSTGRES_IDLE_IN_TRANSACTION_TIMEOUT` and `POSTGRES_LOCK_TIMEOUT`
  are now `POSTGRES_STATEMENT_TIMEOUT_MS`, `POSTGRES_IDLE_IN_TRANSACTION_TIMEOUT_MS` and
  `POSTGRES_LOCK_TIMEOUT_MS`; values and defaults are unchanged.
- The operational probe omits a database, storage or certificate sample it could not measure
  instead of reporting 0; `chronicle_database_up` and the storage alerts' no-data state report it.
- The Caddy image ships the license files of every Go module it links.
- `POOL_LISTENER_TLS=true` now reaches Caddy. Before, the pool listener behind a load balancer
  served plain HTTP whatever the setting said.
- A usage event whose text fields are too large to index (over 2048 bytes together) is discarded
  and counted on upload. Before, one such event stopped the move to event storage for every study.
- Behind a proxy, a pool listener bound off loopback must serve TLS (`POOL_LISTENER_TLS=true`,
  set by setup) or name an approved `POOL_PLAINTEXT_WAIVER`; config-guard refuses plain HTTP
  otherwise. The listener moved to container port 8080; the host port is unchanged. Caddy
  reaches the backend over HTTPS on 8443 and verifies its certificate.
- Restore refuses a dump without the release header (a pre-reset backup: fresh install
  required) or one that carries server-access statements (`COPY ... PROGRAM`, `lo_import`,
  `pg_read_file` and similar), before it changes anything.
  Withdrawal containment after restore runs from one SQL file.
- config-guard names the variable when an export limit, `MIN_FREE_DISK_GIB`, `BACKUP_KEEP_*` or
  `BACKEND_XMX` is malformed, and refuses `REQUIRE_MFA=true` with the internal password login.
  `REQUIRE_MFA` now defaults to false, as `.env.example` says.
- Rotating the dashboard password ends every dashboard session issued before it.
- A failed backup no longer leaves the previous success marker behind; the backup image refuses
  non-numeric retention ages.
- PostgreSQL error logs omit the failing statement and its detail lines.
- PostgreSQL image 18.6.1-4 (expat, gnutls and Python fixes); the backup image no longer patches
  them itself.
- `./chronicle doctor` and `verify` report whether the database volume sits on encrypted storage.
  `check` and `up` warn when monitoring alerts reach no one and when the log queue can outgrow
  host memory. Monitoring refuses release images that are not digest-pinned.
- New alert: background tasks failing, by task. The permission-change alert now covers
  role-membership changes and user deletion under `/chronicle/principal`.
- The server no longer has the dashboard, role, token-revocation or token-refresh endpoints,
  the mail stack, the open-redirect filter, `Organization.settings`, or the unused
  `organization_members`, `organization_quotas` and `refresh_tokens` tables. Row-level security
  policies evaluate their helpers once per statement. A usage event whose phone did not report a
  collection time is stored with `collected_at` NULL instead of the upload time.
- Upload diagnostics no longer accept the six issue codes the Android app stopped sending
  (`SENSOR_SAMPLE_QUARANTINED`, `SENSOR_DEAD_LETTER_DROPPED`, `SENSOR_AGE_EXPIRED`,
  `SENSOR_CAPACITY_DROPPED`, `USAGE_QUEUE_EVICTED`, `DISTRIBUTION_POLICY_ERASED`).
- The Application dashboard shows browser errors by kind; the backend scrape now keeps
  `chronicle_browser_errors_total` and `chronicle_api_key_usage_total`.
- Bind mounts carry `:z` for SELinux-enforcing Docker daemons.
- Docs: internal dashboard CA rotation, consent and withdrawal evidence purge; exports, webhook
  deliveries, finished jobs and study events are kept until explicitly deleted.
- Local CI: the fast group runs the Android unit job, which lints the open release variant. A
  native rule forbids Room `fallbackToDestructiveMigration*`. Semgrep also scans chronicle-models,
  rhizome and rhizome-client; the detekt baseline drops entries that no longer fire.
- Setup removes the generation date when legacy mobile signing is disabled.
- Setup preflight rejects invalid encryption flags and secret generation dates.
- The server warns about malformed secret age metadata and keeps running.
- Certificate and TDE initializers recover generation receipts after failed writes.
- New generation receipts update secret age while preserving newer rotation dates.
- Local CI includes rotation integration tests and runs each selected job once.
- The edge answers 413 to every upload whose declared size exceeds the generated body ceiling, before the request
  reaches the backend. 2026.10.9 sometimes answered 502, and the Android app retried the same
  oversized batch instead of splitting it.
- Android build 74: after a withdrawal that keeps prior data, the app returns to the enrollment
  screen by itself instead of showing the old study in Settings.
- The server answers 413, not 400, when a streamed or HTTP/2 upload body exceeds the limit.
  The edge also checks every Content-Length value an HTTP/2 client sends. Caddy, the server,
  the CLI and `.env.example` take the limit from one generated constant.
- Restore no longer rolls back on installations with TDE key-generation evidence. Dumps leave
  that evidence out, and restore keeps the destination's own copy.
- Android build 77 (Play internal): no queued upload can stall on size. Each request is sized
  under the limit before it is sent and is split if the server still answers 413. A single
  sample too large to send, or a stored row over 1 MiB, is set aside with its reason and
  reported in upload diagnostics; the rest of the queue keeps uploading.
- Android build 76 could not upload any data in its release build and was replaced by build
  77 the same day. Collected data stayed queued on the device and uploads after updating.
- Android build 79: the daily 19:00 app-usage survey reminder posts in studies without
  questionnaires. Earlier builds waited for the questionnaire module and stayed silent.
- Saving study settings without changing them no longer answers 409 while an enrollment
  invitation is pending.
- The participant dialog's time-use diary links for today and yesterday both work. Issuing
  one no longer revokes the other.

- First-install instructions extract the public key shipped in the bundle. Operators compare
  its fingerprint with the one the maintainer sends separately before verifying the download.

## [2026.10.9]

Server, dashboard and Android build 69 (Play internal, open flavor).

### Upgrading

- Upgrades refuse studies with payload encryption enabled or historical encrypted collection
  payloads, because encrypted participant export is not supported. Keep the previous release
  running and complete an approved decrypt-and-export migration before retrying. Do not delete
  ciphertext to bypass the check.
- Restore requires `--trusted-sha256=...` from an independently reviewed dump. Unresolved
  checkpoints using older restore contracts are refused before database replacement. Preserve
  the original database, checkpoint and restore lock for qualified recovery.
- V114–V134 run before the backend starts when upgrading from 2026.10.3. Earlier installations
  also run their pending migrations. Upgrading from 2026.10.1 or earlier: read the 2026.10.2
  notes below first for log rotation and disk space for V111.
- V127 sets existing studies' withdrawal policy to `ERASE`. Review the policy before choosing
  `KEEP_PRIOR_DATA`: older installed apps promise deletion on withdrawal. Clients supporting
  `ERASED` also clear local enrollment and queued data when researcher erasure enters quarantine.
- `CHRONICLE_INTERNAL_WEB_SECRET` must have at least 32 characters. It also encrypts researcher
  create receipts. Rotating it makes earlier receipt results unreadable; retrying those creates
  returns 409 without creating again.
- Internal dashboards require a bcrypt `DASHBOARD_PASSWORD_HASH`, `TESTING_LOGIN_ENABLED=false`
  and `REQUIRE_MFA=false`. Use the existing dashboard password; run `./chronicle setup` if no
  hash exists. Upgrade, adopt, `up` and scheduled reconciliation migrate the old login settings
  when a valid hash exists. If `TESTING_LOGIN_ENABLED=true` remains, configuration checks refuse
  startup; leaving the variable set to `false` is supported.
- Dashboard sessions expire after 15 idle minutes by default (`CHRONICLE_SESSION_IDLE_MINUTES`,
  integer 1–120). Password-login sessions last at most 480 minutes by default
  (`DASHBOARD_SESSION_MINUTES`, a positive whole number), even with activity. Set both values
  to the institution's session limits.
- Install Python 3.9 or newer. Automatic reconciliation requires `crontab`, `logger`, `systemctl`
  and an enabled, active `cron` or `crond` service. Set `CHRONICLE_RECONCILE_ENABLED=false` only
  when an alternative manages startup and health checks.
- Allow the default 5 GiB free-space reserve and 10,000 free inodes on the state, Docker and
  database filesystems. Updates and upgrades additionally reserve 3 GiB on the state and Docker
  filesystems. Scheduled backup verification needs twice the larger of the live database size
  and uncompressed dump size as additional free space.
- The Compose network uses `CHRONICLE_SUBNET` (default `172.28.0.0/16`). Choose an unused private
  IPv4 subnet if it overlaps a host, VPN or Docker network. Backend trusted-proxy CIDRs follow
  that subnet. Upgrades migrate legacy proxy settings and preserve loopback dashboard access.
  Set `CADDY_TRUSTED_PROXIES` to exact upstream proxy CIDRs before relying on forwarded addresses;
  missing remote ranges warn without blocking the upgrade.
- Dashboard and Grafana binds must be specific private or loopback addresses. Unrestricted
  allowlists are refused. An upstream load balancer must support the generated body ceiling, 16 KiB
  headers and 300-second idle timeouts, and replace forwarded protocol headers with HTTPS.
  Enable `PUBLIC_HTTP_ENABLED` only when upstream HTTP redirects to the canonical HTTPS origin.
- `HTTP_BIND` and `INTERNAL_BIND` take IPv4 addresses only. Configuration checks refuse a
  specific IPv6 address: Docker relays an IPv6 listener into the IPv4 stack network through its
  proxy, so every client appears as the Docker gateway and the allowlists never match.
- Keep the environment file at mode `0600` and use literal `KEY=value` assignments. Commands,
  interpolation and backslash escapes are refused. Remove unsupported Compose control settings;
  `COMPOSE_FILE` and `COMPOSE_PROJECT_NAME` remain supported.
- API clients editing participant notes/tags or questionnaires must load the content and its
  `ETag` together, then send that revision in `If-Match` on PATCH. Missing revisions return 428;
  stale revisions return 412. Keep the draft and reload before saving again. Custom mobile HMAC
  clients must sign the normalized path without its trailing slash.
- Verify the release archive's checksum signature against an independently trusted release
  public key before installing it. The new `./chronicle update` refuses missing or invalid
  signatures before extracting or executing a downloaded bundle.

### Server

- The server uses Spring Framework 7.0.9, Spring Security 7.0.7 and Jetty 12.1.14 with ee11.
  Jackson remains on version 2. Netty 4.2.18 fixes Transfer-Encoding request smuggling
  (CVE-2026-89044). Trailing-slash requests are normalized before security, and
  mobile HMAC signatures are verified over that normalized path. Servlet error pages return
  generic JSON with an error ID and no stack trace.
- Researcher participant or study erasure reports `ERASED` to supporting devices during
  quarantine, holds and subsequent erasure. Older clients receive `NOT_ENROLLED`. Uploads and
  new form codes are refused, and device-key expiry stops extending. A collected-data purge
  keeps enrollment; database failures never count as ended participation.
- V114 adds erased device-key tombstones containing only the key hash, erasure kind and expiry,
  without study, participant or random device identifiers. Completion deletes the key rows and keeps
  those hashes for 365 days, including expired or revoked keys. They permit only participation
  status and an already-withdrawn acknowledgment; manually revoked keys still return 401.
- V115 removes key rows left by earlier completed erasures and creates their tombstones. If
  another enrollment owns a reused hash, its credential remains and a migration notice reports
  the skipped hash count. Review those shared credentials. New enrollments cannot reuse erased
  or already-owned key material or an erased participant ID.
- Withdrawal follows the study's policy. `ERASE` starts deletion quarantine; `KEEP_PRIOR_DATA`
  stops collection and revokes the withdrawing device's credential while retaining prior server
  data. Withdrawal remains visible with its timestamp after participant erasure, and withdrawn
  participants cannot resume collection.
- Participant disclosures and withdrawal policy cannot change after enrollment. Pending
  enrollment attempts also block disclosure and collection-setting changes. Versioned collection
  settings cannot be removed, and unsupported Play collection policies are rejected before
  researchers issue an invitation.
- Pausing or completing participation records a capture cutoff. While the study remains active,
  queued captures before that cutoff can upload; later or undated captures are discarded.
  V133 backfills legacy cutoffs only from participant-bound audit evidence. Without reliable
  evidence, uploads stay unacknowledged on the device.
- Module uploads honor the consent and settings revision under which records were collected.
  Sensor receipts identify accepted, discarded and held samples separately, so held records stay
  on the phone while accepted records continue uploading.
- Researcher API keys belong to one study. READ_ONLY, WRITE and ADMIN scopes use an explicit route
  allowlist, capped by the creator's current study access and role membership on every request.
  Maximum lifetimes are 365, 90 and 30 days respectively; participant deletion and purge require
  ADMIN. Keys cannot manage keys, permissions, organizations or system administration. Audit
  records identify the key; its replacement or creator can still download its exports.
- Researcher key rotation commits revocation and replacement together. Sending `X-Api-Key` with
  a sign-in bearer token or authentication cookie returns 400. Unsupported DPoP authorization
  returns 401; Chronicle accepts Bearer tokens.
- Logout revokes presented cookie and bearer tokens until expiry. Revocations and session
  activity survive backend restarts. Removing user permissions also revokes their sessions and
  refresh tokens. Built-in login successes and failures are audited.
- Restore continuity contract 5 preserves withdrawal and erasure records, device-key tombstones
  and their original expiry, retention holds, participant pauses/completions, archived studies,
  capture and purge cutoffs, and collection consent records. Restore replays completed deletions,
  handles subjects absent from the backup and removes expired markers before consuming the
  checkpoint. Unproven or conflicting bindings block startup.
- V117 adds encrypted researcher create receipts. Study, questionnaire, async-export and
  researcher-key creates accept an optional `Idempotency-Key`. Keep the same key and exact body
  across retries: the original result is returned, and a changed body returns 409. Clients without
  the header keep their earlier behavior. New tables use the existing TDE default on encrypted
  self-hosts.
- Participant notes/tags and questionnaire reads return content and revision together. Revision
  checks and edits share a database lock, preventing a second tab from overwriting the first
  tab's save. Verified participant questionnaire reads remain available.
- Turning Data Collection off disables optional modules in saved settings, public reads and
  enrollment manifests; required modules remain. Study duration enforcement runs at startup
  and hourly and pauses enrolled participants. Retention expiry raises a deletion alert while
  preserving data and researcher access; deletion remains an explicit action.
- Retention holds require a future review time. Overdue holds produce logs and monitoring alerts
  and remain in effect until explicitly released. Participant deletion and its status audit
  commit together, audit replays no longer duplicate deletion events, and erasure avoids global
  write locks that would block unrelated studies.
- V120 permits verified erasure of collection-setting revisions and withdrawal receipts. V121
  removes deferred iOS device names when a deletion is cancelled. Audit descriptions no longer
  fail when bulk deletion or valid key names exceed the previous length limit.
- Exports reserve space for both Excel working files and the final download, stop at configured
  limits and remove partial files. Long exports avoid the database idle-transaction timeout,
  and failed download setup returns its connection. Spreadsheet-formula text is escaped in CSV;
  numeric values remain numeric.
- Historical diary sleep exports use the diary date for the following morning's wake-up time.
  Diary submission dates use the configured study time zone. Study durations entered as days
  remain exact day counts instead of being converted to approximate years and months.
- Phone verification returns 501 without marking a number verified. Unsupported email delivery
  is recorded as failed and its job is cancelled. Completed and failed webhook delivery records
  are pruned after 30 days.
- Malformed upload strings, timezones and dates are rejected before storage. Database input
  errors return 400, access denials 403, and temporary database failures 503 with `Retry-After: 5`.
  Error responses carry an error ID; logs omit SQL payloads. Readiness checks remain bounded
  when the connection pool stalls. Published API field definitions match server responses.

### Dashboard

- Researchers enter the shared dashboard password in the application login form. Caddy no longer
  asks for it separately. Sign-out and idle expiry require password entry again. The idle lock
  hides dashboard content and dialogs while preserving drafts for the same researcher after
  reauthentication; expired requests also trigger the lock.
- Each study's Audit tab includes researcher API-key scope and expiry choices, last-use details
  and revoke confirmation. The raw key is shown once, excluded from shared response caches and
  cleared on dismissal or study change. Late responses from another study are ignored.
- Study, questionnaire, export and API-key creates retain the same request and idempotency key
  across lost responses and retries. Notes and questionnaire editors send the loaded revision,
  preserve rejected drafts and offer explicit reload after conflicts. Study settings saves also
  use the loaded revision.
- Pause writes `PAUSED`. Turning Data Collection off saves disabled optional modules. Module
  status and sensor cadence reflect the current collection policy. Enrollment QR codes and
  links remain bound to the participant they were issued for during an in-flight request.
- Study forms include withdrawal policy and an IANA study time zone. They preserve exact duration
  values and unchanged legacy calendar durations. Retention expiry displays a deletion reminder.
  Participant lists show withdrawal timestamps and prevent resuming withdrawn or erased enrollment.
- Study forms explain which required or invalid fields block saving and ask before discarding
  unsaved changes. Failed page loads and enrollment-code requests offer Retry; network failures
  use readable messages.
- Participant forms wait for the study's survey or diary settings instead of substituting another
  instrument after failed loads. The portal diary link opens yesterday's diary. Links respect
  participant-session scope, and expired or unavailable sessions retain answers with a retryable
  warning.
- Enrollment previews explain whether withdrawal erases or retains prior server data. Unsupported
  or mismatched previews prevent enrollment.
- Participant downloads start with today's date range and select the only available data type
  automatically. Missing, reversed or excessive date ranges block download with a readable error.
- Compliance violations are paged, and diagnostics filters wait briefly for typing to stop
  before requesting another page. Collection acknowledgment loads report failures and offer Retry.
- Navigation, tables, settings-audit expansion and questionnaire choice ordering work from the
  keyboard. Mobile navigation keeps focus inside the drawer, closes with Escape and returns focus
  to its opener. Collapsed links retain their names, and focused content clears the sticky header.
- Forms have associated labels, pages have headings and distinct browser titles, and asynchronous
  errors are announced to screen readers. Narrow layouts wrap long headings, button focus remains
  visible in forced-colors mode, and the crash page remains readable in the dark theme.

### Android (open flavor, versionCode 69)

- Platform API handling covers Android 8–16. Notifications create their channels before checking
  runtime permission, the app switch, channel importance and blocked channel groups. A reminder
  on a cold start no longer disappears because its channel was missing. Suppressed low-storage
  notices remain eligible after permission is granted.
- Unlock monitoring receives `USER_PRESENT` across supported Android versions instead of silently
  dropping broadcasts from SystemUI. App-only broadcasts retain private receiver handling.
- Foreground-service start and promotion refusals are handled without starting collectors.
  Exact-alarm refusal falls back to an inexact reminder, and granting exact-alarm access triggers
  scheduling reconciliation. Exact access remains optional under reminder timing.
- Missing Usage Access, Health Connect grants, provider availability or supported features skip
  the affected read and preserve its checkpoint instead of retrying the whole collection worker.
  Access revoked during a read also preserves the checkpoint.
- Health Connect reads granted record types when another selected type is unavailable. Background
  permission is required only while the app is not open. Reads retain a consent-bounded 24-hour
  overlap for late records and remember delivered record IDs across restarts. Partial grants keep
  the checkpoint; concurrent reads cannot reset another scope, and discarding data clears seen IDs.
- Overview, Uploads and Data Sharing explain ended or paused participation. `NOT_ENROLLED` stops
  collection and removes reminders while retaining local rows; a 401 alone never ends enrollment.
  `ERASED` stops collection and clears local enrollment, queued data and recovery copies. Pending
  or support-needed withdrawal takes priority in status text.
- Queue writes advance beyond both queued and acknowledged data, so delayed writers cannot be
  skipped. Cleanup retains the user-attribution record needed by the next poll. Queues retain
  their collection-policy evidence, and held modules keep their rows while active modules upload.
  Sensor uploads remove only samples the server accepts or explicitly discards.
- Network calls have a 30-second overall timeout, and workers cancel in-flight calls when stopped.
  Slow responses cannot indefinitely block consent changes or withdrawal.
- Interrupted direct-boot drains keep complete records separate from the live file. Encrypting
  an older plaintext database preserves its schema version before the normal database upgrade.
- Low storage shows a private notice and paused status while retaining queued data. Uploads
  rejected with 400, 413 or 422 retain their data and stop repeating the unchanged request until
  settings, credentials or the app version change; temporary failures retry with a delay.
- Failed collector registration and lost activity, sleep or sensor access are reported with
  recovery options. Lifecycle and sleep samples that cannot be saved are counted without logging
  their contents.
- Applying a new settings version durably queues the accepted and declined decisions once,
  including offline, and retries until the server receives them.
- Temporary enrollment-preview failures preserve the invitation and consent flow. Reminder
  requests retry 502–504 and network failures instead of minting replacement form codes through
  the legacy fallback. Retired reminder taps clear the notice and explain its unavailability
  without issuing a new code. Failed scheduling remains eligible for retry.
- Survey reminders use a generic public lock-screen message; questionnaire logs omit prompts
  and choices. Permission denials lead to Settings instead of repeated prompts.
- Data Sharing preserves control focus through refreshes. Enrollment and recovery changes are
  announced to screen readers; consent text is readable in both themes and errors use
  participant-facing messages.
- Settings opens the packaged platform policy. Disclosure and Settings show the study's HTTPS
  withdrawal link and policy effective date; missing policy content is reported. Enrollment
  explains withdrawal policy and requires participant or guardian eligibility confirmation.

### Self-host

- Fresh setup selects a free private Docker subnet when the default is taken and preserves it on
  reruns. `up` and `upgrade` report overlapping Docker networks before creating resources or stopping
  the running release. Upgrades from 2026.10.3 recreate the network and retain exporter and Caddy
  volume-helper permissions needed after rollback.
- Upgrade preflights check configuration, immutable images, PostgreSQL major compatibility,
  storage, network availability and reconciliation prerequisites before stopping writers.
  Upgrades take a consistent verified rollback dump and write its hash into an upgrade receipt.
  Failures after the new release starts retain recovery state instead of restarting an older
  backend against a potentially migrated database.
- Operator commands enforce active deployment and Compose ownership and serialize upgrades,
  restores and secret rotations. Run subsequent commands from the release directory reported
  after a successful upgrade.
- Backups use `chronicle-selfhost-backup`, rebuilt from upstream backup scripts on the pinned
  Percona image. Schedules, rotation folders and dump format remain unchanged. Each scheduled
  dump must restore successfully into a scratch database before publication, with TDE checked
  when enabled. Verification and startup waits default to 3,600 seconds.
- Restore checks the reviewed hash and restricted dump format before stopping writers, then
  restores a fixed copy of those verified bytes. A `--no-start` rollback consumes its checkpoint
  only after proving the restored backup already protects every captured continuity record.
- Doctor checks verified-backup freshness, scratch capacity and projected retained-backup space,
  and warns about excessive WAL growth. Setup checks service memory ceilings plus host headroom,
  provides reduced limits for a 4 GiB host and defaults monitoring off below 10 GiB.
- The public listener permits researcher keys only for read-only Time Use Diary `/data` and
  `/participants/data`, and questionnaire `/data` downloads. These routes require `X-Api-Key`;
  dashboard bearer tokens and cookies do not pass the public boundary. Other researcher routes
  remain private. Participant pages continue working when dashboard cookies share their hostname.
- All five export limits reach the backend: `CHRONICLE_EXPORT_MAX_ROWS=1000000`,
  `CHRONICLE_EXPORT_MAX_BYTES=536870912`, `CHRONICLE_EXPORT_MAX_RUNTIME_SECONDS=1800`,
  `CHRONICLE_EXPORT_MAX_TOTAL_BYTES=8589934592`, and `CHRONICLE_EXPORT_MIN_FREE_BYTES=1073741824`.
  Values must be positive integers; invalid values stop backend startup.
- Caddy and the metrics server run without root; a helper repairs existing Caddy volume ownership.
  PostgreSQL, backup and CA-export containers have read-only roots with bounded writable paths.
  Caddy reaps healthcheck child processes, and the backend exits on out-of-memory failure to restart.
- Forwarded addresses are resolved from right to left through configured proxies. Direct TLS
  modes ignore forwarded identities from Docker's gateway. SNAT without client forwarding uses
  the load balancer's address; trust configuration cannot recover the original client address.
  Edge limits use IP addresses without retaining credential headers.
- Monitoring caches verified-backup checks, detects container OOM events and stalled log delivery,
  and checks authenticated database readiness. Alerts cover isolated failed exports and erasures,
  retention expiry, overdue holds and backend dashboard-login failures. Application views include
  Caddy errors and warnings, and concurrent operator events are preserved.
- Local HTTPS monitoring trusts the trial CA. For another private public-origin CA, configure
  `MONITORING_PUBLIC_CA_FILE` with its certificate under the mounted state TLS directory. Grafana
  receives only its own certificate and key, and independent monitoring startup validates its
  password and private bind.
- Setup and doctor warn when monitoring has no `CHRONICLE_ALERT_WEBHOOK_URL`. Failed upgrades
  record the operation-failure metric used by alerts. Verification checks canonical upstream HTTP
  redirects when public HTTP is enabled.
- Periodic reconciliation preserves unchanged frontend files and installation certificates.
  `./chronicle down` pauses reconciliation until a successful manual `up`. Published installations
  receive a daily update check that reports available releases without applying them.
- `./chronicle update` verifies signed checksums and prints every intervening changelog entry before
  applying an update. Help works before operational preflight, arguments are checked and forwarded,
  and setup rejects invalid Compose project names. Setup reruns preserve credentials and saved
  operational answers.
- PostgreSQL secret rotation no longer waits for the completed CA-export job to remain running.
  Dashboard password rotation recreates both backend and edge. Source deployments select their
  environment file with `CHRONICLE_ENV_FILE`. Rotation updates mounted credentials, verifies
  dependents and restores old values on failure; interrupted rotations retain recovery instructions.
  Custodian recovery validates shares and preserves backup passphrase bytes.
- Bundles include licenses and source references, and release assets include image-digest-bound
  SBOMs. Optional source and production deployment manifests require immutable image digests,
  which production rollback preserves.
- Hashed fonts use immutable caching. Source-deployment API responses use compression, and APK
  and preprocessing responses retain security headers. Operator documentation describes
  always-recorded device/enrollment metadata, external preprocessing fallback and archive identities
  for support reports.
- Third-party images updated: Percona PostgreSQL 18.6.1-3, Grafana 13.2.3,
  VictoriaMetrics 1.153.0, VictoriaLogs 1.53.0, cAdvisor 0.60.6,
  docker-socket-proxy 0.5.0 and fluent-bit 5.1.3.

## [2026.10.3]

Self-host bundle fix for 2026.10.2. Server, dashboard and Android build 67 are unchanged from 2026.10.2;
install 2026.10.3 instead of 2026.10.2. Upgrading from 2026.10.1 or earlier: read the 2026.10.2 notes
below first (log file rotation, disk space for V111).

### Self-host
- The 2026.10.2 configuration check failed on the new `CHRONICLE_RECORD_STAFF_IP` setting, so
  `./chronicle up` and updates to 2026.10.2 refused to start. The check now knows the backend reads
  the setting directly.

## [2026.10.2]

Server and Android build 67. iOS changes are not in this release.

### Server
- Participant IP addresses are no longer stored or logged. This covers the app, enrollment, form links
  and reviewer access. Audit rows and log lines show `ip:[withheld]`.
- Dashboard (staff) IP addresses are recorded only when `CHRONICLE_RECORD_STAFF_IP=true` (default
  `false`), and then only as a keyed fingerprint.
- V110 removes the IP addresses already stored in `audit_logs`, `study_settings_audit` and
  `refresh_tokens`.
- References in logs and deletion records (`participant:`, `study:`, `ip:`) are keyed with
  `CHRONICLE_INTERNAL_WEB_SECRET`, so a copied log cannot be reversed by hashing guesses.
  Rotating that secret changes the references.
- iOS device names ("Alex's iPhone") are no longer stored. V111 replaces stored names with the
  enrolled random device ID, or a random ID when no device record matches. Rows of a participant with an
  open or failed deletion are skipped; they are erased when that deletion completes. The device
  system name column held the device name; it now holds the system name.
- V112: the backend database role can no longer read the legacy audit tables or delete from the
  deletion-audit outbox.
- Saving study settings with an unchanged data collection setting no longer conflicts with the stored
  revision history. Sets were read back in a different order after a restart.
- V113 accepts the new `COLLECTION_ACCESS_MISSING` diagnostic. The dashboard lists it under
  "Collection paused".
- Metric `chronicle_api_key_source_ip_hash` removed.

### Self-host operators
- Delete or rotate backend log files and audit log files written before this release. They can hold
  client IP addresses or unkeyed fingerprints of them. New files do not.
- V111 rewrites every iOS sensor row once, in one transaction, before the backend starts. Free disk
  space of at least the size of the `sensor_data` table is needed; a large iOS table extends the
  upgrade downtime. Android-only installations have few or no such rows.

### Android (open flavor, versionCode 67, 2026.10.02-internal.open.1)
- When an accepted module lacks its Android access, the app reports it to the server. When access that
  was granted is lost (for example, Android removes the accessibility service when the app is
  force-stopped), the participant also gets one "Action needed" notification per loss.
- When background data is off, or Data Saver is on without an exemption, a dialog asks the participant
  to allow background data. Before, uploads on mobile data failed silently.
- Overview shows "Device offline" when there is no validated network, instead of "Study server healthy".
- A Health Connect read that did not start (no scope, client or grant) no longer fails the module and
  delays the whole sync.
- A step counter's first value after registration is stamped at registration time, not at the time of
  the last step, which could be before enrollment.

## [2026.10.1]

Server and Android build 66. Found by enrolling a Pixel with build 65 against a trial self-host.

### Server
- Study IDs and other server-generated IDs are random. Before, a new server issued them in sequence
  (`00000000-0000-0000-8000-000000000000`, then `...0002`), so the next one was predictable.
  Existing IDs do not change.

### Android (open flavor, versionCode 66, 2026.10.01-internal.open.1)
- Minimum Android version is 8.0 (was 6.0). From versionCode 55, enrollment from a link crashed the
  app on every device: supporting Android 6 put a separate copy of the date classes in the app, which
  the app's JSON reader could not handle. Builds 55 to 65 are affected; replace them with 66.
- Upload diagnostics are sent again; their dates could not be encoded.
- Battery samples upload again. The release build renamed the classes behind the charging state,
  health and plug type fields, and every battery upload failed.
- Returning from a permission prompt no longer opens a second battery or background dialog.
- The exact-alarm settings page opens once, after enrollment, instead of on every app launch.
  Reminders use inexact alarms when it is not granted.
- versionCode 65 was not uploaded to Play.

## [2026.9.30]

Self-host scripts and documentation, and Android build 65. The server and dashboard code are
unchanged from 2026.9.29.

### Self-host
- `rotate-secret dashboard` also restarts the backend, which checks the same password; before, the new
  password opened the dashboard page but sign-in failed. The rotation now confirms a backend sign-in.
- `rotate-secret metrics` with monitoring on also updates the monitoring scraper and confirms it can
  read the backend again.
- `./chronicle verify --dashboard-password` also confirms a backend sign-in, and waits out the
  sign-in rate limit instead of reporting a wrong password.
- A local trial no longer reports "startup failed" after exporting its CA; `./chronicle up` prints the
  QR code after the stack is healthy.
- Monitoring alerts on the public and internal certificates separately, and keeps alerting after a
  certificate has expired.
- `pre-adopt-*` safety dumps are pruned after `PRE_OP_BACKUP_KEEP_DAYS` like the other safety dumps.
- The configuration check runs under the Bash 3.2 that ships with macOS.
- Documentation:
  - Off-host backups: encrypt the whole backup directory before it leaves the host.
  - Certificate renewal: run `cert-init` so the web server can read the new key.
  - Moving from a trial to production: rerun `./chronicle setup`.
  - The incident audit export command authenticates to PostgreSQL.
  - Only the pinned Percona PostgreSQL image is supported.
  - New "Which Android build" table: modules, certificates and upload diagnostics per build.
  - Legal checklists, developer notes and descriptions of unshipped components removed.
- The GitHub release page lists the install and update steps.

### Android (open flavor, versionCode 65, 2026.09.30-internal.open.1)
- After enrollment, the app opens Data Sharing when an accepted module still needs Android access
  (Usage Access for app usage), and Overview says so. Before, a participant who never opened Data
  Sharing had no app usage collected.
- Questionnaire reminders are delivered again, including when the alarm starts the app. Build 64
  dropped all of them.
- Reopening the app after Android stopped it no longer shows the enrollment screen.
- Rotating the phone during enrollment keeps the invitation and the consent answers given so far.
- Lifecycle events refused for low storage are counted as lost.
- A storage pause is not recorded under a different study or participant.
- A start-up recovery path no longer uses an API missing on Android 6.

## [2026.9.29]

Fixes for hangs, crashes and erasure/consent races, most of which predate 2026.9.28.

### Server
- V108 records erased upload diagnostics by event ID, study ID and an MD5 of study and participant ID; these records
  stay until the study is erased. A device that replays an erased diagnostic, for example with a clock that runs ahead, no longer stores it again. Study erasure removes these records too. Diagnostics erased before V108 have no such record.
- Data-quality alert generation holds the study deletion lock until its inserts commit; a purge can no longer leave alerts behind.
- Participant diagnostics downloads through the published client request JSON; the OpenAPI query names match the server.
- V109: a collected-data purge records a per-participant cutoff. Uploads and buffer drains drop rows observed before
  it and keep the rest, so a device retry cannot restore purged data. Purges completed before V109 get a cutoff from
  their start time. The cutoff uses the device's observation time; a device clock far off can misplace rows near it.
- Participant erasure now covers `devices`, webhook delivery payloads, participant-scoped notifications and revoked
  export requests, including for erasures completed before V109. Unsent compliance messages without a participant
  scope are dropped. Consent acknowledgments and the notification delivery log are kept.
- Connection leaks in imports and nested pool borrows are fixed; drains, purge finalizers and notification writes take
  table locks in one order. ID allocation can no longer block forever when its producer fails.
- Draining the iOS upload buffer quarantines a malformed sample alone and stores the rest. A new iOS upload containing
  a malformed sample is still rejected whole (HTTP 400).
- Researcher notifications without a participant no longer fail the V74 upgrade.
- Jackson 2.22.3 (CVE-2026-68497: CPU denial of service through unbounded numeric parsing).

### Dashboard
- Clearing every study limit is refused with an explanation instead of silently keeping the old limits.
- Studies with legacy iOS sensor settings can be saved again.
- Date-only values show the calendar date in every timezone (zones behind UTC showed the previous day).
- Each study-settings save sends the revision returned by the save before it.
- A diagnostics export ending on a day whose midnight is skipped (DST) no longer includes the following day.

### Android (open flavor, versionCode 64, 2026.09.29-internal.open.1)
- Diagnostics recording, storage checks and usage collection can no longer hang each other while a withdrawal or settings change waits.
- A batch refused for low storage is retried; where the data cannot be collected again, it is counted as lost instead of dropped silently.
- Discarding a sensor also removes its samples waiting in memory, in direct-boot files, in unreadable direct-boot records and in half-written copies. An interrupted discard finishes on the next drain.
- Direct-boot files keep their field names across release builds. Build 63 wrote obfuscated names; such files cannot be read, and are recorded as lost.
- Legacy direct-boot samples without an owner go only to an enrollment that started before them.
- App network usage is never read from before the current enrollment or after a discard.
- A storage pause from one enrollment is never recorded under the next one.
- Sensor, accessibility, notification and broadcast callbacks never wait on the database or the persistence lock, so
  a withdrawal or settings change can no longer freeze the app (ANR).
- Storage, encryption or WorkManager start-up failures no longer crash the app; collection stays closed and retries.
- Data captured before a participant discards a module, a withdrawal or an enrollment change is never stored or
  uploaded afterwards. Discarding a module also clears its read cursors, queued samples, survey alarms and sealed
  upload files. An interrupted discard finishes on the next start. A module the researcher disables still uploads
  what it already queued, unless the study says to discard it.
- A temporary refusal (paused module, low storage) keeps the usage window and accepted sensor samples for retry.
- Checkpoints from build 63 carry over, so the upgrade neither skips nor re-reads usage, network or Health Connect data.

## [2026.9.28]

### Server
- Upload diagnostics and data-quality alerts are kept for the life of the study; the 30-day deletes are gone. Explicit participant or study erasure still removes them. V107 widens the diagnostic vocabularies to the shared Android catalog and adds deletion guards on `upload_diagnostics`.
- Diagnostics that started before a completed participant erasure are acknowledged but not stored again.
- V105 tables `usage_event_annotations` and `participant_pseudonyms` carry deletion guards; a registry test requires guards on every registry table.
- `GET /chronicle/v3/study/{studyId}/participants/android/diagnostics`: paged diagnostics and alert history per participant. Bulk and per-participant downloads offer `UploadDiagnostics` and `DataQualityAlerts`; the alert export adds `evaluation_start`, `evaluation_end` and `threshold`.
- Every export uses an inclusive start and an exclusive end.
- Study settings, details and limits are saved in sequence, each revision-guarded (`If-Match`).
- Public study settings for an unknown study return 404.
- Retention expiry only revokes non-admin access. It never starts an erasure, so a date or clock fault cannot destroy data.

### Dashboard
- Participant rows show the retained Android diagnostics history with filters and a download.
- Participant downloads need both dates and send the local offset; the default range is the last 30 days, 31 at most.
- A participant list that fills the last page is reported as an error instead of being cut off silently.

### Self-host
- `backups/secret-rotation/*.sql.gz` dumps are pruned after `PRE_OP_BACKUP_KEEP_DAYS` like the other pre-operation dumps.

### Android (open flavor, versionCode 63, 2026.09.28-internal.open.1)
- Diagnostics are kept on the phone until the server stores them, never expired or capped. Counts a legacy server rejects are parked and offered again; delivered history is replayed once a day.
- Low storage pauses collection and reports it, instead of evicting queued usage rows.
- Malformed rows are quarantined one by one; the rest of the batch still uploads.
- The usage upload cursor and the upload count commit together.
- Direct-boot records drain under the enrollment that owns them; a failure there no longer throws from the sensor callback.
- Research build: Delete Server now withdraws. Collection stops at once; the server is asked to delete the enrollment's data, and data on the phone is erased only after the server confirms.

## [2026.9.27]

### Server
- Participant deletion also removes usage-event annotations and participant pseudonyms; both were left behind before. V105 hides them while a deletion is in quarantine. A test now fails on any table with a `participant_id` column that deletion neither covers nor deliberately keeps.
- Dashboard login and the OIDC callback write `LOGIN` / `LOGIN_FAILED` audit events.
- V106 accepts three Android diagnostic counts: sensor samples expired by age, sensor samples dropped at the row cap, usage rows evicted on low storage. Counts only.
- `GET /chronicle/v3/study/{studyId}/participants/android/data-drops`: per participant, the data each Android device discarded in the last 30 days.

### Dashboard
- An expanded participant row shows the data the device discarded (last 30 days).
- Preprocessing opens the published preprocessing app when the deployment does not run its own (self-host); before, the button was disabled.
- Interval-configurable modules come from the shared module contract instead of a copy in the dashboard.

### Self-host
- Re-running `./chronicle setup` keeps HTTP, internal and Grafana ports held by this deployment's own containers instead of reporting them taken.
- Setup asks again until a bind address is on this host; the dashboard and Grafana never bind to all interfaces.
- Preflight checks host tools and Docker Compose >= 2.17, and warns on low memory.
- Backup dumps are readable by their owner only (`0600`).
- The bundle ships `THIRD-PARTY.md`.
- `docs/BACKUP-RESTORE.md` names host disk encryption as the control for dumps at rest and lists the connections between containers that are not encrypted (reach Grafana through an SSH tunnel). `docs/DEPLOYMENT-COMPATIBILITY.md` maps each server release to its Android build.

### Security
- Keycloak realm templates no longer allow `http://localhost` redirects or web origins.
- Release images are scanned one by one right after each build, so a fixable HIGH/CRITICAL finding stops the release before the next build.

### Android (open flavor, versionCode 62, 2026.09.27-internal.open.1)
- Settings -> Open-source licenses lists every bundled library with its license text.
- Discarded data is counted and reported to the server: sensor samples expired by age or dropped at the row cap. With less than 200 MiB free, each upload pass evicts the oldest 10% of queued usage rows and counts them; before, the queue grew until the disk was full.
- A request rejected for clock skew (> 25 s) is re-signed with the server's clock and retried once.
- Responses larger than 8 MiB are refused.
- Sensor age cleanup pauses while uploads are failing; the row cap still bounds storage.
- Notification details survive release minification; sleep-activity writes log their outcome; settings refresh branches on the HTTP status, not error text.
- Release dependencies locked in `app/gradle.lockfile`; Gradle wrapper checksum pinned.

## [2026.9.25]

### Self-host
- Every container drops all Linux capabilities (ownership fixes only where mounted paths need them), runs with a read-only root and sized tmpfs; `guard-config.sh` refuses a release image not pinned by digest, also for a bare `docker compose up`.
- Postgres bounds one statement (5 min), an idle open transaction (1 min) and a lock wait (30 s): `POSTGRES_STATEMENT_TIMEOUT`, `POSTGRES_IDLE_IN_TRANSACTION_TIMEOUT`, `POSTGRES_LOCK_TIMEOUT`. Migrations, database init and restore opt out, so an upgrade that rewrites a large table is never cut off.
- Caddy 2.11.4 on Alpine 3.23. Dashboard served with a same-origin Content-Security-Policy; the internal dashboard listener meters every request per client before the password check (`RATE_LIMIT_GUARD_EVENTS`/`RATE_LIMIT_GUARD_WINDOW`); `index.html` is always revalidated so a browser never keeps a page that points at files a newer release removed.
- Pre-upgrade and pre-restore safety dumps are deleted after `PRE_OP_BACKUP_KEEP_DAYS` (30); before, they grew without bound.
- Monitoring overlay: new alert rules (disk, backup age, certificate expiry, probe failures) and optional delivery to `CHRONICLE_ALERT_WEBHOOK_URL`; runbook entry per alert.
- `./chronicle` checks the host clock (signed uploads fail silently on a wrong clock), refuses to start below a free-disk floor, sizes memory ceilings for hosts under 8 GB, and bounds release downloads before extracting them.
- New `docs/INCIDENT-RESPONSE.md`; the Postgres 18 upgrade guide ships in the bundle.

### Server
- Migration V104 accepts the new Android diagnostic codes (sensor dead letters, app crashes and ANRs). Counts only; no payload, message or stack text.
- JWKS and token-exchange calls have connect and read timeouts; a slow identity provider no longer holds request threads.
- Participant and study lists page in a stable order, so no row repeats or goes missing across pages.
- Participant form sessions carry the study's privacy-policy and withdrawal links.
- Rolled log archives are deleted after 30 days.

### Dashboard
- Participant forms: a retry after a lost response is recorded once; editing answers after a failure no longer leaves the form stuck; requests time out instead of spinning; footer links the study's privacy policy and withdrawal page.
- Study save: untouched limits are not re-sent (a title edit no longer moves the study end date or fails for non-admins); every settings step that did not save is named; a concurrent edit reloads the form instead of being overwritten.
- Participant, study and audit lists read every page the server returns (large studies were cut off at 100 rows).
- Bulk export preselects only data types the study collects.
- Failed pages offer "Try again"; network, timeout and offline errors read as sentences; a stale page after an update reloads itself.
- Third-party notices ship with the dashboard; fonts load as separate files (stylesheet 160 kB -> 40 kB budget).

### Android (open flavor, versionCode 61, 2026.09.25-internal.open.1)
- Device-user prompt has its own high-importance notification channel, so it pops up after unlock and muting survey reminders no longer mutes it. Settings detects each reason the prompt cannot show (permission, app notifications off, channel blocked, channel silent) and opens the exact settings page.
- Every screen clears status bar, navigation bar, camera cutout and keyboard on Android 15+.
- A retried encrypted upload resends the same envelope, so the server stores it once.
- Sensor dead letters and app crashes/ANRs are counted in upload diagnostics; the app version is sent with each collection acknowledgment.
- Privacy and consent links open on Android 11+; in-app policies name device model, manufacturer, Android version, audit IP and Google Play services location.

## [2026.9.22]

### Security
- Bouncy Castle 1.84 -> 1.85 across server, api, models, rhizome and rhizome-client: GHSA-9pwp-9qqc-pr26 (X.509 name-constraint bypass via trailing dot) and GHSA-qp49-qgx5-5m26 (lazy ASN.1 sequence resets the nesting-depth guard). Full server suite green on 1.85.
- Dashboard build tooling: js-yaml 4.3.2 (GHSA-2883-xcg3-v3hh), smol-toml 1.8.0 (GHSA-7w5x-hrqm-74c2).
- APK download service: both download locations now keep `nosniff`, CSP, `X-Frame-Options` and `Referrer-Policy` (nginx drops server-level `add_header` in a location that sets its own).

### Dashboard
- Study form exports its configuration to a JSON file and imports one back, so a study setup can be reused on another study or deployment without re-typing. Nothing is written until the form is submitted. Imported files are completed from the module contract so the form shows exactly what it will save; features the form does not offer, legacy sensor settings and per-module dispositions are not carried; editing a study keeps its own participant policy; entries the form cannot apply are named in the status line.

### Self-host
- `./chronicle setup` refuses a non-public hostname (for example `study.pilot.test`) at the hostname question instead of letting `./chronicle up` refuse it after every other question. The prompt points to the trial mode for a same-network test.

## [2026.9.18]

### Self-host
- `./chronicle check`/`up` failed on every deployment after an upgrade: the readability guard flagged the private `upgrade-receipts/` directory. Pruned, and the printed `chmod` remediation leaves it private. `adopt` could never reach a healthy stack for the same reason.
- `verify` and monitoring status probe the local stack with `--noproxy '*'`; on a host with `HTTP_PROXY` set the proxy answered instead of Caddy.
- Re-running `setup` out of the trial mode no longer carries the trial's private `CHRONICLE_PUBLIC_BASE_URL` into a production `.env`.
- `upgrade.sh` and `rotate-secret.sh` compute digests with python3; `sha256sum` no longer required (macOS).
- Web healthcheck and monitoring probe target the `:8081` internal listener over TLS; the `:80` probe answered an empty 200 in own-tls and local-https modes.
- Monitoring overlay runs config-guard as root so `configuration.prom` can be written; the "configuration validation failed" alert no longer fires forever.
- README and CONFIGURATION name the internal listener for the dashboard; the public origin serves participants only.
- Release script refuses a dirty tree or out-of-sync submodules. Local CI runs the migration-safety fixture suite; the security runner registers the update, adopt and failure-propagation suites.

### Server
- Creating an organization seeds the creator as OWNER in `organization_members`; every organization-scoped endpoint was 403 for a new organization once the authorization aspect was registered.
- Settings reads take the revision before the settings map, so the `ETag` can never be newer than the map it accompanies.

### Dashboard
- A 412 on a settings write stops the remaining writes instead of sending them unguarded.
- Clearing every limit field no longer PUTs `{}`, which the server read as the default limits.

### Android
- Open flavor declares `SCHEDULE_EXACT_ALARM`; without it every launch bounced enrolled participants into system Settings.

## [2026.9.17]

### Self-host
- `./chronicle adopt`: copies `backups/` and `tls/` through a root container from the source PostgreSQL image, so the root-owned TLS key and dumps arrive intact; refuses a source with a preserved restore, upgrade or rotation lock.
- `./chronicle up` readability guard walks the whole bundle instead of one directory and prints the `chmod a+rX` remediation.
- `./chronicle update` verifies the bundle sha256 in-process; `sha256sum` no longer required.
- `upgrade.sh` runs release Compose commands as the operator uid/gid, so db-backup and restore containers do not leave root-owned dumps; pre-upgrade dump excludes `chronicle_restore_continuity` like restore does.
- Bundle ships `backups/` 0700 and `tls/` 0755 explicitly; release-bundle test asserts both.
- Migration gate rejects duplicate Flyway version numbers.
- Docs: extract bundles with `tar -xzpf`; `./chronicle up` named wherever the stack is started.

### Server
- Upload diagnostics batches answered 500: the service forced autocommit back on inside the halt recheck, so the guard's commit failed. Previous autocommit restored; regression test on a real PostgreSQL.

### Android
- OEM background-guidance dialog: vendor settings packages declared in `<queries>` for every flavor, so `resolveActivity` finds them on API 30+ instead of landing on the Settings root.

## [2026.9.14]

### Self-host
- `./chronicle update [--check]`: fetch latest release, verify sha256, extract beside current bundle, hand off to guarded upgrade.
- `./chronicle adopt --from <source selfhost>`: one-time cut-over from a source checkout to release bundles (pre-adopt dump, state copied, same Compose project so database volumes are reused).
- `/privacy` and `/withdrawal` redirects removed; store listings use the institutional privacy URL.
- Release bundles built by `scripts/publish-images.sh` (GHCR digest-pinned images + GitHub release). Versions `YYYY.M.D`, one bundle per day.
- Restore container runs as the operator account, as db-backup does; the image's postgres uid could not enter the 0700 backups directory, so no restore could find its dump.
- `./chronicle up` waits for every service to be healthy. Rollback, recovery and manual-backup docs use it; bare `docker compose up` recreates db-backup as root.
- Bundle build and `./chronicle update` extraction set 0755 directories regardless of umask; `./chronicle up` refuses an owner-only directory with the fix.
- `./chronicle verify` no longer expects the retired `/privacy` and `/withdrawal` pages.
- Release smoke drill (`tests/smoke/selfhost-release-smoke.sh`) passes end to end against the 2026.9.14 images: fresh install, upgrade, rollback, forward recovery, TDE rotation, restore.

### Server
- Study settings revision: `ETag` on settings reads and writes, optional `If-Match` precondition, 412 with current state on conflict (V103). Per-type PATCH merges into row-locked map.
- Device uploads run atomically with the collection-halt predicate; a consent decline landing mid-upload now rejects the batch.
- Organization membership self-grant closed (V102 split RLS policies; organization aspect registered).
- Refresh-token rotation claims the row atomically; blocklist rejects tokens minted in the revocation second; nonce TTL must cover request age plus clock skew.
- Audit entries never dropped on flush retries; export create/download audited.
- Authenticated device writes require study write access.
- Exports: header kept on zero rows; module/sensor timestamps rendered in row timezone.
- Usage upload acknowledges the persisted count. `upload_telemetry` cannot be disabled.

### Android
- OEM background guidance after enrollment (Xiaomi/Redmi/POCO, Huawei/Honor, Oppo/Realme/OnePlus, Vivo, Samsung); open/research builds request the battery exemption with the system dialog.
- Open flavor compiles the restricted collectors in (v58 collected nothing for sensor, accessibility, notification, sleep and activity modules).
- Queue write cursor monotonic across clock steps; direct-boot snapshot retired when the sensor gate closes; unknown encryption policy fails closed.
- Consent copy rendered as translatable resources with parity test; withdrawal text = uninstall the app.
- versionCode 59.

### Dashboard
- Settings writes send `If-Match`; conflict message on 412; untouched participant policy not re-sent; unknown modules carried through.
- Public research policy page retired. i18n report fails on empty keys; catalog guards. `dev:local` refuses non-loopback host.

### Models and API
- Retrofit responses that cannot be deserialized fail instead of returning null; bodied DELETE declarations fixed; `AclKey` ordering fixed.
- Notification usage event types 10 and 12 named.

### Tooling
- Migration-safety gate in local CI (immutable published migrations, additive-only SQL, version ordering).
- Translator workbook export/import (`make i18n-sheet-export/import`); i18n lint tool gate.
- Toolchain pins: Gradle 9.7.1, Kotlin 2.4.10, Percona 18.6.1-1, Keycloak 26.7.3, Traefik 3.7.12, fluent-bit 5.1.1, Grafana 13.1.3; verify-toolchain checks active JDK, Python floor, every image pin. deps-freshness and fluent-bit-config CI jobs.
- Infra scripts fail loud (restore drill, backup archive, key rotation); dev host ports bound to loopback; plaintext replication pg_hba entry dropped; TDE key probe works on a fresh cluster.
- rhizome: honor `http2-enabled=false`, optional key-manager password, client-auth order. rhizome-client: retry backoff only before another attempt.

## [2026.9.4]

### Added

- Android Internal Testing build 58 (`2026.09.03-internal.open.1`): the open flavor with translation support, built and uploaded from local CI.
- `make changelog RELEASE=<version>` drafts the changelog entry from the commits staged for publish.

### Changed

- Public history is curated: `make publish-stage` lays the filtered private tree over the public tip and `make publish-push` fast-forwards the logical commits built from it, gated by a secrets scan and a commit-message check. Commit messages follow Conventional Commits; `docs/GIT-WORKFLOW.md` describes the model.

### Fixed

- The self-host Grafana viewer helper crashed on Python 3.9 because of a postponed-annotation syntax in a signature.
- The capability-ownership check looked for English UI text that now lives in the translation table.

### Security

- Web dependencies: fast-uri 4.1.4, browserslist 4.28.8, and qs 6.16.0 close the advisories reported by `bun audit`.

## [2026.9.3]

### Added

- Translation support across the web dashboard, Android app, iOS app, and server-sent messages: English base tables with per-language override hooks, `Accept-Language` on every client call, and a dev-only `en-XA` pseudo-locale. Upstream Spanish, German, Swedish, and Hebrew diary wording is preserved verbatim.
- A hardcoded-string gate for every surface (`make i18n-lint`), with a table-driven proof suite and a mutation test (`make i18n-lint-proof`).
- Publishing from the private development repositories to the public mirrors, gated by a secrets scan and a `.publishignore` per repository.
- `CONTRIBUTING.md`, `SECURITY.md`, and `docs/GIT-WORKFLOW.md`.

### Changed

- All continuous integration now runs locally (`lefthook`, `scripts/local-ci.sh`). The GitHub Actions workflows and the checks that inspected them were retired; the Maestro emulator runner scripts moved to `tests/maestro/`.
- Android `SetTextI18n` is now a build error, and debug builds enable pseudolocales.


### Security

- The shared JVM dependency policy now requires RabbitMQ Java client 5.34.0 and verifies the new RabbitMQ/Netty artifacts used by the server and Rhizome builds.

### Fixed

- Public selfhost deployments now admit the Android app's bounded startup synchronization burst while retaining per-client edge and backend rate limits. [#159](https://github.com/uzaira0/chronicle-platform/pull/159)
