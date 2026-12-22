"""Probe the configured public and internal exposure boundaries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from gettext import gettext as _
import getpass
import hashlib
from http.cookiejar import MozillaCookieJar
import ipaddress
import json
import math
import os
import plistlib
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
from urllib.parse import urlsplit

from .common import GIB, LOW_FREE_PERCENT, MIN_FREE_INODES, compose, compose_project, dashboard_ca, dashboard_origin, database_volume_path, run, require, storage_report
from . import backup_setup
from .mobile_canary import CANARY_FILE_SETTING, CANARY_ROUTES
from .credentials import parse_timestamp, secret_dates
from .dump import BACKUP_SCRATCH_FACTOR, BACKUP_VERIFICATION_CACHE, TDE_GENERATION_SCHEMA, DumpError, backup_marker, cached_verified_backup, enrolled_backup_identity, scheduled_backup_pattern, validate_backup_dump, verified_backup
from .release import ANDROID_COMPATIBILITY, free_disk_floor, postgres_sql
from .env_migration import DeploymentMode, deployment_mode
from .startup import caddy_duration_nanoseconds
from .envfile import read_env, value
from .route_surface import PUBLIC_SURFACE
from . import ui
from .ui import OperatorError

BACKUP_COMPRESSION_ESTIMATE = 0.20
BACKUP_RETENTION_KEYS = ("BACKUP_KEEP_DAYS", "BACKUP_KEEP_WEEKS", "BACKUP_KEEP_MONTHS")
# Doctor warns below this share of free space; only the MIN_FREE_DISK_GIB startup reserve fails.
WAL_WARNING_FACTOR = 2
METRICS_MAX_AGE_SECONDS = 120
RATE_LIMIT_PROBE_WORKERS = 32
RATE_LIMIT_PROBE_MAX_REQUESTS = 400
# A burst that drew no 429 is repeated, after a pause, up to this many bursts in all: right after
# a start the backend can answer too slowly for one burst to fill a rate-limit window, while the
# window keeps counting the earlier bursts' requests.
RATE_LIMIT_PROBE_BURSTS = 3
RATE_LIMIT_PROBE_PAUSE_SECONDS = 5
# One curl process sends a worker's share of a burst; this bounds each of its requests.
RATE_LIMIT_PROBE_TIMEOUT_SECONDS = 10
MONITORING_JOBS = {"chronicle-backend", "chronicle-containers", "chronicle-host", "chronicle-operational",
                   "chronicle-public", "chronicle-log-forwarder", "chronicle-operations", "chronicle-configuration"}
DATABASE_PRIVILEGES_VIOLATION = 1
DATABASE_PRIVILEGES_UNAVAILABLE = 2
DATABASE_PRIVILEGES_RECOVERY = "Recover a reviewed backup that preserves ACLs"
DATABASE_PRIVILEGES_RETRY = "Restore database connectivity and rerun doctor"

# Every revoke of docker/init-db-roles.sql, as (kind, object, role, privileges it must not hold,
# whether the object must exist) rows; tests/quality/test_runtime_role_revokes.py fails when a row
# is missing or one is not revoked there. The audit, audit-buffer, outbox and restore-receipt rows
# fail on a missing table, as they always did; the others check a table or function only when the
# schema has it.
DATABASE_PRIVILEGES_SQL = """
SELECT NOT EXISTS (
    SELECT 1 FROM (VALUES
        ('schema', 'public', 'public', 'CREATE', false),
        ('schema', 'public', 'chronicle_app', 'CREATE', false),
        ('schema', 'public', 'chronicle_admin', 'CREATE', false),
        ('table', 'chronicle_participant_token_key', 'public', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN', false),
        ('table', 'chronicle_participant_token_key', 'chronicle_app', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN', false),
        ('table', 'chronicle_participant_token_key', 'chronicle_admin', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN', false),
        ('table', 'participant_token_keys', 'public', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN', false),
        ('table', 'participant_token_keys', 'chronicle_app', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN', false),
        ('table', 'participant_token_keys', 'chronicle_admin', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN', false),
        ('table', 'audit_logs', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE', false),
        ('table', 'audit_logs', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE', false),
        ('table', 'audit', 'chronicle_app', 'SELECT,UPDATE,DELETE,TRUNCATE', true),
        ('table', 'audit', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE', true),
        ('table', 'audit_buffer', 'chronicle_app', 'SELECT,UPDATE,DELETE,TRUNCATE', true),
        ('table', 'audit_buffer', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE', true),
        ('table', 'study_settings_audit', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE', false),
        ('table', 'study_settings_audit', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE', false),
        ('table', 'participant_collection_acknowledgment', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE', false),
        ('table', 'participant_collection_acknowledgment', 'chronicle_admin', 'UPDATE,DELETE,TRUNCATE', false),
        ('table', 'mobile_withdrawal_requests', 'chronicle_app', 'UPDATE,DELETE,TRUNCATE', false),
        ('table', 'mobile_withdrawal_requests', 'chronicle_admin', 'INSERT,UPDATE,DELETE,TRUNCATE', false),
        ('table', 'data_deletion_audit_outbox', 'chronicle_app', 'DELETE,TRUNCATE', true),
        ('table', 'data_collection_settings_revisions', 'chronicle_app', 'INSERT,UPDATE,DELETE,TRUNCATE', false),
        ('table', 'data_collection_settings_revisions', 'chronicle_admin', 'INSERT,UPDATE,DELETE,TRUNCATE', false),
        ('table', 'restore_continuity_reconciliations', 'chronicle_app', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN', true),
        ('table', 'restore_continuity_reconciliations', 'chronicle_admin', 'INSERT,UPDATE,DELETE,TRUNCATE', true),
        ('function', 'record_data_collection_settings_revision()', 'chronicle_app', 'EXECUTE', false),
        ('function', 'record_data_collection_settings_revision()', 'chronicle_admin', 'EXECUTE', false)
    ) AS forbidden(kind, object_name, role_name, privileges, required)
    WHERE CASE kind
        WHEN 'schema' THEN has_schema_privilege(role_name, object_name, privileges)
        WHEN 'table' THEN CASE WHEN to_regclass('public.' || object_name) IS NULL THEN required
                               ELSE has_table_privilege(role_name, to_regclass('public.' || object_name), privileges) END
        WHEN 'function' THEN CASE WHEN to_regprocedure('public.' || object_name) IS NULL THEN required
                                  ELSE has_function_privilege(role_name, to_regprocedure('public.' || object_name), privileges) END
    END
) AND NOT EXISTS (
    SELECT 1 FROM (VALUES
        ('chronicle_app', 'studies', 'SELECT'),
        ('chronicle_app', 'audit', 'INSERT')
    ) AS required(role_name, table_name, privilege)
    WHERE to_regclass('public.' || table_name) IS NULL
       OR NOT has_table_privilege(role_name, to_regclass('public.' || table_name), privilege)
)
""".strip()


def line(message_id, state=None, **fields):
    """One row of a check list on stdout: state ok (✔), action (▲) or alarm (✖) replaces the message's own.
    A technical line a script reads keeps its label: detail_label="FAIL" (failed_checks)."""
    message = ui.message(message_id)
    if state is not None:
        message = message._replace(state=state)
    stream = sys.stdout
    if ui.wants_plain(stream) or not ui.load_rich():
        stream.write(ui.render_plain(message, fields))
    else:
        ui.render_rich(ui.console_for(stream), message, fields)
    stream.flush()


def technical(label, text):
    """Only the technical line of a check whose row the line above already shows."""
    stream = sys.stdout
    if ui.wants_plain(stream) or not ui.load_rich():
        stream.write(f"    {label} {text}\n")
    else:
        from rich.padding import Padding
        from rich.text import Text
        ui.console_for(stream).print(Padding(Text(f"{label} {text}", style="dim"), (0, 0, 0, 4)))
    stream.flush()


def host_of(origin):
    """host[:port] of an origin, for a heading (the address without its scheme)."""
    return urlsplit(origin).netloc or origin


def size_text(count):
    """A byte count in GiB with one decimal, or MiB below 1 GiB."""
    if count >= GIB:
        return f"{count / GIB:.1f} GiB"
    return f"{count / 1024 ** 2:.0f} MiB"


class CheckResult(NamedTuple):
    status: int
    message: str


class SessionResult(NamedTuple):
    authenticated: bool
    http_code: str


def verify_database_privileges():
    try:
        container = compose("ps", "-q", "postgres", capture=True, check=True).stdout.strip()
        require(container, "PostgreSQL container is unavailable")
        answer = postgres_sql(container, DATABASE_PRIVILEGES_SQL)
        require(answer in ("t", "f"), "invalid database privileges query result")
    except (OSError, ValueError, subprocess.SubprocessError):
        return CheckResult(DATABASE_PRIVILEGES_UNAVAILABLE, f"Could not check database privileges. {DATABASE_PRIVILEGES_RETRY}.")
    if answer == "f":
        return CheckResult(DATABASE_PRIVILEGES_VIOLATION, f"Database runtime privileges violate audit/restore least privilege. {DATABASE_PRIVILEGES_RECOVERY}.")
    return CheckResult(0, "Database runtime roles retain audit and restore privilege restrictions")


def free_space_row(name, subject, free_percent, free):
    """A low percentage is advice. Failure belongs to storage_report's startup reserve, which
    ./chronicle up enforces, so doctor never fails a filesystem that startup accepts. free_percent
    is None when the filesystem reports no block counts (df prints "-")."""
    if free_percent is None:
        return (name, "warn", _("{subject} capacity could not be read").format(subject=subject),
                _("Run df -h on the Chronicle state and database filesystems"))
    if free_percent >= LOW_FREE_PERCENT:
        return (name, "ok", _("{subject} has {percent}% free ({gib} GiB)").format(
            subject=subject, percent=free_percent, gib=free // GIB), "none")
    return (name, "warn", _("{subject} has only {percent}% free ({gib} GiB)").format(
        subject=subject, percent=free_percent, gib=free // GIB),
            _("Plan more capacity before free space reaches MIN_FREE_DISK_GIB, where ./chronicle up refuses to start"))


def disk_rows(settings, state):
    """Doctor's host filesystem rows; they need Docker but not the database."""
    disk = os.statvfs(state)
    # df's rounding: the used share rounds up, so the free share rounds down.
    usable = disk.f_blocks - disk.f_bfree + disk.f_bavail
    free_percent = 100 * disk.f_bavail // usable if usable > 0 else None
    rows = [free_space_row("disk", "Host filesystem", free_percent, disk.f_bavail * disk.f_frsize)]
    try:
        report = storage_report(state, os.environ.get("CHRONICLE_OPS_PROJECT", compose_project(settings)),
                                free_disk_floor(settings))
    except (OSError, ValueError, subprocess.SubprocessError):
        # The reserve covers Docker's and the database's filesystems, which only Docker can name.
        return rows + [("storage-reserve", "fail", _("Startup disk reserve could not be measured"),
                        _("Check Docker connectivity, then rerun ./chronicle doctor"))]
    for name, enough, available, inodes, required in report:
        rows.append((name + "-reserve", "ok" if enough else "fail",
                     _("{name}: {available} bytes and {inodes} inodes free; startup requires {required} bytes and {minimum_inodes} inodes").format(
                         name=name, available=available, inodes=inodes, required=required, minimum_inodes=MIN_FREE_INODES),
                     "none" if enough else _("Add filesystem capacity before restarting Chronicle")))
    if all(row[1] for row in report):
        # Startup fits; say now, as a warning, when the next update's safety dump would not.
        try:
            rows += [(name + "-update-reserve", "warn", message, action)
                     for name, message, action in update_shortfalls(settings, state)]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return rows


def update_shortfalls(settings, state):
    """Filesystems with room to start Chronicle but not for an update's peak (its safety dump and
    staged release), as (name, message, action); the update itself still refuses below it."""
    from .common import UPDATE_PEAK_BYTES
    project = os.environ.get("CHRONICLE_OPS_PROJECT", compose_project(settings))
    return [(name, _("{name}: {available} bytes free; an update needs {required} bytes").format(
                 name=name, available=available, required=required),
             _("Free or add space before the next ./chronicle update, which refuses to start below it"))
            for name, enough, available, _inodes, required
            in storage_report(state, project, free_disk_floor(settings), UPDATE_PEAK_BYTES) if not enough]


def update_reserve():
    """The daily update check's warning: exit 1 when an update would not fit. These lines go to the update
    log the schedule writes (reconcile.py), whose text stays as it is."""
    from .envfile import read_env
    settings = read_env(Path.cwd() / ".env") if (Path.cwd() / ".env").exists() else {}
    try:
        shortfalls = update_shortfalls(settings, os.environ["CHRONICLE_OPS_STATE"])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"warning: could not measure the update disk reserve: {error}", file=sys.stderr)
        return 0  # doctor reports an unreadable reserve; this check only announces a shortfall
    for _name, message, action in shortfalls:
        print(f"warning: {message}. {action}", file=sys.stderr)
    return 1 if shortfalls else 0


def capacity_checks(settings, backups):
    psql = ('PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -qAt -h 127.0.0.1 '
            '-U "${POSTGRES_USER:-chronicle_owner}" -d "${POSTGRES_DB:-chronicle}" -c ')
    command = ('df -Pk "$PGDATA"; ' + psql +
               "\"SELECT json_build_object('database_bytes',pg_database_size(current_database()),"
               "'weekly_storage',to_regclass('public.chronicle_storage_history') IS NOT NULL,"
               "'wal_bytes',(SELECT coalesce(sum(size),0) FROM pg_ls_waldir()),"
               "'max_wal_bytes',pg_size_bytes(current_setting('max_wal_size')))\"")
    result = compose("exec", "-T", "postgres", "/bin/bash", "-ceu", command, capture=True, timeout=15, check=True)
    lines = result.stdout.splitlines()
    data = json.loads(lines[-1])
    free = int(lines[-2].split()[3]) * 1024
    used = lines[-2].split()[4].rstrip("%")
    free_percent = 100 - int(used) if used.isdigit() else None
    rows = [free_space_row("database-disk", "Database volume", free_percent, free)]
    if data.get("weekly_storage"):
        check = psql + '"SELECT now() >= closed_before FROM public.sensor_week_closure"'
        clock = compose("exec", "-T", "postgres", "/bin/bash", "-ceu", check, capture=True, timeout=15)
        if clock.returncode != 0 or clock.stdout.strip() not in ("t", "f"):
            rows.append(("sensor-clock", "fail", "Could not verify the last closed sensor week",
                         "Check the installed database schema and run chronicle partitions status"))
        elif clock.stdout.strip() == "f":
            rows.append(("sensor-clock", "fail", "The server clock is behind the last closed sensor week",
                         "Check time synchronization and run chronicle partitions status. Keep queued sensor readings."))
    database = value(settings, "POSTGRES_DB", "chronicle")
    dump_size = int(data["database_bytes"] * BACKUP_COMPRESSION_ESTIMATE)
    uncompressed = data["database_bytes"]
    backup_valid = False
    if "overlays/backups.yml" in value(settings, "COMPOSE_FILE"):
        try:
            if value(settings, "CHRONICLE_BACKUP_ENGINE") == "restic":
                backup_setup.verified_restic_backup(backups, database, value(settings, "BACKUP_SCHEDULE"))
            else:
                backup = cached_verified_backup(backups, database, Path(backups) / BACKUP_VERIFICATION_CACHE,
                                                value(settings, "BACKUP_SCHEDULE"))
                dump_size = backup.path.stat().st_size
                uncompressed = max(uncompressed, backup.uncompressed_bytes)
            backup_valid = True
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
    reserve = BACKUP_SCRATCH_FACTOR * uncompressed
    wal = ("postgres-wal", "warn" if data["wal_bytes"] > WAL_WARNING_FACTOR * data["max_wal_bytes"] else "ok",
           f"pg_wal uses {data['wal_bytes']} bytes; soft max_wal_size is {data['max_wal_bytes']}", "Inspect replication slots and long transactions; never delete WAL files")
    if "overlays/backups.yml" not in value(settings, "COMPOSE_FILE"):
        return rows + [wal]
    rows.append(("backup", "ok" if backup_valid else "fail",
                 "Active database has a fresh restore-verified backup" if backup_valid else "Active database has no fresh verified backup",
                 "none" if backup_valid else "Inspect db-backup logs and available scratch capacity"))
    optional = value(settings, "CHRONICLE_OPTIONAL_BACKUP_DIR")
    if optional:
        try:
            backup_setup.verified_restic_backup(optional, database, value(settings, "BACKUP_SCHEDULE"), backup_setup.COPY)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            rows.append(("backup-copy", "warn", "Location 2 has no confirmed recent backup", "chronicle logs db-backup"))
        else:
            rows.append(("backup-copy", "ok", "The backup at location 2 passed the restore check", "none"))
    rows.append(("backup-reserve", "ok" if free >= reserve else "fail",
                 f"Next restore-check needs {reserve} additional bytes; database filesystem has {free}", "Add database capacity before the next backup"))
    rows.append(backup_footprint(settings, backups, dump_size))
    rows.append(wal)
    return rows


def footprint(settings, backups, dump_size=None):
    """The backup storage estimate as (status, kind, values); backup_footprint words it for doctor and
    show_backup_footprint for setup and check. Kinds: no-retention, no-backup, unmeasured, every (a tier
    keeps every backup), projected."""
    keep = [value(settings, key) for key in BACKUP_RETENTION_KEYS]
    if not all(keep):
        return "warn", "no-retention", {}
    if value(settings, "CHRONICLE_BACKUP_ENGINE") == "restic":
        # Shared snapshots do not grow by the size of one SQL dump per retained day.
        try:
            disk = os.statvfs(backups)
            free = disk.f_bavail * disk.f_frsize
        except OSError as error:
            return "warn", "unmeasured", {"error": error}
        floor = int(free_disk_floor(settings)) * GIB
        return ("ok" if free > floor else "warn"), "restic", {"free": free, "floor": floor}
    dumps = {}
    database = value(settings, "POSTGRES_DB", "chronicle")
    try:
        for directory in ("last", "daily", "weekly", "monthly"):
            try:
                entries = list((Path(backups) / directory).iterdir())
            except FileNotFoundError:
                continue
            owned = scheduled_backup_pattern(database, directory)
            for path in entries:
                if owned.fullmatch(path.name) and not path.is_symlink():
                    info = path.stat()
                    dumps[info.st_dev, info.st_ino] = (info.st_mtime, info.st_size)
        if dump_size is None:
            if not dumps:
                return "ok", "no-backup", {}
            dump_size = max(dumps.values())[1]
        disk = os.statvfs(backups)
    except OSError as error:
        return "warn", "unmeasured", {"error": error}
    free, floor_gib = disk.f_bavail * disk.f_frsize, int(free_disk_floor(settings))
    usable = free - floor_gib * 1024 ** 3
    values = {"free": free, "floor_gib": floor_gib, "dump_size": dump_size}
    if "all" in keep:
        return ("ok" if usable >= dump_size else "warn"), "every", values
    count = sum(int(days) for days in keep) + 1
    additional = max(0, count * dump_size - sum(size for _, size in dumps.values()))
    values.update(count=count, additional=additional)
    return ("ok" if usable >= additional else "warn"), "projected", values


def backup_footprint(settings, backups, dump_size=None):
    """Whether the backup filesystem holds the operator's chosen retention and still keeps
    MIN_FREE_DISK_GIB free. Setup, check and doctor share this estimate; dump_size defaults
    to the newest dump on disk. The row's words are doctor's JSON (likelyCause, recoveryCommand)."""
    row, action = "backup-footprint", "Choose a shorter backup retention with ./chronicle setup, or add backup capacity"
    status, kind, values = footprint(settings, backups, dump_size)
    if kind == "no-retention":
        return (row, "warn", "Backup retention has not been chosen",
                "Run ./chronicle setup and answer the backup retention questions")
    if kind == "no-backup":
        return (row, "ok", "No backup yet; the disk estimate appears after the first backup", "none")
    if kind == "unmeasured":
        return (row, "warn", f"Could not measure backup storage: {values['error']}", "Check access to the backup directory")
    if kind == "restic":
        return (row, status, f"Encrypted backup storage has {values['free']} bytes free; reserve {values['floor']} bytes",
                "none" if status == "ok" else action)
    kept = (f"the backup filesystem has {values['free']} bytes free and keeps MIN_FREE_DISK_GIB={values['floor_gib']} "
            "GiB in reserve")
    if kind == "every":
        return (row, status, f"Retention keeps every backup in at least one tier, so each dump adds about "
                             f"{values['dump_size']} bytes; {kept}", action)
    count, dump_size = values["count"], values["dump_size"]
    return (row, status, f"Retention projects {count * dump_size} bytes ({count} dumps), {values['additional']} more "
                         f"than on disk; {kept}", action)


def show_backup_footprint(settings, backups):
    """The backup storage estimate as one row for setup and check (python3 -m chronicle_ops backup-footprint)."""
    status, kind, values = footprint(settings, backups)
    if kind in ("no-retention", "no-backup"):
        line("verify.footprint." + kind)
        return 0
    if kind == "unmeasured":
        line("verify.footprint.unmeasured", detail=str(values["error"]))
        return 0
    if kind == "restic":
        line("verify.footprint.restic", "ok" if status == "ok" else "action",
             free=size_text(values["free"]), reserve=size_text(values["floor"]))
        return 0
    sizes = {"free": size_text(values["free"]), "reserve": f"{values['floor_gib']} GiB",
             "each": size_text(values["dump_size"])}
    if kind == "every":
        line("verify.footprint.fits-each" if status == "ok" else "verify.footprint.short-each", **sizes)
    elif status == "ok":
        line("verify.footprint.fits", need=size_text(values["count"] * values["dump_size"]), **sizes)
    else:
        line("verify.footprint.short", need=size_text(values["additional"]), **sizes)
    return 0


def tde_key_generated_at():
    """Creation date init-tde.sh recorded for the active TDE key; None once a rotation replaced that key."""
    container = compose("ps", "-q", "postgres", capture=True, check=True).stdout.strip()
    require(container, "PostgreSQL container is unavailable")
    answer = postgres_sql(container, f"SELECT to_char(generated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') "
                                     f"FROM {TDE_GENERATION_SCHEMA}.chronicle_generated_key "
                                     "WHERE key_name = (SELECT key_name FROM pg_tde_key_info());")
    return parse_timestamp(answer) if answer else None


def secret_age_rows(settings, state, tde_generated_at=None, now=None):
    """Days since each secret was generated or last rotated. A report only: the age limit is the operator's policy."""
    dates = secret_dates(settings, state)
    if tde_generated_at is not None:
        dates['tde'] = max(tde_generated_at, dates.get('tde', tde_generated_at))
    now = now or datetime.now(timezone.utc)
    ages = ', '.join(f'{name} {(now - date).days} d' for name, date in sorted(dates.items()))
    return [('secret-ages', 'ok', 'Days since each secret was generated or rotated: ' + (ages or 'none recorded'), 'none')]


def healthy_targets(payload, now=None):
    targets = payload.get("data", {}).get("activeTargets", [])
    now = time.time() if now is None else now
    jobs = set()
    for target in targets:
        job = target.get("labels", {}).get("job")
        if job not in MONITORING_JOBS:
            continue
        try:
            age = now - parse_timestamp(target["lastScrape"]).timestamp()
        except (ValueError, KeyError):
            return False
        if target.get("health") != "up" or not 0 <= age <= METRICS_MAX_AGE_SECONDS:
            return False
        jobs.add(job)
    return jobs == MONITORING_JOBS


def monitoring_checks():
    result = compose("exec", "-T", "grafana", "wget", "-T", "8", "-qO-", "http://victoriametrics:8428/api/v1/targets", capture=True, timeout=15)
    metrics_ok = result.returncode == 0 and healthy_targets(json.loads(result.stdout))
    daemons_ready = all(compose("exec", "-T", "grafana", "wget", "-T", "8", "-q", "--spider", endpoint,
                               quiet=True, timeout=15).returncode == 0 for endpoint in
                        ("http://victoriametrics:8428/-/healthy", "http://victorialogs:9428/health", "http://fluent-bit:2020/api/v1/health"))
    metrics_ok &= daemons_ready
    # The existing operator-event tail path exercises Fluent Bit's redaction and delivery.
    category = "doctor_" + secrets.token_hex(8)
    compose("exec", "-T", "operational-probe", "/monitoring/record-operation.sh", "doctor", "success", category, check=True, timeout=15)
    deadline, delivered = time.monotonic() + 30, False
    while time.monotonic() < deadline:
        result = compose("exec", "-T", "grafana", "wget", "-T", "8", "-qO-",
                         "http://victorialogs:9428/select/logsql/query?query=failure_category%3A" + category,
                         capture=True, timeout=15)
        if result.returncode == 0 and category in result.stdout:
            delivered = True
            break
        time.sleep(2)
    return [("metrics-pipeline", "ok" if metrics_ok else "fail", "All required scrape targets and daemons are healthy and fresh" if metrics_ok else "A required target/daemon is missing, stale or unhealthy", "Inspect failed or missing VictoriaMetrics targets"),
            ("logs-pipeline", "ok" if delivered else "fail", "Redacted doctor canary traverses Fluent Bit to VictoriaLogs" if delivered else "Redacted canary was not delivered", "Inspect Fluent Bit tail input and delivery")]


STORAGE_ENCRYPTION_WAIVER = "BACKUP_STORAGE_ENCRYPTION_WAIVER"


def reviewed_storage_waiver(waiver):
    return bool(waiver.strip()) and "CHANGE_ME" not in waiver and not any(c in waiver for c in "\r\n")


def storage_unconfirmed(message_id, subject, report, **fields):
    fields["env"] = str(Path.cwd() / ".env")
    if report is None:
        line(message_id, "action", **fields)
    else:
        check = "Backup storage encryption check" if subject == "backup" else "Database volume storage encryption check"
        report(False, check, say=message_id, **fields)
    return 1


def verify_backup_storage(backups, waiver="", subject="backup", *, report=None):
    encrypted = False
    try:
        path = Path(backups).resolve()
        while True:
            try:
                path.stat()
                break
            except FileNotFoundError:
                if path == path.parent:
                    raise
                path = path.parent
        if sys.platform == "darwin":
            device = run(["df", "-P", str(path)], capture=True)
            if device.returncode == 0:
                info = run(["diskutil", "info", "-plist", device.stdout.splitlines()[-1].split()[0]], capture=True)
                if info.returncode == 0:
                    data = plistlib.loads(info.stdout.encode())
                    encrypted = data.get("FileVault") is True or data.get("Encrypted") is True
        else:
            mount = run(["findmnt", "-n", "-o", "SOURCE", "-T", str(path)], capture=True)
            if mount.returncode == 0:
                device = mount.stdout.strip().split("[", 1)[0]
                devices = run(["lsblk", "--inverse", "--tree", "--json", "--output", "TYPE", device], capture=True)
                if devices.returncode == 0:
                    roots = json.loads(devices.stdout)["blockdevices"]
                    encrypted = bool(roots)
                    pending = [(entry, False) for entry in roots]
                    while pending:
                        entry, covered = pending.pop()
                        covered |= entry["type"] == "crypt"
                        children = entry.get("children", [])
                        if children:
                            pending.extend((child, covered) for child in children)
                        elif not covered:
                            encrypted = False
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        encrypted = False
    kind = "backup" if subject == "backup" else "database"
    if encrypted:
        line(f"verify.{kind}-storage.encrypted", "ok")
        return 0
    if reviewed_storage_waiver(waiver):
        line(f"verify.{kind}-storage.waiver", "action")
        return 0
    return storage_unconfirmed(f"verify.{kind}-storage.unconfirmed", subject, report, folder=str(backups))


def verify_database_storage(project, waiver="", *, report=None):
    """Encrypted tables and WAL still require protection of the underlying storage and keyring."""
    try:
        path = database_volume_path(project)
        if path is None:
            # Before the named volume exists, Docker's data root is its backing storage.
            info = run(["docker", "info", "--format", "{{.DockerRootDir}}"], capture=True, check=True).stdout.strip()
            path = Path(info) if info and Path(info).is_absolute() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        path = None
    if path is None:
        if reviewed_storage_waiver(waiver):
            line("verify.database-storage.waiver", "action")
            return 0
        return storage_unconfirmed("verify.database-storage.not-found", "database volume", report)
    return verify_backup_storage(path, waiver, "database volume", report=report)


def verify_backup(backups, database=None, schedule=None, *, report=None, restic=False):
    if database is not None:
        failure = None
        try:
            if restic:
                backup_setup.verified_restic_backup(backups, database, schedule)
            else:
                verified_backup(backups, database, schedule, expected_system_identifier=enrolled_backup_identity(backups))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            failure = f"verified backup unavailable: {error}"
        if report is not None:
            say = "verify.backup.tested.fail" if failure else "verify.backup.tested.ok"
            report(failure is None, "Backup restore verification", say=say, technical_detail=failure)
        elif failure:
            line("verify.backup.tested.fail", "alarm", detail=failure, detail_label="FAIL")
        else:
            line("verify.backup.tested.ok", "ok")
        return int(failure is not None)
    candidates = sorted((Path(backups) / "last").glob("*.sql.gz"))
    if not candidates:
        line("verify.backup.none", "alarm", detail="no SQL dump yet — nothing recoverable if the keyring is lost",
             detail_label="FAIL")
        return 1
    for path in candidates:
        try:
            validate_backup_dump(path)
        except (OSError, DumpError) as error:
            line("verify.backup.bad-file", "alarm", file=str(path), detail=f"SQL dump {error}: {path}", detail_label="FAIL")
            return 1
    line("verify.backup.exists", "ok")
    return 0


def curl_config(name, text):
    if "\n" in text or "\r" in text:
        raise ValueError("credential must not contain a line break")
    return '{} = "{}"\n'.format(name, text.replace("\\", "\\\\").replace('"', '\\"'))


def curl(url, *args, config=None, timeout=10):
    parsed = urlsplit(url)
    settings = read_env(Path.cwd() / ".env") if (Path.cwd() / ".env").is_file() else {}
    from .ingress import VERIFY_HEADER, VERIFY_SCHEME, fence_path
    state = Path(os.environ.get('CHRONICLE_OPS_STATE', '.'))
    if fence_path(state).exists():
        secret = value(settings, 'CHRONICLE_INTERNAL_WEB_SECRET')
        require(secret, 'closed-ingress verification requires the internal web credential')
        config = (config or '') + curl_config('header', VERIFY_HEADER + ': ' + VERIFY_SCHEME + ' ' + secret)
    management = dashboard_origin(settings)
    trust = []
    if parsed.scheme == "https" and (url.startswith(management + "/") or deployment_mode(value(settings, "COMPOSE_FILE")) is DeploymentMode.LOCAL_HTTPS):
        tls = Path(os.environ.get("CHRONICLE_OPS_STATE", ".")) / "tls"
        certificate = dashboard_ca(tls) if url.startswith(management + "/") else tls / "local-ca.crt"
        trust = ["--cacert", str(certificate)]
    result = run(["curl", *trust, *(["--config", "-"] if config is not None else []),
                  "--noproxy", "*", "--silent", "--show-error", "--max-time", str(timeout), *args, url],
                 capture=True, input=config)
    return result.returncode, (result.stdout or "").rstrip("\n")


class ProbeStatus(Enum):
    """What one anonymous probe's HTTP answer proves about the boundary it tests."""
    REFUSED = "refused"
    FORBIDDEN = "forbidden"
    RATE_LIMITED = "rate-limited"
    SERVER_ERROR = "server error"
    UNREACHABLE = "unreachable"
    ACCEPTED = "accepted"


def probe_status(code, refused):
    if code in refused:
        return ProbeStatus.REFUSED
    if code == "403":
        # The internal listener's source allowlist answered before the boundary under test could.
        return ProbeStatus.FORBIDDEN
    if code == "429":
        return ProbeStatus.RATE_LIMITED
    if code in ("", "000"):
        return ProbeStatus.UNREACHABLE
    if code.startswith("5"):
        return ProbeStatus.SERVER_ERROR
    return ProbeStatus.ACCEPTED


def anonymous_request(url, *args):
    """One anonymous request: its HTTP status ("000" when nothing answered) and Retry-After header."""
    _, response = curl(url, "-o", "/dev/null", "-D", "-", "-w", "\n%{http_code}", *args)
    headers, _, code = response.rpartition("\n")
    retry_after = re.search(r"(?im)^retry-after:[ \t]*([^\r\n]+)", headers)
    return code or "000", retry_after.group(1).strip() if retry_after else None


def rerun_action(retry_after):
    # A 429 from the edge (caddy rate_limit) or the backend (RateLimitFilter) carries Retry-After.
    if retry_after:
        if retry_after.isascii() and retry_after.isdigit():
            return f"rerun ./chronicle verify after {retry_after} s (the server's Retry-After)"
        try:
            retry_at = parsedate_to_datetime(retry_after)
            if retry_at.tzinfo is not None:
                return f"rerun ./chronicle verify after {retry_at.astimezone(timezone.utc).isoformat()} (the server's Retry-After)"
        except (TypeError, ValueError, OverflowError):
            pass
    return "wait for the rate-limit window to pass, then rerun ./chronicle verify"


def report_refusal(report, subject, code, retry_after, refused, refused_text, accepted_text, *, say, confirmed=None):
    """Use the exposure screen for a success response or a confirmed dashboard session."""
    status = probe_status(code, refused)
    text = {ProbeStatus.REFUSED: refused_text,
            ProbeStatus.FORBIDDEN: "was refused by the source allowlist before the app session check",
            ProbeStatus.RATE_LIMITED: "was rate limited, so the refusal is unproven; " + rerun_action(retry_after),
            ProbeStatus.SERVER_ERROR: "returned a server error",
            ProbeStatus.UNREACHABLE: "did not answer",
            ProbeStatus.ACCEPTED: accepted_text}[status]
    rejected = status is ProbeStatus.REFUSED
    exposed = status is ProbeStatus.ACCEPTED and (code.startswith("2") if confirmed is None else confirmed)
    outcome = ".ok" if rejected else ".exposed" if exposed else ".unproven"
    report(rejected, f"{subject} {text} ({code})", say=say + outcome, exposure=exposed)


def verify_public_origin(origin):
    """Public HTTPS acceptance for up and doctor. The message is doctor's likelyCause in doctor --json,
    whose text stays as it is; up shows its own screen after a failure."""
    if urlsplit(origin).scheme != "https":
        print("public acceptance requires an HTTPS origin", file=sys.stderr)
        return 1
    for path, expected in (("/health", "204"), ("/chronicle/", "200")):
        status, response = curl(origin.rstrip("/") + path, "-o", "/dev/null", "-w", "%{http_code}")
        if status or response != expected:
            if status:
                message = f"Could not complete public HTTPS {path} (curl exit {status}); check DNS, LB routing and released-client TLS trust."
            elif path == "/health" and response == "503":
                message = "HTTPS responded, but Chronicle is not ready (503). Inspect backend, database and encryption health."
            else:
                message = f"Public HTTPS {path} responded with HTTP {response} (expected {expected}). Inspect routing and the application response."
            print(message, file=sys.stderr)
            return 1
    return 0


def check_proxy_http_redirect(http_url, expected_location):
    status, response = curl(http_url, "--connect-timeout", "5", "--dump-header", "-",
                            "-o", "/dev/null", "-w", "\n%{http_code}")
    lines = response.replace("\r", "").splitlines()
    code = lines[-1] if lines else ""
    locations = [line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("location:")]
    return code if status == 0 and code in ("301", "302", "307", "308") and locations and locations[-1] == expected_location else None


def dashboard_session(origin, password):
    config = ""
    with tempfile.TemporaryDirectory(prefix="chronicle-session-") as folder:
        cookies = str(Path(folder) / "session")
        status, response = curl(origin + "/chronicle/v3/auth/dashboard-login", "--cookie-jar", cookies,
                                "-H", "Content-Type: application/json", "-H", "Origin: " + origin,
                                "-w", "\n%{http_code}", timeout=15,
                                config=config + curl_config("data-binary", json.dumps({"password": password})))
        body, _, code = response.rpartition("\n")
        try:
            login = json.loads(body)
            if status or code != "200" or login.get("authenticated") is not True or not login.get("csrfToken"):
                return SessionResult(False, code)
            status, response = curl(origin + "/chronicle/v3/auth/session", "--cookie", cookies, "--cookie-jar", cookies,
                                    "-H", "Origin: " + origin, "-w", "\n%{http_code}", config=config)
            body, _, code = response.rpartition("\n")
            session = json.loads(body)
            # /session reissues the CSRF cookie; the token it returns must be the one it set.
            jar = MozillaCookieJar(cookies)
            jar.load(ignore_discard=True, ignore_expires=True)
            issued = next((cookie.value for cookie in jar if cookie.name == "ol_csrf_token"), None)
            return SessionResult(status == 0 and code == "200" and session.get("authenticated") is True
                                 and bool(issued) and session.get("csrfToken") == issued, code)
        except (OSError, ValueError, AttributeError):
            return SessionResult(False, code)


def verification_password(args):
    dashboard_password = os.environ.pop("DASHBOARD_PASSWORD", "")
    if args:
        if dashboard_password:
            raise OperatorError("verify.password.both")
        if sys.stdin.isatty():
            dashboard_password = getpass.getpass("Dashboard password: ")
        else:
            line = sys.stdin.readline()
            if not line:
                raise OperatorError("verify.password.missing")
            dashboard_password = line.rstrip("\n")
        if not dashboard_password:
            raise OperatorError("verify.password.empty")
    return dashboard_password


# The row each probe label shows (chronicle_ops/text/verify.py); "" is a dashboard address on the public origin.
ROUTE_MESSAGES = {"ready": "verify.route.ready", "dashboard": "verify.route.page",
                  "dashboard assets": "verify.route.page-files", "participant form": "verify.route.survey",
                  "retired API blocked": "verify.route.retired", "direct backend route blocked": "verify.route.backend",
                  "private deployment file blocked": "verify.route.private-file", "": "verify.route.dashboard-hidden",
                  "public HTTPS through the LB (strict certificate validation)": "verify.route.lb-health",
                  "public HTTPS assets through the LB": "verify.route.lb-page"}


def surface_probe(pub, retry_sleep, report):
    def hit(origin, path, served=False):
        code = "000"
        for _attempt in range(4):
            _output, code = curl(origin + path, *(["-L"] if served else []), "-o", "/dev/null", "-w",
                           "%{http_code} %{size_download}" if served else "%{http_code}")
            if code.split(" ")[0] != "429":
                break
            time.sleep(retry_sleep)
        return code

    def probe(path, expected, label="", origin=pub, served=False):
        response = hit(origin, path, served)
        code, _, size = response.partition(" ")
        ok = code in expected and (not served or (size.isdigit() and int(size) > 0))
        wanted = "reachable" if len(expected) == 3 else " or ".join(expected)
        detail = "" if ok else (f"was rate limited, so the answer is unproven; {rerun_action(None)} "
                                if probe_status(code, expected) is ProbeStatus.RATE_LIMITED else
                                f"served {size or '0'} bytes (expected 200 and a page) "
                                if served else f"(expected {wanted}) ")
        base = ROUTE_MESSAGES.get(label, "verify.route.other")
        unproven = not ok and probe_status(code, expected) is ProbeStatus.RATE_LIMITED
        say = "verify.route.unproven" if unproven else base + (".ok" if ok else ".fail")
        # An unexpected error still fails. Only a success response confirms an exposure.
        exposure = expected == ("404",) and code.startswith("2")
        report(ok, f"{code:<3} {path} " + detail + label, say=say, exposure=exposure, path=path)

    return probe


def verify_public_surface(pub, probe):
    ui.show("verify.heading.public", public_host=host_of(pub))
    for route in PUBLIC_SURFACE:
        probe(route.path, route.statuses, route.label, served=route.served)


def verify_internal_surface(settings, dashboard_password, report, probe):
    ui.show("verify.heading.dashboard-hidden")
    for path in ("/chronicle/v3/auth/testing-login", "/chronicle/v3/auth/session", "/chronicle/v3/auth/oidc/login",
                 "/chronicle/api/web/study", "/chronicle/v3/time-use-diary/S/data", "/chronicle/v3/survey/S/questionnaire/Q/responses"):
        probe(path, ("404",))
    internal = dashboard_origin({key: value(settings, key) for key in ("DASHBOARD_BASE_URL", "INTERNAL_BIND", "INTERNAL_PORT")})
    ui.show("verify.heading.internal", internal_host=host_of(internal))
    status, _ = curl(internal + "/health", "-o", "/dev/null")
    report(status == 0, "internal listener is HTTPS (credentials are not sent in clear)" if not status else "internal listener did not answer over HTTPS",
           say="verify.internal.https.ok" if not status else "verify.internal.https.fail")
    code, retry_after = anonymous_request(internal + "/chronicle/api/web/study")
    loopback_management = ipaddress.ip_address(value(settings, "INTERNAL_BIND", "127.0.0.1").strip("[]")).is_loopback
    source_rejected = probe_status(code, ("401",)) is ProbeStatus.FORBIDDEN and not loopback_management
    if source_rejected:
        line("verify.internal.outside-allowlist")
        report(True, f"dashboard API requires an app session ({code})", say="verify.internal.allowlist.ok")
    else:
        report_refusal(report, "dashboard API", code, retry_after, ("401",),
                       "requires an app session", "answered without an app session", say="verify.internal.session")
        authenticated, code = dashboard_session(internal,
                                                "not-the-" + secrets.token_hex(4) + "-password")
        report_refusal(report, "wrong dashboard password", "200" if authenticated else code, None, ("401",),
                       "is rejected", "was not rejected", say="verify.internal.wrong-password", confirmed=authenticated)
    cors = compose("exec", "-T", "backend", "grep", "-qF", '"' + internal + '"', "/server/rendered-config/cors.yaml", quiet=True)
    report(cors.returncode == 0, "the dashboard origin is on the API allowlist" if not cors.returncode else
           f"the dashboard origin {internal} is not on the API allowlist — sign-in cannot complete.",
           say="verify.internal.sign-in-address." + ("ok" if not cors.returncode else "fail"),
           internal_host=host_of(internal), env=str(Path.cwd() / ".env"))
    if dashboard_password and not source_rejected:
        deadline = time.monotonic() + 75
        while True:
            authenticated, code = dashboard_session(internal, dashboard_password)
            if code != "429" or time.monotonic() >= deadline:
                break
            time.sleep(15)
        report(authenticated, "backend issued an authenticated dashboard session and accepted its cookie" if authenticated else f"dashboard session contract failed ({code})",
               say="verify.internal.sign-in." + ("ok" if authenticated else "fail"))
    else:
        line("verify.internal.password-not-checked")


def verify_mobile_bootstrap(settings, pub, report):
    ui.show("verify.heading.mobile")
    # A device reads its platform's collection settings without a credential (MobileApiSignatureFilter
    # PUBLIC_SETTINGS_PATHS); settings/type/DataCollection is the researcher's route and needs a session.
    settings_paths = {label: f"/chronicle/v3/study/00000000-0000-0000-0000-000000000000/settings/collection/{platform}"
                      for platform, label in (("android", "Android"), ("ios", "iOS"))}
    enrollment_path = "/chronicle/v4/study/00000000-0000-0000-0000-000000000000/participant/reviewer/enroll"
    reviewer_path = "/chronicle/v4/mobile/reviewer-enrollment"
    settings_probes = {label: anonymous_request(pub + path) for label, path in settings_paths.items()}
    device = {"@class": "com.openlattice.chronicle.sources.AndroidDevice",
              **dict.fromkeys(("device", "model", "codename", "brand", "product"), "synthetic"),
              "osVersion": "1", "sdkVersion": "1"}
    enrollment_code, enrollment_retry = anonymous_request(pub + enrollment_path, "-H", "Content-Type: application/json",
        "-H", f"X-Chronicle-App-Build: android/{ANDROID_COMPATIBILITY['minimum_version_code']}",
        "-H", "X-Chronicle-Random-Device-Id: selfhost-verifier", "--data", json.dumps(device, separators=(",", ":")))
    reviewer_code, reviewer_retry = anonymous_request(pub + reviewer_path, "-X", "POST")
    _, page = curl(pub + "/reviewer", "-L", "-o", "/dev/null", "-w", "%{http_code}|%{url_effective}|%{size_download}")
    parts = page.split("|")
    page_ok = len(parts) == 3 and parts[:2] == ["200", pub + "/chronicle/reviewer"] and parts[2].isdigit() and int(parts[2]) > 0
    report(page_ok, f"/reviewer reaches the anonymous Chronicle page ({pub}/chronicle/reviewer)" if page_ok else f"/reviewer did not reach a nonempty anonymous Chronicle page ({page})",
           say="verify.mobile.reviewer-page." + ("ok" if page_ok else "fail"))
    for label, (settings_code, settings_retry) in settings_probes.items():
        subject = f"public {label} collection settings"
        reachable = settings_code.startswith("2") or settings_code in ("400", "404", "409", "422")
        if settings_code in ("000", "401", "403"):
            reason = f"{subject} are refused without a credential"
        elif settings_code.startswith("5"):
            reason = f"{subject} returned a server error"
        elif settings_code == "429":
            reason = f"{subject} were rate limited, so reachability is unproven; " + rerun_action(settings_retry)
        else:
            reason = f"{subject} are reachable" if reachable else f"{subject} returned an unexpected status"
        report(reachable, f"{reason} ({settings_code})", say="verify.mobile.settings." + ("ok" if reachable else "fail"),
               platform=label)
    report_refusal(report, "enrollment without a one-time code", enrollment_code, enrollment_retry, ("401", "403"),
                   "is refused", "was not refused", say="verify.mobile.join")
    report_refusal(report, "exact reviewer route", reviewer_code, reviewer_retry, ("401", "403", "404"),
                   "refuses requests without its credential", "accepted an unauthenticated request",
                   say="verify.mobile.reviewer")

    recipe = value(settings, CANARY_FILE_SETTING, os.environ.get(CANARY_FILE_SETTING, ""))
    state = "configured for release smoke only" if recipe else "not configured"
    line("verify.mobile.canary", detail=f"mobile canary {state}; enrollment and upload probes run in the disposable release smoke")


def send_canary(request):
    config = ''.join(curl_config('header', key + ': ' + val) for key, val in request.headers.items())
    config += curl_config('data-binary', json.dumps(request.body))
    # Only replay the identical acknowledgment during the receipt authority's advertised pause.
    acknowledgment = urlsplit(request.url).path.endswith(CANARY_ROUTES['collection_ack'])
    options = ('-D', '-') if acknowledgment else ()
    for attempt in range(13):
        status, response = curl(request.url, '-X', 'POST', '-H', 'Content-Type: application/json',
                                *options, '-w', '\n%{http_code}', config=config)
        body, separator, code = response.rpartition('\n')
        # A transport failure can leave an incomplete response containing the device credential.
        http = code if separator and re.fullmatch('[0-9]{3}', code) else 'unavailable'
        if not acknowledgment or status:
            break
        headers, _, body = body.replace('\r\n', '\n').partition('\n\n')
        if http != '503' or attempt == 12 or not re.search(r'(?im)^retry-after:[ \t]*5[ \t]*$', headers):
            break
        time.sleep(5)
    if status or not http.startswith('2'):
        raise ValueError(f'synthetic mobile POST failed (curl {status}, HTTP {http})')
    return json.loads(body) if body else None


# Edge quotas cover only pre-authentication routes (caddy/snippets.caddy chronicle_mobile_rate_match).
MOBILE_RATE_PROBE = "/chronicle/v4/study/x/participant/x/enrollment-preview"


def send_burst(url, count, workers):
    """GET url count times from up to `workers` curl processes, each sending its share over one reused
    connection, so the rate reached depends on the server rather than on process start-up and a TLS
    handshake per request. Returns (status codes, seconds elapsed); a request with no answer is '000'."""
    workers = max(1, min(workers, count))
    shares = [count // workers + (1 if index < count % workers else 0) for index in range(workers)]

    def send(share):
        more = ''.join(curl_config('url', url) + curl_config('output', '/dev/null') for _ in range(share - 1))
        codes = curl(url, '-o', '/dev/null', '-w', '%{http_code}\n', config=more,
                     timeout=RATE_LIMIT_PROBE_TIMEOUT_SECONDS)[1].split()
        return codes[:share] + ['000'] * (share - len(codes))

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        codes = [code for share in pool.map(send, shares) for code in share]
    return codes, time.monotonic() - started


def verify_mobile_rate_limit(settings, pub, report):
    ui.show("verify.heading.rate-limit")
    events = int(value(settings, "RATE_LIMIT_MOBILE_ABUSE_EVENTS", "200"))
    require(events > 0, "RATE_LIMIT_MOBILE_ABUSE_EVENTS must be positive")
    window_text = value(settings, "RATE_LIMIT_MOBILE_WINDOW", "1s")
    window = caddy_duration_nanoseconds(window_text)
    # Trusted SNAT has a fleet-sized edge ceiling; the backend still limits anonymous traffic.
    burst = min(events * 2, RATE_LIMIT_PROBE_MAX_REQUESTS)
    sent, limited, overflowed, fastest = 0, False, window is None, 0.0
    for attempt in range(RATE_LIMIT_PROBE_BURSTS):
        if attempt:
            time.sleep(RATE_LIMIT_PROBE_PAUSE_SECONDS)
        codes, elapsed = send_burst(pub + MOBILE_RATE_PROBE, burst, RATE_LIMIT_PROBE_WORKERS)
        sent += burst
        if "429" in codes:
            limited = True
            break
        answered = sum(code != "000" for code in codes)
        fastest = max(fastest, answered / max(elapsed, 1e-9))
        # The burst's elapsed time is covered by ceil(elapsed / window) disjoint windows; more answered
        # requests than `events` in each of them puts more than `events` in one, which the edge must refuse.
        if window and answered > events * max(1, math.ceil(elapsed * 1e9 / window)):
            overflowed = True
    if limited:
        report(True, "mobile enrollment abuse is rate limited by the edge", say="verify.rate.ok")
    elif overflowed:
        report(False, f"{sent} requests to mobile enrollment were never rate limited", say="verify.rate.never-refused",
               count=sent)
    else:
        # The host never sent fast enough to exceed the limit: a missing 429 proves nothing either way.
        report(False, f"mobile enrollment rate limiting is unproven: this host sent at most {fastest:.0f} "
               f"requests/s, too few to exceed {events} per {window_text}; rerun ./chronicle verify when "
               "the host is less busy", warning=True, say="verify.rate.unproven")


def mode_if_present(path):
    try:
        return path.stat().st_mode
    except FileNotFoundError:
        return 0


FIRST_BACKUP_ENV = "CHRONICLE_VERIFY_FIRST_BACKUP"


def first_backup_context(backups, database, recovery):
    """Bind a major update's acceptance to the exact marker left by the previous release.

    Older releases have no system_identifier. Neither kind of marker is evidence of a
    verified backup on the replacement cluster.
    """
    from .database_identity import SYSTEM_ID
    try:
        candidate, previous = recovery["candidate_database_id"], recovery["previous_database_id"]
        if (recovery.get("fresh_database") is not True or candidate == previous
                or not all(re.fullmatch(SYSTEM_ID, ident) for ident in (candidate, previous))):
            return None
        marker = backup_marker(backups, database)
        if not stat.S_ISREG(marker.lstat().st_mode):
            return None
        raw = marker.read_bytes()
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("database") != database
                or data.get("system_identifier", previous) != previous):
            return None
        return f"{candidate}:{previous}:{hashlib.sha256(raw).hexdigest()}"
    except (OSError, ValueError, KeyError, TypeError):
        return None


def first_backup_running(backups, database, *, restic=False):
    context = os.environ.get(FIRST_BACKUP_ENV)
    if not context or BASELINE_ENV not in os.environ:
        return False
    from .database_identity import require_no_restore
    from .reconcile import RECOVERY_FILE, RECOVERY_PHASE, UPGRADE_LOCK
    from .services import inspected
    try:
        state = Path(os.environ["CHRONICLE_OPS_STATE"])
        recovery = json.loads((state / UPGRADE_LOCK / RECOVERY_FILE).read_text())
        if (not isinstance(recovery, dict) or recovery.get("phase") != RECOVERY_PHASE
                or recovery.get("owner") != str(Path.cwd())
                or context != first_backup_context(backups, database, recovery)):
            return False
        require_no_restore(state)
        candidate = recovery["candidate_database_id"]
        if enrolled_backup_identity(backups) != candidate:
            return False
        rows, _ = inspected(compose, ["db-backup"])
        # A long first dump may outlast Docker's health start_period. Neither
        # health state proves progress without the live publisher check below.
        if rows not in (["db-backup\trunning\tstarting\t0"], ["db-backup\trunning\tunhealthy\t0"]):
            return False
        postgres = compose("ps", "-q", "postgres", capture=True, check=True, timeout=15).stdout.strip()
        if not postgres or postgres_sql(postgres, "SELECT system_identifier FROM pg_control_system()") != candidate:
            return False
        # Docker can report "starting" after the startup job has already failed.
        check = "first-restic-running" if restic else "first-running"
        probe = compose("exec", "-T", "db-backup", "python3", "/selfcheck.py", check,
                        database, candidate, capture=True, timeout=15)
        return probe.returncode == 0 and context == first_backup_context(backups, database, recovery)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def verify_configured_backups(settings, report) -> bool:
    """Return True only when major-update verification deferred a live first backup."""
    backups = Path(os.environ["CHRONICLE_OPS_BACKUPS"])
    if "overlays/backups.yml" not in value(settings, "COMPOSE_FILE"):
        return False
    verify_backup_storage(backups, value(settings, STORAGE_ENCRYPTION_WAIVER), report=report)
    try:
        mode = mode_if_present(backups)
        if stat.S_ISDIR(mode):
            ui.show("verify.heading.backups", folder=str(backups))
            mode_bits = stat.S_IMODE(mode)
            report(mode_bits == 0o700, f"{backups} is 0700 — dumps are not readable by other local accounts" if mode_bits == 0o700 else f"{backups} is {mode_bits:o} — every local account can read the full database (want 0700)",
                   say="verify.backups.private." + ("ok" if mode_bits == 0o700 else "fail"), folder=str(backups),
                   folder_command=shlex.quote(str(backups)))
            unwritable = sum(not os.access(directory, os.W_OK) for directory in [backups, *backups.iterdir()] if stat.S_ISDIR(mode_if_present(directory)))
            report(unwritable == 0, "dumps belong to this account — they can be pruned and copied without sudo" if not unwritable else f"{unwritable} director(y/ies) under {backups} are not writable by this account — backups cannot be pruned without sudo",
                   say="verify.backups.changeable." + ("ok" if not unwritable else "fail"), count=unwritable,
                   folder=str(backups))
    except OSError as error:
        report(False, f"Could not inspect backup directory permissions: {error}", say="verify.backups.unreadable",
               folder=str(backups))
    database = value(settings, "POSTGRES_DB", "chronicle")
    restic = value(settings, "CHRONICLE_BACKUP_ENGINE") == "restic"
    if first_backup_running(backups, database, restic=restic):
        report(False, "The new PostgreSQL cluster's first backup is still running. Keep the safety dump "
               "and run ./chronicle doctor to confirm restore verification.", warning=True)
        return True
    verify_backup(backups, database, value(settings, "BACKUP_SCHEDULE"), report=report, restic=restic)
    optional = value(settings, "CHRONICLE_OPTIONAL_BACKUP_DIR")
    if optional:
        try:
            backup_setup.verified_restic_backup(optional, database, value(settings, "BACKUP_SCHEDULE"), backup_setup.COPY)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            report(False, "Location 2 has no confirmed recent backup", warning=True, say="doctor.restic.copy-unchecked")
        else:
            report(True, "The backup at location 2 passed the restore check", say="doctor.restic.copy-checked")
    return False


def verify_encryption(settings, report, *, first_pending=False):
    backups = Path(os.environ["CHRONICLE_OPS_BACKUPS"])
    if value(settings, "ENABLE_ENCRYPTION", "true") == "true":
        ui.show("verify.heading.encryption")
        counts = []
        for operator in ("=", "<>"):
            sql = "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_am a ON a.oid=c.relam WHERE n.nspname='public' AND c.relkind='r' AND a.amname" + operator + "'tde_heap';"
            try:
                result = compose("exec", "-T", "postgres", "/bin/bash", "-euc",
                                 'IFS= read -r -d "" PGPASSWORD\nexport PGPASSWORD\n'
                                 'exec psql -X -qAt -v ON_ERROR_STOP=1 -h 127.0.0.1 '
                                 '-U "${POSTGRES_USER:-chronicle_owner}" -d "${POSTGRES_DB:-chronicle}" -f -',
                                 capture=True, input=value(settings, "POSTGRES_PASSWORD") + "\0" + sql + "\n")
                count = result.stdout.strip()
                require(result.returncode == 0 and count.isdigit(), "invalid encryption query result")
            except (OSError, ValueError, subprocess.SubprocessError):
                break
            counts.append(int(count))
        if len(counts) != 2:
            report(False, "Could not verify table encryption. Check the PostgreSQL query failure.",
                   say="verify.encryption.unchecked")
        else:
            enc, plain = counts
            report(plain == 0 and enc > 0, f"all {enc} tables are encrypted (tde_heap)" if plain == 0 and enc > 0 else
                   f"{plain} table(s) still on plain heap" if plain else "No encrypted public tables were found. Check database initialization.",
                   say="verify.encryption." + ("all" if plain == 0 and enc > 0 else "plain" if plain else "none-found"),
                   count=enc if plain == 0 else plain)
        if value(settings, "CHRONICLE_BACKUP_ENGINE") == "restic":
            # keyring-check requires the lock held by the scheduled publisher. Recheck the
            # original publisher after the table queries. If it exited, require both proofs.
            database = value(settings, "POSTGRES_DB", "chronicle")
            pending = first_pending and first_backup_running(backups, database, restic=True)
            if first_pending and not pending:
                verify_backup(backups, database, value(settings, "BACKUP_SCHEDULE"), report=report, restic=True)
            for number, repo in enumerate((backup_setup.REPOSITORY, backup_setup.COPY), 1):
                if number == 1 and pending:
                    report(False, "The first encrypted backup is still running. Its keyring copy is unconfirmed.",
                           say="verify.restic.key-unchecked", warning=True, number=number)
                    continue
                if number == 2 and not value(settings, "CHRONICLE_OPTIONAL_BACKUP_DIR"):
                    break
                status = backup_setup.keyring_status(repo)
                if status == "mismatch":
                    report(False, f"No matching copy of the active keyring at location {number}.",
                           say="verify.restic.key-mismatch", number=number)
                elif status == "unchecked":
                    report(False, f"Could not confirm an encrypted copy of the active keyring at location {number}.",
                           say="verify.restic.key-unchecked", warning=number == 2, number=number)
                else:
                    report(True, f"Encrypted copy at location {number} matches the active keyring.",
                           say="verify.restic.key-checked", number=number)
            return
        keyring = backups / "keyring" / "chronicle-keyring.per"
        try:
            has_keyring = keyring.is_file() and keyring.stat().st_size > 0
        except OSError:
            has_keyring = False
        report(has_keyring,
               f"keyring copied into {backups}/keyring" if has_keyring else "The backup keyring copy is missing or empty. Check keyring backup creation before relying on these backups.",
               say="verify.encryption.key-copy." + ("ok" if has_keyring else "fail"))



# What each fixed address is trusted for, named when it moves.
ADDRESS_TRUST = {"web": "the backend trusts forwarded client addresses only from",
                 "web-forward": "Caddy accepts client addresses (PROXY protocol) only from"}


def core_network_problems(layout, live):
    """How the running networks differ from what CHRONICLE_CORE_PREFIX derives (network-subnet.py
    core_layout): each derived network's subnet, and each fixed address a trust rule names.
    live: {network: {"subnets": [...], "addresses": {service: address}}}."""
    problems = []
    for name, wanted in layout["networks"].items():
        subnets = (live.get(name) or {}).get("subnets") or []
        if wanted["subnet"] not in subnets:
            problems.append(f"the running {name} network is {', '.join(subnets) or 'missing'}, but CHRONICLE_CORE_PREFIX "
                            f"selects {wanted['subnet']}; run ./chronicle up to recreate it from .env")
    for service, (network, address) in layout["addresses"].items():
        held = ((live.get(network) or {}).get("addresses") or {}).get(service)
        if held != address:
            problems.append(f"{service} holds {held or 'no address'} on the {network} network, but "
                            f"{ADDRESS_TRUST.get(service, 'the stack expects')} {address}; run ./chronicle up")
    return problems


def verify_core_network(settings, report):
    """Compare the live networks derived from CHRONICLE_CORE_PREFIX with .env (guard-config.sh
    checks only that the prefix is a private /24)."""
    from .common import network_subnet
    prefix = value(settings, "CHRONICLE_CORE_PREFIX")
    if not prefix:
        report(False, "CHRONICLE_CORE_PREFIX is not set; run ./chronicle setup or update", say="verify.network.no-setting")
        return
    layout = network_subnet().core_layout(prefix)
    project = os.environ.get("CHRONICLE_OPS_PROJECT", compose_project(settings))
    names = list(layout["networks"])
    try:
        containers = {service: compose("ps", "-q", service, capture=True, check=True).stdout.strip()
                      for service in layout["addresses"]}
        networks = json.loads(run(["docker", "network", "inspect", *[f"{project}_{name}" for name in names]],
                                  capture=True, check=True, timeout=30).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        report(False, f"could not inspect the networks {', '.join(f'{project}_{name}' for name in names)}; run ./chronicle up",
               say="verify.network.unreadable")
        return
    live = {}
    for network in networks:
        name = network.get("Name", "").removeprefix(f"{project}_")
        attached = network.get("Containers") or {}
        live[name] = {"subnets": [entry.get("Subnet") for entry in (network.get("IPAM") or {}).get("Config") or []
                                  if entry.get("Subnet")],
                      "addresses": {service: (attached.get(container) or {}).get("IPv4Address", "").split("/")[0]
                                    for service, container in containers.items() if container in attached}}
    problems = core_network_problems(layout, live)
    held = ", ".join(f"{service} {address} on {network}" for service, (network, address) in layout["addresses"].items())
    report(not problems, "; ".join(problems) or
           f"the core and ingress networks are {', '.join(n['subnet'] for n in layout['networks'].values())}, "
           f"and {held}, the addresses the trust rules name",
           say="verify.network." + ("fail" if problems else "ok"))


def verify_proxy_surface(settings, mode, external, probe, report):
    if mode is DeploymentMode.BEHIND_PROXY:
        probe("/health", ("204",), "public HTTPS through the LB (strict certificate validation)", origin=external)
        probe("/chronicle/", ("200",), "public HTTPS assets through the LB", origin=external, served=True)
    if mode is DeploymentMode.BEHIND_PROXY and value(settings, "PUBLIC_HTTP_ENABLED", "false") == "true":
        external = external.rstrip("/")
        host = urlsplit(external).hostname
        http_authority = f"[{host}]" if host and ":" in host else host or ""
        http = "http://" + http_authority
        ui.show("verify.heading.redirect", public_host=http_authority)
        code = check_proxy_http_redirect(http + "/health", external + "/health") if http_authority else None
        ok = code is not None
        report(ok, f"{code} redirects to the canonical HTTPS health URL ({external}/health)" if ok else f"HTTP /health must redirect with 301, 302, 307 or 308 to exactly {external}/health",
               say="verify.redirect." + ("ok" if ok else "fail"))


# JSON list of the FAIL messages of the pre-update verification (set by the update).
BASELINE_ENV = "CHRONICLE_VERIFY_BASELINE"
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
# Checks whose message carries a measurement, with the rule for when it got worse. Every other
# check that failed before the update and fails after it is the same failure, whatever numbers
# (an HTTP status, a path) its message shows.
MEASURED_CHECKS = (
    ("count", re.compile(r"(\d+) table\(s\) still on plain heap")),
    ("count", re.compile(r"(\d+) director\(y/ies\) under .+ are not writable")),
    ("mode", re.compile(r" is ([0-7]{3,4}) — every local account can read")),
)


def check_identity(message):
    """A check's identity across releases and runs: its message with every number replaced, as
    any release's verify prints it (older releases know nothing else)."""
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", ANSI_ESCAPE.sub("", message))).strip()


def measurement(message):
    """(rule, value) of a measured check's message, or None."""
    text = ANSI_ESCAPE.sub("", message)
    for rule, pattern in MEASURED_CHECKS:
        match = pattern.search(text)
        if match:
            return rule, int(match[1], 8 if rule == "mode" else 10)
    return None


def regressed(message, baseline):
    """Whether a failed check is a regression against the pre-update failures: it did not fail
    before, or its count grew, or its permission mode gained a bit."""
    identity = check_identity(message)
    before = [measurement(old) for old in baseline if check_identity(old) == identity]
    if not before:
        return True
    now = measurement(message)
    if now is None:
        return False
    earlier = [value for rule, value in filter(None, before) if rule == now[0]]
    if not earlier:
        return True
    if now[0] == "count":
        return now[1] > max(earlier)
    return all(now[1] & ~old for old in earlier)


def failed_checks(output):
    """The FAIL messages in a ./chronicle verify transcript (any release prints them so)."""
    return [match[1].strip() for line in output.splitlines()
            if (match := re.match(r"\s*FAIL\s+(.*)", ANSI_ESCAPE.sub("", line)))]


def regressions(returncode, output, baseline):
    """The failures of one verify run that the update caused: FAIL lines that regressed against
    the baseline, or the whole run when it failed without naming a check."""
    if not returncode:
        return []
    failed = failed_checks(output)
    if not failed:
        return [f"./chronicle verify exited {returncode} without naming a failed check"]
    return [message for message in failed if regressed(message, baseline)]


def reporter(baseline=()):
    """Return the report callback and queries for failed and exposed checks.

    A check in the baseline is a warning so only a regression fails the update.
    """
    failed = exposed = False

    def report(ok, message, *, warning=False, say=None, exposure=False, technical_detail=None, **fields):
        """message is the check's technical text, which identifies the check across releases; say is the
        row the operator reads (chronicle_ops/text/verify.py), filled from fields. A failure's technical line
        is "FAIL <message>", which failed_checks reads; without say only that line is shown, under the row
        the check printed itself."""
        nonlocal failed, exposed
        already = False
        if not ok and not warning and baseline and not regressed(message, baseline):
            warning, message, already = True, message + " (already failing before this update)", True
        failed |= not ok and not warning
        exposed |= exposure and not ok and not warning
        label = "FAIL" if not ok and not warning else "Details:"
        if say is None:
            if not ok:
                technical(label, message)
        elif ok:
            line(say, "ok", **fields)
        else:
            line(say, "action" if warning else "alarm", detail=technical_detail or message, detail_label=label, **fields)
            if technical_detail:
                technical(label, message)
        if already:
            line("verify.already-failing")

    return report, lambda: failed, lambda: exposed


def verify(args):
    dashboard_password = verification_password(args)
    settings = read_env(Path.cwd() / ".env")
    def setting(key, default=""):
        return value(settings, key, default)
    if "CHRONICLE_OPS_STATE" in os.environ:
        require((Path.cwd() / (setting("CHRONICLE_STATE_DIR") or ".")).resolve() ==
                Path(os.environ["CHRONICLE_OPS_STATE"]).resolve(),
                "verify.settings-changed", detail="state directory changed while acquiring the lock")
        require(compose_project(settings) == os.environ["CHRONICLE_OPS_PROJECT"],
                "verify.settings-changed", detail="Compose project changed while acquiring the lock")
    os.environ["COMPOSE_FILE"] = setting("COMPOSE_FILE")
    dashboard_password = value(settings, "DASHBOARD_PASSWORD") or dashboard_password
    mode = deployment_mode(setting("COMPOSE_FILE"))
    exposure = "internal" if mode else ""
    external = setting("CHRONICLE_PUBLIC_BASE_URL") or "https://" + setting("DOMAIN")
    pub = external
    retry_sleep = float(setting("RATE_LIMIT_RETRY_SLEEP", "1.2"))
    report, failed, exposed = reporter(json.loads(os.environ.get(BASELINE_ENV) or "[]"))

    probe = surface_probe(pub, retry_sleep, report)
    verify_public_surface(pub, probe)
    if exposure == "internal":
        verify_internal_surface(settings, dashboard_password, report, probe)
    verify_mobile_bootstrap(settings, pub, report)
    verify_mobile_rate_limit(settings, pub, report)
    time.sleep(retry_sleep)
    privileges_status, privileges_message = verify_database_privileges()
    report(privileges_status == 0, privileges_message,
           say={0: "verify.privileges.ok", DATABASE_PRIVILEGES_VIOLATION: "verify.privileges.violation"}.get(
               privileges_status, "verify.privileges.unavailable"))
    first_pending = verify_configured_backups(settings, report)
    verify_encryption(settings, report, first_pending=first_pending)
    verify_database_storage(compose_project(settings), setting(STORAGE_ENCRYPTION_WAIVER), report=report)
    verify_proxy_surface(settings, mode, external, probe, report)
    verify_core_network(settings, report)
    print()
    if failed():
        ui.show("verify.failed.exposure" if exposed() else "verify.failed")
        return 1
    ui.show("verify.passed.behind-proxy" if mode is DeploymentMode.BEHIND_PROXY else "verify.passed")
    return 0


def service_contract_violations(paths):
    """Validate rendered service definitions and overlays without contacting Docker."""
    from .common import WRITABLE_ROOT_REASON_LABEL
    try:
        import yaml
    except ImportError:  # PyYAML is not an operator-host requirement; source CI has it.
        return "__NO_YAML__"

    base = {}
    defined = {}
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            document = yaml.safe_load(handle) or {}
        for name, service in (document.get("services") or {}).items():
            if path.endswith("docker-compose.yml"):
                base[name] = service
            if "image" in service:
                defined[(path, name)] = service
    problems = []
    for (path, name), service in sorted(defined.items()):
        label = f"{path}:{name}"
        labels = service.get("labels") or {}
        if isinstance(labels, list):
            labels = dict(entry.split("=", 1) for entry in labels if "=" in entry)
        if service.get("read_only") is not True and not str(labels.get(WRITABLE_ROOT_REASON_LABEL, "")).strip():
            problems.append(f"{label} root filesystem is writable without a justified exemption")
        if "logging" not in service:
            problems.append(f"{label} has no logging cap")
        if "no-new-privileges:true" not in (service.get("security_opt") or []):
            problems.append(f"{label} lacks no-new-privileges")
        if "ALL" not in (service.get("cap_drop") or []):
            problems.append(f"{label} does not drop all capabilities")
        if "pids_limit" not in service or "mem_limit" not in service:
            problems.append(f"{label} has no pid or memory limit")
        uid = str(service.get("user", "")).split(":")[0]
        if service.get("restart") not in (None, "no") and (uid == "root" or uid.isdecimal() and int(uid) == 0):
            if name == "docker-socket-proxy":
                if service.get("entrypoint") != ["haproxy"] or service.get("networks") != ["docker-api"] or service.get("cap_add"):
                    problems.append(f"{label} violates the documented socket-proxy root exception")
            else:
                problems.append(f"{label} is long-running as root without a reviewed exception")
        for volume in service.get("volumes") or []:
            source = volume.split(":", 1)[0] if isinstance(volume, str) else volume.get("source", "")
            if source in ("/var/run", "/var/run/docker.sock", "/run", "/run/docker.sock"):
                # Only the GET-only proxy on its internal network may hold the socket. Its policy is
                # monitoring/docker-api.cfg, read by the haproxy entrypoint (no environment switches).
                if name != "docker-socket-proxy" or source != "/var/run/docker.sock" \
                        or service.get("entrypoint") != ["haproxy"] or service.get("networks") != ["docker-api"]:
                    problems.append(f"{label} mounts the Docker socket directory {source}")
        if service.get("restart") not in (None, "no") and "healthcheck" not in service and name not in {"victoriametrics", "victorialogs", "fluent-bit"}:
            problems.append(f"{label} is long-running with no healthcheck")
    # Containers with data or credentials have no route off the host (docs/NETWORK-EGRESS.md);
    # chronicle_ops/services.py owns which networks are internal and which services are edges.
    from .services import egress_violations
    documents = {}
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            documents[path] = yaml.safe_load(handle) or {}
    problems.extend(egress_violations(documents))
    return "\n".join(problems)
