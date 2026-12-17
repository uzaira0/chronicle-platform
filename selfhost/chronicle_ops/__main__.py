"""Entry point for the installed selfhost package."""

import argparse
from gettext import gettext as _
import os
import signal
import sys
import time

from .common import Interrupted, interrupted
from .dump import canonical_digest
from .receipts import finish_operation, record_operation, write_operation_receipt, write_text
from .restore import Restore
from .startup import DEFAULT_STARTUP_TIMEOUT_SECONDS


class OperatorParser(argparse.ArgumentParser):
    """argparse uses this same class to construct every subcommand."""

    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)


def argument_parser():
    parser = OperatorParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("keys").add_argument("action", choices=("restore-from-backup",))
    replacement = commands.add_parser("replacement").add_subparsers(dest="action", required=True)
    for action in ("prepare", "seal", "restore", "offline"):
        step = replacement.add_parser(action)
        step.add_argument("project")
        step.add_argument("source")
        if action != "prepare":
            step.add_argument("target")
        if action in ("restore", "offline"):
            step.add_argument("manifest", type=canonical_digest)
    restore = commands.add_parser("restore")
    restore.add_argument("--yes", action="store_true")
    restore.add_argument("--no-start", action="store_true")
    restore.add_argument("--recover", action="store_true")
    restore.add_argument("--replace-database", action="store_true")
    restore.add_argument("--target-project")
    restore.add_argument("--target-system-id", metavar="ID|empty")
    restore.add_argument("--target-keyring-sha256", type=canonical_digest)
    restore.add_argument("--abandon-reservation", action="store_true")
    restore.add_argument("--supersede-sha256", type=canonical_digest)
    restore.add_argument("--trusted-sha256", default=None, type=canonical_digest)
    restore.add_argument("dump", nargs="?", default="")
    child = commands.add_parser("rollback")
    child.add_argument("--from", dest="source", required=True)
    child.add_argument("--trusted-sha256", required=True, type=canonical_digest)
    child.add_argument("--yes", action="store_true")
    child.add_argument("dump")
    verify = commands.add_parser("verify")
    verify.add_argument("--dashboard-password", action="store_true")
    for command in ("record-operation", "write-operation-receipt"):
        child = commands.add_parser(command)
        child.add_argument("operation")
        child.add_argument("outcome")
        child.add_argument("category", nargs="?", default="none")
        if command == "write-operation-receipt":
            child.add_argument("duration", nargs="?", default="0", type=int)
    child = commands.add_parser("reconcile")
    child.add_argument("action", nargs="?", choices=("install", "uninstall", "stop", "resume", "preflight", "host", "lock-path", "check", "check-start", "stopped"), default="install")
    commands.add_parser("owner-check")
    commands.add_parser("install-command")
    storage = commands.add_parser("storage").add_subparsers(dest="action")
    storage.add_parser("setup")
    storage.add_parser("check").add_argument("--doctor", action="store_true")
    storage.add_parser("recover")
    storage.add_parser("cleanup").add_argument("--backups", action="store_true")
    for name in ("probe", "move"):
        target = storage.add_parser(name)
        target.add_argument("kind", choices=("database", "backups"))
        target.add_argument("directory")
    commands.add_parser("partitions").add_argument("action", choices=("status", "repair"))
    passwords = commands.add_parser("passwords").add_subparsers(dest="action", required=True)
    passwords.add_parser("setup")
    passwords.add_parser("check").add_argument("number", choices=("1", "2"))
    passwords.add_parser("replace").add_argument("number", choices=("1",))
    passwords.add_parser("restore").add_argument("number", choices=("1",))
    child = commands.add_parser("uninstall-volumes")
    child.add_argument("project")
    child = commands.add_parser("database-identity")
    child.add_argument("action", choices=("setup", "setup-keyring", "check", "reserve", "initialize", "backup",
                                          "rotate", "keyring", "disk", "prepared", "start-pinned"))
    child = commands.add_parser("enroll-database")
    child.add_argument("identifier")
    commands.add_parser("setup-env")
    commands.add_parser("setup-storage")
    child = commands.add_parser("host-memory")
    child.add_argument("action", choices=("check", "monitoring-default", "logging", "ceilings"))
    child = commands.add_parser("record-source-images")
    child.add_argument("--backend-image", required=True)
    child.add_argument("--frontend-image", required=True)
    child.add_argument("--caddy-image", required=True)
    child = commands.add_parser("update")
    child.add_argument("--check", action="store_true")
    child.add_argument("--recover-slh-key", nargs=2, metavar=("ABSOLUTE_PEM", "TRUSTED_SHA256"),
                       help="use an independently authenticated replacement SLH-DSA key for this version")
    child.add_argument("--apply-from", help=argparse.SUPPRESS)
    child.add_argument("version", nargs="?", type=lambda text: text.removeprefix("v"))
    child = commands.add_parser("cleanup")
    child.add_argument("--releases-dir", required=True)
    child.add_argument("--apply", action="store_true")
    child = commands.add_parser("storage-check")
    commands.add_parser("update-reserve")
    child = commands.add_parser("public-check")
    child = commands.add_parser("backup-storage")
    commands.add_parser("database-storage")
    commands.add_parser("backup-footprint")
    commands.add_parser("database-privileges")
    child = commands.add_parser("certificates")
    child.add_argument("action", choices=("digest", "compare", "record"))
    child = commands.add_parser("compose-services")
    child.add_argument("role", choices=("core", "monitoring"))
    child = commands.add_parser("start-core")
    child.add_argument("--initialize", action="store_true")
    child.add_argument("--force-recreate", action="store_true")
    child.add_argument("--renew-anon-volumes", action="store_true")
    child.add_argument("--no-recreate", action="store_true")
    child.add_argument("services", nargs="+")
    child = commands.add_parser("start-monitoring")
    # ./chronicle passes the options it gave Compose for the core services. A forced recreation
    # always renews the anonymous volumes (common.FORCED_RECREATION), with or without the second option.
    child.add_argument("--force-recreate", action="store_true")
    child.add_argument("--renew-anon-volumes", action="store_true")
    child.add_argument("--no-recreate", action="store_true")
    child.add_argument("--no-deps", action="store_true")
    commands.add_parser("monitoring-health")
    commands.add_parser("config-drift")
    child = commands.add_parser("alerts")
    child.add_argument("--syslog", action="store_true")
    child = commands.add_parser("host-versions")
    child.add_argument("--show", action="store_true", help="show the rows to the operator instead of printing them")
    child = commands.add_parser("host-architecture")
    child.add_argument("--show", choices=("setup", "check", "up"), help="show the problem as this command does")
    child = commands.add_parser("operation-lock")
    child.add_argument("--state")
    child.add_argument("--nonblocking", action="store_true")
    child.add_argument("args", nargs=argparse.REMAINDER)
    return parser


def run_operation_lock(options):
    from .common import acquire_operation_lock, LOCK_FD_ENV
    from .envfile import read_env, value
    from .common import require
    from pathlib import Path
    # Read only the state location to bootstrap locking; the child reloads settings under it.
    state = options.state
    if state is None:
        path = Path.cwd() / ".env"
        require(path.is_file() and not path.is_symlink(), ".env must be a regular file")
        require(path.stat().st_mode & 0o777 == 0o600, ".env must have mode 0600")
        state = value(read_env(path), "CHRONICLE_STATE_DIR", ".") or "."
    command = options.args[1:] if options.args[:1] == ["--"] else options.args
    require(command, "operation-lock requires a command")
    try:
        acquire_operation_lock(state, blocking=not options.nonblocking)
    except BlockingIOError:
        return 0
    os.environ["CHRONICLE_OPS_STATE"] = str(Path(state).resolve())
    os.set_inheritable(int(os.environ[LOCK_FD_ENV]), True)
    os.execvp(command[0], command)


def run_verify(options):
    from .verify import verify
    from .common import acquire_operation_lock, release_operation_lock
    status = 1
    started = time.monotonic()
    descriptor = None
    try:
        descriptor = acquire_operation_lock(os.environ["CHRONICLE_OPS_STATE"])
        status = verify(["--dashboard-password"] if options.dashboard_password else [])
        if status == 0 and descriptor is not None:
            from .reconcile import complete_recovery
            complete_recovery()
    except Interrupted as error:
        status = error.status
    finally:
        release_operation_lock(descriptor)
        finish_operation("verify", status, "verification_failed", started)
    return status


def run_reconcile(options):
    from .reconcile import install, preflight, check_mutations, STOP_MARKER
    from .common import OPERATION_LOCK
    from pathlib import Path
    state = Path(os.environ["CHRONICLE_OPS_STATE"])
    if options.action == "stopped":
        return 0 if (state / STOP_MARKER).exists() else 1
    if options.action == "lock-path":
        print(state / OPERATION_LOCK)
    elif options.action in ("check", "check-start"):
        check_mutations(state, Path.cwd(), allow_forward=options.action == "check-start")
    elif options.action == "preflight":
        preflight()
    elif options.action == "host":
        # Doctor's row: why an enabled schedule cannot run here, or nothing.
        from .reconcile import SCHEDULE_PENDING, is_enabled, unavailable
        reason = is_enabled() and unavailable()
        if not reason and is_enabled() and (state / SCHEDULE_PENDING).is_file():
            reason = "the last update or rollback could not write the operator crontab, so the schedule may still start the previous release"
        if reason:
            print(reason)
    elif options.action == "install":
        # Only setup reaches this action (the CLI accepts stop|uninstall) and it may precede the first
        # start; update installs after a verified start through reconcile.install directly.
        install(Path.cwd() / "chronicle", state, os.environ["CHRONICLE_OPS_PROJECT"], before_first_start=True)
    elif options.action == "uninstall":
        from .reconcile import uninstall
        uninstall(state, os.environ["CHRONICLE_OPS_PROJECT"])
    elif options.action == "stop":
        write_text(state / STOP_MARKER, "")
    else:
        (state / STOP_MARKER).unlink(missing_ok=True)
        # A host that gained cron since setup (or since a skipped install), or whose crontab an
        # update or rollback could not write (SCHEDULE_PENDING), gets its schedule here.
        from .reconcile import SCHEDULE_PENDING, is_enabled, unavailable
        pending = state / SCHEDULE_PENDING
        if is_enabled() and (pending.exists() or not (state / "reconcile.sh").exists()) and not unavailable():
            install(Path.cwd() / "chronicle", state, os.environ["CHRONICLE_OPS_PROJECT"])
            pending.unlink(missing_ok=True)
    return 0


def run_certificates(options):
    from .release import certificate_digest, certificates_changed, record_applied_certificates
    state = os.environ["CHRONICLE_OPS_STATE"]
    if options.action == "digest":
        print(certificate_digest(state))
    elif options.action == "compare":
        print("changed" if certificates_changed(state, sys.stdin.read()) else "unchanged")
    else:
        record_applied_certificates(state, sys.stdin.read().rstrip("\n"))
    return 0


def run_services(options):
    """The launcher's view of services.py: one classification for bash and Python."""
    from .common import FORCED_RECREATION, compose, warn
    from .services import environment_monitoring, environment_roles, monitoring_health, start_monitoring
    import subprocess
    if options.command == "start-core":
        from .database_identity import command
        from .services import start_split
        from .startup import StartupBudget
        recreate = FORCED_RECREATION if options.force_recreate else (("--no-recreate",) if options.no_recreate else ())
        state = os.environ["CHRONICLE_OPS_STATE"]
        budget = StartupBudget.for_launcher()
        try:
            with budget.stage("PostgreSQL"):
                command(state, "start-pinned")
                if options.initialize:
                    command(state, "initialize")
            start_split(compose, options.services, [], str(budget.limit), ("--no-deps", *recreate),
                        verify_started=lambda: command(state, "backup"), budget=budget)
        except subprocess.SubprocessError as error:
            raise ValueError(f"core service startup failed ({error})") from None
        return 0
    if options.command == "monitoring-health":
        for service, state in monitoring_health():
            print(service + "\t" + state)
        return 0
    try:
        if options.command == "compose-services" and options.role == "monitoring":
            core, monitoring = [], environment_monitoring()  # No Compose call when the overlay is off.
        else:
            core, monitoring = environment_roles()
    except (OSError, subprocess.SubprocessError) as error:
        if options.command == "start-monitoring":
            warn(f"could not resolve the monitoring services ({error}); run ./chronicle doctor")
            return 0
        raise ValueError(f"could not resolve the Compose service list: {error}") from None
    if options.command == "compose-services":
        print("\n".join(core if options.role == "core" else monitoring))
        return 0
    start_monitoring(compose, monitoring, [*(FORCED_RECREATION if options.force_recreate else ()),
                                           *(("--no-recreate",) if options.no_recreate else ()),
                                           *(("--no-deps",) if options.no_deps else ())])
    return 0


def run_settings_command(options):
    if options.command == "owner-check":
        import subprocess
        from pathlib import Path

        from .release import require_current_owner
        try:
            require_current_owner(Path.cwd(), os.environ["CHRONICLE_OPS_STATE"], os.environ["CHRONICLE_OPS_PROJECT"])
        except subprocess.SubprocessError:
            raise ValueError("Could not check which release runs the study. Check Docker Compose.") from None
    elif options.command == "install-command":
        from .path_command import install_command
        from pathlib import Path
        return install_command(os.environ["CHRONICLE_OPS_STATE"], Path.cwd(), os.environ["CHRONICLE_OPS_PROJECT"])
    elif options.command == "enroll-database":
        from pathlib import Path
        from .database_identity import MARKER, config_json, read_identity, running_cluster
        from .receipts import durable_replace
        state = Path(os.environ["CHRONICLE_OPS_STATE"])
        evidence = state / ".chronicle-legacy-source" / "original-id"
        consumed = evidence.with_name("enrolled")
        # A missing system-id inside an existing identity directory is never a legacy upgrade.
        if (os.path.lexists((state / MARKER).parent) or os.path.lexists(consumed)
                or read_identity(evidence) != options.identifier):
            raise ValueError("No unused pre-upgrade source identity. Preserve backups and follow docs/BACKUP-RESTORE.md.")
        running_cluster(state, config_json(), target=options.identifier)
        durable_replace(evidence, consumed)
    elif options.command == "uninstall-volumes":
        from .database_identity import uninstall_volumes
        uninstall_volumes(os.environ["CHRONICLE_OPS_STATE"], options.project)
    elif options.command == "database-identity":
        from .database_identity import command as database_identity_command
        from .startup import StartupBudget
        if "CHRONICLE_OPS_STARTUP_STARTED" in os.environ:
            with StartupBudget.for_launcher().stage("PostgreSQL"):
                database_identity_command(os.environ["CHRONICLE_OPS_STATE"], options.action)
        else:
            database_identity_command(os.environ["CHRONICLE_OPS_STATE"], options.action)
    elif options.command == "record-source-images":
        from .release import record_source_images
        record_source_images({"BACKEND_IMAGE": options.backend_image,
                              "SELFHOST_FRONTEND_IMAGE": options.frontend_image,
                              "CADDY_IMAGE": options.caddy_image})
    elif options.command == "reconcile":
        return run_reconcile(options)
    elif options.command == "cleanup":
        from .release import cleanup_releases
        from .common import acquire_operation_lock, release_operation_lock
        descriptor = acquire_operation_lock(os.environ["CHRONICLE_OPS_STATE"])
        try:
            cleanup_releases(options.releases_dir, os.environ["CHRONICLE_OPS_STATE"], options.apply)
        finally:
            release_operation_lock(descriptor)
    elif options.command == "storage-check":
        from .common import require_storage
        from .release import free_disk_floor
        require_storage(os.environ["CHRONICLE_OPS_STATE"], os.environ["CHRONICLE_OPS_PROJECT"], free_disk_floor({}))
    elif options.command == "public-check":
        from .verify import verify_public_origin
        from .envfile import read_env, value
        from pathlib import Path
        settings = read_env(Path.cwd() / ".env")
        return verify_public_origin(value(settings, "CHRONICLE_PUBLIC_BASE_URL") or "https://" + value(settings, "DOMAIN"))
    elif options.command == "setup-storage":
        from .setup_env import confirm_storage_encryption
        confirm_storage_encryption()
    elif options.command == "backup-storage":
        from .verify import STORAGE_ENCRYPTION_WAIVER, verify_backup_storage
        from .envfile import read_env, value
        from pathlib import Path
        return verify_backup_storage(os.environ["CHRONICLE_OPS_BACKUPS"],
                                     value(read_env(Path.cwd() / ".env"), STORAGE_ENCRYPTION_WAIVER))
    elif options.command == "database-storage":
        from .verify import STORAGE_ENCRYPTION_WAIVER, verify_database_storage
        from .envfile import read_env, value
        from pathlib import Path
        return verify_database_storage(os.environ["CHRONICLE_OPS_PROJECT"],
                                       value(read_env(Path.cwd() / ".env"), STORAGE_ENCRYPTION_WAIVER))
    elif options.command == "backup-footprint":
        from .envfile import read_env
        from .verify import show_backup_footprint
        from pathlib import Path
        return show_backup_footprint(read_env(Path.cwd() / ".env"), os.environ["CHRONICLE_OPS_BACKUPS"])
    elif options.command == "database-privileges":
        from .verify import verify_database_privileges
        status, message = verify_database_privileges()
        print(message)
        return status
    elif options.command == "certificates":
        return run_certificates(options)
    elif options.command == "update-reserve":
        from .verify import update_reserve
        return update_reserve()
    elif options.command == "host-versions":
        from .host_versions import check
        return check(options.show)
    elif options.command == "host-architecture":
        from .host_versions import architecture_check
        return architecture_check(options.show)
    elif options.command == "alerts":
        from .alerts import command
        return command(options.syslog)
    elif options.command == "config-drift":
        from .services import config_drift_row
        print("\x1f".join(config_drift_row()))
        return 0
    elif options.command in ("compose-services", "start-core", "start-monitoring", "monitoring-health"):
        return run_services(options)
    elif options.command == "record-operation":
        record_operation(options.operation, options.outcome, options.category)
    else:
        write_operation_receipt(options.operation, options.outcome, options.category, options.duration)
    return 0


def run_partitions(repair):
    import subprocess

    from . import database_identity, partitions, ui
    from .common import holds_operation_lock, require

    state = os.environ["CHRONICLE_OPS_STATE"]
    require(not repair or holds_operation_lock(state), "Use chronicle partitions repair to lock the installation.")
    require((database_identity.recorded(state) or "").isdigit(), "Start the enrolled database first.")
    try:
        container = database_identity.postgres_container()
        database_identity.running_cluster(state, database_identity.config_json(), pin=container)
        report = partitions.maintain(container, repair=repair)
    except subprocess.SubprocessError:
        raise ValueError("Could not check weekly storage. Check the database service and run chronicle doctor.") from None
    alarms = report["alarms"]
    ui.show("partitions.alarm" if alarms else "partitions.ok", count=report["backlog"],
            repaired=len(report["repaired"]), detail=", ".join(alarms))
    if report["studies"]:
        columns = ("key", "weeks", "missing", "future", "unsafe")
        ui.table(("Study", "Weeks", "Missing", "Future", "Unsafe"),
                 [[str(study[key]) for key in columns] for study in report["studies"]])
    return int(bool(alarms))


def main(args=None):
    options = argument_parser().parse_args(args)
    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, interrupted)
    if options.command == "storage":
        from .storage import main as storage
        if options.action in ("setup", "move", "cleanup") and not (
                sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()):
            raise ValueError("Use an interactive terminal to change storage.")
        if options.action in ("probe", "move"):
            return storage([options.action, options.kind, options.directory])
        if options.action == "check" and options.doctor:
            return storage(["check", "--doctor"])
        if options.action == "cleanup" and options.backups:
            return storage(["cleanup", "--backups"])
        return storage([options.action] if options.action else [])
    if options.command == "partitions":
        return run_partitions(options.action == "repair")
    if options.command == "keys":
        from . import key_recovery
        return key_recovery.restore()
    if options.command == "replacement":
        from . import replacement
        return replacement.run(options)
    if options.command == "passwords":
        from .backup_setup import main as passwords
        return passwords(["setup"] if options.action == "setup" else [options.action, options.number])
    if options.command == "operation-lock":
        return run_operation_lock(options)
    if options.command == "setup-env":
        from .setup_env import write_setup_environment
        write_setup_environment()
        return 0
    if options.command == "host-memory":
        from .host_memory import host_memory
        return host_memory(options.action)
    if options.command == "restore":
        if options.replace_database and (options.recover or not options.trusted_sha256 or
                                         not options.target_project or not options.target_system_id):
            raise ValueError("--replace-database requires --trusted-sha256, --target-project and --target-system-id "
                             "and cannot be combined with --recover")
        if not options.replace_database and (options.target_project is not None or options.target_system_id is not None or
                                             options.target_keyring_sha256 or options.abandon_reservation or options.supersede_sha256):
            raise ValueError("target confirmation, --abandon-reservation and --supersede-sha256 require --replace-database")
        if options.supersede_sha256 and options.abandon_reservation:
            raise ValueError("--abandon-reservation cannot change the reviewed dump")
        if options.recover and (options.dump or options.trusted_sha256):
            raise ValueError(_("restore --recover resumes the committed database; do not supply a dump or digest"))
        return Restore(os.environ["CHRONICLE_OPS_STATE"], os.environ["CHRONICLE_OPS_BACKUPS"],
                       options.dump, options.trusted_sha256 or "",
                       os.environ.get("RESTORE_START_WAIT_TIMEOUT_SECONDS", os.environ.get("START_WAIT_TIMEOUT_SECONDS", DEFAULT_STARTUP_TIMEOUT_SECONDS)),
                       options.no_start, options.yes, replace_database=options.replace_database,
                       target_project=options.target_project, target_system_id=options.target_system_id,
                       target_keyring_sha256=options.target_keyring_sha256,
                       abandon_reservation=options.abandon_reservation,
                       supersede_sha256=options.supersede_sha256).execute(recover=options.recover)
    if options.command == "rollback":
        from .restore import rollback
        return rollback(options.source, options.dump, options.trusted_sha256 or "", options.yes)
    if options.command == "update":
        from .update import apply_candidate, update
        if options.recover_slh_key and (not options.version or options.check or options.apply_from):
            raise ValueError("--recover-slh-key requires an explicit version and a normal update")
        if options.apply_from:
            return apply_candidate(options.apply_from)
        return update(options.check, options.version, options.recover_slh_key)
    if options.command == "verify":
        return run_verify(options)
    return run_settings_command(options)


def run_cli(args=None):
    args = sys.argv[1:] if args is None else args
    # Doctor's JSON contract uses the probe's technical error, including the recovery command.
    # Pass this internal option before the command to retain the original stderr format.
    diagnostic_errors = bool(args and args[0] == "--diagnostic-errors")
    if diagnostic_errors:
        args = args[1:]
    from .ui import OperatorError, render, report_error
    try:
        return main(args)
    except (OSError, ValueError) as error:
        if diagnostic_errors:
            detail = error.fields.get("detail") if isinstance(error, OperatorError) else None
            print("error: " + str(detail or error), file=sys.stderr)
        else:
            report_error(error)
        return 1
    except Interrupted as error:
        if diagnostic_errors:
            print("error: " + str(error), file=sys.stderr)
        else:
            render("general.interrupted", sys.stderr, detail=str(error))
        return error.status


if __name__ == "__main__":
    sys.exit(run_cli())
