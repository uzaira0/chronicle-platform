#!/usr/bin/env python3
"""Restore the scheduled dump into a reserved scratch database before publication."""

import fcntl
import gzip
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

SCRATCH = "chronicle_restore_selfcheck_" + os.urandom(12).hex()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from chronicle_ops.dump import (
    APPLICATION_TABLE_POLICIES,
    backup_scratch_bytes,
    CATALOG_GATE_SQL,
    DUMP_EXCLUDE_OPTIONS,
    RESTORE_EXTENSIONS_SQL,
    backup_marker,
    publish_backup,
    retention_time,
    scheduled_backup_pattern,
    validate_dump,
    verified_backup,
)

MANIFEST_SQL = """
SELECT json_build_object(
  'database_bytes', pg_database_size(current_database()),
  'version', coalesce((SELECT max(version) FROM public.flyway_schema_history), ''),
  'extensions', (SELECT json_agg(extname ORDER BY extname) FROM pg_extension),
  'tables', (SELECT coalesce(json_agg(c.relname ORDER BY c.relname), '[]'::json)
             FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')))
"""


def row_counts_sql(tables):
    # Use restore's reviewed table inventory, counting only tables present in this schema version.
    counts = " UNION ALL ".join(f"SELECT '{table}' AS name, count(*) AS rows FROM {table}"
                                for table in APPLICATION_TABLE_POLICIES if table.removeprefix("public.") in tables)
    # A parallel count over a pg_tde table segfaults the backend; compose turns parallelism off, an override must not.
    return ("SET max_parallel_workers_per_gather = 0;\n"
            "SELECT coalesce(json_object_agg(name, rows), '{}'::json) FROM (" + counts + ") counts;"
            if counts else "SELECT '{}'::json;")


def psql(database, sql, capture=True, timeout=None):
    result = subprocess.run(
        ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-d", database],
        input=sql, text=True, check=True, timeout=timeout,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
    )
    return result.stdout.strip() if capture else ""


def read_sql(sql):
    # Disconnecting with an open transaction counts as a rollback in pg_stat_database.
    # ON_ERROR_STOP prevents COMMIT after an error, including a failed COPY.
    return f"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n{sql.rstrip().removesuffix(';')};\nCOMMIT;"


def read(database, sql):
    return psql(database, read_sql(sql))


def drop_scratch(guard):
    # DROP DATABASE waits for a forced checkpoint, which can exceed 15 seconds on busy disks.
    psql("postgres", guard + f"DROP DATABASE {SCRATCH};", False, timeout=120)


def verification_lock(directory):
    descriptor = os.open(directory / ".backup-verification.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    return descriptor


def remove_fragments(directory, database, current=None):
    # Interrupted dumps and their release-stamp copies can both hold full data.
    fragments = [scheduled_backup_pattern(database, "last", suffix) for suffix in
                 (".sql.gz.partial", ".sql.gz.release.partial", ".sql.gz.partial.release.partial")]
    for abandoned in directory.iterdir():
        if abandoned != current and any(pattern.fullmatch(abandoned.name) for pattern in fragments):
            abandoned.unlink()


def prune_database(root, database, suffix, now, elapsed, limits, current):
    # A failed tier update must leave the previously advertised links usable.
    tiers = ("last", "daily", "weekly", "monthly")
    protected = [current]
    for tier in tiers:
        try:
            protected.append((root / tier / f"{database}-latest{suffix}").stat())
        except FileNotFoundError:
            pass
    for tier, unit, limit in zip(tiers, (60, 86400, 86400, 86400), limits):
        if limit == "all":
            continue
        # find -mtime/-mmin +N expired after N+1 whole units. Use the checked
        # sample even if the host clock changes while validating the previous dump.
        required = (int(limit) + 1) * unit
        if 0 <= elapsed < required:
            continue
        cutoff = now - required
        owned = scheduled_backup_pattern(database, tier, suffix)
        for path in (root / tier).iterdir():
            if not owned.fullmatch(path.name):
                continue
            try:
                entry = path.lstat()
                if (stat.S_ISREG(entry.st_mode) and entry.st_mtime <= cutoff
                        and not any(os.path.samestat(entry, copy) for copy in protected)):
                    path.unlink()
                    print(f"Pruned expired {tier} backup {path}", file=sys.stderr)
            except FileNotFoundError:
                continue
            except OSError as error:
                print(f"Could not prune {path}: {error}", file=sys.stderr)


def reset_stage(root):
    stage = root / ".backup-stage"
    last = stage / "last"
    for directory in (stage, last):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("unsafe backup staging directory")
    # A kill between linking a dump and moving its marker leaves the unpublished link in last/.
    for marker in last.glob("*-verified.json"):
        if marker.is_symlink():
            raise ValueError("unsafe staged backup marker")
        database = marker.name.removesuffix("-verified.json")
        name = json.loads(marker.read_text())["file"]
        if not scheduled_backup_pattern(database, "last").fullmatch(name):
            raise ValueError("invalid staged backup filename")
        staged, final = last / name, root / "last" / name
        if not staged.is_symlink() and not final.is_symlink() and final.is_file() and staged.exists() and staged.samefile(final):
            published = backup_marker(root, database)
            if not published.exists() or json.loads(published.read_text())["file"] != name:
                final.unlink()
    for path in last.iterdir():
        if path.name.endswith(("-verified.json", "-verified.json.partial", ".sql.gz", ".sql.gz.partial",
                               ".sql.gz.release.partial", ".sql.gz.partial.release.partial")):
            path.unlink()
    return last


def apply_retention(filenames):
    from chronicle_ops.receipts import durable_replace
    # Check the whole run before changing even the first database's history.
    root = Path(os.environ["BACKUP_DIR"])
    stage = root / ".backup-stage"
    expected = os.environ["CHRONICLE_EXPECTED_POSTGRES_ID"]
    databases = os.environ["POSTGRES_DBS"].split()
    if not databases or len(databases) != len(filenames) or not re.fullmatch("[1-9][0-9]{0,19}", expected):
        raise ValueError("incomplete backup run or missing PostgreSQL cluster identity")
    dumps = {}
    for database, filename in zip(databases, filenames):
        backup = verified_backup(stage, database, "", require_fresh=False, expected_system_identifier=expected)
        final = root / "last" / backup.path.name
        if final != Path(filename) or os.path.lexists(final) or backup.path.is_symlink():
            raise ValueError(f"verified backup for {database} does not belong to this run")
        dumps[database] = final
    # If even the last link fails, every marker is still staged and cleanup can undo all links.
    for final in dumps.values():
        os.link(stage / "last" / final.name, final)
    for database, final in dumps.items():
        durable_replace(backup_marker(stage, database), backup_marker(root, database))
        (stage / "last" / final.name).unlink()
    for database in databases:
        remove_fragments(root / "last", database)
    sample = retention_time(root, new_dumps=set(dumps.values()))
    if sample:
        now, elapsed, _ = sample
        limits = [os.environ[name] for name in ("KEEP_MINS", "KEEP_DAYS", "KEEP_WEEKS", "KEEP_MONTHS")]
        for database, path in dumps.items():
            prune_database(root, database, os.environ["BACKUP_SUFFIX"], now, elapsed, limits, path.stat())
        print(*sample)


def prepare_backup():
    from chronicle_ops.release import free_disk_floor
    root = Path(os.environ["BACKUP_DIR"])
    floor = int(free_disk_floor({}))
    disk = os.statvfs(root)
    free = disk.f_bavail * disk.f_frsize
    if free < floor * 1024 ** 3:
        message = (f"{root} has {free} bytes free, under MIN_FREE_DISK_GIB={floor} GiB; "
                   "increase backup capacity or free unrelated space before retrying")
        identity = os.environ.get("CHRONICLE_POSTGRES_ID_FILE")
        if identity:
            holds = sorted(p.name for p in Path(identity).parent.glob(".chronicle-*.lock.dump"))
            if holds:
                message += f". Outstanding holds: {', '.join(holds)}. Run ./chronicle verify to clear orphan holds."
        raise RuntimeError(message)


def publisher_start(pid):
    """Check the original backup.sh process, including PID reuse and zombies."""
    if type(pid) is not int or pid <= 1:
        raise ValueError("invalid publisher PID")
    if sys.platform == "darwin":  # Native operator test runs have no procfs.
        output = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "state=", "-o", "lstart="],
                                check=True, capture_output=True, text=True, timeout=3).stdout
        state, start = output.strip().split(None, 1)
    else:
        # Linux stat fields 3 (state) and 22 (start ticks). The parenthesized
        # command name may itself include spaces or closing parentheses.
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2].split()
        if len(fields) < 20 or not fields[19].isdigit():
            raise ValueError("invalid publisher process status")
        state, start = fields[0], fields[19]
    if state[0] not in "RSDI":
        raise ValueError("startup publisher is no longer running")
    return start


def first_running(database, identity):
    """A failed, killed or later scheduled run must never attest startup progress."""
    success = os.environ["BACKUP_SUCCESS_MARKER"]
    if (Path(success + ".first").read_text() != f"{database}\n{identity}\n"
            or Path(os.environ["CHRONICLE_POSTGRES_ID_FILE"]).read_text().strip() != identity):
        return False
    publisher_lock = ".backup.lock"
    if os.environ.get("CHRONICLE_BACKUP_ENGINE") == "restic":
        # The replacement cluster starts with an empty repository. Any receipt,
        # including a stale or damaged one, must go through ordinary verification.
        try:
            (Path(os.environ["BACKUP_DIR"]) / ".chronicle-restic-verified.json").lstat()
        except FileNotFoundError:
            pass
        else:
            return False
        publisher_lock = ".selfcheck.lock"
    return publisher_running(publisher_lock) and not os.path.lexists(success)


def publisher_running(publisher_lock, previous=None):
    publisher = Path(os.environ["BACKUP_SUCCESS_MARKER"] + ".publisher")
    stamp = publisher.read_text()
    pid, start, *prior = json.loads(stamp)
    if prior != ([] if previous is None else [previous]):
        return False
    with (Path(os.environ["BACKUP_DIR"]) / publisher_lock).open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return publisher_start(pid) == start and publisher.read_text() == stamp
        return False


def dump_snapshot(database, dump_file, options):
    # Keep the exporting transaction alive until pg_dump has consumed this exact snapshot.
    environment = os.environ.copy()
    environment["PGOPTIONS"] = environment.get("PGOPTIONS", "") + " -c idle_in_transaction_session_timeout=0"
    owner = subprocess.Popen(
        ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-d", database],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=environment,
    )
    assert owner.stdin is not None and owner.stdout is not None
    try:
        owner.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n")
        identifier = "system_identifier::text"
        if "POSTGRES_DBS" in environment:
            identifier = """CASE WHEN pg_catalog.to_regclass('public.chronicle_storage_history') IS NOT NULL
                OR pg_catalog.to_regclass('public.streams') IS NOT NULL
                THEN 'restic-required' ELSE system_identifier::text END"""
        owner.stdin.write(f"SELECT {identifier}, pg_catalog.inet_server_addr() FROM pg_catalog.pg_control_system();\n")
        owner.stdin.flush()
        actual, _, address = owner.stdout.readline().strip().partition("|")
        if actual == "restic-required":
            raise RuntimeError("PG19 storage requires encrypted restic backups. Run ./chronicle passwords setup.")
        if not re.fullmatch("[1-9][0-9]{0,19}", actual) or actual != environment.get("CHRONICLE_EXPECTED_POSTGRES_ID", actual):
            raise RuntimeError("PostgreSQL cluster identity mismatch before snapshot")
        if address:
            # Keep PGHOST for TLS verification, but attach pg_dump to the exporter's address.
            environment["PGHOSTADDR"] = address
        if "POSTGRES_DBS" in environment:
            prepare_backup()
        owner.stdin.write(CATALOG_GATE_SQL + "\nSELECT pg_export_snapshot();\n" + MANIFEST_SQL + ";\n")
        owner.stdin.flush()
        snapshot = owner.stdout.readline().strip()
        if not re.fullmatch(r"[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+", snapshot):
            raise RuntimeError("source snapshot unavailable")
        if environment.get("BACKUP_ON_START") == "TRUE" and "POSTGRES_DBS" in environment:
            # Advertise progress only after the exporter has verified its own cluster.
            Path(environment["BACKUP_SUCCESS_MARKER"] + ".first").write_text(f"{database}\n{actual}\n")
        manifest = json.loads(owner.stdout.readline())
        manifest["system_identifier"] = actual
        owner.stdin.write(row_counts_sql(manifest["tables"]) + "\n")
        owner.stdin.flush()
        manifest["row_counts"] = json.loads(owner.stdout.readline())
        command = ["pg_dump", "-d", database, *options, *DUMP_EXCLUDE_OPTIONS, "--snapshot=" + snapshot]
        # Keep pg_dump's existing output/options, including its compression and table AMs.
        with open(dump_file, "xb") as output:
            subprocess.run(command, stdout=output, check=True, env=environment)
            output.flush()
            os.fsync(output.fileno())
        owner.stdin.write("COMMIT;\n\\q\n")
        owner.stdin.flush()
        owner.stdin.close()
        if owner.wait() != 0:
            raise RuntimeError("source snapshot failed")
        return manifest
    finally:
        if owner.poll() is None:
            owner.terminate()
        owner.wait()
        owner.stdout.close()
        if not owner.stdin.closed:
            owner.stdin.close()


def check_dump(database, dump_file, source):
    with scratch_database(database, source, validate_dump(dump_file)) as guard:
        restore_scratch(dump_file, source, guard)


@contextmanager
def scratch_database(database, source, size, *, ownership_record=None):
    # Every psql invocation opens a fresh connection. ON_ERROR_STOP must reject a
    # replacement cluster in that same session before any SQL or dump replay.
    identity = source["system_identifier"]
    if not re.fullmatch("[1-9][0-9]{0,19}", identity):
        raise ValueError("invalid PostgreSQL system identifier")
    guard = f"""DO $$ BEGIN
IF (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) IS DISTINCT FROM '{identity}'
THEN RAISE EXCEPTION 'PostgreSQL cluster identity mismatch'; END IF; END $$;
"""

    # PostgreSQL has no free-space SQL API; server-side df measures its volume, not the sidecar.
    try:
        disk = psql(database, guard + """
CREATE TEMP TABLE backup_selfcheck_disk (line text);
COPY backup_selfcheck_disk FROM PROGRAM 'df -Pk -- "$PGDATA"';
SELECT line FROM backup_selfcheck_disk;
""")
        available = int(disk.splitlines()[-1].split()[3]) * 1024
        needed = backup_scratch_bytes(source["database_bytes"], size)
        if ownership_record is not None:
            # The restored database remains on this volume during the first backup rehearsal.
            needed += max(size, source["database_bytes"])
        if available < needed:
            raise ValueError("too small")
    except (subprocess.CalledProcessError, ValueError, IndexError):
        raise RuntimeError("insufficient space") from None

    # Only a successful CREATE confers ownership. A collision must leave the other database alone.
    psql("postgres", guard + f"CREATE DATABASE {SCRATCH} TEMPLATE template0;", False)
    try:
        yield guard
    finally:
        # Publication can be interrupted after rename, before the writer returns.
        if ownership_record is None or not os.path.lexists(ownership_record):
            try:
                drop_scratch(guard)
            except (OSError, subprocess.SubprocessError) as error:
                raise RuntimeError(f"scratch cleanup failed for {SCRATCH}") from error


def prepare_scratch(guard):
    encryption = os.environ.get("ENABLE_ENCRYPTION", "true")
    if encryption not in ("true", "false"):
        raise ValueError("ENABLE_ENCRYPTION must be true or false")
    method = "tde_heap" if encryption == "true" else "heap"
    if encryption == "true":
        init_tde = Path(__file__).with_name("init-tde.sh")
        if not init_tde.is_file():
            init_tde = Path(__file__).resolve().parents[1] / "init-tde.sh"
        bootstrap = subprocess.run(["bash", str(init_tde), "--database-sql", SCRATCH],
                                   text=True, capture_output=True, check=True).stdout
        psql(SCRATCH, guard + bootstrap, False)
        ready = psql(SCRATCH, guard + """
SELECT current_setting('default_table_access_method') = 'tde_heap'
   AND (SELECT key_name IS NOT NULL FROM pg_tde_key_info());
""")
        if ready != "t":
            raise RuntimeError("scratch database lacks TDE key or tde_heap default")
    # Exactly what restore.sh creates on a fresh volume, so a missing extension fails here too.
    psql(SCRATCH, guard + RESTORE_EXTENSIONS_SQL, False)
    return method


def restore_scratch(dump_file, source, guard):
    method = prepare_scratch(guard)
    restore = subprocess.Popen(
        ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", SCRATCH],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    )
    assert restore.stdin is not None
    try:
        restore.stdin.write(guard.encode())
        with gzip.open(dump_file, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                restore.stdin.write(chunk)
        restore.stdin.close()
        if restore.wait() != 0:
            raise RuntimeError("restore failed")
    except BrokenPipeError:
        raise RuntimeError("restore failed") from None
    finally:
        if not restore.stdin.closed:
            try:
                restore.stdin.close()
            except BrokenPipeError:
                pass
        restore.wait()
    restored = json.loads(psql(SCRATCH, guard + CATALOG_GATE_SQL + "\n" + MANIFEST_SQL + ";"))
    missing = set(source["extensions"]) - set(restored["extensions"]) - ({"pg_tde"} if method == "heap" else set())
    if missing:
        raise RuntimeError("restored database lacks extensions: " + ", ".join(sorted(missing)))
    if restored["version"] != source["version"]:
        raise RuntimeError("schema version mismatch")
    if not set(source["tables"]).issubset(restored["tables"]):
        raise RuntimeError("missing public tables")
    restored_counts = json.loads(psql(SCRATCH, guard + row_counts_sql(restored["tables"])))
    for table, count in source["row_counts"].items():
        if restored_counts.get(table) != count:
            raise RuntimeError(f"{table.removeprefix('public.')} row count mismatch")
    wrong_method = psql(SCRATCH, guard + f"""
SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 JOIN pg_am a ON a.oid = c.relam
 WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.amname <> '{method}';
""")
    if wrong_method != "0":
        raise RuntimeError(f"restored tables do not use {method}")


def restic_marker(locator=None):
    # Health runs without unlocking restic. Pin the files from the completed restore test.
    from chronicle_ops.database_identity import read_identity
    receipt = read_identity(Path(os.environ["BACKUP_DIR"]) / ".chronicle-restic-verified.json", limit=4096)
    record = json.loads(receipt or "null")
    identity = Path(os.environ["CHRONICLE_POSTGRES_ID_FILE"])
    if (not isinstance(record, dict) or (locator is not None and record["manifest_id"] != locator)
            or not stat.S_ISREG(identity.lstat().st_mode) or record["system_identifier"] != identity.read_text().strip()):
        raise ValueError("restic receipt does not match the verified backup")
    config = Path(os.environ["RESTIC_REPOSITORY"]) / "config"
    info = config.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 4096:
        raise ValueError("invalid restic config")
    return hashlib.sha256(config.read_bytes()).hexdigest() + " " + hashlib.sha256(receipt.encode()).hexdigest()


def main(args=None):
    args = sys.argv[1:] if args is None else args
    publishing = args in (["first-publisher"], ["scheduled-publisher"])
    if publishing or (len(args) == 3 and args[0] in ("first-running", "first-restic-running")):
        try:
            if publishing:
                pid = os.getppid()
                stamp = [pid, publisher_start(pid)]
                if args == ["scheduled-publisher"]:
                    previous = restic_marker()
                    if Path(os.environ["BACKUP_SUCCESS_MARKER"]).read_text().splitlines() != [previous]:
                        return 1
                    stamp.append(previous)
                print(json.dumps(stamp))
                return 0
            if (args[0] == "first-restic-running") != (os.environ.get("CHRONICLE_BACKUP_ENGINE") == "restic"):
                return 1
            return 0 if first_running(args[1], args[2]) else 1
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            return 1
    if args == ["stage"]:
        try:
            print(reset_stage(Path(os.environ["BACKUP_DIR"])))
            return 0
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Could not prepare backup staging: {error}", file=sys.stderr)
            return 1
    if args[:1] == ["retain"]:
        try:
            descriptor = verification_lock(Path(os.environ["BACKUP_DIR"]) / "last")
            try:
                apply_retention(args[1:])
            finally:
                os.close(descriptor)
            return 0
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Backup retention refused: {error}", file=sys.stderr)
            return 1
    if args == ["health"]:
        try:
            published = Path(os.environ["BACKUP_SUCCESS_MARKER"]).read_text().splitlines()
            if os.environ.get("CHRONICLE_BACKUP_ENGINE") == "restic":
                expected = restic_marker()
                if published == [expected]:
                    return 0
                # Retention and hooks run after readback but before the final atomic rename.
                staged = Path(os.environ["BACKUP_SUCCESS_MARKER"] + ".new")
                return int(not (len(published) == 1 and published[0].split(" ")[0] == expected.split(" ")[0]
                                and publisher_running(".selfcheck.lock", published[0])
                                and staged.read_text().splitlines() == [expected]))
            if not published:
                return 1
            for filename in published:
                if Path(filename).stat().st_size == 0:
                    return 1
            return 0
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return 1
    mode, database, filename, *options = args
    if database in ("chronicle_restore_selfcheck", SCRATCH):
        print("Restore self-check FAIL: scratch database cannot be the source", file=sys.stderr)
        return 1  # Do not let cleanup drop the configured source.
    dump_file = Path(filename)
    partial = dump_file.with_name(dump_file.name + ".partial")
    status = 1
    descriptor = verification_lock(dump_file.parent)
    if os.path.lexists(partial):
        os.close(descriptor)
        print("Restore self-check FAIL: dump fragment already exists", file=sys.stderr)
        return 1
    try:
        if mode != "dump":
            raise ValueError("unknown self-check mode")
        source = dump_snapshot(database, partial, options)
        check_dump(database, partial, source)
        if "POSTGRES_DBS" not in os.environ:
            remove_fragments(dump_file.parent, database, partial)
        status = 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("Restore self-check FAIL: " + str(error), file=sys.stderr, flush=True)
    finally:
        if status == 0:
            try:
                publish_backup(dump_file, database, source, pending=partial)
                print("Restore self-check OK: restore verified", flush=True)
            except (OSError, ValueError) as error:
                print("Restore self-check FAIL: " + str(error), file=sys.stderr, flush=True)
                if not partial.exists():
                    dump_file.unlink(missing_ok=True)
                status = 1
        try:
            partial.unlink(missing_ok=True)
        finally:
            os.close(descriptor)
    return status


def interrupted(signum, _frame):
    raise RuntimeError(f"self-check interrupted by signal {signum}")


if __name__ == "__main__":
    for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, interrupted)
    sys.exit(main())
