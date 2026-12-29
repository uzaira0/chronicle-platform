"""Guarded restore orchestration and recovery."""

from collections import Counter
from datetime import datetime, timezone
from enum import Enum
import errno
from gettext import gettext as _
import os
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from .reconcile import RECOVERY_FILE, RECOVERY_PHASE, RESTORE_LOCK, ROTATION_MARKER, UPGRADE_LOCK, recovery_command

from .dump import RESTORE_MUTATION_MARKER, DumpError, EXIT_RESTORE_TRANSACTION_ROLLED_BACK, validate_dump
from .common import FORCED_RECREATION, Interrupted, acquire_operation_lock, release_operation_lock, application_services, compose, compose_project, failure_cause, require, same_path, warn
from .receipts import OPERATOR_RECEIPTS_DIR, durable_move, finish_operation, json_text, publish_journal, write_text, write_json
from .envfile import backup_directory, read_env, state_directory, value
from .reconcile import STOP_MARKER
from .services import environment_monitoring, environment_roles, start_split
from .startup import DEFAULT_STARTUP_TIMEOUT_SECONDS, startup_timeout
from . import ui

# The guides the restore screens name, in the installed bundle beside chronicle_ops.
RESTORE_GUIDE = Path(__file__).resolve().parent.parent / "docs" / "BACKUP-RESTORE.md"
UPGRADE_GUIDE = Path(__file__).resolve().parent.parent / "docs" / "UPGRADE-ROLLBACK.md"


class RestoreError(Exception):
    """A refusal of the restore. message is an operator message id (chronicle_ops/text/restore.py), shown
    with fields; any other text is a check the operator cannot act on, shown under the general explanation
    with the text on its Details line."""

    def __init__(self, message, **fields):
        self.message_id = message if ui.is_message(message) else None
        fields.setdefault("guide", str(RESTORE_GUIDE))
        self.fields = fields
        super().__init__(ui.one_line(message, **fields) if self.message_id else message)

    def report(self, stream=None):
        stream = sys.stderr if stream is None else stream
        if self.message_id:
            ui.render(self.message_id, stream, **self.fields)
        else:
            ui.render("general.stopped", stream, detail=str(self))


def human_size(size):
    """Bytes as the operator reads them on a storage report: GiB or MiB with one decimal."""
    for unit, scale in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2)):
        if size >= scale:
            return "{:.1f} {}".format(size / scale, unit)
    return "{} bytes".format(size)


def resolve_host_path(root_text, container_text):
    parts = PurePosixPath(container_text).parts
    if len(parts) < 3 or parts[:2] != ("/", "backups"):
        raise RestoreError("restore path must be below /backups")
    relative = parts[2:]
    if any(part in {"", ".", ".."} for part in relative):
        raise RestoreError("restore path contains an unsafe component")
    if not relative[-1].endswith(".sql.gz"):
        raise RestoreError("restore path must end in .sql.gz")
    try:
        root = Path(root_text).resolve(strict=True)
        target = root.joinpath(*relative).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise RestoreError("cannot resolve restore path: {}".format(error)) from None
    if any(character in str(target) for character in ("\n", "\r", "\x00")):
        raise RestoreError("restore path resolves to a name containing a control character")
    if os.path.commonpath((str(root), str(target))) != str(root):
        raise RestoreError("restore path resolves outside the backups directory")
    if not target.is_file():
        raise RestoreError("restore path is not a regular file")
    return target


def private_copy(source, directory):
    """Copy source to a new owner-only file in directory, which restore.sh can read as /backups/<name>."""
    descriptor, name = tempfile.mkstemp(prefix=".reviewed-restore.", suffix=".sql.gz", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as writer, open(source, "rb") as reader:
            shutil.copyfileobj(reader, writer)
            writer.flush()
            os.fsync(writer.fileno())
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


class RestorePhase(Enum):
    """Restore lock phases, in the only order a restore may enter them."""
    PREPARED = "prepared"
    STOPPING_SERVICES = "stopping-services"
    RESTORING = "restoring"
    DATABASE_RESTORED = "database-restored"
    STARTING_SERVICES = "starting-services"
    VERIFIED = "verified"

    @property
    def database_restored(self):
        return self in (self.DATABASE_RESTORED, self.STARTING_SERVICES, self.VERIFIED)


class RestoreOutcome(Enum):
    UNCHANGED = "unchanged"
    RESTORED = "restored"
    UNCERTAIN = "uncertain"


RESTORED_STOP = "restored; explicit up required\n"


def require_reviewed_dump(record, dump, digest):
    reviewed = record.get('dump') or ('/backups/' + Path(record['backup']).name if record.get('backup') else None)
    require(reviewed == dump and record.get('sha256') == digest,
            'rollback dump or digest differs from the recovery journal')


def require_restore_runtime(directory):
    """Check the files Compose will mount before stopping writers or closing ingress."""
    from .release import read_manifest, require_release_files
    files = ('restore.sh', 'secret-files.sh', '.env.example', 'db-init.sh', 'init-tde.sh', 'database-app-role.sql',
             'restore-checkpoint-capture.sql', 'restore-checkpoint-verify.sql', 'restore-continuity.version',
             'restore-withdrawal-containment.sql', 'restore-restrictions-containment.sql',
             'restore-restrictions-verify.sql', 'restore-token-key-continuity.sql',
             'chronicle_ops/__init__.py', 'chronicle_ops/backup_setup.py', 'chronicle_ops/common.py',
             'chronicle_ops/credentials.py', 'chronicle_ops/cron.py', 'chronicle_ops/database_identity.py',
             'chronicle_ops/dump.py', 'chronicle_ops/env_migration.py', 'chronicle_ops/envfile.py',
             'chronicle_ops/host_memory.py', 'chronicle_ops/mobile_canary.py', 'chronicle_ops/receipts.py',
             'chronicle_ops/reconcile.py', 'chronicle_ops/release.py', 'chronicle_ops/route_surface.py',
             'chronicle_ops/startup.py', 'chronicle_ops/storage.py', 'chronicle_ops/text/__init__.py',
             'chronicle_ops/text/backup_setup.py', 'chronicle_ops/text/doctor.py',
             'chronicle_ops/text/general.py', 'chronicle_ops/text/host.py', 'chronicle_ops/text/launcher.py',
             'chronicle_ops/text/restore.py', 'chronicle_ops/text/rotate.py', 'chronicle_ops/text/update.py',
             'chronicle_ops/text/verify.py', 'chronicle_ops/ui.py', 'chronicle_ops/verify.py',
             'chronicle_ops/restore-session.properties', 'chronicle_ops/restore-table-policy.json')
    for folder in ('chronicle_ops', 'chronicle_ops/text'):
        require(not (directory / folder).is_symlink(), 'unsafe restore runtime directory')
    for name in files:
        path = directory / name
        require(path.is_file() and not path.is_symlink() and path.read_bytes().strip(),
                f'required restore file is missing, empty or unsafe: {path}')
    require(re.fullmatch(rb'[1-9][0-9]*\n?', (directory / 'restore-continuity.version').read_bytes()),
            'invalid restore-continuity.version')
    manifest = directory.parent / 'release-manifest.json'
    if os.path.lexists(manifest):
        release, _ = read_manifest(manifest, False, discovery=True, installed=True)
        required = {'selfhost/' + name for name in files}
        require(required <= release['files'].keys(), 'release manifest omits required restore files')
        require_release_files(manifest.parent, manifest, {name: release['files'][name] for name in required})


class Restore:
    LOCK_FIELDS = ("owner-pid", "phase", "restore-file")

    def __init__(self, root, backups, container_path, digest, timeout, no_start,
                 assume_yes, terminal=None, owner_pid=None, recovery_owner=None, target_version=None, rollback=False,
                 keep_file=None, expected_target=None, replace_database=False, target_project=None,
                 target_system_id=None, target_keyring_sha256=None, abandon_reservation=False, supersede_sha256=None):
        self.root = Path(root)
        self.backups = backups
        self.mutation_marker = Path(backups) / RESTORE_MUTATION_MARKER
        database = os.environ.get("POSTGRES_DB", "chronicle")
        self.container_path = container_path or f"/backups/last/{database}-latest.sql.gz"
        self.digest, self.timeout = digest, timeout
        self.no_start, self.assume_yes, self.terminal = no_start, assume_yes, terminal
        self.owner_pid = str(owner_pid or os.getpid())
        self.recovery_owner = recovery_owner
        self.target_version = target_version
        self.expected_target = expected_target
        self.replace_database = replace_database
        self.target_project = target_project
        self.target_system_id = target_system_id
        self.target_keyring_sha256 = target_keyring_sha256
        self.abandon_reservation = abandon_reservation
        self.supersede_sha256 = supersede_sha256
        self.review = None
        self.prior_fence = None
        self.already_enrolled = False
        self.initialize = False
        self.container = None
        # Only Rollback sets this: restore.sh then proves the older dump keeps every protected fact.
        # Leaving services stopped (no_start) is a separate fact and changes nothing in the restore.
        self.rollback = rollback
        # An update's own rollback only: the /backups file restore.sh writes facts the restored release cannot hold to.
        self.keep_file = keep_file
        self.pinned = None
        self.started = time.monotonic()
        self.lock = self.root / RESTORE_LOCK
        self.held = self.preserve = self.restart = False
        self.phase = None
        self.previous = []
        self.stopped = application_services([])
        self.completion = None

    def dc(self, *args, **kwargs):
        result = compose(*args, **kwargs)
        return result.returncode, (result.stdout or "").rstrip("\n")

    def roles(self, message, monitoring_only=False):
        try:
            return environment_monitoring(compose) if monitoring_only else environment_roles(compose)
        except (OSError, subprocess.SubprocessError, KeyError) as error:
            raise RestoreError(message, detail="could not resolve the Compose services: {}".format(error)) from None

    def verify_live(self):
        from .database_identity import config_json, postgres_container, running_cluster
        if self.container is None:
            self.pin_container(postgres_container())
        actual = running_cluster(self.root, config_json(), pin=self.container)
        if self.expected_target is not None:
            require(actual == self.expected_target, "restore target changed")

    def pin_container(self, container):
        require(container and self.container in (None, container), "PostgreSQL restore container changed")
        self.container = container

    def restart_services(self, services, message=None):
        """Restart services and report whether any failed to become ready."""
        monitoring = self.roles(message or "restore.service-list-failed", True)
        core = [service for service in services if service not in monitoring and service != "ca-export"]
        monitors = [service for service in services if service in monitoring]
        attempted = False
        try:
            self.verify_live()
            attempted = True
            failed = start_split(compose, core, monitors, self.timeout, ("--no-deps",),
                                 verify_started=self.verify_live)
            # The local CA exporter exits successfully, so it cannot participate in up --wait.
            if "ca-export" in services:
                self.require_dc("restore.restored-no-ca", "run", "--rm", "--no-deps", "ca-export")
            return bool(failed)
        except (RestoreError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            if isinstance(error, ValueError):
                warn(str(error))
            if attempted:
                self.stop_again("restore.restart-failed-stopping", "restart failure")
            if message:
                raise RestoreError(message) from None
            return True

    def require_dc(self, message, *args, **kwargs):
        status, output = self.dc(*args, **kwargs)
        if status:
            raise RestoreError(message, detail="docker compose {} exited with status {}".format(" ".join(args), status))
        return output

    def write_lock(self, name, value):
        if not re.fullmatch("[a-z-]+", name):
            raise RestoreError("internal error: invalid restore lock field")
        temporary = self.lock / ".{}.{}".format(name, self.owner_pid)
        try:
            temporary.write_text(str(value) + "\n", encoding="utf-8", errors="surrogateescape")
        except OSError:
            raise RestoreError("could not write restore operation metadata") from None
        try:
            temporary.chmod(0o600)
        except OSError:
            raise RestoreError("could not protect restore operation metadata") from None
        try:
            os.replace(temporary, self.lock / name)
        except OSError:
            raise RestoreError("could not publish restore operation metadata") from None

    def enter(self, phase):
        phases = list(RestorePhase)
        position = 0 if self.phase is None else phases.index(self.phase) + 1
        if position == len(phases) or phase is not phases[position]:
            raise RestoreError("internal error: restore cannot move from {} to {}".format(self.phase, phase))
        self.write_lock("phase", phase.value)
        self.phase = phase

    def release(self):
        from .receipts import durable_replace, remove_dump_hold
        if not self.held:
            return True
        if not self.lock.is_dir() or self.lock.is_symlink():
            return False
        retired = self.lock.with_name(self.lock.name + '.completed-' + uuid.uuid4().hex)
        try:
            paths = list(self.lock.iterdir())
            for path in paths:
                # write_text may have been interrupted between mkstemp and publishing database-id.
                if path.is_symlink() or not path.is_file() or not (
                        path.name in (*self.LOCK_FIELDS, "database-id", "database-intent", "restore-review",
                                      "recovery-owner", "sha256")
                        or re.fullmatch(r"\.(?:owner-pid|phase)\.[0-9]+|\.database-(?:id|intent)-[a-z0-9_]{8}", path.name)):
                    return False
            # An interruption must leave either the full active journal or no active lock.
            durable_replace(self.lock, retired)
        except OSError as error:
            if not os.path.lexists(self.lock) and retired.is_dir():
                self.held = False
                raise OSError(f"restore lock moved to {retired} but its parent directory could not be synchronized "
                              f"({error}). Preserve the retired journal for review") from None
            return False
        self.held = False
        try:
            remove_dump_hold(self.lock)
            for path in paths:
                (retired / path.name).unlink()
            retired.rmdir()
        except OSError:
            warn(f"could not remove the retired restore journal at {retired}")
        return True

    def cleanup(self):

        if self.restart:
            self.preserve = False
            if self.previous:
                ui.tell("restore.restarting-previous", services=", ".join(self.previous))
                try:
                    failed = self.restart_services(self.previous)
                except RestoreError:
                    failed = True
                self.preserve = failed
                ui.tell("restore.previous-not-restarted" if failed else "restore.previous-restarted")
            self.restart = False
        if self.held:
            if self.preserve:
                ui.tell("restore.preserved", lock=str(self.lock), guide=str(RESTORE_GUIDE))
            else:
                try:
                    if not self.release():
                        ui.tell("restore.lock-release-failed", lock=str(self.lock), guide=str(RESTORE_GUIDE))
                except OSError as error:
                    warn(str(error))

    def trust_dump(self, path):
        try:
            validate_dump(path, self.digest)
            manifest = Path.cwd().parent / 'release-manifest.json'
            if self.target_version or manifest.is_file():
                from .dump import require_restore_version
                version = self.target_version or json.loads(manifest.read_text())['release_version']
                require_restore_version(path, version)
        except DumpError as error:
            self.reject_dump(error)

    def reject_dump(self, error):
        fields = dict(getattr(error, "fields", {}))
        fields.update(file=self.container_path, backups=self.backups)
        raise RestoreError(getattr(error, "message_id", None) or "restore.dump-not-chronicle",
                           **({} if getattr(error, "message_id", None) else {"detail": str(error)}), **fields)

    def interlocks(self, acquired=False):
        for name, operation in ((UPGRADE_LOCK, "upgrade"), (ROTATION_MARKER, "secret rotation")):
            lock = self.root / name
            if os.path.lexists(lock):
                if operation == "upgrade" and self.recovery_owner:
                    recovery = json.loads((lock / RECOVERY_FILE).read_text())
                    if same_path(recovery["owner"], self.recovery_owner):
                        require_reviewed_dump(recovery, self.container_path, self.digest)
                        continue
                kind = "update" if operation == "upgrade" else "rotation"
                if acquired:
                    raise RestoreError("restore.raced-" + kind, detail="{} {}".format(operation, lock))
                raise RestoreError("restore.blocked-" + kind, detail="{} is active or incomplete ({}); {}".format(
                    operation, lock, recovery_command(lock)))

    def validate_input(self):
        if not self.root.is_dir():
            raise RestoreError("restore.state-missing", state=str(self.root),
                               detail="CHRONICLE_STATE_DIR does not exist: {}".format(self.root))
        if "\n" in self.container_path or "\r" in self.container_path:
            raise RestoreError("restore.dump-unusable", file=self.container_path.replace("\n", " ").replace("\r", " "),
                               backups=self.backups, detail="restore path must not contain control characters")
        try:
            host_path = resolve_host_path(self.backups, self.container_path)
        except RestoreError as error:
            raise RestoreError("restore.dump-unusable", file=self.container_path, backups=self.backups,
                               detail=str(error)) from None
        info = host_path.stat()
        if not info.st_size:
            raise RestoreError("restore.dump-empty", file=self.container_path, backups=self.backups,
                               detail="restore dump is empty: " + str(host_path))
        ui.show("restore.heading", file=self.container_path)
        ui.show("restore.checking")
        self.trust_dump(host_path)
        if self.mutation_started():
            raise RestoreError("restore.unresolved-marker",
                               detail="unresolved restore mutation marker: " + str(self.mutation_marker))
        return info

    def mutation_started(self):
        try:
            self.mutation_marker.stat()
        except FileNotFoundError:
            self.mutation_marker.parent.stat()
            return False
        return True

    def outcome(self, phase):
        """The one phase rule for an interrupted restore, shared by --recover and rollback.

        restore.sh writes the mutation marker before its replacement transaction begins, and this
        process removes it only after recording database-restored or a rolled-back transaction.
        """
        if phase.database_restored:
            return RestoreOutcome.RESTORED
        return RestoreOutcome.UNCERTAIN if self.mutation_started() else RestoreOutcome.UNCHANGED

    def perform(self):
        from .database_identity import fence_restore
        self.validate_destination()
        approved = self.validate_input()
        self.inspect_services()
        self.confirm()
        self.interlocks()
        if os.path.lexists(self.lock):
            raise RestoreError("restore.blocked-restore", detail=f"another restore is active or incomplete ({self.lock}). "
                               f"Run {recovery_command(self.lock)}")
        self.preflight()
        self.acquire_restore_lock(approved)
        self.pin_input()
        if self.fenced():
            fence_restore(self.root, **self.fence_fields(), abandon=self.abandon_reservation,
                          supersede=self.supersede_sha256, observed=self.expected_target)
        self.stop_services()
        self.restore_database()
        self.complete()

    def validate_destination(self):
        from .database_identity import SYSTEM_ID
        if not self.replace_database:
            require(not self.abandon_reservation and self.supersede_sha256 is None
                    and self.target_project is None and self.target_system_id is None
                    and self.target_keyring_sha256 is None, "replacement options require --replace-database")
            return
        require(not self.recovery_owner and not self.rollback and self.expected_target is None,
                "rollback or update cannot authorize a replacement")
        require(self.target_project and self.target_project == os.environ.get("CHRONICLE_OPS_PROJECT"),
                "confirm the configured Compose project with --target-project")
        empty = self.target_system_id == "empty"
        require(empty or (isinstance(self.target_system_id, str) and re.fullmatch(SYSTEM_ID, self.target_system_id)),
                "confirm the destination with --target-system-id ID or --target-system-id empty")
        require(not self.abandon_reservation or empty, "--abandon-reservation requires --target-system-id empty")
        require(self.supersede_sha256 is None or (not self.abandon_reservation
                and re.fullmatch('[a-f0-9]{64}', self.supersede_sha256) and self.supersede_sha256 != self.digest),
                "--supersede-sha256 requires a different rejected digest and cannot abandon a reservation")
        require(self.target_keyring_sha256 is None or (not empty and re.fullmatch('[a-f0-9]{64}', self.target_keyring_sha256)),
                "--target-keyring-sha256 requires a numeric --target-system-id and a SHA-256 digest")

    def replacement_options(self):
        return ({"abandon": self.abandon_reservation, "keyring_sha256": self.target_keyring_sha256}
                if self.replace_database else {})

    def fenced(self):
        return self.review is not None and self.review['mode'] != 'in-place'

    def fence_fields(self):
        if self.review is None:
            raise RestoreError("missing restore review")
        return {field: self.review[field] for field in ('project', 'target', 'digest')}

    def recovery_options(self):
        if self.review is not None and self.replace_database and not self.initialize:
            return {"state": self.root, "replace": True, "keyring_sha256": self.review['keyring_sha256']}
        return {}

    def preflight(self):
        from .database_identity import (
            check_restore_approval,
            require_no_restore,
            restore_fence,
            restore_preflight,
            restore_reservation,
        )
        require_restore_runtime(Path.cwd())
        if self.recovery_owner or self.rollback:
            require(self.expected_target and not self.replace_database, "missing or invalid recovery target")
        target, fresh = restore_preflight(self.root, expected=self.expected_target, replace=self.replace_database,
                                          **self.replacement_options())
        require(self.expected_target is None or self.expected_target == target, "restore target changed")
        require(target or fresh, "missing verified restore target")
        self.expected_target = target
        self.initialize = fresh or bool(self.recovery_owner and not self.rollback)
        if self.recovery_owner or self.rollback:
            return
        project = os.environ.get('CHRONICLE_OPS_PROJECT')
        require(project, 'missing Compose project for restore')
        destination = target or 'empty'
        if fresh and target and restore_reservation(self.root):
            # A previous attempt may have completed initdb on storage approved as empty.
            prior = restore_fence(self.root)
            require(prior, 'Missing restore approval for the reserved database')
            if prior['target'] == 'empty':
                destination = 'empty'
        if self.replace_database:
            require(self.target_system_id == destination, 'restore destination differs from --target-system-id')
            require(not self.abandon_reservation or (fresh and not target),
                    '--abandon-reservation requires empty database and keyring volumes')
        elif not fresh:
            require_no_restore(self.root)
        self.review = {
            'project': project, 'target': destination, 'digest': self.digest,
            'mode': 'replace' if self.replace_database else 'fresh' if fresh else 'in-place',
            'initialize': fresh, 'keyring_sha256': self.target_keyring_sha256, 'abandon': self.abandon_reservation,
        }
        if self.supersede_sha256 is not None:
            self.review['supersede'] = self.supersede_sha256
        if self.fenced():
            check_restore_approval(self.root, **self.fence_fields(), abandon=self.abandon_reservation,
                                   supersede=self.supersede_sha256, observed=target)

    def locked_target(self):
        from .database_identity import SYSTEM_ID
        target = self.lock / "database-id"
        require(target.is_file() and not target.is_symlink(), "missing verified restore target, preserve the journal")
        identity = target.read_text().strip()
        require(re.fullmatch(SYSTEM_ID, identity) and
                (self.expected_target is None or self.expected_target == identity), "restore target changed")
        return identity

    def bind_restored(self):
        from .database_identity import config_json, running_cluster
        self.expected_target = self.locked_target()
        running_cluster(self.root, config_json(), target=self.expected_target, pin=self.container)

    def complete(self):
        from .database_identity import clear_restore_fence, require_restore_fence
        if self.fenced() and not self.already_enrolled:
            require_restore_fence(self.root, **self.fence_fields())
        self.bind_restored()
        if self.fenced():
            clear_restore_fence(self.root, **self.fence_fields())
        if self.no_start:
            write_text(self.root / STOP_MARKER, RESTORED_STOP)
        else:
            self.start()
        if self.rollback:
            return  # Rollback records completion in its own journal before releasing this lock.
        self.preserve = False
        if not self.release():
            self.preserve = True
            raise RestoreError("restore.lock-not-released", detail="could not release " + str(self.lock))

    def inspect_services(self):
        services = self.require_dc("restore.services-unreadable", "--profile", "restore",
                                   "config", "--services", capture=True).split("\n")
        for name in ("postgres", "backend", "web", "restore"):
            if name not in services:
                raise RestoreError("restore.service-missing", service=name,
                                   detail="Docker Compose configuration is missing required service: " + name)
        self.stopped = application_services(services)
        running = self.require_dc("restore.services-unreadable", "--profile", "restore",
                                  "ps", "--status", "running", "--services", capture=True).split("\n")
        if "restore" in running:
            raise RestoreError("restore.already-running", detail="a one-shot restore container is already running")
        self.previous = [name for name in self.stopped if name in running]

    def confirm(self, recovering=None):
        if self.assume_yes:
            return
        if not (sys.stdin.isatty() if self.terminal is None else self.terminal):
            raise RestoreError("restore.needs-terminal", guide=str(RESTORE_GUIDE),
                               detail="confirmation requires a terminal")
        question = {RestoreOutcome.RESTORED: "restore.confirm-resume-restored",
                    RestoreOutcome.UNCHANGED: "restore.confirm-release-unchanged",
                    None: ("restore.confirm-rollback" if self.rollback else
                           "restore.confirm-no-start" if self.no_start else "restore.confirm")}[recovering]
        if recovering is not None and self.no_start:
            question += "-no-start"
        ui.show(question, file=self.container_path, backups=self.backups)
        if recovering is None and self.replace_database:
            ui.show("restore.confirm-replacement", project=self.target_project, target=self.target_system_id)
            if self.supersede_sha256:
                ui.show("restore.supersede", old=self.supersede_sha256, new=self.digest)
        # Only y or Y goes on: Enter, or any other answer, stops before anything changes.
        if input(_("Answer [y/N]: ")) not in ("y", "Y"):
            raise RestoreError("restore.cancelled")

    def acquire_restore_lock(self, approved):
        self.interlocks()
        fields = {"owner-pid": self.owner_pid + "\n", "restore-file": self.container_path + "\n",
                  "phase": RestorePhase.PREPARED.value + "\n"}
        if self.recovery_owner:
            fields.update({"recovery-owner": self.recovery_owner + "\n", "sha256": self.digest + "\n"})
        if self.review is not None:
            fields["restore-review"] = json_text(self.review)
        if self.initialize or self.replace_database:
            fields["database-intent"] = "replace\n" if self.replace_database else "fresh\n"
        if self.expected_target:
            fields["database-id"] = self.expected_target + "\n"
        try:
            publish_journal(self.lock, fields, dump=self.container_path, digest=self.digest, approved=approved, backups=self.backups)
        except FileExistsError:
            raise RestoreError("restore.blocked-restore", detail="another restore is active or incomplete ({}); {}".format(
                self.lock, recovery_command(self.lock))) from None
        except OSError as error:
            raise RestoreError("restore.lock-create-failed", state=str(self.root),
                               detail="could not create the operation lock: {}".format(error)) from None
        self.held = True
        self.preserve = self.fenced()
        self.phase = RestorePhase.PREPARED
        self.interlocks(acquired=True)

    def pin_input(self):
        """Freeze the confirmed dump: restore.sh receives this private copy, never the mutable path."""
        ui.show("restore.rechecking")
        try:
            source = resolve_host_path(self.backups, self.container_path)
        except RestoreError as error:
            raise RestoreError("restore.dump-unusable", file=self.container_path, backups=self.backups,
                               detail=str(error)) from None
        needed = source.stat().st_size
        disk = os.statvfs(self.backups)
        shortage = RestoreError("restore.no-space-for-copy", needed=human_size(needed), backups=self.backups,
                                detail="{} bytes needed in {}".format(needed, self.backups))
        if disk.f_bavail * disk.f_frsize < needed:
            raise shortage
        try:
            self.pinned = private_copy(source, self.backups)
        except OSError as error:
            if error.errno == errno.ENOSPC:
                raise shortage from None
            raise
        self.trust_dump(self.pinned)

    def stop_services(self):
        ui.show("restore.stopping", services=", ".join(self.stopped))
        self.enter(RestorePhase.STOPPING_SERVICES)
        self.preserve = self.initialize or self.replace_database
        self.restart = not self.preserve
        self.quiesce()
        self.preserve, self.restart = True, False

    def quiesce(self):
        self.require_dc("restore.stop-failed", "stop", *self.stopped)
        running = self.require_dc("restore.stop-failed", "--profile", "restore",
                                  "ps", "--status", "running", "--services", capture=True).split("\n")
        for name in self.stopped:
            if name in running:
                raise RestoreError("restore.still-running", service=name,
                                   detail="Compose service '{}' is still running".format(name))
        if "restore" in running:
            raise RestoreError("restore.already-running", detail="a different one-shot restore container is running")

    def restore_database(self):
        from .database_identity import (
            record_init_keyring,
            record_rejected_restore,
            require_restore_fence,
            restore_target,
        )
        from .dump import EXIT_REJECTED_BEFORE_MUTATION
        previous = self.lock / "database-id"
        if os.path.lexists(previous):
            self.expected_target = self.locked_target()
        if self.pinned is None:
            raise RestoreError("the dump to restore was not pinned")
        if self.fenced():
            require_restore_fence(self.root, **self.fence_fields())
        if self.replace_database or (self.initialize and not self.recovery_owner):
            target = restore_target(expected=self.expected_target, state=self.root, fresh=self.initialize,
                                    replace=self.replace_database, timeout=self.timeout, verified=self.pin_container,
                                    **self.replacement_options())
        else:
            require(self.expected_target, "missing verified restore target")
            target = restore_target(expected=self.expected_target, timeout=self.timeout, verified=self.pin_container)
        require(self.expected_target is None or target == self.expected_target, "restore target changed")
        self.expected_target = target
        if not previous.exists():
            write_text(previous, target + "\n")
        # Only a new cluster needs TDE and roles prepared. Neither run may recreate dependencies.
        if self.initialize:
            self.require_dc("could not initialize the verified restore target", "run", "--rm", "--no-deps",
                            "-e", "CHRONICLE_RESTORE_TARGET=" + target, "db-init")
            require(restore_target(expected=target, timeout=self.timeout, verified=self.pin_container) == target,
                    "restore target changed after database initialization")
            if not self.recovery_owner:
                record_init_keyring(self.root, target, self.container)
        self.enter(RestorePhase.RESTORING)
        args = ["run", "--rm", "--no-deps", "-e", "CHRONICLE_RESTORE_ORCHESTRATED=true",
                "-e", "CHRONICLE_RESTORE_TARGET=" + target]
        if self.rollback:
            args += ["-e", "CHRONICLE_RESTORE_ROLLBACK=true"]
        elif self.recovery_owner and self.initialize and self.no_start and not self.replace_database:
            # Only the major updater owns this fresh, identity-checked target. It must
            # still run the offline conversion before normal migration can start.
            args += ["-e", "CHRONICLE_RESTORE_MAJOR_TARGET=" + target]
        if self.keep_file:
            args += ["-e", "CHRONICLE_RESTORE_KEEP_FILE=" + self.keep_file]
        manifest = Path.cwd().parent / 'release-manifest.json'
        if manifest.is_file():
            args += ['-e', 'RELEASE_VERSION=' + json.loads(manifest.read_text())['release_version']]
        args += ["-e", "CHRONICLE_RESTORE_TRUSTED_SHA256=" + self.digest,
                 "-e", "RESTORE_FILE=/backups/" + self.pinned.name, "restore"]
        status, _ = self.dc("--profile", "restore", *args)
        if status:
            if status == EXIT_RESTORE_TRANSACTION_ROLLED_BACK:
                self.mutation_marker.unlink(missing_ok=True)
            if self.fenced() and status in (EXIT_RESTORE_TRANSACTION_ROLLED_BACK, EXIT_REJECTED_BEFORE_MUTATION) \
                    and not self.mutation_started():
                # Marker absence alone is not permission to authorize a different dump.
                record_rejected_restore(self.root, **self.fence_fields(), observed=target)
                warn("dump rejection confirmed. After --recover --no-start, a reviewed replacement may "
                     f"supersede this dump with --supersede-sha256={self.digest}")
            if self.initialize or self.replace_database:
                raise RestoreError("restore into the new database failed; services remain stopped and the restore lock is retained")
            if status == EXIT_RESTORE_TRANSACTION_ROLLED_BACK or not self.mutation_started():
                # restore.sh commits the withdrawal checkpoint before the replacement transaction.
                # Even a failure saving its companion can leave it pending before the first mutation.
                if (status != EXIT_REJECTED_BEFORE_MUTATION and self.previous
                        and "migrate" in self.stopped and "migrate" not in self.previous):
                    self.previous.append("migrate")
                self.restart, self.preserve = True, False
                if status == EXIT_RESTORE_TRANSACTION_ROLLED_BACK:
                    raise RestoreError("restore.rolled-back", backups=self.backups,
                                       detail="restore transaction was rolled back; the live database was preserved")
                raise RestoreError("restore.failed-before-change",
                                   detail="restore failed before database mutation; the live database was preserved")
            raise RestoreError("restore.failed-stopped", detail="database restore failed with status {}".format(status))
        self.enter(RestorePhase.DATABASE_RESTORED)
        self.mutation_marker.unlink(missing_ok=True)

    def start(self):
        from .database_identity import recorded, restore_target
        ui.show("restore.starting", seconds=self.timeout)
        self.enter(RestorePhase.STARTING_SERVICES)
        configured, monitoring = self.roles("restore.service-list-failed")
        startup = [service for service in configured if service not in ("postgres", "ca-export")]
        if not startup or "postgres" not in configured:
            raise RestoreError("restore found no long-running services to start")
        try:
            expected = self.expected_target or recorded(self.root)
            require(expected, "missing verified restore target")
            from .startup import StartupBudget
            budget = StartupBudget(self.timeout)
            with budget.stage("PostgreSQL"):
                self.require_dc("could not prepare PostgreSQL", "up", "--no-start", "--remove-orphans", *FORCED_RECREATION, "postgres")
                self.container = None  # Only this explicit recreation may change the container.
                require(restore_target(expected=expected, timeout=self.timeout, verified=self.pin_container,
                                       **self.recovery_options()) == expected,
                        "restore target changed before startup")
                self.verify_live()
            start_split(compose, startup, monitoring, self.timeout, ("--no-deps", *FORCED_RECREATION),
                        verify_started=self.verify_live, budget=budget)
        except (RestoreError, OSError, ValueError, subprocess.SubprocessError) as error:
            if isinstance(error, ValueError):
                warn(str(error))
            self.stop_failed_start("restore.start-failed-stopping", "startup failure", "restore.restored-unhealthy")
        if "ca-export" in configured:
            status, _ = self.dc("run", "--rm", "--no-deps", "ca-export")
            if status:
                self.stop_failed_start("restore.ca-export-failed-stopping", "CA export failure", "restore.restored-no-ca")
        self.enter(RestorePhase.VERIFIED)

    def stop_failed_start(self, warning, reason, error):
        self.stop_again(warning, reason)
        raise RestoreError(error, detail="post-restore " + reason)

    def stop_again(self, warning, reason):
        warn(warning)
        try:
            stopped = compose("stop", *self.stopped, quiet=True, stderr=subprocess.PIPE)
            if not stopped.returncode:
                return
            cause = failure_cause(stopped, "docker compose stop")
        except (OSError, subprocess.SubprocessError):
            cause = "docker compose stop failed"
        warn("restore.stop-unconfirmed", detail=f"after the {reason}: {cause}")

    def inspect_review(self, phase):
        from .database_identity import (
            RESTORE_RESERVATION,
            SYSTEM_ID,
            check_restore_approval,
            recorded,
            require_no_restore,
            require_restore_fence,
            restore_fence,
            restore_reservation,
        )
        path = self.lock / 'restore-review'
        if self.recovery_owner:
            require(not os.path.lexists(path), 'unexpected standalone restore lock during rollback')
            return
        if not os.path.lexists(path):
            require(phase is RestorePhase.PREPARED and not self.initialize and not self.replace_database
                    and self.expected_target is None, 'missing restore review; preserve the journal')
            return
        require(path.is_file() and not path.is_symlink(), 'unsafe restore review; preserve the journal')
        review = json.loads(path.read_text())
        fields = {'project', 'target', 'digest', 'mode', 'initialize', 'keyring_sha256', 'abandon'}
        require(isinstance(review, dict) and set(review) in (fields, fields | {'supersede'}), 'invalid restore review')
        require(review['project'] and review['project'] == os.environ.get('CHRONICLE_OPS_PROJECT'),
                'restore journal belongs to a different project')
        target, digest, keyring = review['target'], review['digest'], review['keyring_sha256']
        supersede = review.get('supersede')
        require('supersede' not in review or (self.replace_database and self.expected_target and not review['abandon']
                and isinstance(supersede, str) and re.fullmatch('[a-f0-9]{64}', supersede) and supersede != digest),
                'invalid prior dump approval')
        mode = 'replace' if self.replace_database else 'fresh' if self.initialize else 'in-place'
        require(review['mode'] == mode and isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest)
                and isinstance(review['initialize'], bool) and (self.replace_database or review['initialize'] == self.initialize)
                and isinstance(review['abandon'], bool) and (not review['abandon'] or (self.replace_database and target == 'empty'))
                and (keyring is None or (self.replace_database and not review['initialize']
                     and isinstance(keyring, str) and re.fullmatch('[a-f0-9]{64}', keyring))),
                'invalid restore review; preserve the journal')
        self.initialize = review['initialize']
        require((target == 'empty' and self.initialize) or
                (isinstance(target, str) and re.fullmatch(SYSTEM_ID, target) and target == self.expected_target),
                'restore journal destination changed')
        self.review = review
        if self.initialize and phase.database_restored:
            reservation = re.fullmatch(RESTORE_RESERVATION, restore_reservation(self.root) or '')
            require((reservation and reservation[5] == self.expected_target and reservation[6]) or
                    (not reservation and recorded(self.root) == self.expected_target),
                    'initialized restore target differs from its reservation')
        prior = restore_fence(self.root)
        if self.fenced() and prior is not None:
            if phase is RestorePhase.PREPARED and self.no_start:
                # A crash before atomic replacement leaves the previous approval in force.
                # Recovery may retire the lock but must never change the approved dump.
                if not (review['abandon'] and prior['project'] == review['project']):
                    check_restore_approval(self.root, **self.fence_fields(), observed=self.expected_target,
                                           supersede=supersede if prior['digest'] != digest else None)
                self.prior_fence = prior
            else:
                rejected = phase is RestorePhase.RESTORING and prior.get('rejected_target') == self.expected_target
                require_restore_fence(self.root, **self.fence_fields(), allow_rejected=rejected)
        elif self.fenced() and phase is RestorePhase.PREPARED:
            require(supersede is None, 'missing original rejection evidence; preserve the journal')
            return  # Killed between publishing the approved journal and fencing the target.
        else:
            # The fence may already have been cleared after a verified replay and enrollment.
            require(not self.fenced() or phase.database_restored, 'missing restore fence; preserve the journal')
            require_no_restore(self.root)
            require(recorded(self.root) == self.expected_target, 'restore journal database changed')
            self.already_enrolled = self.fenced()

    def inspect_recovery(self):
        require(self.lock.is_dir() and not self.lock.is_symlink(), "restore.recover-no-lock",
                detail="no safe restore lock at {}".format(self.lock))
        self.interlocks()
        for name in self.LOCK_FIELDS:
            require((self.lock / name).is_file() and not (self.lock / name).is_symlink(), "restore.recover-record-unsafe",
                    guide=str(RESTORE_GUIDE), detail="restore metadata {} is missing or unsafe".format(self.lock / name))
        owner = (self.lock / "owner-pid").read_text().strip()
        require(owner.isdecimal() and int(owner) > 0, "restore.recover-record-unsafe", guide=str(RESTORE_GUIDE),
                detail="invalid restore owner PID in {}".format(self.lock))
        phase = RestorePhase((self.lock / "phase").read_text().strip())
        intent = self.lock / 'database-intent'
        if os.path.lexists(intent):
            require(intent.is_file() and not intent.is_symlink(), 'unsafe restore intent; preserve the journal')
            mode = intent.read_text().strip()
            require(mode in ('fresh', 'replace'), 'invalid restore intent; preserve the journal')
            self.initialize, self.replace_database = mode == 'fresh', mode == 'replace'
        recovery_owner, digest = self.lock / "recovery-owner", self.lock / "sha256"
        if self.recovery_owner or os.path.lexists(recovery_owner) or os.path.lexists(digest):
            require(self.recovery_owner and recovery_owner.is_file() and not recovery_owner.is_symlink()
                    and digest.is_file() and not digest.is_symlink()
                    and same_path(recovery_owner.read_text().rstrip("\n"), self.recovery_owner)
                    and (self.lock / "restore-file").read_text().rstrip("\n") == self.container_path
                    and digest.read_text().strip() == self.digest,
                    "restore lock does not belong to this recovery; preserve it for review")
        if os.path.lexists(self.lock / "database-id") or phase.database_restored or (
                self.recovery_owner and phase is RestorePhase.RESTORING):
            self.expected_target = self.locked_target()
        self.inspect_review(phase)
        running = self.require_dc("restore.services-unreadable", "--profile", "restore", "ps", "--all",
                                  "--status", "running", "--services", capture=True).splitlines()
        require("restore" not in running, "restore.already-running", detail="a restore container is still running")
        return phase

    def recover(self):
        from .database_identity import (
            SYSTEM_ID,
            fence_restore,
            recorded,
            restore_fence,
            restore_target,
        )
        require(not self.replace_database, "restore recovery cannot authorize a replacement")
        self.validate_destination()
        phase = self.inspect_recovery()
        outcome = self.outcome(phase)
        require(outcome is not RestoreOutcome.UNCERTAIN, "restore.recover-uncertain", guide=str(RESTORE_GUIDE),
                detail="database outcome is uncertain: {} and {} are kept".format(self.lock, self.mutation_marker))
        if self.review is None:
            require(phase is RestorePhase.PREPARED and self.no_start, 'preflight was interrupted. Use --recover --no-start')
            self.confirm(recovering=outcome)
            self.held = self.preserve = True
            require(self.release(), 'could not release preflight lock')
            self.completion = "restore.preflight-released"
            return
        if outcome is RestoreOutcome.UNCHANGED and not self.no_start:
            require(not self.initialize and not self.replace_database and re.fullmatch(SYSTEM_ID, recorded(self.root) or ''),
                    "the new database was not restored. Use ./chronicle restore --recover --no-start and retry the reviewed restore")
        self.inspect_services()
        self.confirm(recovering=outcome)
        if self.prior_fence is not None:
            require(restore_fence(self.root) == self.prior_fence, 'restore approval changed during recovery')
        elif self.fenced() and phase is RestorePhase.PREPARED:
            fence_restore(self.root, **self.fence_fields())
        if self.no_start:
            self.quiesce()
        if outcome is RestoreOutcome.UNCHANGED:
            self.release_unchanged()
            return
        from .dump import CATALOG_GATE_SQL
        from .release import postgres_sql
        require(restore_target(expected=self.expected_target, timeout=self.timeout, verified=self.pin_container,
                               **self.recovery_options())
                == self.expected_target and self.container, "restore recovery target changed")
        postgres_sql(self.container, CATALOG_GATE_SQL)
        self.mutation_marker.unlink(missing_ok=True)
        self.held = self.preserve = True
        self.phase = RestorePhase.DATABASE_RESTORED
        self.write_lock("owner-pid", self.owner_pid)
        self.complete()

    def release_unchanged(self):
        """Interrupted before any database mutation: retire the lock and resume the services."""
        self.held = self.preserve = True
        if self.no_start:
            write_text(self.root / STOP_MARKER, "restore not applied; explicit up required\n")
        else:
            require(not self.restart_services(self.stopped, "restore.released-not-started"),
                    "restore.released-not-started", guide=str(RESTORE_GUIDE))
        require(self.release(), "restore.lock-release-failed", lock=str(self.lock), guide=str(RESTORE_GUIDE))
        if self.initialize or self.replace_database:
            self.completion = "restore.new-not-restored"
        else:
            self.completion = "restore.recovered-unchanged-stopped" if self.no_start else "restore.recovered-unchanged"

    def execute(self, recover=False):
        status = 1
        operation_lock = None
        try:
            operation_lock = acquire_operation_lock(self.root)
            self.timeout = startup_timeout(self.timeout, "RESTORE_START_WAIT_TIMEOUT_SECONDS")
            if recover:
                self.recover()
            else:
                self.perform()
            status = 0
        except RestoreError as error:
            error.report()
        except (OSError, EOFError, ValueError, KeyError) as error:
            ui.report_error(error)
        except subprocess.SubprocessError:
            phase = self.phase.value if self.phase else "preflight"
            ui.report_error(RestoreError(f"restore command failed or timed out during {phase}"))
        except Interrupted as error:
            status = error.status
        finally:
            try:
                finish_operation("restore", status, "restore_failed", self.started)
                if status and self.held:
                    self.cleanup()
            finally:
                try:
                    if self.pinned:
                        self.pinned.unlink(missing_ok=True)
                finally:
                    release_operation_lock(operation_lock)
        if status == 0 and self.completion:
            ui.show(self.completion)
        elif status == 0 and not self.rollback:
            ui.show("restore.complete-stopped" if self.no_start else "restore.complete",
                    seconds=int(time.monotonic() - self.started))
        return status


def rollback_settings_path(state):
    return state / OPERATOR_RECEIPTS_DIR / f".env.rollback-{time.time_ns()}-{uuid.uuid4().hex}"


def archive_rollback_settings(current, state, destination=None):
    private = state / OPERATOR_RECEIPTS_DIR
    require(not private.is_symlink(), "unsafe operator receipt directory")
    private.mkdir(mode=0o700, exist_ok=True)
    private.chmod(0o700)
    archived_env = Path(destination) if destination else rollback_settings_path(state)
    require(not os.path.lexists(archived_env),
            "candidate .env.rollback already exists; archive it privately before retrying rollback")
    durable_move(current / ".env", archived_env)
    return archived_env


# One decision: the pool listener's address, the sources it admits and its transport. guard-config.sh
# refuses an off-host bind without TLS or a recorded waiver, so rollback moves the candidate's group whole.
POOL_LISTENER_SETTINGS = frozenset({'HTTP_BIND', 'POOL_ALLOWED_IPS', 'CADDY_TRUSTED_PROXIES',
                                    'POOL_LISTENER_TLS', 'POOL_PLAINTEXT_WAIVER', 'POOL_LISTENER_MIN_TLS'})

ROLLBACK_PHASES = ('rollback-restore', 'rollback-restored', 'rollback-down',
                   'rollback-settings', 'rollback-owner', 'rollback-started', 'rollback-verified')
# Journal `operation` of the operator's own rollback. An update's journal has none: resuming it
# rolls back and then updates again, while resuming this one only finishes the rollback.
ROLLBACK_OPERATION = 'rollback'
MAJOR_ROLLBACK_REFUSAL = ('manual rollback across PostgreSQL majors is unsafe because the older database '
                          'cannot preserve withdrawals and erasures recorded after the upgrade. '
                          'Keep the current release and both sets of volumes.')
# Where an update's rollback keeps the facts recorded after the update that the previous release cannot hold
# (restore.sh writes them to backups/<dump>.kept-facts*.json; the rollback moves them here and names them).
KEPT_FACTS_DIR = 'rollback-kept-facts'
KEPT_FACTS_SUFFIX = '.kept-facts'


def kept_facts_stem(dump):
    """backups/pre-upgrade-….sql.gz -> pre-upgrade-….kept-facts: one name per rollback dump, so a resumed rollback
    finds what an earlier attempt kept."""
    name = PurePosixPath(str(dump)).name
    return (name[:-len('.sql.gz')] if name.endswith('.sql.gz') else name) + KEPT_FACTS_SUFFIX


def kept_facts_files(state, stem=''):
    """The kept-facts files in the state directory (of one rollback dump when stem is given), sorted."""
    folder = Path(state) / OPERATOR_RECEIPTS_DIR / KEPT_FACTS_DIR
    return sorted(folder.glob(f'{stem}*.json')) if folder.is_dir() else []


def describe_kept_facts(path):
    """'3 facts (2 data_collection_settings_revisions, 1 ios_battery)' for one kept-facts file."""
    try:
        facts = json.loads(Path(path).read_text())['facts']
    except (OSError, ValueError, KeyError, TypeError) as error:
        return f'unreadable ({error})'
    kinds = Counter(fact.get('kind', '?') if isinstance(fact, dict) else '?' for fact in facts)
    detail = ', '.join(f'{count} {kind}' for kind, count in sorted(kinds.items()))
    return f'{len(facts)} fact{"s" if len(facts) != 1 else ""} ({detail})'


class Rollback:
    def __init__(self, previous, current, state, record, assume_yes):
        from .database_identity import SYSTEM_ID, recorded
        self.previous, self.current, self.state, self.record = previous, current, state, record
        self.assume_yes = assume_yes
        self.marker = state / UPGRADE_LOCK
        self.settings = read_env(previous / '.env')
        require(state_directory(previous, self.settings) == state,
                'previous settings no longer point to the locked recovery state directory')
        archive = Path(record.get('settings_archive', current / '.env'))
        current_env = current / '.env' if (current / '.env').exists() else archive
        require(current_env.is_file() and not current_env.is_symlink() and current_env.stat().st_mode & 0o777 == 0o600,
                'rollback.settings-unsafe', file=str(current_env), detail=f'chmod 600 {current_env}')
        self.current_settings = read_env(current_env)
        require(backup_directory(state, self.current_settings) == backup_directory(state, self.settings),
                'rollback.other-deployment', detail='backup locations differ')
        require(state_directory(current, self.current_settings) == state,
                'rollback.other-deployment', detail=f'the state folders of {previous} and {current} differ')
        self.project = compose_project(self.settings)
        require(self.project == compose_project(self.current_settings) == record.get('project', self.project),
                'rollback.other-deployment', detail=f'the Compose projects of {previous} and {current} differ')
        require(record.get('restore_into') != 'previous' and not record.get('previous_major_restored'),
                MAJOR_ROLLBACK_REFUSAL)
        if record.get('fresh_database'):
            target = record.get('previous_database_id')
        else:
            target = recorded(state)
        require(isinstance(target, str) and re.fullmatch(SYSTEM_ID, target)
                and record.get('previous_database_id', target) == target,
                'missing or changed rollback database identity; preserve the original volumes')
        record['previous_database_id'] = target

    def save(self, phase):
        self.record['phase'] = phase
        write_json(self.marker / RECOVERY_FILE, self.record)

    def restore_database(self):
        if self.record.get('fresh_database'):
            # A PostgreSQL major update loaded the dump into new volumes and never touched the old
            # ones; the previous release starts on those, so there is nothing to restore. A restore
            # into the new volumes that was interrupted is abandoned with them.
            if os.path.lexists(self.state / RESTORE_LOCK):
                target = self.record.get('candidate_database_id')
                require(target, 'interrupted restore has no recorded candidate database identity')
                abandoned = Restore(self.state, str(backup_directory(self.state, self.current_settings)), self.record['dump'], self.record['sha256'],
                                    DEFAULT_STARTUP_TIMEOUT_SECONDS, True, True, recovery_owner=str(self.current),
                                    expected_target=target)
                abandoned.inspect_recovery()
                abandoned.held = True
                abandoned.mutation_marker.unlink(missing_ok=True)
                require(abandoned.release(), 'could not retire the interrupted restore into the new database volumes')
            ui.show('rollback.no-restore-needed')
            return
        from .database_identity import verify_recovery
        from .env_migration import running_selection
        verify_recovery(self.state, self.record, self.current, self.project,
                        running_selection(self.current_settings, self.current))
        self.restore_dump()
        self.keep_facts()

    def dump_restore(self):
        manifest = self.previous.parent / 'release-manifest.json'
        # An update's rollback keeps what the previous release cannot hold; the operator's own rollback refuses it.
        keep = (None if self.record.get('operation') == ROLLBACK_OPERATION
                else '/backups/' + kept_facts_stem(self.record['dump']) + '.json')
        return Restore(self.state, str(backup_directory(self.state, self.current_settings)), self.record['dump'],
                       self.record['sha256'], os.environ.get('RESTORE_START_WAIT_TIMEOUT_SECONDS', DEFAULT_STARTUP_TIMEOUT_SECONDS),
                       True, self.assume_yes, recovery_owner=str(self.current), rollback=True,
                       target_version=json.loads(manifest.read_text())['release_version'] if manifest.is_file() else None,
                       keep_file=keep, expected_target=self.record['previous_database_id'])

    def keep_facts(self):
        """Move what restore.sh kept out of the backups directory into the state directory's operator files."""
        if self.record.get('operation') == ROLLBACK_OPERATION or 'dump' not in self.record:
            return
        stem = kept_facts_stem(self.record['dump'])
        written = sorted((backup_directory(self.state, self.current_settings)).glob(f'{stem}*.json'))
        if written:
            folder = self.state / OPERATOR_RECEIPTS_DIR / KEPT_FACTS_DIR
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            for path in written:
                target = folder / path.name
                if target.exists():  # never replace what an earlier attempt of this rollback kept
                    target = folder / f'{path.stem}.{time.time_ns()}.json'
                durable_move(path, target)
        kept = kept_facts_files(self.state, stem)
        if kept:
            self.record['kept_facts'] = [str(path) for path in kept]

    def report_kept_facts(self):
        kept = self.record.get('kept_facts') or []
        if not kept:
            return
        manifest = self.previous.parent / 'release-manifest.json'
        try:
            version = 'Chronicle ' + json.loads(manifest.read_text())['release_version']
        except (OSError, ValueError, KeyError):
            version = 'the previous version'
        for path in kept:
            warn('rollback.facts-kept', version=version, file=str(path), guide=str(UPGRADE_GUIDE),
                 detail=describe_kept_facts(path))

    def approve(self):
        """A new rollback checks its dump and asks the operator before its journal exists and before
        ingress closes, so a refusal or a dump that fails the checks leaves the deployment as it was."""
        from .upgrade import verification_timeout
        verification_timeout(self.previous)
        require_restore_runtime(self.current)
        try:
            operation = self.dump_restore()
            approved = operation.validate_input()
            operation.confirm()
        except RestoreError as error:
            error.report()
            raise ui.OperatorError('rollback.not-started', detail=str(error)) from None
        self.assume_yes = True  # confirmed once: the restore step does not ask again
        return approved

    def restore_dump(self):
        """Restore the rollback dump with the release in the working directory (Compose reads it)."""
        operation = self.dump_restore()
        expected = self.record['previous_database_id']
        completed = self.record.get('restored_database_id')
        require(completed is None or completed == expected, 'completed rollback target changed')
        restored = False
        if os.path.lexists(operation.lock):
            outcome = operation.outcome(operation.inspect_recovery())
            restored = outcome is RestoreOutcome.RESTORED
            if restored:
                operation.bind_restored()
            else:
                # Replay only the same reviewed dump, against the original target.
                from .database_identity import restore_target
                require(completed is None, 'restore lock conflicts with the completed rollback')
                require(restore_target(expected=expected) == expected, "rollback restore target changed")
            operation.held = True
            operation.mutation_marker.unlink(missing_ok=True)
            if not restored:
                require(operation.release(), 'could not retire interrupted restore lock')
        elif completed is not None:
            return
        if not restored:
            require(operation.execute() == 0, 'rollback.restore-failed', detail='automatic rollback restore failed; recovery state kept')
        # A crash while moving kept facts must never replay an already committed replacement.
        self.record['restored_database_id'] = expected
        self.save(self.record['phase'])
        require(operation.release(), 'could not retire completed restore lock')

    def stop_candidate(self):
        compose('down', '--remove-orphans', check=True)
        created = self.record.get('created_volumes') or []
        if self.record.get('fresh_database') or self.record.get('candidate_database_volumes'):
            # Old journals may include database volumes based only on a pre-update listing.
            retained = self.record.get('candidate_database_volumes') or created
            warn("The new PostgreSQL major's volumes were kept for inspection before retrying the update"
                 + (f" ({', '.join(retained)})" if retained else ""))
            return
        keys = self.record.get('created_volume_keys', {})
        for name in created:
            from .upgrade import owned_volume
            from .common import run
            try:
                if name in keys and owned_volume(name, self.project, keys[name]):
                    run(['docker', 'volume', 'rm', name], capture=True, check=True, timeout=120)
                    continue
            except (ValueError, OSError, subprocess.SubprocessError):
                pass
            warn('rollback.volumes-left', detail=name)

    def transfer_settings(self):
        from .env_migration import merge_env, running_selection
        for key in POOL_LISTENER_SETTINGS - self.current_settings.keys():
            self.settings.pop(key, None)
        self.settings.update({key: raw for key, raw in self.current_settings.items()
                              if key in POOL_LISTENER_SETTINGS
                              or key.endswith(('_PASSWORD', '_SECRET', '_SECRET_PREVIOUS', '_BIND', '_ALLOWED_IPS'))
                              # The alert route is a credential too (its URL usually carries a token).
                              or key in {'DASHBOARD_PASSWORD_HASH', 'JWT_SECRET_PREVIOUS_EXPIRES_AT',
                                         'CHRONICLE_ALERT_WEBHOOK_URL', 'CHRONICLE_ALERT_EGRESS'}
                              or key.startswith('BACKUP_KEEP_') or key == 'PRE_OP_BACKUP_KEEP_DAYS'
                              or key.startswith('CHRONICLE_REVIEWER_')})
        merge_env(self.settings, (self.previous / '.env.example').read_text(), self.previous / '.env',
                  self.state, running_selection(self.settings, self.previous), preserve_images=True)

    def archive_settings(self):
        if (self.current / '.env').exists():
            archive = self.record.get('settings_archive')
            if archive is None or os.path.lexists(archive):
                archive = str(rollback_settings_path(self.state))
                self.record['settings_archive'] = archive
                self.save(self.record['phase'])
            archive_rollback_settings(self.current, self.state, archive)

    def transfer_owner(self):
        """Ownership is mandatory (read back); the crontab only warns, so the previous release
        still starts and serves on a host whose crontab cannot be written (UPD-N1). The candidate's
        settings are archived only after that readback: the release the front door runs always
        has its .env, so its `./chronicle update` can find and resume this journal."""
        from .reconcile import install_after_transfer
        from .release import current_owner, set_current_owner
        set_current_owner(self.previous, self.state)
        require(current_owner(self.state) == self.previous.resolve(),
                f'could not record {self.previous} as the owning release')
        self.archive_settings()
        install_after_transfer(self.previous / 'chronicle', self.state, self.project, update_only=True)

    def start_previous(self):
        from .env_migration import running_selection
        from .upgrade import start_recovered_release
        settings = read_env(self.previous / '.env')
        names = running_selection(settings, self.previous)
        start_recovered_release(self.state, self.record, self.previous, self.project, names, settings, reverting=True)

    def report_readiness(self):
        """After the commit: services the start did not wait on (db-backup's first dump). Only reports."""
        from .env_migration import running_selection
        from .upgrade import report_release_readiness
        try:
            names = running_selection(read_env(self.previous / '.env'), self.previous)
        except (OSError, ValueError) as error:
            warn('rollback.settings-unreadable', detail=str(error))
            return
        report_release_readiness(self.previous, self.project, names)

    def verify_previous(self):
        # An update's journal carries its pre-update baseline; a manual rollback's has none (strict).
        from .upgrade import verify_release
        verify_release(self.previous / 'chronicle', self.record.get('baseline', []))

    def execute(self):
        from .ingress import close_ingress, open_ingress
        from .receipts import locked_dump
        from .upgrade import COMMITTED, ROLLBACK_STOP, clear_recovery, settle_failed_recovery
        replay = self.record['phase'] == 'rollback-restore' and not self.record.get('fresh_database')
        if replay:
            require_restore_runtime(self.current)
        if replay and not self.record.get('restored_database_id'):
            # A scheduled backup can advance latest after approval or during an interruption.
            with locked_dump(self.marker, self.record['dump'], self.record['sha256'],
                             backups=backup_directory(self.state, self.current_settings)) as (hold, identity):
                require(json.loads(hold.read_text()) == identity,
                        'rollback dump no longer matches its hold. Restore the reviewed file before retrying.')
                close_ingress(self.state)
        else:
            close_ingress(self.state)
        if not os.path.lexists(self.state / STOP_MARKER):  # An operator's own pause outlives the rollback.
            write_text(self.state / STOP_MARKER, ROLLBACK_STOP)
        os.environ.update(CHRONICLE_OPS_STATE=str(self.state), CHRONICLE_OPS_PROJECT=self.project,
                          CHRONICLE_OPS_BACKUPS=str(backup_directory(self.state, self.current_settings)),
                          COMPOSE_FILE=value(self.current_settings, 'COMPOSE_FILE'))
        steps = (self.restore_database, self.stop_candidate, self.transfer_settings,
                 self.transfer_owner, self.start_previous, self.verify_previous)
        index = ROLLBACK_PHASES.index(self.record['phase'])
        try:
            for position in range(index, len(steps)):
                steps[position]()
                self.save(ROLLBACK_PHASES[position + 1])
        except BaseException:
            settle_failed_recovery(self.state)
            raise
        self.record['owner'] = str(self.previous)
        self.save(COMMITTED)
        open_ingress(self.state)
        (self.state / STOP_MARKER).unlink(missing_ok=True)
        clear_recovery(self.marker)
        self.report_readiness()
        self.report_kept_facts()
        return 0


def announce_discarded_data(backups, dump):
    """A rollback after commit replaces live data with an older dump: say how old, before anything changes."""
    try:
        written = resolve_host_path(backups, dump).stat().st_mtime
    except (OSError, RestoreError) as error:
        warn("rollback.dump-undated", detail="{}: {}".format(dump, error))
        return
    age = time.time() - written
    elapsed = ("{} days and {} hours ago".format(int(age) // 86400, int(age) % 86400 // 3600) if age >= 0
               else "a time later than the clock of this computer")
    ui.show("rollback.replaces", file=dump, backups=str(backups), age=elapsed,
            written=datetime.fromtimestamp(written, timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))


def database_moved(previous, current, project):
    """A manual rollback must observe all protected facts in the current database."""
    from .database_identity import (
        MARKER,
        SYSTEM_ID,
        recorded,
        recorded_previous,
        volume_probe,
    )
    from .env_migration import running_selection
    from .release import compose_release, postgres_major
    from .upgrade import database_volumes
    configs = []
    old = read_env(previous / '.env')
    active_settings = read_env(current / '.env')
    require(compose_project(active_settings) == project and
            state_directory(current, active_settings) == state_directory(previous, old),
            'rollback --from must belong to the active project and state directory')
    for directory, settings in ((previous, old), (current, active_settings)):
        names = running_selection(settings, directory)
        config = compose_release(directory, project, names, 'config', '--format', 'json', capture=True, check=True).stdout
        configs.append(json.loads(config))
    if database_volumes(configs[0]) != database_volumes(configs[1]):
        return True
    # Check the actual data format against the previous binary before any dump replay.
    result = volume_probe(configs[0], '/data/db', 'cat /data/db/PG_VERSION && postgres --version', directory=previous)
    major, _, version_text = result.stdout.strip().partition('\n')
    require(result.returncode == 0 and major.isdigit(), 'cannot verify PostgreSQL major before rollback')
    if int(major) != postgres_major(version_text, configs[0]['services']['postgres']['image']):
        return True
    # A repointed overlay can hide a committed major change. Ignore uncommitted attempts.
    manifest = previous.parent / 'release-manifest.json'
    if not manifest.is_file():
        return False
    version = json.loads(manifest.read_text()).get('release_version')
    require(isinstance(version, str), 'missing previous release version')
    state = state_directory(previous, old)
    active = recorded(state)
    prior = recorded_previous(state, version)
    if prior and prior != active:
        return True
    path = (state / MARKER).with_name(f'committed-from-{version}.json')
    if not os.path.lexists(path):
        return False
    require(path.is_file() and not path.is_symlink(), 'unsafe database transition')
    record = json.loads(path.read_text())
    require(isinstance(record, dict) and all(isinstance(record.get(key), str) and record[key]
            for key in ('project', 'previous', 'owner', 'previous_database_id', 'candidate_database_id'))
            and re.fullmatch(SYSTEM_ID, record['previous_database_id'])
            and re.fullmatch(SYSTEM_ID, record['candidate_database_id']), 'invalid database transition')
    if record['project'] != project or record['candidate_database_id'] != active:
        return False
    require(record.get('candidate_postgres_major', int(major)) == int(major), 'inconsistent database transition')
    return True


def rollback(source, dump, digest, assume_yes=False, *, locked_state=None):
    from .common import holds_operation_lock
    from .reconcile import ENABLED_ENV
    from .release import require_current_owner
    old, current = Path(source).resolve(), Path.cwd().resolve()
    require(old != current, 'rollback.from-is-current', detail=f'--from {old}')
    require((old / 'chronicle_ops/__main__.py').is_file(), 'rollback.from-not-release', previous=str(old),
            detail=f'no chronicle_ops/__main__.py in {old}')
    require((old / '.env').is_file() and not (old / '.env').is_symlink()
            and (old / '.env').stat().st_mode & 0o777 == 0o600, 'rollback.settings-unsafe', file=str(old / '.env'),
            detail=f'chmod 600 {old / ".env"}')
    settings = read_env(old / '.env')
    configured = state_directory(old, settings)
    state = Path(locked_state).resolve() if locked_state is not None else configured
    require(configured == state, 'previous settings no longer point to the locked recovery state directory')
    if locked_state is not None:
        require(holds_operation_lock(state), 'update recovery lost its deployment lock')
    marker = state / UPGRADE_LOCK
    journal = marker / RECOVERY_FILE
    resuming = journal.exists()
    require(locked_state is None or resuming, 'rollback recovery journal disappeared. Preserve the deployment state')
    if resuming:
        pending = json.loads(journal.read_text())
        require(isinstance(pending, dict) and pending.get('phase') in (RECOVERY_PHASE, *ROLLBACK_PHASES),
                'journal is not awaiting rollback')
        require(pending.get('restore_into') != 'previous' and not pending.get('previous_major_restored'),
                MAJOR_ROLLBACK_REFUSAL)
        require(same_path(pending['previous'], old) and same_path(pending['owner'], current),
                'rollback recovery owner differs')
        require_reviewed_dump(pending, dump, digest)
        if pending.get('operation') == ROLLBACK_OPERATION:
            from .upgrade import verification_timeout
            verification_timeout(old)
    else:
        # Taking the lock can create a file or clean up a stale marker in the wrong deployment.
        from .database_identity import require_no_restore
        require_no_restore(state)
        require_current_owner(current, state, compose_project(settings), claim=False)
        require(not database_moved(old, current, compose_project(settings)), MAJOR_ROLLBACK_REFUSAL)
    descriptor = acquire_operation_lock(state) if locked_state is None else None
    try:
        require(resuming == journal.exists(), 'rollback state changed while waiting for the lock. Retry rollback.')
        require(read_env(old / '.env') == settings, 'previous settings changed while waiting for the lock. Retry rollback.')
        if resuming:
            record = json.loads((marker / RECOVERY_FILE).read_text())
            require(record == pending, 'rollback journal changed while waiting for the lock. Retry rollback.')
            if record['phase'] in (RECOVERY_PHASE, 'rollback-restore') and not record.get('fresh_database'):
                require(not database_moved(old, current, compose_project(settings)), MAJOR_ROLLBACK_REFUSAL)
            require(same_path(record['previous'], old) and same_path(record['owner'], current),
                    'rollback.other-journal', detail=f'the recorded change is from {record["previous"]} to {record["owner"]}')
        else:
            require_no_restore(state)
            require(not os.path.lexists(state / RESTORE_LOCK), 'another restore is active or incomplete')
            require(not database_moved(old, current, compose_project(settings)), MAJOR_ROLLBACK_REFUSAL)
            require_current_owner(current, state, compose_project(settings))
            announce_discarded_data(backup_directory(state, settings), dump)
            record = dict(previous=str(old), owner=str(current), phase=ROLLBACK_PHASES[0], operation=ROLLBACK_OPERATION)
        if record['phase'] not in ROLLBACK_PHASES:
            record['phase'] = ROLLBACK_PHASES[0]
        if os.path.lexists(state / RESTORE_LOCK):
            require(record['phase'] == 'rollback-restore', 'unrelated restore lock; preserve it for review')
        record.update(dump=dump, sha256=digest)
        operation = Rollback(old, current, state, record, assume_yes)
        if resuming:
            write_json(marker / RECOVERY_FILE, record)
        else:
            approved = operation.approve()
            publish_journal(marker, {RECOVERY_FILE: json_text(record)}, dump=dump, digest=digest, approved=approved,
                            backups=backup_directory(state, settings))
        os.environ.setdefault(ENABLED_ENV, value(settings, ENABLED_ENV, 'true'))
        return operation.execute()
    finally:
        release_operation_lock(descriptor)
