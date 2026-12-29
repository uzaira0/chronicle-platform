import fcntl
import gzip
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_restore import DUMP
from test_restore_schemas import PgTdeFixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "selfhost/backup-image"))
import selfcheck


class SelfcheckTests(unittest.TestCase):
    def setUp(self):
        for name, options in (("os.open", {"return_value": 17}), ("os.close", {}), ("fcntl.flock", {})):
            mock = patch("selfcheck." + name, **options)
            mock.start()
            self.addCleanup(mock.stop)

    source = {"system_identifier": "123", "database_bytes": 4096, "version": "112", "extensions": [], "tables": ["studies", "study_participants"],
              "row_counts": {"public.studies": 2, "public.study_participants": 3}}

    def test_cleanup_on_success_failure_timeout_and_signal(self):
        for failure in (None, RuntimeError("restore failed"), RuntimeError("self-check interrupted by signal 15"), subprocess.TimeoutExpired("psql", 15)):
            with self.subTest(failure=failure), patch("selfcheck.os.replace"), patch("selfcheck.publish_backup"), \
                 patch("selfcheck.dump_snapshot", return_value=self.source), \
                 patch("selfcheck.validate_dump", return_value=4096), patch("selfcheck.psql", return_value="disk 100 1 1000000 1% /db"), \
                 patch("selfcheck.restore_scratch", side_effect=failure), patch("selfcheck.drop_scratch") as drop, \
                 patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                self.assertEqual(selfcheck.main(["dump", "chronicle", "backup.sql.gz", "-Z1"]), int(failure is not None))
                drop.assert_called_once()
                self.assertIn("pg_control_system()", drop.call_args.args[0])

    def test_replacement_reserves_room_for_its_first_verified_backup(self):
        for database_bytes, archive_bytes in ((4096, 2048), (2048, 4096)):
            source = {**self.source, "database_bytes": database_bytes}
            for journal, kib, fits in ((None, 8, True), (Path("replacement"), 11, False),
                                       (Path("replacement"), 12, True)):
                with self.subTest(database_bytes=database_bytes, journal=journal, kib=kib), \
                     patch("selfcheck.psql", return_value=f"disk 100 1 {kib} 1% /db") as sql, \
                     patch("selfcheck.drop_scratch"):
                    candidate = selfcheck.scratch_database("postgres", source, archive_bytes, ownership_record=journal)
                    if fits:
                        with candidate:
                            self.assertEqual(sql.call_count, 2)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "insufficient space"), candidate:
                            self.fail("replacement started without verification space")
                        sql.assert_called_once()

    def test_journal_publication_transfers_scratch_even_if_the_writer_is_interrupted(self):
        for visible in (False, True):
            with self.subTest(visible=visible), patch("selfcheck.os.path.lexists", return_value=visible), \
                 patch("selfcheck.psql", return_value="disk 100 1 1000000 1% /db"), patch("selfcheck.drop_scratch") as drop:
                with self.assertRaises(InterruptedError), selfcheck.scratch_database(
                    "postgres", self.source, 4096, ownership_record=Path("replacement")
                ):
                    raise InterruptedError
                self.assertEqual(drop.called, not visible)

    def test_failed_creation_never_drops_an_existing_scratch_database(self):
        with patch("selfcheck.validate_dump", return_value=4096), patch("selfcheck.drop_scratch") as drop, \
             patch("selfcheck.psql", side_effect=["disk 100 1 1000000 1% /db", subprocess.CalledProcessError(3, "psql")]):
            with self.assertRaises(subprocess.CalledProcessError):
                selfcheck.check_dump("chronicle", Path("backup.sql.gz"), self.source)
            drop.assert_not_called()

    def test_reserved_source_never_drops_itself(self):
        with patch("selfcheck.drop_scratch") as drop, patch("sys.stderr", io.StringIO()):
            self.assertEqual(selfcheck.main(["dump", selfcheck.SCRATCH, "backup.sql.gz"]), 1)
            drop.assert_not_called()

    def test_cleanup_failure_turns_success_into_failure(self):
        with patch("selfcheck.dump_snapshot", return_value=self.source), patch("selfcheck.restore_scratch"), \
             patch("selfcheck.validate_dump", return_value=4096), patch("selfcheck.psql", return_value="disk 100 1 1000000 1% /db"), \
             patch("selfcheck.drop_scratch", side_effect=subprocess.CalledProcessError(1, "psql")), \
             patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()) as error:
            self.assertEqual(selfcheck.main(["dump", "chronicle", "backup.sql.gz"]), 1)
            self.assertIn("scratch cleanup failed", error.getvalue())

    def test_space_guard_uses_uncompressed_size_and_fails_closed(self):
        for disk in ("disk 100 1 0 1% /db", "disk 100 1 4 1% /db", "malformed"):
            with self.subTest(disk=disk), patch("selfcheck.validate_dump", return_value=4096), \
                 patch("selfcheck.psql", return_value=disk), \
                 patch("selfcheck.drop_scratch") as drop:
                with self.assertRaisesRegex(RuntimeError, "insufficient space"):
                    selfcheck.check_dump("chronicle", Path("backup.sql.gz"), self.source)
                drop.assert_not_called()

    def test_space_guard_also_reserves_the_source_database_size(self):
        source = dict(self.source, database_bytes=1024 * 1024)
        with patch("selfcheck.validate_dump", return_value=4096), \
             patch("selfcheck.psql", return_value="disk 100 1 16 1% /db"), \
             patch("selfcheck.drop_scratch") as drop:
            with self.assertRaisesRegex(RuntimeError, "insufficient space"):
                selfcheck.check_dump("chronicle", Path("backup.sql.gz"), source)
            drop.assert_not_called()

    def test_scratch_restore_gets_only_the_extensions_a_real_restore_creates(self):
        # A fresh-volume restore creates no extension the dump left out unless restore does it, and the
        # functions that call them still replay without error; the scratch copy must not hide that.
        for source_extensions, passes in ((["pgcrypto", "plpgsql"], True), (["pg_trgm", "pgcrypto", "plpgsql"], False)):
            with self.subTest(extensions=source_extensions):
                scratch, events = {"plpgsql"}, []
                def psql(database, sql, capture=True, timeout=None):
                    for name in re.findall(r'CREATE EXTENSION IF NOT EXISTS "?(\w+)', sql):
                        scratch.add(name)
                        events.append((database, name))
                    if "df -Pk" in sql:
                        return "disk 100 1 1000000 1% /db"
                    if "json_build_object" in sql:
                        return json.dumps(dict(self.source, extensions=sorted(scratch)))
                    if "json_object_agg" in sql:
                        return json.dumps(self.source['row_counts'])
                    return "0" if "count(*)" in sql else ""
                restore = MagicMock()
                restore.wait.return_value = 0
                def replay(command, **kwargs):
                    events.append("replay")
                    self.assertIn("ON_ERROR_STOP=1", command)  # a failing statement fails the check
                    return restore
                source = dict(self.source, extensions=source_extensions)
                with patch.dict("os.environ", ENABLE_ENCRYPTION="false"), patch("selfcheck.validate_dump", return_value=4096), \
                     patch("selfcheck.psql", side_effect=psql), patch("selfcheck.drop_scratch"), \
                     patch("selfcheck.subprocess.Popen", side_effect=replay), patch("selfcheck.gzip.open", return_value=io.BytesIO(b"")):
                    if passes:
                        selfcheck.check_dump("chronicle", Path("backup.sql.gz"), source)
                        # Created in scratch before replay, as restore.sh does on a fresh volume.
                        self.assertLess(events.index((selfcheck.SCRATCH, "pgcrypto")), events.index("replay"))
                    else:
                        with self.assertRaisesRegex(RuntimeError, "pg_trgm"):
                            selfcheck.check_dump("chronicle", Path("backup.sql.gz"), source)

    def test_scratch_cleanup_allows_a_slow_checkpoint_but_stays_bounded(self):
        with patch("selfcheck.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as call:
            selfcheck.drop_scratch("guard\n")
            self.assertEqual("guard\nDROP DATABASE " + selfcheck.SCRATCH + ";", call.call_args.kwargs["input"])
            self.assertEqual(call.call_args.kwargs["timeout"], 120)

    def test_signal_is_an_error_for_the_cleanup_path(self):
        with self.assertRaisesRegex(RuntimeError, "signal 15"):
            selfcheck.interrupted(signal.SIGTERM, None)

class OwnerInput:
    def __init__(self):
        self.text, self.closed = "", False

    def write(self, text):
        self.text += text

    def flush(self):
        pass

    def close(self):
        self.closed = True


class SnapshotOwner:
    """The psql session that holds the exported snapshot open while pg_dump reads it."""
    def __init__(self, replies, status=0):
        self.stdin, self.stdout = OwnerInput(), io.StringIO("".join(reply + "\n" for reply in replies))
        self.status, self.returncode, self.terminated = status, None, False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated, self.returncode = True, -15

    def wait(self):
        if self.returncode is None:
            self.returncode = self.status
        return self.returncode


class SnapshotDumpTests(unittest.TestCase):
    SNAPSHOT = "00000003-0000001B-1"
    MANIFEST = {"database_bytes": 4096, "version": "112", "extensions": ["plpgsql"], "tables": ["studies", "flyway_schema_history"]}

    def dump(self, owner, pg_dump_status=0):
        self.dumped = []
        def pg_dump(command, stdout, check, env):
            self.dump_environment = env
            self.dumped.append((command, owner.stdin.text))
            stdout.write(gzip.compress(DUMP))
            if pg_dump_status:
                raise subprocess.CalledProcessError(pg_dump_status, command)
        with tempfile.TemporaryDirectory() as folder, \
             patch("selfcheck.subprocess.Popen", return_value=owner) as popen, patch("selfcheck.subprocess.run", side_effect=pg_dump):
            partial = Path(folder) / "chronicle-20261031-020000.sql.gz.partial"
            try:
                return selfcheck.dump_snapshot("chronicle", partial, ["-Z1"])
            finally:
                self.environment = popen.call_args.kwargs["env"]
                self.written = partial.read_bytes() if partial.exists() else None

    def test_modern_storage_refuses_scheduled_gzip_before_export(self):
        owner = SnapshotOwner(["restic-required|127.0.0.1"])
        with patch.dict(os.environ, POSTGRES_DBS="chronicle"), self.assertRaisesRegex(RuntimeError, "passwords setup"):
            self.dump(owner)
        self.assertIn("public.chronicle_storage_history", owner.stdin.text)
        self.assertNotIn("pg_export_snapshot", owner.stdin.text)
        self.assertEqual([], self.dumped)

    def test_replacement_after_retention_probe_cannot_export_a_snapshot(self):
        owner = SnapshotOwner(["456"])
        with patch.dict(os.environ, CHRONICLE_EXPECTED_POSTGRES_ID="123"), self.assertRaisesRegex(RuntimeError, "identity mismatch"):
            self.dump(owner)
        self.assertNotIn("pg_export_snapshot", owner.stdin.text)
        self.assertEqual([], self.dumped)

    def test_dump_reads_the_counted_snapshot_while_its_transaction_stays_open(self):
        owner = SnapshotOwner(["123|127.0.0.1", self.SNAPSHOT, json.dumps(self.MANIFEST), json.dumps({"public.studies": 2})])
        manifest = self.dump(owner)
        self.assertEqual(dict(self.MANIFEST, system_identifier="123", row_counts={"public.studies": 2}), manifest)
        self.assertEqual("127.0.0.1", self.dump_environment["PGHOSTADDR"])
        command, sent_before_dump = self.dumped[0]
        self.assertEqual(["pg_dump", "-d", "chronicle", "-Z1", *selfcheck.DUMP_EXCLUDE_OPTIONS, "--snapshot=" + self.SNAPSHOT], command)
        self.assertIn("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;", sent_before_dump)
        self.assertIn("count(*) AS rows FROM public.studies", sent_before_dump)
        self.assertNotIn("COMMIT;", sent_before_dump)  # pg_dump attaches to a live snapshot
        self.assertNotIn("ROLLBACK;", sent_before_dump)
        self.assertTrue(owner.stdin.text.endswith("COMMIT;\n\\q\n"))
        self.assertIn("idle_in_transaction_session_timeout=0", self.environment["PGOPTIONS"])
        self.assertEqual(DUMP, gzip.decompress(self.written))
        self.assertFalse(owner.terminated)

    def test_a_lost_snapshot_or_failed_dump_ends_the_source_transaction(self):
        for replies, owner_status, pg_dump_status, error in (
                ([""], 0, 0, "source snapshot unavailable"),  # psql stopped at the catalog gate
                ([self.SNAPSHOT, json.dumps(self.MANIFEST), "{}"], 0, 1, "returned non-zero exit status 1"),
                ([self.SNAPSHOT, json.dumps(self.MANIFEST), "{}"], 2, 0, "source snapshot failed")):
            with self.subTest(error=error):
                owner = SnapshotOwner(["123|", *replies], owner_status)
                with self.assertRaisesRegex((RuntimeError, subprocess.CalledProcessError), error):
                    self.dump(owner, pg_dump_status)
                # Never left holding an open transaction: either it exited on its own or it is terminated.
                if owner.terminated:
                    self.assertNotIn("COMMIT;", owner.stdin.text)
                self.assertEqual(owner_status == 0, owner.terminated)
                self.assertIsNotNone(owner.returncode)
                if error == "source snapshot unavailable":
                    self.assertEqual([], self.dumped)
                    self.assertIsNone(self.written)


REAL_POPEN = subprocess.Popen


class ScratchDatabase:
    """Answers check_dump's queries the way the scratch restore would, and records the replayed dump."""
    def __init__(self, source, restored=None, counts=None, wrong_method="0", ready="t", replay_status=0, broken_pipe=False):
        self.restored = dict(source, **(restored or {}))
        self.counts = dict(source["row_counts"], **(counts or {}))
        self.wrong_method, self.ready, self.replay_status, self.broken_pipe = wrong_method, ready, replay_status, broken_pipe
        self.statements, self.replayed = [], bytearray()

    def psql(self, database, sql, capture=True, timeout=None):
        self.statements.append((database, sql))
        if "df -Pk" in sql:
            return "disk 100 1 1000000 1% /db"
        if "pg_tde_key_info" in sql:
            return self.ready
        if "json_build_object" in sql:
            return json.dumps(self.restored)
        if "json_object_agg" in sql:
            return json.dumps(self.counts)
        return self.wrong_method if "a.amname" in sql else ""

    def write(self, chunk):
        if self.broken_pipe:
            raise BrokenPipeError
        self.replayed += chunk

    def close(self):
        if self.broken_pipe:
            raise BrokenPipeError  # psql already exited under ON_ERROR_STOP

    closed = False

    def popen(self, command, **kwargs):
        if command[0] != "psql":
            return REAL_POPEN(command, **kwargs)  # the shipped init-tde.sh bootstrap runs for real
        restore = MagicMock(stdin=self)
        restore.wait.return_value = self.replay_status
        return restore


class ScratchRestoreTests(unittest.TestCase):
    source = dict(SelfcheckTests.source, extensions=["pg_tde", "plpgsql"])

    def check(self, scratch, encryption):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", ENABLE_ENCRYPTION=encryption), \
             patch("selfcheck.psql", side_effect=scratch.psql), patch("selfcheck.drop_scratch"), \
             patch("selfcheck.subprocess.Popen", side_effect=scratch.popen):
            dump = Path(folder) / "chronicle.sql.gz.partial"
            dump.write_bytes(gzip.compress(DUMP))
            selfcheck.check_dump("chronicle", dump, self.source)

    def test_a_scratch_copy_that_differs_from_the_source_is_never_published(self):
        for encryption, scratch, error in (
                ("false", ScratchDatabase(self.source, replay_status=3), "restore failed"),
                ("false", ScratchDatabase(self.source, broken_pipe=True), "restore failed"),
                ("false", ScratchDatabase(self.source, restored={"version": "111"}), "schema version mismatch"),
                ("false", ScratchDatabase(self.source, restored={"tables": ["studies"]}), "missing public tables"),
                ("false", ScratchDatabase(self.source, counts={"public.study_participants": 2}), "study_participants row count mismatch"),
                ("false", ScratchDatabase(self.source, wrong_method="1"), "restored tables do not use heap"),
                ("true", ScratchDatabase(self.source, restored={"extensions": ["plpgsql"]}), "lacks extensions: pg_tde"),
                ("true", ScratchDatabase(self.source, ready="f"), "lacks TDE key or tde_heap default"),
                ("true", ScratchDatabase(self.source, wrong_method="2"), "restored tables do not use tde_heap"),
                ("yes", ScratchDatabase(self.source), "ENABLE_ENCRYPTION must be true or false")):
            with self.subTest(error=error, encryption=encryption):
                with self.assertRaisesRegex((RuntimeError, ValueError), error):
                    self.check(scratch, encryption)

    def test_a_matching_scratch_copy_passes_with_the_whole_dump_replayed(self):
        for encryption in ("false", "true"):
            with self.subTest(encryption=encryption):
                scratch = ScratchDatabase(self.source, restored={"extensions": ["plpgsql"]} if encryption == "false" else None)
                self.check(scratch, encryption)
                guard, dump = bytes(scratch.replayed).split(b"END $$;\n", 1)
                self.assertEqual(DUMP, dump)
                self.assertIn(b"pg_catalog.pg_control_system()", guard)
                self.assertIn(b"IS DISTINCT FROM '123'", guard)
                self.assertIn(b"RAISE EXCEPTION", guard)
                for _, sql in scratch.statements:
                    self.assertTrue(sql.startswith(guard.decode()), sql)
                bootstrap = [sql for database, sql in scratch.statements
                             if database == selfcheck.SCRATCH and "default_table_access_method = 'tde_heap'" in sql]
                # The shipped init-tde.sh bootstrap encrypts the scratch copy exactly as db-init does the real one.
                self.assertEqual(int(encryption == "true"), len(bootstrap))
                method = "tde_heap" if encryption == "true" else "heap"
                self.assertIn(f"a.amname <> '{method}'", scratch.statements[-1][1])


class SelfcheckEntryTests(unittest.TestCase):
    def test_health_passes_only_while_every_published_dump_is_non_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            marker, dump, empty = (Path(folder) / name for name in ("backup-success", "chronicle-1.sql.gz", "chronicle-2.sql.gz"))
            dump.write_bytes(gzip.compress(DUMP))
            empty.write_bytes(b"")
            for contents, status in ((None, 1), ("", 1), (f"{dump}\n{empty}\n", 1), (f"{dump}\n", 0)):
                with self.subTest(contents=contents):
                    marker.unlink(missing_ok=True)
                    if contents is not None:
                        marker.write_text(contents)
                    with patch.dict(os.environ, BACKUP_SUCCESS_MARKER=str(marker)):
                        self.assertEqual(status, selfcheck.main(["health"]))

    def test_a_new_run_removes_full_data_fragments_a_killed_run_left_behind(self):
        with tempfile.TemporaryDirectory() as folder:
            last = Path(folder) / "last"
            last.mkdir()
            abandoned = [last / ("chronicle-20261030-020000-1.sql.gz" + suffix) for suffix in
                         (".partial", ".release.partial", ".partial.release.partial")]
            foreign = last / "chronicle-pilot-20261030-020000.sql.gz.partial"
            for path in (*abandoned, foreign):
                path.write_bytes(gzip.compress(DUMP))
            seen = []
            def snapshot(database, partial, options):
                seen.extend(path for path in abandoned if path.exists())
                partial.write_bytes(gzip.compress(DUMP))
                return SelfcheckTests.source
            with patch("selfcheck.dump_snapshot", side_effect=snapshot), patch("selfcheck.check_dump"), \
                 patch("selfcheck.drop_scratch"), patch("sys.stdout", io.StringIO()):
                self.assertEqual(0, selfcheck.main(["dump", "chronicle", str(last / "chronicle-20261031-020000.sql.gz")]))
            self.assertEqual(abandoned, seen)
            self.assertTrue(foreign.exists())
            self.assertEqual(sorted(["chronicle-20261031-020000.sql.gz", "chronicle-verified.json", foreign.name]),
                             sorted(path.name for path in last.iterdir() if not path.name.startswith(".")))

    def test_a_dump_whose_verified_marker_cannot_be_written_is_withdrawn(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "last/chronicle-20261031-020000.sql.gz"
            destination.parent.mkdir()
            def snapshot(database, partial, options):
                partial.write_bytes(gzip.compress(DUMP))
                return SelfcheckTests.source
            def marker_disk_full(path, database, source, *, pending):
                os.replace(pending, path)
                raise OSError(28, "No space left on device")
            with patch("selfcheck.dump_snapshot", side_effect=snapshot), patch("selfcheck.check_dump"), \
                 patch("selfcheck.drop_scratch"), patch("selfcheck.publish_backup", side_effect=marker_disk_full), \
                 patch("sys.stderr", io.StringIO()) as error:
                self.assertEqual(1, selfcheck.main(["dump", "chronicle", str(destination)]))
            self.assertIn("Restore self-check FAIL: [Errno 28] No space left on device", error.getvalue())
            self.assertEqual([], [path.name for path in destination.parent.iterdir() if not path.name.startswith(".")])

    def test_timeout_before_scratch_creation_drops_nothing_and_publishes_nothing(self):
        # backup.sh runs the check under `timeout --signal=TERM`; the stand-in psql delivers that TERM mid-snapshot.
        with tempfile.TemporaryDirectory() as folder:
            bin_dir, last = Path(folder) / "bin", Path(folder) / "last"
            bin_dir.mkdir()
            last.mkdir()
            calls = Path(folder) / "psql.log"
            (bin_dir / "psql").write_text('#!/usr/bin/env bash\nIFS= read -r line\nprintf "%s\\n" "$line" >> "$PSQL_LOG"\n'
                                          'case $line in BEGIN*) kill -TERM "$PPID";; esac\ncat > /dev/null\n')
            (bin_dir / "psql").chmod(0o755)
            result = subprocess.run([sys.executable, "-s", selfcheck.__file__, "dump", "chronicle", str(last / "chronicle-1.sql.gz")],
                                    env=dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], PSQL_LOG=str(calls),
                                             PYTHONDONTWRITEBYTECODE="1"),
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual((1, ""), (result.returncode, result.stdout), result.stderr)
            self.assertIn("Restore self-check FAIL: self-check interrupted by signal 15", result.stderr)
            self.assertEqual(["BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;"], calls.read_text().splitlines())
            self.assertEqual([], [path.name for path in last.iterdir() if not path.name.startswith(".")])


class SelfcheckPublicationTests(unittest.TestCase):
    def test_stamp_failure_keeps_an_existing_dump_at_the_same_name(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / 'last/chronicle-existing.sql.gz'
            destination.parent.mkdir()
            destination.write_bytes(gzip.compress(DUMP))
            selfcheck.publish_backup(destination, 'chronicle', SelfcheckTests.source)
            previous = destination.read_bytes()
            def snapshot(database, partial, options):
                partial.write_bytes(gzip.compress(DUMP))
                return SelfcheckTests.source
            with patch('selfcheck.dump_snapshot', side_effect=snapshot), patch('selfcheck.check_dump'), \
                 patch('selfcheck.drop_scratch'), patch('chronicle_ops.dump.stamp_installed_backup', side_effect=OSError('disk full')), \
                 patch('sys.stderr', io.StringIO()):
                self.assertEqual(1, selfcheck.main(['dump', 'chronicle', str(destination)]))
            self.assertTrue(destination.exists(), 'stamp failure deleted the previous published dump')
            self.assertEqual(previous, destination.read_bytes())
            self.assertEqual([], list(destination.parent.glob('*.partial')))

    def test_dump_is_stamped_before_its_public_name_becomes_visible(self):
        replace = os.replace
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / 'last/chronicle-killed.sql.gz'
            destination.parent.mkdir()
            def snapshot(database, partial, options):
                partial.write_bytes(gzip.compress(DUMP))
                return SelfcheckTests.source
            def killed_after_replace(source, target):
                replace(source, target)
                if Path(target) == destination:
                    raise SystemExit('killed after publication')
            with patch('selfcheck.dump_snapshot', side_effect=snapshot), patch('selfcheck.check_dump'), \
                 patch('selfcheck.drop_scratch'), patch('selfcheck.os.replace', side_effect=killed_after_replace):
                with self.assertRaises(SystemExit):
                    selfcheck.main(['dump', 'chronicle', str(destination)])
            with gzip.open(destination, 'rb') as dump:
                self.assertTrue(dump.readline().startswith(b'-- Chronicle release: '))

    def test_a_failed_second_producer_never_replaces_the_published_dump(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / 'last/chronicle-20261031-020000.sql.gz'
            destination.parent.mkdir()
            def snapshot(database, partial, options):
                partial.write_bytes(gzip.compress(DUMP))
                return SelfcheckTests.source
            with patch('selfcheck.dump_snapshot', side_effect=snapshot), patch('selfcheck.check_dump'), \
                 patch('selfcheck.drop_scratch'):
                self.assertEqual(0, selfcheck.main(['dump', 'chronicle', str(destination)]))
            first = destination.read_bytes()
            def truncated(database, partial, options):
                partial.write_bytes(gzip.compress(DUMP)[:20])
                return SelfcheckTests.source
            with patch('selfcheck.dump_snapshot', side_effect=truncated), patch('selfcheck.drop_scratch'), \
                 patch('selfcheck.check_dump', side_effect=RuntimeError('restore failed')), patch('sys.stderr', io.StringIO()):
                self.assertEqual(1, selfcheck.main(['dump', 'chronicle', str(destination)]))
            self.assertEqual(first, destination.read_bytes())
            self.assertEqual([], list(destination.parent.glob('*.partial')))


class BackupScriptTests(unittest.TestCase):
    """Runs the shipped backup.sh up to the dump step; a stub selfcheck.sh stands in for pg_dump."""

    def run_backup(self, folder, selfcheck_status=1, hooks=None, *, background=False, **overrides):
        image = Path(folder) / 'image'
        image.mkdir()
        for name in ('backup.sh', 'env.sh', 'selfcheck.py', 'selfcheck.sh'):
            (image / name).write_bytes((Path(selfcheck.__file__).parent / name).read_bytes())
        # The image mounts hooks at /hooks; never run a host's /hooks. Without fixture hooks the directory is absent.
        script = (image / 'backup.sh').read_text()
        self.assertEqual(1, script.count('HOOKS_DIR="/hooks"'))
        (image / 'backup.sh').write_text(script.replace('HOOKS_DIR="/hooks"', f'HOOKS_DIR="{hooks or Path(folder) / "no-hooks"}"'))
        if hooks:
            # The image ships Debian run-parts (`-a ARG`); point it at the fixture.
            (image / 'run-parts').write_text('#!/usr/bin/env bash\nset -e\nwhile [[ $1 == -* ]]; do [[ $1 == -a ]] && { phase=$2; shift; }; shift; done\n'
                                             'for hook in "$1"/*; do "$hook" "$phase"; done\n')
            (image / 'run-parts').chmod(0o755)
            overrides['PATH'] = str(image) + os.pathsep + overrides.get('PATH', os.environ['PATH'])
        if selfcheck_status is not None:
            (image / 'selfcheck.sh').write_text(
                '#!/usr/bin/env python3\nimport gzip, os, sys\nfrom pathlib import Path\nfrom chronicle_ops.dump import publish_backup\n'
                'from selfcheck import prepare_backup\nprepare_backup()\n'
                f'if {selfcheck_status}: sys.exit("Restore self-check FAIL: fixture")\n'
                'if sys.argv[2] == os.getenv("FAIL_DB"): sys.exit("cluster identity mismatch")\n'
                'if sys.argv[2] == os.getenv("OLD_DB"): sys.exit(0)\n'
                f'p = Path(sys.argv[3]); p.write_bytes(gzip.compress({DUMP!r}))\n'
                'source = {"system_identifier": "456" if sys.argv[2] == os.getenv("WRONG_DB") else "123"}\n'
                'publish_backup(p, sys.argv[2], source)\n')
        (image / 'selfcheck.sh').chmod(0o755)
        environment = dict(os.environ, BACKUP_DIR=str(self.backups), BACKUP_SUCCESS_MARKER=str(self.marker),
                           POSTGRES_DB='chronicle', POSTGRES_DB_FILE='**None**', POSTGRES_HOST='postgres', POSTGRES_PORT='5432',
                           POSTGRES_USER='chronicle', POSTGRES_USER_FILE='**None**', POSTGRES_PASSWORD='fixture',
                           POSTGRES_PASSWORD_FILE='**None**', POSTGRES_PASSFILE_STORE='**None**', BACKUP_KEEP_MINS='1440',
                           BACKUP_KEEP_DAYS='7', BACKUP_KEEP_WEEKS='4', BACKUP_KEEP_MONTHS='6', BACKUP_SUFFIX='.sql.gz',
                           POSTGRES_CLUSTER='FALSE', BACKUP_LATEST_TYPE='none', MIN_FREE_DISK_GIB='0', PYTHONDONTWRITEBYTECODE='1',
                           PYTHONPATH=str(Path(__file__).resolve().parents[2] / 'selfhost'))
        if 'CHRONICLE_POSTGRES_ID_FILE' not in overrides:
            (image / 'psql').write_text('#!/bin/sh\necho 123\n')
            (image / 'psql').chmod(0o700)
            (image / 'system-id').write_text('123\n')
            environment.update(CHRONICLE_POSTGRES_ID_FILE=str(image / 'system-id'), PATH=str(image) + os.pathsep + os.environ['PATH'])
        environment.update(overrides)
        if background:
            return subprocess.Popen(['bash', str(image / 'backup.sh')], env=environment, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return subprocess.run(['bash', str(image / 'backup.sh')], env=environment, capture_output=True, text=True, timeout=60)

    def published(self, folder, *, clock_recorded=False):
        self.backups = Path(folder) / 'backups'
        (self.backups / 'daily').mkdir(parents=True)
        if clock_recorded:
            from chronicle_ops.dump import retention_time
            retention_time(self.backups)
        dump = self.backups / 'daily/chronicle-20261030.sql.gz'
        dump.write_bytes(gzip.compress(DUMP))
        self.marker = Path(folder) / 'backup-success'
        self.marker.write_text(str(dump) + '\n')
        with patch.dict(os.environ, BACKUP_SUCCESS_MARKER=str(self.marker)):
            self.assertEqual(0, selfcheck.main(['health']))

    def test_wrong_cluster_refuses_a_scheduled_dump_before_retention(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            root = Path(folder)
            probe = root / 'psql'
            probe.write_text('#!/bin/sh\necho 456\n')
            probe.chmod(0o700)
            marker = root / 'cluster-id'
            marker.write_text('123\n')
            dump = next((self.backups / 'daily').iterdir())
            before = dump.read_bytes()
            result = self.run_backup(folder, CHRONICLE_POSTGRES_ID_FILE=str(marker),
                                     PATH=folder + os.pathsep + os.environ['PATH'])
            self.assertNotEqual(0, result.returncode)
            self.assertIn('cluster identity mismatch', result.stderr)
            self.assertEqual(dump.read_bytes(), before)
            self.assertFalse((self.backups / 'last').exists())

    def startup_exporter(self, root):
        self.published(root)
        self.marker.unlink()  # init.sh starts with no success marker
        identity = root / 'system-id'
        identity.write_text('123\n')
        probe = root / 'psql'
        probe.write_text("""#!/bin/sh
case " $* " in *" -c "*) echo 123; exit;; esac
while IFS= read -r line; do
  case "$line" in
    *pg_control_system*) echo '123|127.0.0.1';;
    *pg_export_snapshot*) echo '00000003-0000001B-1'; echo '{"tables":[]}'; echo '{}';;
  esac
done
""")
        probe.chmod(0o700)
        return identity

    def test_linux_first_backup_requires_the_original_live_publisher_and_backup_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'system-id').write_text('123\n')
            (root / 'success.publisher').write_text(json.dumps([543, '987']))
            (root / 'success.first').write_text('chronicle\n123\n')
            process = root / 'stat'
            def fixture_path(path):
                return process if path == '/proc/543/stat' else Path(path)
            with patch.dict(os.environ, BACKUP_DIR=folder, BACKUP_SUCCESS_MARKER=str(root / 'success'),
                            CHRONICLE_POSTGRES_ID_FILE=str(root / 'system-id')), \
                 patch('selfcheck.sys.platform', 'linux'), patch('selfcheck.Path', side_effect=fixture_path), \
                 (root / '.backup.lock').open('w') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                for state, ticks, expected in (('S', '987', 0), ('R', '988', 1), ('Z', '987', 1), ('T', '987', 1)):
                    with self.subTest(state=state, ticks=ticks):
                        process.write_text(f'543 (backup ) job) {state} ' + '0 ' * 18 + ticks + ' 0\n')
                        self.assertEqual(expected, selfcheck.main(['first-running', 'chronicle', '123']))
                process.write_text('543 (bash) R ' + '0 ' * 18 + '987 0\n')
                fcntl.flock(lock, fcntl.LOCK_UN)
                self.assertEqual(1, selfcheck.main(['first-running', 'chronicle', '123']))
                self.assertEqual(1, selfcheck.main(['first-restic-running', 'chronicle', '123']))
                with patch.dict(os.environ, CHRONICLE_BACKUP_ENGINE='restic'), (root / '.selfcheck.lock').open('w') as job:
                    fcntl.flock(lock, fcntl.LOCK_SH)
                    self.assertEqual(1, selfcheck.main(['first-restic-running', 'chronicle', '123']))
                    fcntl.flock(job, fcntl.LOCK_EX)
                    self.assertEqual(0, selfcheck.main(['first-restic-running', 'chronicle', '123']))
                    (root / '.chronicle-restic-verified.json').write_text('{"system_identifier":"old"}')
                    self.assertEqual(1, selfcheck.main(['first-restic-running', 'chronicle', '123']))

    def test_surviving_dump_cannot_attest_a_killed_publisher(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            identity = self.startup_exporter(root)
            hooks = root / 'hooks'
            hooks.mkdir()
            hook = hooks / '01-fds'
            hook.write_text('#!/bin/sh\nif [ -e /dev/fd/7 ]; then touch "$BACKUP_DIR/inherited"; fi\n')
            hook.chmod(0o700)
            pg_dump = root / 'pg_dump'
            pg_dump.write_text("""#!/usr/bin/env python3
import os, time
from pathlib import Path
root = Path(os.environ['BACKUP_DIR'])
(root / 'ready').touch()
for _ in range(500):
    if (root / 'finish').exists():
        break
    time.sleep(.02)
(root / 'finished').touch()
raise SystemExit(1)
""")
            pg_dump.chmod(0o700)
            publisher = self.run_backup(folder, selfcheck_status=None, hooks=hooks, background=True,
                                        BACKUP_ON_START='TRUE', CHRONICLE_POSTGRES_ID_FILE=str(identity),
                                        PATH=folder + os.pathsep + os.environ['PATH'])
            try:
                deadline = time.monotonic() + 10
                while not (self.backups / 'ready').exists() and time.monotonic() < deadline and publisher.poll() is None:
                    time.sleep(.02)
                self.assertTrue((self.backups / 'ready').exists())
                with patch.dict(os.environ, BACKUP_DIR=str(self.backups), BACKUP_SUCCESS_MARKER=str(self.marker),
                                CHRONICLE_POSTGRES_ID_FILE=str(identity)):
                    self.assertEqual(0, selfcheck.main(['first-running', 'chronicle', '123']))
                    publisher.kill()
                    self.assertEqual(-signal.SIGKILL, publisher.wait(timeout=5))
                    self.assertFalse((self.backups / 'finished').exists())
                    self.assertEqual(1, selfcheck.main(['first-running', 'chronicle', '123']))
                    self.assertFalse((self.backups / 'inherited').exists())
            finally:
                (self.backups / 'finish').touch()
                publisher.communicate(timeout=15)
            self.assertTrue((self.backups / 'finished').exists())

    def test_only_live_first_job_with_verified_exporter_can_report_startup_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            identity = self.startup_exporter(root)
            pg_dump = root / 'pg_dump'
            pg_dump.write_text("""#!/bin/sh
for target in 'chronicle 123' 'other 123' 'chronicle 456'; do
  python3 "$IMAGE/selfcheck.py" first-running $target
  echo "$?" >> "$BACKUP_DIR/probes"
done
exit 1
""")
            pg_dump.chmod(0o700)
            hooks = root / 'hooks'
            hooks.mkdir()
            hook = hooks / '01-probe'
            hook.write_text("""#!/bin/sh
if [ "$1" = error ]; then
  python3 "$IMAGE/selfcheck.py" first-running chronicle 123
  echo "$?" >> "$BACKUP_DIR/error-probes"
fi
""")
            hook.chmod(0o700)
            for attempt in ('first', 'retry'):
                job = root / attempt
                job.mkdir()
                result = self.run_backup(str(job), selfcheck_status=None, hooks=hooks, BACKUP_ON_START='TRUE', IMAGE=str(job / 'image'),
                                         CHRONICLE_POSTGRES_ID_FILE=str(identity), PATH=folder + os.pathsep + os.environ['PATH'])
                self.assertNotEqual(0, result.returncode)
                self.assertIn('pg_dump', result.stderr)
                with patch.dict(os.environ, BACKUP_SUCCESS_MARKER=str(self.marker), CHRONICLE_POSTGRES_ID_FILE=str(identity)):
                    self.assertEqual(1, selfcheck.main(['first-running', 'chronicle', '123']))
            self.assertEqual(['0', '1', '1', '1', '1', '1'], (self.backups / 'probes').read_text().splitlines())
            self.assertEqual(['1', '1'], (self.backups / 'error-probes').read_text().splitlines())

    def test_replacement_in_the_exporting_session_preserves_retention_and_scratch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.published(folder, clock_recorded=True)
            verified = self.backups / 'last/chronicle-20261030-020000.sql.gz'
            verified.parent.mkdir()
            verified.write_bytes(gzip.compress(DUMP))
            selfcheck.publish_backup(verified, 'chronicle', {})
            expired = self.backups / 'daily/chronicle-20261030.sql.gz'
            safety = self.backups / 'pre-restore-20261001-000000.sql.gz'
            fragment = self.backups / 'last/chronicle-20261030-020000.sql.gz.partial'
            for path in (expired, safety, fragment):
                path.write_bytes(gzip.compress(DUMP))
                os.utime(path, (0, 0))
            clock = self.backups / '.backup-retention-clock.json'
            before = clock.read_bytes()
            hooks = root / 'hooks'
            hooks.mkdir()
            hook = hooks / '50-prune-pre-operation-dumps'
            hook.write_bytes((Path(selfcheck.__file__).parents[1] / 'backup-prune-hook.sh').read_bytes())
            hook.chmod(0o755)
            marker = root / 'system-id'
            marker.write_text('123\n')
            probe = root / 'psql'
            probe.write_text("""#!/bin/sh
case " $* " in *" -c "*) echo 123; exit;; esac
while IFS= read -r line || [ -n "$line" ]; do
  echo "$line" >> "$BACKUP_DIR/queries"
  case "$line" in *pg_control_system*) echo 456;; esac
done
""")
            probe.chmod(0o700)
            result = self.run_backup(folder, selfcheck_status=None, hooks=hooks, PRE_OP_BACKUP_KEEP_DAYS='1',
                                     CHRONICLE_POSTGRES_ID_FILE=str(marker),
                                     PATH=folder + os.pathsep + os.environ['PATH'])
            self.assertNotEqual(0, result.returncode)
            self.assertIn('cluster identity mismatch', result.stderr)
            self.assertNotIn('DROP DATABASE', (self.backups / 'queries').read_text())
            self.assertTrue(expired.exists())
            self.assertTrue(safety.exists())
            self.assertTrue(fragment.exists())
            self.assertEqual(before, clock.read_bytes())

    def test_retention_requires_a_new_matching_manifest_for_every_database(self):
        for failure in ('FAIL_DB', 'WRONG_DB', 'OLD_DB', None):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                self.published(folder, clock_recorded=True)
                last = self.backups / 'last'
                last.mkdir()
                for database in ('chronicle', 'trial'):
                    previous = last / f'{database}-20261030-020000.sql.gz'
                    previous.write_bytes(gzip.compress(DUMP))
                    selfcheck.publish_backup(previous, database, {'system_identifier': '123'})
                expired = self.backups / 'daily/chronicle-20261030.sql.gz'
                safety = self.backups / 'pre-restore-expired.sql.gz'
                fragment = last / 'chronicle-20261030-020000.sql.gz.partial'
                for path in (expired, safety, fragment):
                    path.write_bytes(gzip.compress(DUMP))
                    os.utime(path, (0, 0))
                clock = self.backups / '.backup-retention-clock.json'
                before = clock.read_bytes()
                hooks = root / 'hooks'
                hooks.mkdir()
                hook = hooks / '50-prune-pre-operation-dumps'
                hook.write_bytes((Path(selfcheck.__file__).parents[1] / 'backup-prune-hook.sh').read_bytes())
                hook.chmod(0o755)
                previous_files = {p.name: p.read_bytes() for p in last.iterdir()}
                result = self.run_backup(folder, selfcheck_status=0, hooks=hooks, PRE_OP_BACKUP_KEEP_DAYS='1',
                                         BACKUP_LATEST_TYPE='symlink', POSTGRES_DB='chronicle,trial',
                                         **({failure: 'trial'} if failure else {}))
                self.assertEqual(bool(failure), bool(result.returncode), result.stderr)
                for path in (expired, safety, fragment):
                    self.assertEqual(bool(failure), path.exists(), result.stderr)
                self.assertEqual(not failure, (last / 'chronicle-latest.sql.gz').exists())
                if failure:
                    self.assertEqual(before, clock.read_bytes())
                    self.assertEqual(previous_files, {p.name: p.read_bytes() for p in last.iterdir() if not p.name.startswith('.')})
                    self.assertIn('retention blocked', result.stderr)
                    self.assertFalse([p for p in self.backups.glob('.backup-stage/last/*') if not p.name.startswith('.')])

    def test_repeated_second_database_failures_discard_staged_and_killed_run_data(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            stage = self.backups / '.backup-stage/last'
            stage.mkdir(parents=True)
            old = stage / 'chronicle-20261030-020000.sql.gz'
            old.write_bytes(gzip.compress(DUMP))
            selfcheck.publish_backup(old, 'chronicle', {'system_identifier': '123'})
            (stage / 'trial-20261030-020000.sql.gz.partial').write_bytes(b'interrupted')
            (self.backups / 'last').mkdir()
            os.link(old, self.backups / 'last' / old.name)
            for run in ('first', 'second'):
                image = Path(folder) / run
                image.mkdir()
                result = self.run_backup(image, selfcheck_status=0, POSTGRES_DB='chronicle,trial', FAIL_DB='trial')
                self.assertIn('cluster identity mismatch', result.stderr)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual([], list(self.backups.rglob('last/*.sql.gz*')))
                self.assertEqual([], list(self.backups.rglob('*-verified.json')))

    def test_retention_timeout_does_not_publish_or_keep_staged_dumps(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            (Path(folder) / 'sitecustomize.py').write_text(
                'import sys, time\nif sys.argv[1:2] == ["retain"]: time.sleep(5)\n')
            result = self.run_backup(folder, selfcheck_status=0, BACKUP_VERIFY_TIMEOUT_SECONDS='1',
                                     PYTHONPATH=os.pathsep.join((folder, str(Path(selfcheck.__file__).parents[1]))))
            self.assertNotEqual(0, result.returncode)
            self.assertIn('retention blocked', result.stderr)
            self.assertEqual([], list(self.backups.rglob('last/*.sql.gz*')))
            self.assertFalse(self.marker.exists())

    def test_stage_cleanup_preserves_advertised_and_unrelated_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            live = root / 'last/chronicle-20261030-020000.sql.gz'
            live.parent.mkdir()
            live.write_bytes(gzip.compress(DUMP))
            selfcheck.publish_backup(live, 'chronicle', {'system_identifier': '123'})
            stage = selfcheck.reset_stage(root)
            os.link(live, stage / live.name)
            (stage / 'chronicle-verified.json').write_bytes((live.parent / 'chronicle-verified.json').read_bytes())
            unrelated = stage / 'notes.txt'
            unrelated.write_text('keep')
            selfcheck.reset_stage(root)
            self.assertTrue(live.is_file())
            self.assertEqual('keep', unrelated.read_text())

    def test_failed_second_link_rolls_back_the_first_before_marker_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            (Path(folder) / 'sitecustomize.py').write_text(
                'import os\nlink = os.link\ndef guarded(source, target):\n'
                '    if target.name.startswith("trial-"): raise OSError("fixture link failure")\n'
                '    link(source, target)\nos.link = guarded\n')
            result = self.run_backup(folder, selfcheck_status=0, POSTGRES_DB='chronicle,trial',
                                     PYTHONPATH=os.pathsep.join((folder, str(Path(selfcheck.__file__).parents[1]))))
            self.assertNotEqual(0, result.returncode)
            self.assertIn('fixture link failure', result.stderr)
            self.assertEqual([], list(self.backups.rglob('last/*.sql.gz*')))
            self.assertEqual([], list(self.backups.rglob('*-verified.json')))

    def test_prior_cluster_and_unidentified_markers_cannot_authorize_retention(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            path = self.backups / 'last/chronicle-20261030-020000.sql.gz'
            path.parent.mkdir()
            for source in ({}, {'system_identifier': '456'}):
                path.write_bytes(gzip.compress(DUMP))
                selfcheck.publish_backup(path, 'chronicle', source)
                with self.assertRaisesRegex(ValueError, 'cluster identity'):
                    selfcheck.verified_backup(self.backups, 'chronicle', '', require_fresh=False,
                                              expected_system_identifier='123')

    def test_upgrade_without_a_retention_clock_preserves_unexpired_history_on_a_fast_host(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            verified = self.backups / 'last/chronicle-verified.sql.gz'
            verified.parent.mkdir()
            verified.write_bytes(gzip.compress(DUMP))
            selfcheck.publish_backup(verified, 'chronicle', {})
            older = self.backups / 'daily/chronicle-20261030.sql.gz'
            import time
            previous_clock = time.time() - 365 * 86400
            os.utime(older, (previous_clock, previous_clock))
            result = self.run_backup(folder, selfcheck_status=0)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertTrue(older.is_file(), 'first upgraded run credited unobserved wall time to retention')

    def test_unreadable_retention_clock_keeps_publishing_a_new_verified_dump(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            older = self.backups / 'daily/chronicle-20261030.sql.gz'
            os.utime(older, (0, 0))
            (self.backups / '.backup-retention-clock.json').mkdir()
            result = self.run_backup(folder, selfcheck_status=0, BACKUP_LATEST_TYPE='symlink')
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("Chronicle keeps every backup for now, because Chronicle cannot check the computer's clock",
                          result.stderr)
            self.assertTrue(older.exists())
            marker = json.loads((self.backups / 'last/chronicle-verified.json').read_text())
            latest = self.backups / 'last/chronicle-latest.sql.gz'
            self.assertTrue(latest.samefile(self.backups / 'last' / marker['file']))
            self.assertTrue(latest.samefile(self.marker.read_text().strip()))

    def test_full_backup_volume_never_authorizes_early_pruning(self):
        for clock_ok, recovery_ok in ((True, True), (False, True), (True, False)):
            with self.subTest(clock_ok=clock_ok, recovery_ok=recovery_ok), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                self.published(folder, clock_recorded=True)
                last = self.backups / 'last'
                last.mkdir()
                verified = last / 'chronicle-20261030-020000.sql.gz'
                if recovery_ok:
                    verified.write_bytes(gzip.compress(DUMP))
                    selfcheck.publish_backup(verified, 'chronicle', {})
                expired = self.backups / 'daily/chronicle-20261030.sql.gz'
                os.utime(expired, (0, 0))
                if not clock_ok:
                    record = self.backups / '.backup-retention-clock.json'
                    sample = json.loads(record.read_text())
                    record.write_text(json.dumps(dict(sample, wall=sample['wall'] - 86400,
                                                      prune_wall=sample.get('prune_wall', sample['wall']) - 86400)))

                (root / 'sitecustomize.py').write_text('''import errno, os
from pathlib import Path
from types import SimpleNamespace
from chronicle_ops import receipts
expired = Path(os.environ["BACKUP_DIR"]) / "daily/chronicle-20261030.sql.gz"
persist = receipts.write_json
def write_json(path, value):
    if path.name == ".backup-retention-clock.json" and expired.exists():
        raise OSError(errno.ENOSPC, "fixture backup volume is full")
    persist(path, value)
receipts.write_json = write_json
def statvfs(path):
    return SimpleNamespace(f_bavail=0 if expired.exists() else 4 * 1024**3, f_frsize=1)
os.statvfs = statvfs
''')
                result = self.run_backup(folder, selfcheck_status=0, MIN_FREE_DISK_GIB='1',
                                         PYTHONPATH=os.pathsep.join((str(root), str(Path(__file__).resolve().parents[2] / 'selfhost'))))
                self.assertIn('under MIN_FREE_DISK_GIB', result.stderr)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual(recovery_ok, verified.exists(), result.stderr)
                self.assertTrue(expired.exists(), result.stderr)

    def test_a_failed_unlink_does_not_cancel_the_backup_or_other_pruning(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = Path(__file__).resolve().parents[2] / 'selfhost'
            self.published(folder, clock_recorded=True)
            last = self.backups / 'last'
            last.mkdir()
            verified = last / 'chronicle-20261030-020000.sql.gz'
            verified.write_bytes(gzip.compress(DUMP))
            selfcheck.publish_backup(verified, 'chronicle', {})
            expired = self.backups / 'daily/chronicle-20261030.sql.gz'
            denied = (self.backups / 'daily/chronicle-20261031.sql.gz',
                      self.backups / 'pre-restore-denied.sql.gz')
            for path in (expired, *denied):
                path.write_bytes(gzip.compress(DUMP))
                os.utime(path, (0, 0))
            (root / 'sitecustomize.py').write_text('''import errno
from pathlib import Path
unlink = Path.unlink
def guarded(path, *args, **kwargs):
    if path.name in ("chronicle-20261031.sql.gz", "pre-restore-denied.sql.gz"):
        raise PermissionError(errno.EACCES, "fixture cannot unlink")
    return unlink(path, *args, **kwargs)
Path.unlink = guarded
''')
            hooks = root / 'hooks'
            hooks.mkdir()
            hook = hooks / '50-prune-pre-operation-dumps'
            hook.write_bytes((source / 'backup-prune-hook.sh').read_bytes())
            hook.chmod(0o755)
            result = self.run_backup(folder, selfcheck_status=0, hooks=hooks, PRE_OP_BACKUP_KEEP_DAYS='1',
                                     PYTHONPATH=os.pathsep.join((str(root), str(source))))
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertTrue(verified.exists())
            self.assertFalse(expired.exists())
            for path in denied:
                self.assertTrue(path.exists())
                self.assertIn(str(path), result.stderr)

    def test_a_failed_backup_withdraws_the_earlier_success_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            result = self.run_backup(folder)
            self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn('Restore self-check FAIL: fixture', result.stderr)
            self.assertFalse(self.marker.exists())
            with patch.dict(os.environ, BACKUP_SUCCESS_MARKER=str(self.marker)):
                self.assertEqual(1, selfcheck.main(['health']))

    def test_an_overlapping_run_fails_without_touching_the_holders_state(self):
        import fcntl
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder)
            with open(self.backups / '.backup.lock', 'a+') as holder:
                fcntl.flock(holder, fcntl.LOCK_EX)
                before = sorted(path.relative_to(self.backups) for path in self.backups.rglob('*'))
                result = self.run_backup(folder, selfcheck_status=0)
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertIn('Backup skipped: another backup run is still publishing', result.stderr)
                self.assertEqual(before, sorted(path.relative_to(self.backups) for path in self.backups.rglob('*')))
                self.assertEqual(self.marker.read_text(), str(self.backups / 'daily/chronicle-20261030.sql.gz') + '\n')
                # The holder keeps its lock and finishes the slot.
                with open(self.backups / '.backup.lock') as probe, self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_low_disk_names_recovery_holds_and_cleanup_command(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, BACKUP_DIR=folder,
                CHRONICLE_POSTGRES_ID_FILE=str(Path(folder) / 'system-id'), MIN_FREE_DISK_GIB='999999'):
            (Path(folder) / '.chronicle-upgrade.lock.dump').touch()
            with self.assertRaisesRegex(RuntimeError, r'\.chronicle-upgrade\.lock\.dump.*chronicle verify'):
                selfcheck.prepare_backup()

    def test_expired_safety_dumps_survive_low_disk_rejection(self):
        import time
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as folder:
            self.published(folder, clock_recorded=True)
            verified = self.backups / 'last/chronicle-verified.sql.gz'
            verified.parent.mkdir()
            verified.write_bytes(gzip.compress(DUMP))
            selfcheck.publish_backup(verified, 'chronicle', {})
            hooks = Path(folder) / 'hooks'
            hooks.mkdir()
            hook = hooks / '50-prune-pre-operation-dumps'  # the overlays/backups.yml mount name
            hook.write_bytes((root / 'selfhost/backup-prune-hook.sh').read_bytes())
            hook.chmod(0o755)
            expired = self.backups / 'pre-restore-20261001-000000.sql.gz'
            fresh = self.backups / 'pre-restore-20261030-000000.sql.gz'
            for path in (expired, fresh):
                path.write_bytes(gzip.compress(DUMP))
            old = time.time() - 3 * 24 * 60 * 60
            os.utime(expired, (old, old))
            result = self.run_backup(folder, hooks=hooks, PRE_OP_BACKUP_KEEP_DAYS='1', MIN_FREE_DISK_GIB='999999')
            self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn('under MIN_FREE_DISK_GIB', result.stderr)
            self.assertTrue(expired.exists())
            self.assertTrue(fresh.exists())
        # The backup runbook promises exactly this order to the operator.
        guide = ' '.join((root / 'selfhost/docs/BACKUP-RESTORE.md').read_text().split())
        self.assertIn('A failed identity check or low disk space leaves existing copies in place.', guide)


class SelfcheckDatabaseTests(PgTdeFixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.load_application_fixture()
        cls.sql("CREATE TABLE public.battery_telemetry (sample_id text); "
                "INSERT INTO public.battery_telemetry VALUES ('battery-1'), ('battery-2'), ('battery-3'); "
                "INSERT INTO public.studies (study_id) VALUES ('00000000-0000-0000-0000-000000000001');")

    def test_snapshot_fingerprints_do_not_report_rollbacks_unless_the_read_fails(self):
        # The minimal restore fixture predates the coverage function used by the snapshot exporter.
        self.sql("""CREATE FUNCTION public.chronicle_coverage()
                    RETURNS TABLE(system_identifier bigint, timeline int, current_lsn pg_lsn)
                    LANGUAGE sql AS $$ SELECT system_identifier, 1, pg_current_wal_lsn() FROM pg_control_system() $$;""")
        self.addCleanup(self.sql, "DROP FUNCTION public.chronicle_coverage();")
        counter = "SELECT xact_rollback FROM pg_stat_database WHERE datname = current_database();"
        before = self.sql(counter)
        result = self.docker("exec", "-i", "--user", "0", "-e", "PGUSER=" + self.database_user,
                             "-e", "PGOPTIONS=", "-e", "PYTHONPATH=/selfhost/backup-image",
                             self.container, "python3", "-B", "-", data=br"""
import hashlib
import os
import tempfile
import restic_set as backup

db = "chronicle"
with tempfile.NamedTemporaryFile(mode="w") as identity:
    identity.write(backup.selfcheck.psql(db, "SELECT system_identifier FROM pg_control_system()"))
    identity.flush()
    os.environ["CHRONICLE_POSTGRES_ID_FILE"] = identity.name
    with backup.snapshot(db) as (sid, _):
        prefix = backup.snapshot_sql(sid)
        hashes = backup.inventory(db, prefix)["fingerprints"]
        backup.consent_check.capture(db, prefix, hashes)
        assert hashes["public.battery_telemetry"]["sha256"] == hashlib.sha256(b"battery-1\nbattery-2\nbattery-3\n").hexdigest()
    print(backup.selfcheck.psql(db, "SELECT xact_rollback FROM pg_stat_database WHERE datname = current_database()"))
    try:
        with backup.snapshot(db) as (sid, _):
            backup.fingerprint(db, backup.snapshot_sql(sid), "public.missing_table", "id")
    except RuntimeError:
        pass
    else:
        raise AssertionError("a failed COPY must abort the snapshot")
""")
        self.assertEqual(before, result.decode().strip())
        self.assertGreater(int(self.sql(counter)), int(before))

    def test_a_dump_missing_battery_rows_is_rejected_without_publication(self):
        directory = self.work / 'missing-battery/last'
        directory.mkdir(parents=True)
        result = subprocess.run(['docker', 'exec', '--user', '0', '-e', 'PGHOST=127.0.0.1',
                                 '-e', 'PGUSER=' + self.database_user, self.container,
                                 'python3', '/selfhost/backup-image/selfcheck.py', 'dump', 'chronicle',
                                 self.container_path(directory / 'chronicle-missing.sql.gz'), '-Z1', '--no-owner',
                                 '--exclude-table-data=public.battery_telemetry'], capture_output=True, text=True, timeout=120)
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn('battery_telemetry row count mismatch', result.stderr)
        self.assertEqual([], list(directory.glob('*.sql.gz*')))
        self.assertFalse((directory / 'chronicle-verified.json').exists())

    def test_complete_dump_records_every_restored_tables_counts(self):
        directory = self.work / 'complete/last'
        directory.mkdir(parents=True)
        self.docker('exec', '--user', '0', '-e', 'PGHOST=127.0.0.1', '-e', 'PGUSER=' + self.database_user,
                    self.container, 'python3', '/selfhost/backup-image/selfcheck.py', 'dump', 'chronicle',
                    self.container_path(directory / 'chronicle-complete.sql.gz'), '-Z1', '--no-owner')
        marker = json.loads(self.docker('exec', '--user', '0', self.container, 'cat',
                                       self.container_path(directory / 'chronicle-verified.json')))
        self.assertEqual(3, marker['row_counts']['public.battery_telemetry'])
        self.assertEqual(1, marker['row_counts']['public.audit'])
        self.assertEqual(1, marker['row_counts']['public.studies'])
        self.assertEqual(self.public_table_count(), len(marker['row_counts']))

    def public_table_count(self):
        return int(self.sql("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p');"))
