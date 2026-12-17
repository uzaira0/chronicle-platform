"""Restore and rollback prompts, recovery messages, and results."""

DUMP = "/backups/daily/chronicle-20261209.sql.gz"
BACKUPS = "/srv/chronicle/state/backups"
GUIDE = "/srv/chronicle/chronicle-selfhost-2026.12.8/selfhost/docs/BACKUP-RESTORE.md"

SCREENS = [
    ("restore-confirm", "restore.confirm", {"file": DUMP, "backups": BACKUPS}),
    ("restore-confirm-no-start", "restore.confirm-no-start", {"file": DUMP, "backups": BACKUPS}),
    ("restore-complete", "restore.complete", {"seconds": "173"}),
    ("restore-complete-stopped", "restore.complete-stopped", {"seconds": "126"}),
    ("restore-digest-mismatch", "restore.digest-mismatch", {"detail": "provenance digest mismatch"}),
    ("restore-preserved", "restore.preserved", {"lock": "/srv/chronicle/state/.chronicle-restore.lock", "guide": GUIDE}),
    ("restore-resume-stopped", "restore.confirm-resume-restored-no-start", {}),
    ("rollback-replaces", "rollback.replaces", {"file": DUMP, "backups": BACKUPS,
                                              "written": "2026-12-09 03:01 UTC", "age": "1 day and 2 hours ago"}),
    ("rollback-restore-failed", "rollback.restore-failed", {"detail": "automatic rollback restore failed"}),
]
