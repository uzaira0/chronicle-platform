# PG19 missing-key rehearsal

Run `bash tests/security/storage-key-recovery.sh` from the repository root with Docker and the local
`chronicle-private-backup19:rehearsal` image from the PG19 backup rehearsal. The script takes no arguments.
It uses only new network-isolated containers and the checkout's read-only SQL files. The database, repository,
passwords and keyrings live in temporary filesystems. The trap removes the fixture containers and their anonymous
volumes on exit. This test has no command to operate on an installation.

## What must still be available

- A running PG19 process with cached keys and intact data, WAL, provider metadata and internal pg_tde files.
  It must still answer identity queries and permit a physical base backup. Keep the process running while
  validating the recovered keyring.
- A trusted PostgreSQL system identifier, application database, repository enrollment and verified scheduled
  restic manifest. The test generates independent synthetic passwords. The backup password opens the repository.
  The keyring inside the repository unlocks the database. A rotation-only file without a bound manifest cannot
  supply this proof.
- Both active generations in the candidate, plus a place for a separate physical copy. The fixture deliberately
  keeps an older ring that lacks the rotated database key. That older ring is only a negative control.
  The positive clone never receives it.
- Exclusive operation with no rotation, concurrent writer or service manager. The fixture uses its own
  PostgreSQL processes and no Compose project.

## Evidence and limits

A verified backup made before database key rotation must be refused while it
is still the latest backup. The stage directory must remain empty and the
original server start time must be unchanged. A second scheduled backup
captures the new generation before a new encrypted sample row is written. The fixture removes the active file and confirms
that both pg_tde verification calls fail. It compares the scheduled receipt, manifest and repository against
the original enrollment, checks the component dependencies and reads the keyring back by full snapshot ID,
size and SHA-256. A foreign cluster is refused.

The release image's `stage_keyring` compares the verified manifest against
the live database and WAL generations. The fixture independently verifies
the expected bytes and calls the launcher's private file helper twice.
The same inode must survive a repeated copy. PostgreSQL keeps running
with the live keyring path absent during these checks.

The test adds an independent decryption check. It uses
`pg_tde_basebackup -X fetch` to copy the running database after key loss.
Percona documents a warning for this mode in *Backup with WAL encryption
enabled*. Fetch copies existing WAL without streaming.
`pg_verifybackup --no-parse-wal` checks the backup manifest and files.
Two separate clones use the older and staged files respectively. Only the
staged file may decrypt the later sample. The test compares the cluster,
database, provider IDs and names, key names and creation times with the
source. After shutdown, publishing twice must retain the checked inode.
The source restarts, verifies both keys and reads the encrypted sample.
The older file remains unchanged.

This exercises the image helpers for key guards 1 and 6. The separate
installed launcher drill covers service control and the recovery journal.
The clone check runs only in the fixture. The drill does not recover a
stopped server, repair damaged data, prove every historical generation
or authorize phone cleanup. All disposable copies are removed on exit.
