"""Exercise the SQL restore CLI with a synthetic snapshot recovered from the smoke stack's encrypted set."""
import fcntl
import json
import os
import signal
import subprocess
import tempfile
from pathlib import Path

import consent_check
import restic_set
import selfcheck
from chronicle_ops.dump import (
    file_sha256,
    installed_backup_version,
    stamp_backup,
    validate_dump,
)


def recover():
    database = restic_set.postgres()
    repo = restic_set.Repository(os.environ["RESTIC_REPOSITORY"])
    root = repo.path.parent
    with (root / ".backup.lock").open("a") as lock:
        # Let an in-flight consent check finish, but bound the wait for the scheduler.
        signal.alarm(60)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        finally:
            signal.alarm(0)
        receipt = json.loads((root / ".chronicle-restic-verified.json").read_text())
        status = repo.status()
        if not status["manifest_id"] or any(status[k] != receipt[k] for k in ("repository_id", "manifest_id")):
            raise ValueError("verified receipt does not match the latest encrypted backup")
        manifest = repo.load(status["manifest_id"])
        if manifest["release"] != os.environ["RELEASE_VERSION"] or manifest["schema_rank"] != "pg19-1":
            raise ValueError("expected a fresh smoke installation at the tested release")
        with tempfile.TemporaryDirectory(dir=root) as work:
            dump = Path(work) / "smoke.sql.gz"
            with restic_set.verified_scratch(repo, database, manifest) as (guard, fingerprints):
                if not (consent_check.verify(selfcheck.SCRATCH, guard, manifest["consent"], fingerprints, repo, manifest)
                        and restic_set.matches_live_consent(database, manifest)):
                    raise ValueError("encrypted smoke backup does not match current consent")
                with restic_set.snapshot(selfcheck.SCRATCH) as (snapshot, _), dump.open("xb") as output:
                    subprocess.run(["pg_dump", "-d", selfcheck.SCRATCH, "--snapshot=" + snapshot,
                                    "--no-owner", "-Z1", *selfcheck.DUMP_EXCLUDE_OPTIONS],
                                   stdout=output, check=True, timeout=300)
            stamp_backup(dump, installed_backup_version(Path("/")))
            validate_dump(dump)
            os.link(dump, root / "clean-restore-smoke.sql.gz")
            return file_sha256(dump)


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["BACKUP_ON_START"] = "FALSE"  # Scratch snapshots must not publish startup markers.
    print(recover())
