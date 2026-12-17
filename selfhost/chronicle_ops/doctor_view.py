"""The screens of chronicle doctor and chronicle status.

doctor.sh collects rows of id, status, summary and action (the technical text that
`chronicle doctor --json` prints as check, status, likelyCause and recoveryCommand). A row
may carry two more fields: the id of its operator message (chronicle_ops.text.doctor) and that
message's fields as name=value pairs joined by \\x1e. Rows without them, which Python checks produce,
get their message here from the row id and status. The screen shows each row's message with the
row's summary on the Details line.

    printf '%s\\0' "${DOCTOR_ROWS[@]}" | python3 -c 'from chronicle_ops.doctor_view import main; main()'
"""
from __future__ import annotations

import json
import os
import re
import sys
from copy import copy
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from . import ui
from .text.backup_setup import PRESERVE_PASSWORDS, RECOVERY_WAIT
from .text.doctor import SERVICE_ROLE

# A failed row in these checks means that the phones cannot send data or that no new backup is made:
# the screen's badge is ALARM. Any other failure or warning is ACTION NEEDED.
ALARM_CHECKS = frozenset({"docker", "public-readiness", "service-postgres", "service-backend", "service-web",
                          "service-db-backup", "backup"})
SYMBOL_STATE = {"ok": "ok", "warn": "action", "fail": "alarm"}
PLACES = {
    "state": "Chronicle's state folder",
    "docker-data": "the storage of the program that runs Chronicle's services",
    "database-volume": "the storage of the study data",
}
FREE = re.compile(r"has (?:only )?(\d+)% free \((\d+) GiB\)")
# These Compose jobs are meant to exit when they finish. A long-running service can also exit 0.
ONE_SHOT_SERVICES = frozenset({
    "ca-export", "caddy-storage-init", "cert-init", "config-guard", "db-init",
    "health-probe", "migrate", "monitoring-cert-init", "monitoring-config", "restore", "secrets-init",
})


class Row:
    def __init__(self, raw: str):
        parts = raw.split("\x1f")
        parts += [""] * (6 - len(parts))
        self.check, self.status, self.summary, self.action = parts[:4]
        self.message_id = parts[4]
        self.fields: Dict[str, str] = {}
        for pair in parts[5].split("\x1e") if parts[5] else ():
            name, _, value = pair.partition("=")
            self.fields[name] = value
        self.recovery = self.status == "fail" and self.fields.get("severity") == "recovery"
        self.defer_restart = False


def recovery_first(rows: Sequence[Row]) -> Sequence[Row]:
    """Keep terminal and JSON advice consistent. A repair checks every registered location."""
    if not any(row.recovery for row in rows):
        return rows
    conflict = any(row.message_id == "doctor.passwords.conflict" for row in rows)
    ordered = sorted(map(copy, rows), key=lambda row: not row.recovery)
    for row in ordered:
        if conflict and row.message_id in ("doctor.passwords.restore", "doctor.passwords.conflict"):
            row.message_id = "doctor.passwords.conflict"
            row.action = PRESERVE_PASSWORDS
        elif row.status != "ok" and ((row.status == "fail" and row.check.startswith("service-"))
                                     or re.search(r"\bchronicle (?:compose )?up\b", row.action)):
            row.defer_restart = True
            row.action = RECOVERY_WAIT
    return ordered


def common_fields() -> Dict[str, str]:
    here = Path.cwd()
    return {"env": str(here / ".env"),
            "backups": os.environ.get("CHRONICLE_OPS_BACKUPS", str(here / "backups")),
            "runbook": str(here / "docs" / "MONITORING-RUNBOOK.md")}


def after_colon(text: str) -> str:
    return text.split(": ", 1)[1] if ": " in text else text


def mapped(row: Row) -> Tuple[str, Dict[str, str]]:
    """(message id, fields) for a row that names no message of its own."""
    check, status, summary = row.check, row.status, row.summary
    if check == "config-drift":
        if status == "ok":
            return "doctor.config-drift.ok", {}
        if summary.startswith("Could not compare"):
            return "doctor.config-drift.unread", {}
        return "doctor.config-drift.stale", {"services": after_colon(summary)}
    if check in ("disk", "database-disk"):
        subject = "This computer's storage" if check == "disk" else "The storage of the study data"
        if status == "fail":
            return "doctor.space.check-failed", {}
        free = FREE.search(summary)
        if free is None:
            return "doctor.space.unread", {"subject_lower": subject[0].lower() + subject[1:]}
        fields = {"subject": subject, "percent": free.group(1), "gib": free.group(2)}
        return ("doctor.space.ok" if status == "ok" else "doctor.space.low"), fields
    if check == "storage-reserve":
        return "doctor.reserve.unread", {}
    if check.endswith("-update-reserve"):
        return "doctor.update-reserve.short", {"place": PLACES.get(check[:-len("-update-reserve")], check)}
    if check == "backup-reserve":
        return ("doctor.backup-reserve.ok" if status == "ok" else "doctor.backup-reserve.short"), {}
    if check.endswith("-reserve"):
        place = PLACES.get(check[:-len("-reserve")], check)
        return ("doctor.reserve.ok" if status == "ok" else "doctor.reserve.short"), {"place": place}
    if check == "backup-capacity":
        return "doctor.capacity.unread", {}
    if check == "postgres-wal":
        return ("doctor.change-log.ok" if status == "ok" else "doctor.change-log.large"), {}
    if check == "backup":
        return ("doctor.backup.ok" if status == "ok" else "doctor.backup.missing"), {}
    if check.startswith("backup-disk-"):
        return "doctor.backup-disk", {"summary": summary}
    if check == "backup-copy":
        return ("doctor.restic.copy-checked" if status == "ok" else "doctor.restic.copy-unchecked"), {}
    if check == "backup-footprint":
        if summary.startswith("Encrypted backup storage"):
            return "doctor.restic.space", {"space": summary}
        if summary.startswith("No backup yet"):
            return "doctor.backup-footprint.first", {}
        if status == "ok":
            return "doctor.backup-footprint.ok", {}
        if "has not been chosen" in summary:
            return "doctor.backup-footprint.unset", {}
        if summary.startswith("Could not measure"):
            return "doctor.backup-footprint.unread", {}
        return "doctor.backup-footprint.full", {}
    if check == "secret-ages":
        return "doctor.secret-ages.ok", {"ages": after_colon(summary)}
    if check == "metrics-pipeline":
        return ("doctor.metrics.ok" if status == "ok" else "doctor.metrics.fail"), {}
    if check == "logs-pipeline":
        return ("doctor.logs.ok" if status == "ok" else "doctor.logs.fail"), {}
    if check == "monitoring-pipeline":
        return "doctor.monitoring-check.fail", {}
    if check == "alerts-firing":
        if status == "ok":
            return "doctor.alerts.none", {}
        firing = re.match(r"(\d+) alert\(s\) firing: (.*)$", summary)
        if firing:
            return "doctor.alerts.firing", {"count": firing.group(1), "names": firing.group(2)}
        return "doctor.alerts.unread", {}
    return "doctor.other." + (status if status in ("ok", "warn", "fail") else "warn"), {"check": check}


def item(row: Row, shared: Dict[str, str]):
    """The (Message, fields) list row for one doctor row. The row's status decides the symbol."""
    if row.message_id and ui.is_message(row.message_id):
        message_id, fields = row.message_id, dict(row.fields)
    else:
        message_id, fields = mapped(row)
    service = fields.get("service")
    if service and "role" not in fields:
        fields["role"] = SERVICE_ROLE.get(service, "a part of Chronicle")
    fields = {**shared, **fields}
    if row.status != "ok":
        detail = row.summary
        if row.action and row.action != "none":
            if message_id == "doctor.operation-lock.preserved":
                detail = row.action
            elif message_id.startswith("doctor.other."):
                detail += " " + row.action
        fields["detail"] = detail
    message = ui.message(message_id)
    if row.defer_restart:
        message = message._replace(steps=(row.action,))
    state = SYMBOL_STATE.get(row.status, "action")
    return message._replace(state=state), fields


def merged(rows: Sequence[Row]) -> List[Row]:
    """One ✔ row for each group of passed rows that say the same thing (the host versions, the
    monitoring services); every other row as it is."""
    out: List[Row] = []
    versions = [row for row in rows if row.check == "host-versions" and row.status == "ok"]
    monitors = [row for row in rows if row.check.startswith("monitor-") and row.status == "ok"]
    for row in rows:
        if row in versions:
            if row is versions[0]:
                out.append(row)
            continue
        if row in monitors:
            if row is monitors[0]:
                first = Row("\x1f".join((row.check, "ok", "", "none", "doctor.monitoring.ok",
                                         "services=" + ", ".join(r.check[len("monitor-"):] for r in monitors))))
                out.append(first)
            continue
        out.append(row)
    return out


def screen(rows: Sequence[Row]) -> Tuple[str, Dict[str, object]]:
    """(summary message id, fields with list_items) of the doctor screen."""
    shared = common_fields()
    rows = merged(recovery_first(rows))
    problems = [row for row in rows if row.status == "fail"] + [row for row in rows if row.status == "warn"]
    passed = [row for row in rows if row.status == "ok"]
    items: List[tuple] = [item(row, shared) for row in problems]
    if problems and passed:
        items.append(("doctor.passed", {}))
    items += [item(row, shared) for row in passed]
    if any(row.recovery for row in problems):
        summary = "doctor.summary.recovery"
    elif any(row.status == "fail" and row.check in ALARM_CHECKS for row in rows):
        summary = "doctor.summary.alarm"
    elif problems:
        summary = "doctor.summary.action"
    else:
        summary = "doctor.summary.ok"
    return summary, {"list_items": items}


def read_rows(data: bytes) -> List[Row]:
    return [Row(raw.decode("utf-8", "replace")) for raw in data.split(b"\0") if raw]


def main(stream=None, *, as_json=False) -> int:
    """Read NUL-separated doctor rows on stdin and render the requested report."""
    rows = read_rows(sys.stdin.buffer.read())
    if as_json:
        checks = [dict(check=row.check, status=row.status, likelyCause=row.summary, recoveryCommand=row.action)
                  for row in recovery_first(rows)]
        overall = "fail" if any(row.status == "fail" for row in rows) else "ok"
        print(json.dumps(dict(overall=overall, checks=checks), separators=(",", ":")), file=stream or sys.stdout)
        return 0
    summary, fields = screen(rows)
    ui.render(summary, stream or sys.stdout, list_items=fields["list_items"])
    return 0


def notes_main(stream=None) -> int:
    """chronicle status: the warning rows (configuration drift, firing alerts), one per line on stdin."""
    shared = common_fields()
    for line in sys.stdin.read().split("\n"):
        row = Row(line)
        if row.status == "warn":
            message, fields = item(row, shared)
            _render_message(message, fields, stream or sys.stdout)
    return 0


def _render_message(message, fields, stream) -> None:
    if ui.wants_plain(stream) or not ui.load_rich():
        stream.write(ui.render_plain(message, fields))
    else:
        ui.render_rich(ui.console_for(stream), message, fields)
    stream.flush()


# ---------------------------------------------------------------------------------- status
def services(text: str) -> list[dict[str, object]]:
    """The services in `docker compose ps --format json` output: one JSON object per line (Compose
    2.21 and newer) or one JSON array (older)."""
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        rows = json.loads(text)
    else:
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    if any(not isinstance(row, dict) or not isinstance(row.get("Service"), str) or not row["Service"]
           for row in rows):
        raise ValueError("Compose returned a row without a service name")
    return rows


def status_screen(entries: Sequence[dict[str, object]]) -> tuple[str, dict[str, object]]:
    """(summary message id, fields with one list row per service) of chronicle status."""
    items: list[tuple] = []
    working = True
    running = False
    for entry in sorted(entries, key=lambda e: str(e.get("Service", ""))):
        service = str(entry.get("Service", ""))
        state = str(entry.get("State", "") or "unknown")
        health = str(entry.get("Health", "") or "")
        running |= state == "running"
        fields = {"service": service, "state": state, "health": f" ({health})" if health else ""}
        if state == "running" and health in ("", "healthy"):
            message = "status.service.ok"
        elif state == "exited" and str(entry.get("ExitCode")) == "0" and service in ONE_SHOT_SERVICES:
            message = "status.service.completed"
        else:
            working = False
            message = "status.service.problem"
        items.append((message, fields))
    if working and not running:
        return "status.summary.none", {"list_items": items}
    return ("status.summary.ok" if working else "status.summary.action"), {"list_items": items}


def status_main(stream=None) -> int:
    """chronicle status: one row per service, from `docker compose ps -a --format json` on stdin."""
    stream = stream or sys.stdout
    try:
        summary, fields = status_screen(services(sys.stdin.read()))
    except ValueError as error:
        ui.render("status.unread", stream, detail=str(error))
        return 1
    ui.render(summary, stream, list_items=fields["list_items"])
    return 0


def composed_screens() -> List[Tuple[str, str, Dict[str, object]]]:
    """Sample doctor screens for snapshots and screenshots (tests/selfhost-py/operator_screens_doctor.py)."""
    def rows(*specs):
        return [Row("\x1f".join(spec)) for spec in specs]
    good = rows(
        ("docker", "ok", "Docker daemon is reachable", "none", "doctor.docker.ok", ""),
        ("compose", "ok", "Compose configuration renders", "none", "doctor.compose.ok", ""),
        ("public-readiness", "ok", "Public HTTPS has dependency-aware readiness", "none", "doctor.public-readiness.ok", ""),
        ("host-versions", "ok", "Docker Engine 29.1.2 is at or above 28.3.3", "none", "doctor.host-versions.ok", ""),
        ("service-postgres", "ok", "postgres is healthy", "none", "doctor.service.ok", "service=postgres"),
        ("service-backend", "ok", "backend is healthy", "none", "doctor.service.ok", "service=backend"),
        ("service-web", "ok", "web is healthy", "none", "doctor.service.ok", "service=web"),
        ("disk", "ok", "Host filesystem has 42% free (120 GiB)", "none"),
        ("service-db-backup", "ok", "db-backup is healthy: its last dump passed the restore check", "none",
         "doctor.db-backup.ok", ""),
        ("backup", "ok", "Active database has a fresh restore-verified backup", "none"),
        ("secret-ages", "ok", "Days since each secret was generated or rotated: dashboard 12 d, jwt 12 d", "none"),
        ("config-drift", "ok", "Running services match the current .env and Compose files", "none"),
    )
    warn = good[:7] + rows(
        ("disk", "warn", "Host filesystem has only 9% free (18 GiB)",
         "Plan more capacity before free space reaches MIN_FREE_DISK_GIB, where ./chronicle up refuses to start"),
        ("config-drift", "warn", "Running with settings older than .env or the Compose files: backend, web",
         "./chronicle up applies them"),
    ) + good[8:12]
    alarm = rows(
        ("service-postgres", "ok", "postgres is healthy", "none", "doctor.service.ok", "service=postgres"),
        ("service-backend", "fail", "backend is running (health: unhealthy)",
         "Run ./chronicle logs backend, correct the first error, then run ./chronicle up",
         "doctor.service.unhealthy", "service=backend"),
        ("service-db-backup", "fail", "db-backup is exited: scheduled backups are not running",
         "Run ./chronicle logs db-backup, correct the first error, then run ./chronicle up", "doctor.db-backup.stopped", ""),
        ("reconciliation", "warn", "Periodic reconciliation is paused", "Run ./chronicle up from the active release to resume",
         "doctor.reconciliation.paused", ""),
    ) + good[:2]
    return [(name, *screen(sample)) for name, sample in (("doctor-ok", good), ("doctor-action", warn),
                                                          ("doctor-alarm", alarm))]
