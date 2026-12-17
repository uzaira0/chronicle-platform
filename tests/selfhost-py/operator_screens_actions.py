"""Current-command screens for the shared renderer checks and screenshots."""

from chronicle_ops import ui
from operator_screens import sample_fields


def screen(specimen, message_id, **fields):
    return specimen, message_id, {**sample_fields(ui.message(message_id)), **fields}


SCREENS = [
    screen("restore-arguments", "launcher.usage", name="restore",
           usage="chronicle restore [--yes] [--no-start] --trusted-sha256=SHA256 [DUMP]"),
    screen("setup-mode", "launcher.setup.mode"),
    screen("setup-compare-key", "launcher.setup.fingerprint"),
    screen("setup-dashboard", "launcher.setup.dashboard-address"),
    screen("setup-dashboard-password", "launcher.setup.dashboard-password"),
    screen("setup-install-command", "launcher.setup.install-command"),
    screen("setup-done", "launcher.setup.done", launcher="chronicle",
           credentials=ui.one_line("launcher.setup.credentials-new")),
    screen("setup-dashboard-login", "launcher.setup.dashboard-login", file="/srv/chronicle/state/certs/internal.crt"),
    screen("setup-dashboard-tunnel", "launcher.setup.dashboard-tunnel", host="jsmith@chronicle-01.lab.example.edu",
           bind="127.0.0.1", port="8081", dashboard="https://127.0.0.1:8081/chronicle"),
    screen("setup-dashboard-direct", "launcher.setup.dashboard-direct", dashboard="https://10.0.0.5:8081/chronicle"),
    screen("up-failed", "launcher.up.failed"),
    screen("backup-done", "launcher.backup.done"),
    screen("backup-failed", "launcher.backup.failed"),
    screen("update-available", "update.check-available"),
    screen("update-recover-key", "update.recovery-key-refused"),
    screen("cleanup-review", "cleanup.review", releases="'/srv/chronicle releases/available releases'"),
    screen("rotate-confirm", "rotate.confirm-jwt-revoke"),
    screen("rotate-alarm", "rotate.rollback-incomplete", folder="/srv/chronicle/state/rotation-recovery",
           runbook="/srv/chronicle/selfhost/docs/SECRET-ROTATION-RUNBOOK.md"),
]

TABLE = (
    ("Backup location", "Last backup", "Result"),
    (("On this server", "9 Dec 2026, 03:01", "✔ saved"),
     ("Research storage", "8 Dec 2026, 03:04", "✖ failed")),
    {"✔ saved": "bold green4", "✖ failed": "warn"},
)
