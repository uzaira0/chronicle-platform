import errno
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "selfhost"))
from chronicle_ops.common import application_services
from chronicle_ops.dump import EXIT_REJECTED_BEFORE_MUTATION, RESTORE_MUTATION_MARKER, safe_dump
from chronicle_ops.restore import EXIT_RESTORE_TRANSACTION_ROLLED_BACK, Interrupted, Restore, RestoreError, RestoreOutcome, resolve_host_path


DUMP = (b"-- PostgreSQL database dump\n\\restrict fixture\nSET statement_timeout = 0;\n"
        b"\\unrestrict fixture\n-- PostgreSQL database dump complete\n")


class MemoryFiles:
    def __init__(self):
        self.dirs = {"/deployment", "/deployment/backups", "/deployment/backups/last"}
        self.files = {"/deployment/backups/last/chronicle-latest.sql.gz": gzip.compress(DUMP, mtime=0)}
        self.links = {}
        self.faults = {}
        self.history = []
        self.free = 1 << 40

    def fault(self, action, path):
        error = self.faults.get((action, str(path)))
        if error:
            raise error

    def mkdir(self, path, **kwargs):
        self.fault("mkdir", path)
        key = str(path)
        if self.exists(key):
            if kwargs.get("exist_ok") and key in self.dirs:
                return
            raise FileExistsError(key)
        self.dirs.add(key)
        self.history.append(("mkdir", key, kwargs.get("mode")))

    def publish(self, path, files, *, dump=None, digest=None, approved=None, backups=None):
        """publish_journal: the marker appears only together with its complete metadata."""
        self.fault("publish", path)
        key = str(path)
        if self.exists(key):
            raise FileExistsError(key)
        self.dirs.add(key)
        for name, content in files.items():
            self.files[key + "/" + name] = content.encode()
        self.history.append(("publish", key, dict(files)))

    def exists(self, path):
        key = str(path)
        return key in self.dirs or key in self.files or key in self.links

    def resolve(self, path, strict=False):
        self.fault("resolve", path)
        path = Path(self.links.get(str(path), str(path)))
        if strict and not self.exists(path):
            raise FileNotFoundError(str(path))
        return path

    def chmod(self, path, mode):
        self.fault("chmod", path)
        self.history.append(("chmod", str(path), mode))

    def write_text(self, path, value):
        self.fault("write", path)
        self.files[str(path)] = value.encode()
        self.history.append(("write", str(path), value))

    def replace(self, source, target):
        self.fault("replace", target)
        self.files[str(target)] = self.files.pop(str(source))
        self.history.append(("replace", str(target), self.files[str(target)]))

    def retire(self, source, target):
        self.fault("retire", source)
        self.dirs.remove(str(source))
        self.dirs.add(str(target))
        for key in list(self.files):
            if Path(key).parent == source:
                self.files[str(target / Path(key).name)] = self.files.pop(key)

    def unlink(self, path, missing_ok=False):
        self.fault("unlink", path)
        self.files.pop(str(path), None)
        self.links.pop(str(path), None)

    def rmdir(self, path):
        self.fault("rmdir", path)
        if any(name.startswith(str(path) + "/") for name in self.files):
            raise OSError("not empty")
        self.dirs.remove(str(path))

    def private_copy(self, source, directory):
        self.fault("copy", source)
        target = Path(directory) / ".reviewed-restore.fixture.sql.gz"
        self.files[str(target)] = self.files[str(source)]
        return target

    def open_gzip(self, path, mode):
        self.fault("gzip", path)
        return gzip.GzipFile(fileobj=io.BytesIO(self.files[str(path)]), mode=mode)

    def statvfs(self, path):
        self.fault('statvfs', path)
        return SimpleNamespace(f_bavail=self.free, f_frsize=1)

    def stat(self, path):
        self.fault('stat', path)
        if str(path) in self.dirs:
            return SimpleNamespace(st_size=0)
        if str(path) not in self.files:
            raise FileNotFoundError(str(path))
        return SimpleNamespace(st_size=len(self.files[str(path)]))

    def patches(self):
        return [
            patch.object(Path, "mkdir", lambda path, **kw: self.mkdir(path, **kw)),
            patch.object(Path, "resolve", lambda path, strict=False: self.resolve(path, strict)),
            patch.object(Path, "exists", lambda path: self.exists(path)),
            patch.object(Path, "is_dir", lambda path: str(path) in self.dirs),
            patch.object(Path, "is_file", lambda path: str(path) in self.files),
            patch.object(Path, "is_symlink", lambda path: str(path) in self.links),
            patch.object(Path, "iterdir", lambda path: (Path(key) for key in [*self.files, *self.links]
                                                       if Path(key).parent == path)),
            patch.object(Path, "stat", lambda path: self.stat(path)),
            patch.object(Path, "chmod", lambda path, mode: self.chmod(path, mode)),
            patch.object(Path, "write_text", lambda path, value, **kw: self.write_text(path, value)),
            patch.object(Path, "unlink", lambda path, missing_ok=False: self.unlink(path, missing_ok)),
            patch.object(Path, "rmdir", lambda path: self.rmdir(path)),
            patch("chronicle_ops.restore.os.replace", self.replace),
            patch("chronicle_ops.receipts.durable_replace", self.retire),
            patch("chronicle_ops.receipts.write_json", lambda path, data: self.write_text(path, json.dumps(data))),
            patch("chronicle_ops.database_identity.sync_directory"),
            patch("chronicle_ops.database_identity.read_identity", lambda path: self.files[str(path)].decode().strip()
                  if str(path) in self.files else None),
            patch("chronicle_ops.restore.publish_journal", self.publish),
            patch("chronicle_ops.restore.os.path.lexists", self.exists),
            patch.object(Path, "open", lambda path, mode, **kw: io.BytesIO(self.files[str(path)])
                         if 'b' in mode else io.StringIO(self.files[str(path)].decode())),
            patch("chronicle_ops.dump.gzip.open", self.open_gzip),
            patch("chronicle_ops.restore.private_copy", self.private_copy),
            patch("chronicle_ops.restore.os.statvfs", self.statvfs),
        ]


class FakeRunner:
    def __init__(self, fs):
        self.fs = fs
        self.calls = []
        self.fail_at = {}
        self.outputs = {}
        self.errors = {}  # call number -> what Compose wrote to stderr, for a caller that pipes it
        self.services = "postgres\nbackend\nweb\ndb-init\ndb-backup\nrestore"
        self.startup = "postgres\nbackend\nweb\ndb-init\ndb-backup\nca-export"
        self.before = "postgres\nbackend\nweb\ndb-backup"
        self.after = "postgres"
        self.ps_count = 0
        self.hook = None

    def compose(self, *args, capture=False, quiet=False, **options):  # check/env: the caller reads returncode.
        status, output = self(["dc", *args], capture=capture, quiet=quiet)
        errors = self.errors.get(len(self.calls)) if options.get("stderr") == subprocess.PIPE else None
        return SimpleNamespace(returncode=status, stdout=output, stderr=errors)

    def __call__(self, args, capture=False, quiet=False):
        self.calls.append((args, capture, quiet))
        number = len(self.calls)
        if self.hook:
            self.hook(number, args)
        if "run" in args and "restore" in args and self.fail_at.get(number) != EXIT_REJECTED_BEFORE_MUTATION:
            self.fs.files["/deployment/backups/" + RESTORE_MUTATION_MARKER] = b"mutation started\n"
        if number in self.fail_at:
            failure = self.fail_at[number]
            if isinstance(failure, BaseException):
                raise failure
            return failure, ""
        if number in self.outputs:
            return 0, self.outputs[number]
        if args[:5] == ["dc", "--profile", "restore", "config", "--services"]:
            return 0, self.services
        if args[:5] == ["dc", "--profile", "restore", "ps", "--status"]:
            self.ps_count += 1
            return 0, self.before if self.ps_count == 1 else self.after
        if args == ["dc", "config", "--services"]:
            return 0, self.startup
        return 0, ""


class RestoreTests(unittest.TestCase):
    lock = "/deployment/.chronicle-restore.lock"
    dump_path = "/deployment/backups/last/chronicle-latest.sql.gz"

    def setUp(self):
        self.fs = MemoryFiles()
        self.runner = FakeRunner(self.fs)
        self.out, self.err = io.StringIO(), io.StringIO()
        for item in self.fs.patches() + [patch("sys.stdout", self.out), patch("sys.stderr", self.err),
                                       patch.dict(os.environ, CHRONICLE_OPS_PROJECT='fixture'),
                                       patch("chronicle_ops.restore.require_restore_runtime"),
                                       patch("chronicle_ops.database_identity.restore_preflight",
                                             side_effect=lambda state, expected, replace, **kw: (expected or '123', False)),
                                       patch("chronicle_ops.database_identity.record_init_keyring"),
                                       patch("chronicle_ops.database_identity.restore_target", return_value='123'),
                                       patch("chronicle_ops.database_identity.postgres_container", return_value='container-1'),
                                       patch("chronicle_ops.database_identity.recorded", return_value='123'),
                                       patch("chronicle_ops.database_identity.config_json", return_value={}),
                                       patch("chronicle_ops.database_identity.running_cluster", return_value='123'),
                                       patch("chronicle_ops.restore.compose", self.runner.compose),
                                       patch("chronicle_ops.restore.acquire_operation_lock", return_value=None),
                                       patch("chronicle_ops.restore.release_operation_lock"),
                                       patch("chronicle_ops.restore.write_text", self.fs.write_text),
                                       patch("chronicle_ops.restore.finish_operation") ]:
            item.start()
            self.addCleanup(item.stop)
        self.operation = Restore("/deployment", "/deployment/backups", "", self.digest(), "17",
                                 False, True, False, "123")

    def digest(self):
        return hashlib.sha256(self.fs.files[self.dump_path]).hexdigest()

    def phases(self):
        return [(row[2]["phase"] if row[0] == "publish" else row[2].decode()).strip() for row in self.fs.history
                if row[:2] in (("publish", self.lock), ("replace", self.lock + "/phase"))]

    def args(self):
        return [row[0] for row in self.runner.calls]

    def recovery(self):
        return [args for args in self.args() if "--no-deps" in args and "--force-recreate" not in args and args[1] == "up"]

    def test_success_order_permissions_and_profile(self):
        self.assertEqual(self.operation.execute(), 0)
        self.assertEqual(self.phases(), ["prepared", "stopping-services", "restoring",
                                        "database-restored", "starting-services", "verified"])
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertEqual(self.args()[2], ["dc", "stop", *application_services(self.runner.services.splitlines())])
        self.assertEqual(self.args()[4], ["dc", "--profile", "restore", "run", "--rm", "--no-deps", "-e",
                                         "CHRONICLE_RESTORE_ORCHESTRATED=true", "-e", "CHRONICLE_RESTORE_TARGET=123", "-e",
                                         "CHRONICLE_RESTORE_TRUSTED_SHA256=" + self.digest(),
                                         "-e", "RESTORE_FILE=/backups/.reviewed-restore.fixture.sql.gz", "restore"])
        self.assertEqual(self.args()[6], ["dc", "up", "--no-start",
                                         "--remove-orphans", "--force-recreate", "--renew-anon-volumes", "postgres"])
        self.assertEqual(self.args()[7], ["dc", "up", "--no-deps", "--force-recreate", "--renew-anon-volumes",
                                         "--exit-code-from", "db-init", "db-init"])
        wait = ["dc", "up", "-d", "--wait", "--wait-timeout", "17", "--no-deps",
                "--force-recreate", "--renew-anon-volumes"]
        self.assertEqual(self.args()[8:10], [wait + ["backend", "web"], wait + ["db-backup"]])
        self.assertEqual(self.args()[10], ["dc", "run", "--rm", "--no-deps", "ca-export"])
        self.assertEqual(self.recovery(), [])
        fields, = [row[2] for row in self.fs.history if row[:2] == ('publish', self.lock)]
        self.assertEqual({'project': 'fixture', 'target': '123', 'digest': self.digest(),
                          'mode': 'in-place', 'initialize': False, 'keyring_sha256': None, 'abandon': False},
                         json.loads(fields.pop('restore-review')))
        self.assertEqual({"owner-pid": "123\n", "restore-file": "/backups/last/chronicle-latest.sql.gz\n",
                          "phase": "prepared\n", "database-id": "123\n"}, fields)
        self.assertIn(("chmod", self.lock + "/.phase.123", 0o600), self.fs.history)

    def test_a_bundle_install_tells_the_restore_container_its_release(self):
        from chronicle_ops.dump import backup_release_header
        from chronicle_ops.release import UPGRADE_FROM_MINIMUM
        # restore.sh refuses a dump from a newer release; in a bundle it learns the installed one from the manifest.
        self.fs.files["/bundle/release-manifest.json"] = json.dumps({"release_version": UPGRADE_FROM_MINIMUM}).encode()
        # Every post-reset producer stamps its release first.
        self.fs.files[self.dump_path] = gzip.compress(backup_release_header(UPGRADE_FROM_MINIMUM), mtime=0) + gzip.compress(DUMP, mtime=0)
        self.operation.digest = self.digest()
        read_text = Path.read_text
        with patch.object(Path, "cwd", return_value=Path("/bundle/selfhost")), \
             patch.object(Path, "read_text", lambda path, **kw: self.fs.files[str(path)].decode()
                          if str(path) in self.fs.files else read_text(path, **kw)):
            self.assertEqual(self.operation.execute(), 0, self.err.getvalue())
        self.assertEqual(self.args()[4], ["dc", "--profile", "restore", "run", "--rm", "--no-deps", "-e",
                                         "CHRONICLE_RESTORE_ORCHESTRATED=true", "-e", "CHRONICLE_RESTORE_TARGET=123", "-e", f"RELEASE_VERSION={UPGRADE_FROM_MINIMUM}", "-e",
                                         "CHRONICLE_RESTORE_TRUSTED_SHA256=" + self.digest(),
                                         "-e", "RESTORE_FILE=/backups/.reviewed-restore.fixture.sql.gz", "restore"])

    def test_no_start(self):
        self.operation.no_start = True
        self.assertEqual(self.operation.execute(), 0)
        # Same-release --no-start runs the ordinary restore; only Rollback asks for the rollback continuity proof.
        self.assertEqual(self.args()[4], ["dc", "--profile", "restore", "run", "--rm", "--no-deps", "-e",
                                         "CHRONICLE_RESTORE_ORCHESTRATED=true", "-e", "CHRONICLE_RESTORE_TARGET=123", "-e",
                                         "CHRONICLE_RESTORE_TRUSTED_SHA256=" + self.digest(),
                                         "-e", "RESTORE_FILE=/backups/.reviewed-restore.fixture.sql.gz", "restore"])
        self.assertFalse(any(args[:2] == ["dc", "up"] for args in self.args()))
        self.assertIn("/deployment/.chronicle-stopped", self.fs.files)
        self.assertEqual(self.phases()[-1], "database-restored")
        self.assertIn("The restore is complete. Chronicle stays stopped", self.out.getvalue())
        self.assertIn("chronicle up", self.out.getvalue())

    def test_rollback_continuity_rejection_preserves_destructive_phase(self):
        self.operation.no_start = self.operation.rollback = True
        self.operation.expected_target = '123'
        self.runner.fail_at[5] = 45
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("CHRONICLE_RESTORE_ROLLBACK=true", self.args()[4])
        self.assertEqual(self.fs.files[self.lock + "/phase"], b"restoring\n")
        self.assertEqual(self.recovery(), [])
        self.assertFalse(any(args[:2] == ["dc", "up"] for args in self.args()))

    def test_rollback_replays_continuity_before_previous_writers(self):
        self.runner.services += "\nmigrate\nca-export"
        self.runner.fail_at[5] = EXIT_RESTORE_TRANSACTION_ROLLED_BACK
        self.assertEqual(self.operation.execute(), 1)
        self.assertEqual(self.recovery(), [
            ["dc", "up", "--no-deps", "--exit-code-from", "migrate", "migrate"],
            *self.expected_restart(),
        ])
        self.assertNotIn(self.lock, self.fs.dirs)

    def test_failed_checkpoint_replay_keeps_lock_and_writers_stopped(self):
        self.runner.services += "\nmigrate"
        self.runner.fail_at = {5: EXIT_RESTORE_TRANSACTION_ROLLED_BACK, 6: 1}
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn(self.lock, self.fs.dirs)
        self.assertEqual([args[-1] for args in self.recovery()], ["migrate"])

    def test_recover_unchanged_local_https_runs_ca_export_separately(self):
        self.runner.services += "\nmigrate\nca-export"
        with patch.object(self.operation, "restore_database", side_effect=Interrupted(signal.SIGHUP)):
            self.assertEqual(self.operation.execute(), 128 + signal.SIGHUP)
        self.assertIn(self.lock, self.fs.dirs)
        recovery = Restore(self.operation.root, self.operation.backups, "", "", "17", False, True)
        self.assertEqual(recovery.execute(recover=True), 0, self.err.getvalue())
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertFalse(any("ca-export" in args for args in self.recovery()))
        self.assertEqual(self.args()[-1], ["dc", "run", "--rm", "--no-deps", "ca-export"])

    def test_recovery_ca_export_failure_stops_writers_and_keeps_lock(self):
        self.runner.services += "\nca-export"
        with patch.object(self.operation, "restore_database", side_effect=Interrupted(signal.SIGHUP)):
            self.assertEqual(self.operation.execute(), 128 + signal.SIGHUP)

        def fail_export(number, args):
            if args[-1] == "ca-export" and "run" in args:
                self.runner.fail_at[number] = 1

        self.runner.hook = fail_export
        recovery = Restore(self.operation.root, self.operation.backups, "", "", "17", False, True)
        self.assertEqual(recovery.execute(recover=True), 1)
        self.assertIn(self.lock, self.fs.dirs)
        self.assertEqual(self.args()[-1], ["dc", "stop", *recovery.stopped])

    def test_rollback_transaction_refusal_resumes_current_services_and_releases_lock(self):
        self.operation.no_start = True
        self.runner.fail_at[5] = EXIT_RESTORE_TRANSACTION_ROLLED_BACK
        self.assertEqual(self.operation.execute(), 1)
        self.assertEqual(self.recovery(), self.expected_restart())
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertIn("live database was preserved", self.err.getvalue())
        self.assertIn("The parts that were running before the restore are running again.", self.err.getvalue())

    def test_optional_services(self):
        self.runner.services = "postgres\nbackend\nweb\nrestore"
        remaining = ["secrets-init", "config-guard", "cert-init", "caddy-storage-init", "db-init",
                     "migrate", "backend", "web", "db-backup"]
        self.runner.startup = "\n".join(["postgres", "", *remaining])
        self.assertEqual(self.operation.execute(), 0)
        self.assertEqual(self.args()[2], ["dc", "stop", *application_services(self.runner.services.splitlines())])
        self.assertEqual([args[-1] for args in self.args()[7:] if "--exit-code-from" in args], remaining[:6])
        self.assertEqual(self.args()[-2][-2:], ['backend', 'web'])
        self.assertEqual(self.args()[-1][-1], 'db-backup')
        for command in self.args()[7:]:
            self.assertIn("--no-deps", command)
            self.assertNotIn("postgres", command)
        self.assertFalse(any(args[-1] == "ca-export" for args in self.args()))

    def expected_restart(self):
        wait = ["dc", "up", "-d", "--wait", "--wait-timeout", "17", "--no-deps"]
        return [wait + ["backend", "web"], wait + ["db-backup"]]

    def test_each_command_failure_and_exact_recovery(self):
        messages = [
            "config --services exited with status 42",
            "ps --status running --services exited with status 42",
            "Chronicle could not stop every part that writes data",
            "ps --status running --services exited with status 42",
            "Do not start Chronicle until the interrupted restore is settled",
            "Chronicle could not read the list of Chronicle's parts",
            *(["The study's data is restored, but Chronicle did not become ready"] * 4),
            "The study's data is restored, but Chronicle could not export the trial certificate authority",
        ]
        for step in range(1, len(messages) + 1):
            with self.subTest(step=step):
                self.setUp()
                self.runner.fail_at[step] = 42
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn(messages[step - 1], self.err.getvalue())
                if step in (3, 4):
                    self.assertEqual(self.recovery(), self.expected_restart())
                else:
                    self.assertEqual(self.recovery(), [])
                self.assertEqual(self.lock in self.fs.dirs, step >= 5)
                if step >= 5:
                    phase = "restoring" if step == 5 else "starting-services"
                    self.assertEqual(self.fs.files[self.lock + "/phase"], (phase + "\n").encode())
                stops = [args for args in self.args() if args[:2] == ["dc", "stop"]]
                self.assertEqual(len(stops), 2 if step >= 7 else 1 if step >= 3 else 0)
                if step >= 7:
                    self.assertEqual(self.runner.calls[-1], (stops[-1], False, True))
                self.doCleanups()

    def test_exit_1_after_mutation_keeps_lock_and_services_stopped(self):
        self.runner.fail_at[5] = 1
        self.assertEqual(1, self.operation.execute())
        self.assertTrue(self.operation.mutation_marker.exists())
        self.assertIn(self.lock, self.fs.dirs)
        self.assertEqual(b"restoring\n", self.fs.files[self.lock + "/phase"])
        self.assertFalse(any("up" in args for args in self.args()))

    def test_exit_46_releases_lock_and_recovers_previous_services(self):
        self.runner.services += "\nmigrate"
        self.runner.fail_at[5] = EXIT_REJECTED_BEFORE_MUTATION
        self.assertEqual(self.operation.execute(), 1)
        self.assertEqual(self.recovery(), self.expected_restart())
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertIn("failed before database mutation", self.err.getvalue())
        self.assertIn("The parts that were running before the restore are running again.", self.err.getvalue())

    def test_recovery_restart_failure_keeps_lock(self):
        self.runner.fail_at = {3: 42, 4: 43}
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn(self.lock, self.fs.dirs)
        self.assertIn("Chronicle could not confirm that every part started again", self.err.getvalue())
        self.assertIn("Do not start Chronicle until the interrupted restore is settled", self.err.getvalue())
        self.assertNotIn("Chronicle started the parts again", self.err.getvalue())
        self.assertNotIn("are running again.", self.err.getvalue())

    def test_recovery_reports_unverified_monitoring_without_claiming_every_part_restarted(self):
        self.runner.fail_at[3] = 42
        with patch("chronicle_ops.restore.start_split", return_value=[("grafana", "unknown")]):
            self.assertEqual(self.operation.execute(), 1)
        self.assertIn(self.lock, self.fs.dirs)
        self.assertIn("Chronicle could not confirm that every part started again", self.err.getvalue())
        self.assertNotIn("are running again.", self.err.getvalue())

    def test_compensation_never_restarts_backups_without_a_verified_live_cluster(self):
        for step, error in ((3, 42), (5, EXIT_REJECTED_BEFORE_MUTATION), (5, EXIT_RESTORE_TRANSACTION_ROLLED_BACK)):
            with self.subTest(step=step, error=error):
                self.setUp()
                self.runner.fail_at[step] = error
                with patch('chronicle_ops.database_identity.running_cluster', side_effect=ValueError('not running')):
                    self.assertEqual(self.operation.execute(), 1)
                self.assertEqual([], self.recovery())
                self.assertIn(self.lock, self.fs.dirs)
                self.doCleanups()

    def test_wrong_recreated_database_blocks_writers_and_backup(self):
        with patch('chronicle_ops.database_identity.running_cluster', side_effect=['123', ValueError('wrong cluster')]):
            self.assertEqual(self.operation.execute(), 1)
        self.assertEqual(['postgres'], [args[-1] for args in self.args() if args[1] == 'up'])
        self.assertIn(self.lock, self.fs.dirs)

    def test_pinned_target_passed_before_startup_and_checked_before_restore(self):
        self.operation.expected_target = '456'
        with patch('chronicle_ops.database_identity.restore_target', return_value='123') as target:
            self.assertEqual(1, self.operation.execute())
        target.assert_called_once_with(expected='456', timeout='17', verified=self.operation.pin_container)
        self.assertFalse(any('run' in args or 'up' in args for args in self.args()))
        self.assertIn(self.lock, self.fs.dirs)

    def test_no_previously_running_services(self):
        self.runner.before = "postgres"
        self.runner.fail_at[3] = 42
        self.assertEqual(self.operation.execute(), 1)
        self.assertEqual(self.recovery(), [])
        self.assertNotIn(self.lock, self.fs.dirs)

    def test_only_fresh_setup_authorizes_creation_and_checks_db_init_before_replay(self):
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=(None, True)), \
                patch('chronicle_ops.database_identity.restore_target', side_effect=['123', '456']) as probe:
            self.assertEqual(self.operation.execute(), 1)
        self.assertEqual({'expected': None, 'state': self.operation.root, 'fresh': True, 'replace': False, 'timeout': '17',
                          'verified': self.operation.pin_container}, probe.call_args_list[0].kwargs)
        self.assertEqual({'expected': '123', 'timeout': '17', 'verified': self.operation.pin_container}, probe.call_args_list[1].kwargs)
        self.assertEqual([['dc', 'run', '--rm', '--no-deps', '-e', 'CHRONICLE_RESTORE_TARGET=123', 'db-init']],
                         [args for args in self.args() if 'run' in args])
        self.assertIn(self.lock, self.fs.dirs)

    def test_unverified_storage_never_starts_dependencies(self):
        with patch('chronicle_ops.database_identity.restore_preflight', side_effect=ValueError('storage mismatch')) as probe:
            self.assertEqual(1, self.operation.execute())
        probe.assert_called_once_with(self.operation.root, expected=None, replace=False)
        self.assertFalse(any('run' in args or 'up' in args or 'stop' in args for args in self.args()))
        self.assertNotIn(self.lock, self.fs.dirs)

    def test_replacement_requires_exact_project_destination_and_empty_abandonment(self):
        for project, target, abandon, keyring in (
                (None, None, False, None), ('another', '123', False, None), ('fixture', None, False, None),
                ('fixture', '456', False, None), ('fixture', '0123', False, None), ('fixture', '123', True, None),
                ('fixture', 'empty', False, None), ('fixture', 'empty', True, 'a' * 64)):
            with self.subTest(project=project, target=target, abandon=abandon):
                operation = Restore('/deployment', self.operation.backups, '', self.digest(), '17', True, True,
                                    replace_database=True, target_project=project, target_system_id=target,
                                    abandon_reservation=abandon, target_keyring_sha256=keyring)
                self.assertEqual(1, operation.execute())
                self.assertFalse(any('stop' in args or 'run' in args or 'up' in args for args in self.args()))
                self.assertNotIn(self.lock, self.fs.dirs)

    def test_abandonment_requires_an_empty_pair_and_is_rechecked_after_quiescing(self):
        self.operation.replace_database = self.operation.abandon_reservation = self.operation.no_start = True
        self.operation.target_project, self.operation.target_system_id = 'fixture', 'empty'
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=(None, True)) as prepare, \
                patch('chronicle_ops.database_identity.restore_target', side_effect=ValueError('keyring changed')) as probe:
            self.assertEqual(1, self.operation.execute())
        self.assertTrue(prepare.call_args.kwargs['abandon'])
        self.assertTrue(probe.call_args.kwargs['abandon'])
        self.assertTrue(probe.call_args.kwargs['fresh'])
        self.assertFalse(any('up' in args or 'run' in args for args in self.args()))
        self.assertTrue(json.loads(self.fs.files[self.lock + '/restore-review'])['abandon'])

    def test_fence_survives_recovery_after_kill_before_reservation_or_fence_creation(self):
        from chronicle_ops.database_identity import require_no_restore, restore_fence
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=(None, True)), \
                patch.object(self.operation, 'pin_input', side_effect=Interrupted(signal.SIGHUP)):
            self.assertEqual(128 + signal.SIGHUP, self.operation.execute())
        self.assertNotIn(self.lock + '/database-id', self.fs.files)
        self.assertIsNone(restore_fence(self.operation.root))
        self.assertFalse(any('stop' in args for args in self.args()))
        def recover():
            return Restore(self.operation.root, self.operation.backups, '', '', '17', True, True).execute(recover=True)
        with patch.dict(os.environ, CHRONICLE_OPS_PROJECT='other'):
            self.assertEqual(1, recover())
        self.assertFalse(any('stop' in args for args in self.args()))
        self.assertEqual(0, recover(), self.err.getvalue())
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertEqual({"project": 'fixture', "target": 'empty', "digest": self.digest()}, restore_fence(self.operation.root))
        with self.assertRaisesRegex(ValueError, 'unfinished restore'):
            require_no_restore(self.operation.root)

    def test_unrelated_retry_cannot_replace_a_fence_or_stop_writers(self):
        from chronicle_ops.database_identity import fence_restore, restore_fence
        fence_restore(self.operation.root, project='fixture', target='empty', digest='a' * 64)
        for target, fresh in ((None, True), ('123', False)):
            with self.subTest(target=target), patch('chronicle_ops.database_identity.restore_preflight', return_value=(target, fresh)):
                self.assertEqual(1, self.operation.execute())
        self.assertFalse(any('stop' in args for args in self.args()))
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertEqual('a' * 64, restore_fence(self.operation.root)['digest'])

    def test_interrupted_abandonment_releases_only_prepared_lock_and_keeps_original_dump_fenced(self):
        from chronicle_ops.database_identity import fence_restore, restore_fence
        old = {"project": 'fixture', "target": 'empty', "digest": self.digest()}
        fence_restore(self.operation.root, **old)
        self.operation.replace_database = self.operation.abandon_reservation = True
        self.operation.target_project, self.operation.target_system_id = 'fixture', 'empty'
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=(None, True)), \
                patch.object(self.operation, 'pin_input', side_effect=Interrupted(signal.SIGHUP)):
            self.assertEqual(128 + signal.SIGHUP, self.operation.execute())
        self.assertEqual(self.digest(), json.loads(self.fs.files[self.lock + '/restore-review'])['digest'])
        self.assertEqual(old, restore_fence(self.operation.root))
        def recover(no_start):
            return Restore(self.operation.root, self.operation.backups, '', '', '17', no_start, True).execute(recover=True)
        self.assertEqual(1, recover(False))
        self.assertIn(self.lock, self.fs.dirs)
        with patch('chronicle_ops.database_identity.fence_restore') as update:
            self.assertEqual(0, recover(True), self.err.getvalue())
        update.assert_not_called()
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertEqual(old, restore_fence(self.operation.root))
        self.assertFalse(any('up' in args or 'run' in args for args in self.args()))

    def replacement(self, *, supersede=None, project='fixture', target='123', abandon=False):
        return Restore(self.operation.root, self.operation.backups, '', self.digest(), '17', True, True,
                       replace_database=True, target_project=project, target_system_id=target,
                       abandon_reservation=abandon, supersede_sha256=supersede)

    def recover_no_start(self):
        return Restore(self.operation.root, self.operation.backups, '', '', '17', True, True).execute(recover=True)

    def reject_and_recover(self, *, empty=False, status=EXIT_RESTORE_TRANSACTION_ROLLED_BACK):
        from chronicle_ops.database_identity import require_no_restore, restore_fence
        digest = self.digest()
        target = 'empty' if empty else '123'
        self.runner.fail_at[6 if empty else 5] = status
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=(None if empty else target, empty)):
            self.assertEqual(1, self.replacement(target=target).execute())
        self.assertEqual(0, self.recover_no_start(), self.err.getvalue())
        self.assertEqual({'project': 'fixture', 'target': target, 'digest': digest, 'rejected_target': '123'},
                         restore_fence(self.operation.root))
        with self.assertRaisesRegex(ValueError, 'unfinished restore'):
            require_no_restore(self.operation.root)
        self.runner.calls.clear()
        self.runner.fail_at.clear()
        self.fs.files[self.dump_path] = gzip.compress(DUMP, mtime=1)
        self.assertNotEqual(self.digest(), digest)
        return digest

    def test_confirmed_rollback_accepts_explicit_new_digest_only_for_original_project_and_destination(self):
        from chronicle_ops.database_identity import restore_fence
        rejected = self.reject_and_recover()
        for project, target, prior in (('fixture', '123', None), ('fixture', '123', 'b' * 64),
                                       ('other', '123', rejected), ('fixture', '456', rejected)):
            with self.subTest(project=project, target=target, prior=prior), \
                    patch.dict(os.environ, CHRONICLE_OPS_PROJECT=project), \
                    patch('chronicle_ops.database_identity.restore_preflight', return_value=(target, False)):
                self.assertEqual(1, self.replacement(supersede=prior, project=project, target=target).execute())
                self.assertNotIn(self.lock, self.fs.dirs)
                self.assertEqual(rejected, restore_fence(self.operation.root)['digest'])
        self.assertFalse(any('stop' in args or 'run' in args for args in self.args()))
        def before_stop(number, args):
            if 'stop' in args:
                self.assertEqual({'project': 'fixture', 'target': '123', 'digest': self.digest()},
                                 restore_fence(self.operation.root))
                review = json.loads(self.fs.files[self.lock + '/restore-review'])
                self.assertEqual((rejected, self.digest()), (review['supersede'], review['digest']))
        self.runner.hook = before_stop
        self.assertEqual(0, self.replacement(supersede=rejected).execute(), self.err.getvalue())
        self.assertIsNone(restore_fence(self.operation.root))
        self.assertTrue(any('CHRONICLE_RESTORE_TRUSTED_SHA256=' + self.digest() in args for args in self.args()))

    def test_approved_empty_retry_requires_the_same_initialized_system_id(self):
        rejected = self.reject_and_recover(empty=True, status=EXIT_REJECTED_BEFORE_MUTATION)
        with patch('chronicle_ops.database_identity.restore_reservation', return_value='pending'), \
                patch('chronicle_ops.database_identity.restore_preflight', side_effect=[('456', True), ('123', True)]):
            self.assertEqual(1, self.replacement(supersede=rejected, target='empty').execute())
            self.assertFalse(any('stop' in args or 'run' in args for args in self.args()))
            self.assertEqual(0, self.replacement(supersede=rejected, target='empty').execute(), self.err.getvalue())

    def test_missing_mutation_marker_without_confirmed_rejection_never_authorizes_another_digest(self):
        from chronicle_ops.database_identity import restore_fence
        rejected = self.digest()
        self.runner.fail_at[5] = 1
        self.assertEqual(1, self.replacement().execute())
        self.assertEqual(1, self.recover_no_start())
        self.assertIn(self.lock, self.fs.dirs)
        self.fs.files.pop('/deployment/backups/' + RESTORE_MUTATION_MARKER)
        self.assertEqual(0, self.recover_no_start())
        self.assertNotIn('rejected_target', restore_fence(self.operation.root))
        self.fs.files[self.dump_path] = gzip.compress(DUMP, mtime=1)
        self.runner.calls.clear()
        self.assertEqual(1, self.replacement(supersede=rejected).execute())
        self.assertFalse(any('stop' in args or 'run' in args for args in self.args()))

    def test_crash_before_new_approval_keeps_rejection_proof_for_retry(self):
        from chronicle_ops.database_identity import restore_fence
        rejected = self.reject_and_recover()
        old = restore_fence(self.operation.root)
        with patch('chronicle_ops.receipts.write_json', side_effect=Interrupted(signal.SIGHUP)):
            self.assertEqual(128 + signal.SIGHUP, self.replacement(supersede=rejected).execute())
        self.assertEqual(old, restore_fence(self.operation.root))
        self.assertEqual(0, self.recover_no_start(), self.err.getvalue())
        self.assertEqual(old, restore_fence(self.operation.root))
        self.assertEqual(0, self.replacement(supersede=rejected).execute(), self.err.getvalue())

    def test_crash_before_recording_rejection_allows_only_the_original_dump(self):
        from chronicle_ops.database_identity import restore_fence
        original = self.fs.files[self.dump_path]
        prior = self.digest()
        self.runner.fail_at[5] = EXIT_RESTORE_TRANSACTION_ROLLED_BACK
        with patch('chronicle_ops.database_identity.record_rejected_restore', side_effect=Interrupted(signal.SIGHUP)):
            self.assertEqual(128 + signal.SIGHUP, self.replacement().execute())
        self.assertEqual(0, self.recover_no_start(), self.err.getvalue())
        self.assertEqual({'project': 'fixture', 'target': '123', 'digest': prior}, restore_fence(self.operation.root))
        self.fs.files[self.dump_path] = gzip.compress(DUMP, mtime=1)
        self.assertEqual(1, self.replacement(supersede=prior).execute())
        self.fs.files[self.dump_path] = original
        self.assertEqual(0, self.replacement().execute(), self.err.getvalue())

    def test_crash_after_new_approval_consumes_old_proof_without_lifting_startup_block(self):
        from chronicle_ops.database_identity import restore_fence
        rejected = self.reject_and_recover()
        retry = self.replacement(supersede=rejected)
        with patch.object(retry, 'stop_services', side_effect=Interrupted(signal.SIGHUP)):
            self.assertEqual(128 + signal.SIGHUP, retry.execute())
        self.assertEqual(0, self.recover_no_start(), self.err.getvalue())
        self.assertEqual({'project': 'fixture', 'target': '123', 'digest': self.digest()},
                         restore_fence(self.operation.root))
        self.assertEqual(1, self.replacement(supersede=rejected).execute())
        self.assertEqual(0, self.replacement().execute(), self.err.getvalue())

    def test_abandonment_cannot_publish_a_new_approval_against_the_old_reservation(self):
        from chronicle_ops.database_identity import fence_restore, restore_fence
        original = {'project': 'fixture', 'target': 'empty', 'digest': 'a' * 64}
        fence_restore(self.operation.root, **original)
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=(None, True)), \
                patch('chronicle_ops.database_identity.restore_reservation', return_value='pending'), \
                patch('chronicle_ops.receipts.write_json') as publish:
            self.assertEqual(1, self.replacement(target='empty', abandon=True).execute())
            self.assertEqual(1, self.replacement(target='empty', abandon=True, supersede='a' * 64).execute())
            with self.assertRaisesRegex(ValueError, 'original reviewed dump'):
                fence_restore(self.operation.root, project='fixture', target='empty', digest=self.digest(), abandon=True)
            publish.assert_not_called()
        self.assertNotIn(self.lock, self.fs.dirs)
        self.assertFalse(any('stop' in args or 'run' in args for args in self.args()))
        self.assertEqual(original, restore_fence(self.operation.root))

    def test_fence_disappearing_before_enrollment_keeps_restore_locked(self):
        from chronicle_ops.database_identity import clear_restore_fence
        self.operation.replace_database = True
        self.operation.target_project, self.operation.target_system_id = 'fixture', '123'
        complete = self.operation.complete
        def unfenced():
            clear_restore_fence(self.operation.root, project='fixture', target='123', digest=self.digest())
            complete()
        with patch.object(self.operation, 'complete', side_effect=unfenced), \
                patch('chronicle_ops.database_identity.running_cluster') as bind:
            self.assertEqual(1, self.operation.execute())
        bind.assert_not_called()
        self.assertEqual('database-restored', self.phases()[-1])
        self.assertIn(self.lock, self.fs.dirs)
        self.assertFalse(any('up' in args for args in self.args()))

    def test_retry_after_initdb_preserves_original_empty_authorization_until_verified_replay(self):
        from chronicle_ops.database_identity import fence_restore, restore_fence
        self.operation.replace_database = self.operation.no_start = True
        self.operation.target_project, self.operation.target_system_id = 'fixture', 'empty'
        fence_restore(self.operation.root, project='fixture', target='empty', digest=self.digest())
        def bind(*args, target, pin):
            self.assertEqual('123', target)
            self.assertEqual('database-restored', self.phases()[-1])
            self.assertEqual('empty', restore_fence(self.operation.root)['target'])
            return target
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=('123', True)), \
                patch('chronicle_ops.database_identity.restore_reservation', return_value='pending'), \
                patch('chronicle_ops.database_identity.record_init_keyring') as proof, \
                patch('chronicle_ops.database_identity.running_cluster', side_effect=bind):
            self.assertEqual(0, self.operation.execute(), self.err.getvalue())
        proof.assert_called_once()
        self.assertIsNone(restore_fence(self.operation.root))
        journal, = [row[2] for row in self.fs.history if row[:2] == ('publish', self.lock)]
        self.assertEqual('empty', json.loads(journal['restore-review'])['target'])
        self.assertEqual('123\n', journal['database-id'])

    def test_journal_changes_cannot_rebind_replacement_or_bypass_review(self):
        self.operation.replace_database = self.operation.no_start = True
        self.operation.target_project, self.operation.target_system_id = 'fixture', '123'
        self.operation.target_keyring_sha256 = 'c' * 64
        self.runner.fail_at[5] = EXIT_REJECTED_BEFORE_MUTATION
        self.assertEqual(1, self.operation.execute())
        path = self.lock + '/restore-review'
        review = json.loads(self.fs.files[path])
        self.assertEqual('c' * 64, review['keyring_sha256'])
        self.runner.calls.clear()
        for changes in (None, {"project": 'other'}, {"target": '456'}, {"digest": 'a' * 64},
                        {"mode": 'in-place'}, {"keyring_sha256": 'bad'}, {"abandon": True}):
            with self.subTest(changes=changes):
                if changes is None:
                    del self.fs.files[path]
                else:
                    self.fs.files[path] = json.dumps(dict(review, **changes)).encode()
                recovery = Restore('/deployment', self.operation.backups, '', '', '17', True, True)
                self.assertEqual(1, recovery.execute(recover=True))
                self.assertTrue(self.fs.exists(self.lock))
        self.assertEqual([], self.args())

    def test_job_timeout_identifies_the_failed_stage_without_starting_writers(self):
        self.runner.fail_at[8] = subprocess.TimeoutExpired(['docker', 'compose', 'up'], 17)
        self.assertEqual(1, self.operation.execute())
        self.assertIn('startup timed out during db-init after', self.err.getvalue())
        self.assertIn('limit 17s', self.err.getvalue())
        self.assertFalse(any('backend' in args for args in self.args() if 'up' in args))
        self.assertIn(self.lock, self.fs.dirs)

    def test_new_target_failure_never_enrolls_or_starts_an_unrestored_database(self):
        for replacing, fresh, status in (
            (False, True, EXIT_REJECTED_BEFORE_MUTATION),
            (False, True, EXIT_RESTORE_TRANSACTION_ROLLED_BACK),
            (True, True, EXIT_REJECTED_BEFORE_MUTATION),
            (True, False, EXIT_REJECTED_BEFORE_MUTATION),
        ):
            with self.subTest(replacing=replacing, fresh=fresh, status=status):
                self.setUp()
                self.operation.replace_database = replacing
                target = None if fresh else '123'
                if replacing:
                    self.operation.target_project = 'fixture'
                    self.operation.target_system_id = target or 'empty'
                intent = b'replace\n' if replacing else b'fresh\n'
                def before_stop(number, args):
                    if 'stop' in args:
                        self.assertEqual(intent, self.fs.files[self.lock + '/database-intent'])
                        if target:
                            self.assertEqual(b'123\n', self.fs.files[self.lock + '/database-id'])
                self.runner.hook = before_stop
                self.runner.fail_at[6 if fresh else 5] = status
                with patch('chronicle_ops.database_identity.restore_preflight', return_value=(target, fresh)) as check, \
                        patch('chronicle_ops.database_identity.restore_target', return_value='123') as probe, \
                        patch('chronicle_ops.database_identity.running_cluster') as enroll:
                    self.assertEqual(1, self.operation.execute())
                    check.assert_called_once_with(self.operation.root, expected=None, replace=replacing,
                                                  **self.operation.replacement_options())
                    self.assertEqual(replacing, probe.call_args_list[0].kwargs['replace'])
                    self.assertEqual(target, probe.call_args_list[0].kwargs['expected'])
                    self.assertEqual(intent, self.fs.files[self.lock + '/database-intent'])
                    self.assertEqual(b'123\n', self.fs.files[self.lock + '/database-id'])
                    def recover(no_start):
                        return Restore(self.operation.root, self.operation.backups, '', '', '17',
                                       no_start, True).execute(recover=True)
                    self.assertEqual(1, recover(False))
                    self.assertIn('--recover --no-start', self.err.getvalue())
                    self.assertIn(self.lock, self.fs.dirs)
                    self.assertEqual(0, recover(True), self.err.getvalue())
                    enroll.assert_not_called()
                    self.assertFalse(any('up' in args for args in self.args()))
                    self.assertNotIn(self.lock, self.fs.dirs)
                    self.assertIn('/deployment/.chronicle-stopped', self.fs.files)
                    from chronicle_ops.database_identity import restore_fence
                    self.assertEqual({"project": 'fixture', "target": target or 'empty', "digest": self.digest(),
                                      "rejected_target": '123'},
                                     restore_fence(self.operation.root))
                self.doCleanups()

    def test_kill_before_new_cluster_id_is_known_cannot_start_empty_database(self):
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=(None, True)), \
             patch('chronicle_ops.database_identity.restore_target', side_effect=Interrupted(signal.SIGTERM)), \
             patch('chronicle_ops.database_identity.running_cluster') as enroll:
            self.assertEqual(128 + signal.SIGTERM, self.operation.execute())
            self.assertNotIn(self.lock + '/database-id', self.fs.files)
            self.assertEqual(b'fresh\n', self.fs.files[self.lock + '/database-intent'])
            recovery = Restore(self.operation.root, self.operation.backups, '', '', '17', False, True)
            self.assertEqual(1, recovery.execute(recover=True))
            self.assertIn(self.lock, self.fs.dirs)
            enroll.assert_not_called()
            self.assertFalse(any('up' in args for args in self.args()))

    def test_successful_replacement_enrolls_only_after_replay(self):
        self.operation.replace_database = self.operation.no_start = True
        self.operation.target_project = 'fixture'
        self.operation.target_system_id = '456'
        def bind(root, config, *, target, pin):
            self.assertEqual('456', target)
            self.assertEqual('database-restored', self.phases()[-1])
            self.assertIn('CHRONICLE_RESTORE_TARGET=456', self.args()[-1])
            return target
        with patch('chronicle_ops.database_identity.restore_preflight', return_value=('456', False)), \
             patch('chronicle_ops.database_identity.restore_target', return_value='456'), \
             patch('chronicle_ops.database_identity.running_cluster', side_effect=bind) as enroll:
            self.assertEqual(0, self.operation.execute(), self.err.getvalue())
            enroll.assert_called_once()
        self.assertNotIn(self.lock, self.fs.dirs)

    def test_restore_runtime_checked_before_stopping_writers(self):
        with patch('chronicle_ops.restore.require_restore_runtime', side_effect=ValueError('missing restore runtime')):
            self.assertEqual(1, self.operation.execute())
        self.assertFalse(any('stop' in args for args in self.args()))
        self.assertNotIn(self.lock, self.fs.dirs)

    def test_changed_container_after_db_init_blocks_writers_and_retains_lock(self):
        def probe(*, expected, timeout, verified):
            verified('container-1')
            return expected
        def checked(*args, pin, **kwargs):
            self.assertEqual('container-1', pin)
            if self.args()[-1][-1] == 'db-init':
                raise ValueError('container changed')
            return '123'
        with patch('chronicle_ops.database_identity.restore_target', side_effect=probe), \
                patch('chronicle_ops.database_identity.running_cluster', side_effect=checked):
            self.assertEqual(1, self.operation.execute())
        self.assertEqual(['postgres', 'db-init'], [args[-1] for args in self.args() if args[1] == 'up'])
        self.assertIn(self.lock, self.fs.dirs)

    def test_changed_database_after_restarting_writers_stops_them_before_backups(self):
        self.runner.fail_at[5] = EXIT_REJECTED_BEFORE_MUTATION
        def checked(*args, **kwargs):
            if self.args()[-1][-1] == 'web':
                raise ValueError('database changed')
            return '123'
        with patch('chronicle_ops.database_identity.running_cluster', side_effect=checked):
            self.assertEqual(1, self.operation.execute())
        self.assertEqual(['web'], [args[-1] for args in self.args() if args[1] == 'up'])
        self.assertEqual('stop', self.args()[-1][1])
        self.assertIn('backend', self.args()[-1])
        self.assertIn(self.lock, self.fs.dirs)

    def test_startup_and_ca_failure_stop_warning(self):
        """The stop that follows a failed start says why it failed too: Compose's own error line
        when it wrote one, else its exit status. Its output was discarded."""
        daemon = " Container fixture-backend-1 Stopping \nCannot connect to the Docker daemon at unix:///var/run/docker.sock\n"
        for step, message in ((7, "startup failure"), (8, "startup failure"), (11, "CA export failure")):
            for errors, cause in ((None, "docker compose stop exited with status 43"),
                                  (daemon, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock")):
                with self.subTest(step=step, cause=cause):
                    self.setUp()
                    self.runner.fail_at = {step: 42, step + 1: 43}
                    self.runner.errors = {step + 1: errors}
                    self.assertEqual(self.operation.execute(), 1)
                    self.assertIn("Chronicle could not confirm that every part stopped.", self.err.getvalue())
                    self.assertIn("Details: after the " + message + ": " + cause + "\n", self.err.getvalue())
                    self.assertNotIn("Stopping", self.err.getvalue())
                    self.assertIn(self.lock, self.fs.dirs)
                    self.doCleanups()

    def test_running_service_rejection(self):
        for running, message, recovery in (("postgres\nrestore", "already running", False),
                                          ("postgres\nbackend", "still running", True),
                                          ("postgres\nrestore", "different one-shot", True)):
            with self.subTest(message=message):
                self.setUp()
                if recovery:
                    self.runner.after = running
                else:
                    self.runner.before = running
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn(message, self.err.getvalue())
                self.assertEqual(bool(self.recovery()), recovery)
                self.assertFalse(any(args[-1] == "restore" and "run" in args for args in self.args()))
                self.assertNotIn(self.lock, self.fs.dirs)
                self.doCleanups()

    def test_required_services(self):
        for missing in ("postgres", "backend", "web", "restore"):
            with self.subTest(missing=missing):
                self.runner.services = "\n".join(name for name in ("postgres", "backend", "web", "restore")
                                                 if name != missing)
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn("missing required service: " + missing, self.err.getvalue())
                self.assertNotIn(self.lock, self.fs.dirs)

    def test_empty_startup_list(self):
        self.runner.startup = "ca-export\n"
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("no long-running services", self.err.getvalue())
        self.assertIn(self.lock, self.fs.dirs)

    def test_service_names_preserve_literal_line_endings(self):
        self.runner.services = "postgres\r\nbackend\nweb\nrestore"
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("missing required service: postgres", self.err.getvalue())
        self.assertNotIn(self.lock, self.fs.dirs)

    def test_timeout_validation(self):
        for value, message in (("0", "positive integer"), ("01", "positive integer"),
                               ("-1", "positive integer"), ("x", "positive integer"),
                               ("nan", "positive integer"), ("inf", "positive integer")):
            with self.subTest(value=value):
                self.operation.timeout = value
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn(message, self.err.getvalue())
                self.assertEqual(self.args(), [])

    def test_operator_can_extend_the_startup_deadline(self):
        for timeout in ("3600", "7200", "18446744073709551616"):
            with self.subTest(timeout=timeout):
                self.setUp()
                self.operation.timeout = timeout
                self.assertEqual(self.operation.execute(), 0, self.err.getvalue())
                startup = [args for args in self.args() if '--wait-timeout' in args]
                self.assertIn(timeout, startup[-1])
                self.doCleanups()

    def test_missing_state_root(self):
        self.fs.dirs.remove("/deployment")
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("CHRONICLE_STATE_DIR does not exist: /deployment", self.err.getvalue())

    def test_control_character_path(self):
        self.operation.container_path = "/backups/bad\n.sql.gz"
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("must not contain control characters", self.err.getvalue())

    def test_missing_or_empty_dump(self):
        self.operation.container_path = "/backups/no.sql.gz"
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("Chronicle cannot use the backup file /backups/no.sql.gz", self.err.getvalue())
        self.operation.container_path = "/backups/last/chronicle-latest.sql.gz"
        self.fs.files[self.dump_path] = b""
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("The backup file /backups/last/chronicle-latest.sql.gz is empty", self.err.getvalue())

    def test_confirmation(self):
        self.operation.assume_yes = False
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("confirmation requires a terminal", self.err.getvalue())
        self.operation.terminal = True
        with patch("builtins.input", return_value=""):
            self.assertEqual(self.operation.execute(), 1)
        self.assertIn("The restore was cancelled. Chronicle changed nothing.", self.err.getvalue())
        self.assertFalse(any("stop" in args or "run" in args for args in self.args()))

    def test_confirmation_acceptance(self):
        self.operation.assume_yes = False
        self.operation.terminal = True
        with patch("builtins.input", return_value="Y") as confirm:
            self.assertEqual(self.operation.execute(), 0)
        confirm.assert_called_once_with("Answer [y/N]: ")
        shown = self.out.getvalue()
        self.assertIn("Replace the study's data with the backup file?", shown)
        self.assertLess(shown.index("1) Stop the parts"), shown.index("2) Save the study's current data"))

    def test_replacement_confirmation_names_project_target_and_both_digests(self):
        self.operation.assume_yes = False
        self.operation.terminal = self.operation.replace_database = True
        self.operation.target_project, self.operation.target_system_id = "fixture", "123"
        self.operation.supersede_sha256 = "b" * 64
        with patch("builtins.input", return_value="y"):
            self.operation.confirm()
        shown = self.out.getvalue()
        self.assertIn("data store 123", shown)
        self.assertIn("project fixture", shown)
        self.assertIn(self.operation.supersede_sha256, shown)
        self.assertIn(self.operation.digest, shown)

    def test_recovery_confirmation_explains_that_no_start_leaves_services_stopped(self):
        self.operation.assume_yes = False
        self.operation.terminal = self.operation.no_start = True
        with patch("builtins.input", return_value="y"):
            for outcome in (RestoreOutcome.RESTORED, RestoreOutcome.UNCHANGED):
                with self.subTest(outcome=outcome):
                    self.out.seek(0)
                    self.out.truncate()
                    self.operation.confirm(recovering=outcome)
                    self.assertIn("stay stopped", self.out.getvalue())

    def test_a_dump_changed_during_confirmation_is_refused_before_any_service_stops(self):
        replaced = gzip.compress(DUMP.replace(b"statement_timeout = 0", b"statement_timeout = 1"), mtime=0)
        newer = "/deployment/backups/daily/chronicle-newer.sql.gz"

        def overwrite():
            self.fs.files[self.dump_path] = replaced

        def repoint_alias():
            self.fs.dirs.add("/deployment/backups/daily")
            self.fs.files[newer] = replaced
            self.fs.links[self.dump_path] = newer

        def remove():  # retention or the operator removed the dump while the prompt waited
            del self.fs.files[self.dump_path]

        no_match = "The backup file does not match the SHA-256 code you gave"
        for change, message in ((overwrite, no_match), (repoint_alias, no_match),
                                (remove, "Chronicle cannot use the backup file /backups/last/chronicle-latest.sql.gz")):
            with self.subTest(change=change.__name__):
                self.setUp()
                def change_while_confirming(question):
                    change()
                    return "y"
                self.operation.assume_yes, self.operation.terminal = False, True
                with patch("builtins.input", change_while_confirming):
                    self.assertEqual(self.operation.execute(), 1)
                self.assertIn(message, self.err.getvalue())
                self.assertFalse([args for args in self.args() if "stop" in args or "run" in args or "up" in args])
                self.assertNotIn(self.lock, self.fs.dirs)
                self.assertFalse([name for name in self.fs.files if ".reviewed-restore." in name])
                self.doCleanups()

    def test_an_unresolved_mutation_marker_refuses_a_new_restore_before_any_service_stops(self):
        # A killed restore left restore.sh's marker; its lock was removed by hand.
        self.fs.files["/deployment/backups/" + RESTORE_MUTATION_MARKER] = b"mutation started\n"
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("An earlier restore did not finish", self.err.getvalue())
        self.assertIn("Interrupted restore recovery", self.err.getvalue())
        self.assertIn(RESTORE_MUTATION_MARKER, self.err.getvalue())
        self.assertEqual([], [args for args in self.args() if "stop" in args or "run" in args or "up" in args])
        self.assertIn("/deployment/backups/" + RESTORE_MUTATION_MARKER, self.fs.files)

    def test_restore_receives_the_pinned_copy_of_the_confirmed_dump(self):
        reviewed = self.fs.files[self.dump_path]
        received = {}
        def capture(number, args):
            if "run" in args and args[-1] == "restore":
                pinned = next(arg for arg in args if arg.startswith("RESTORE_FILE=")).split("=", 1)[1]
                received["path"] = pinned
                received["bytes"] = self.fs.files["/deployment" + pinned]
                self.fs.files[self.dump_path] = b"replaced after the pin"
        self.runner.hook = capture
        self.assertEqual(self.operation.execute(), 0)
        self.assertRegex(received["path"], r"^/backups/\.reviewed-restore\.[^/]+\.sql\.gz$")
        self.assertEqual(reviewed, received["bytes"])
        self.assertFalse([name for name in self.fs.files if ".reviewed-restore." in name])

    def test_pin_without_room_for_the_dump_names_the_size_before_any_service_stops(self):
        size = len(self.fs.files[self.dump_path])
        for case, free, failure in (('measured short', size - 1, None),
                                    ('filled during the copy', size, OSError(errno.ENOSPC, 'No space left on device'))):
            with self.subTest(case=case):
                self.setUp()
                self.fs.free = free
                if failure:
                    self.fs.faults[("copy", self.dump_path)] = failure
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn("To restore, you need {} bytes free in /deployment/backups".format(size),
                              self.err.getvalue())
                self.assertNotIn("Errno", self.err.getvalue())
                self.assertFalse([args for args in self.args() if "stop" in args or "run" in args])
                self.assertNotIn(self.lock, self.fs.dirs)
                self.doCleanups()

    def test_pin_checks_available_bytes_on_the_copy_destination(self):
        size = len(self.fs.files[self.dump_path])
        for available, succeeds in ((size - 1, False), (size, True)):
            with self.subTest(available=available):
                self.setUp()
                def disk(path):
                    # The deployment root can have room while backups/ is a separate full mount.
                    return SimpleNamespace(f_bavail=1 if path == self.operation.backups else 1 << 40,
                                           f_frsize=available)
                with patch('chronicle_ops.restore.os.statvfs', side_effect=disk):
                    self.assertEqual(0 if succeeds else 1, self.operation.execute())
                self.assertEqual(succeeds, any('stop' in args for args in self.args()))
                self.assertFalse([name for name in self.fs.files if '.reviewed-restore.' in name])
                self.doCleanups()

    def test_copy_is_trusted_under_the_restore_lock_before_services_stop(self):
        trust = self.operation.trust_dump
        paths = []
        def check(path):
            paths.append(path)
            if len(paths) == 2:
                self.assertIn(self.lock, self.fs.dirs)
                self.assertEqual(self.phases(), ['prepared'])
                self.assertNotEqual(Path(self.dump_path), path)
                self.assertEqual(self.operation.pinned, path)
                self.assertFalse(any('stop' in args for args in self.args()))
            trust(path)
        with patch.object(self.operation, 'trust_dump', check):
            self.assertEqual(0, self.operation.execute())
        self.assertEqual(2, len(paths))

    def test_pinned_copy_is_removed_on_failure_interrupt_and_cleanup_interrupt(self):
        for failure in (RestoreError('fixture'), KeyboardInterrupt()):
            for during_cleanup in (False, True):
                with self.subTest(failure=type(failure).__name__, during_cleanup=during_cleanup):
                    self.setUp()
                    self.runner.fail_at[5] = failure
                    with patch.object(self.operation, 'cleanup', side_effect=KeyboardInterrupt()) if during_cleanup else patch.object(
                            self.operation, 'cleanup', wraps=self.operation.cleanup):
                        if during_cleanup or isinstance(failure, KeyboardInterrupt):
                            with self.assertRaises(KeyboardInterrupt):
                                self.operation.execute()
                        else:
                            self.assertEqual(1, self.operation.execute())
                    self.assertFalse([name for name in self.fs.files if '.reviewed-restore.' in name])
                    self.doCleanups()

    def test_interlocks_and_dangling_symlinks(self):
        for name, operation in ((".chronicle-upgrade.lock", "upgrade"),
                                (".chronicle-secret-rotation", "secret rotation")):
            with self.subTest(name=name):
                self.fs.links["/deployment/" + name] = "/missing"
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn(operation + " is active or incomplete", self.err.getvalue())
                self.assertNotIn(self.lock, self.fs.dirs)
                self.fs.links.clear()

    def test_post_acquisition_interlocks(self):
        for name in (".chronicle-upgrade.lock", ".chronicle-secret-rotation"):
            with self.subTest(name=name):
                self.setUp()
                def raced(path, files, *, dump, digest, approved, backups, name=name):
                    self.fs.publish(path, files, dump=dump)
                    self.fs.dirs.add("/deployment/" + name)
                with patch("chronicle_ops.restore.publish_journal", raced):
                    self.assertEqual(self.operation.execute(), 1)
                self.assertIn("started while the restore was getting ready", self.err.getvalue())
                self.assertIn("/deployment/" + name, self.err.getvalue())
                self.assertNotIn(self.lock, self.fs.dirs)
                self.assertEqual(self.recovery(), [])
                self.doCleanups()

    def test_adoption_rollback_owner_can_restore_through_the_preserved_upgrade_lock(self):
        from chronicle_ops.reconcile import RECOVERY_FILE, RECOVERY_PHASE
        marker = '/deployment/.chronicle-upgrade.lock'
        self.fs.dirs.add(marker)
        self.fs.files[marker + '/' + RECOVERY_FILE] = json.dumps({
            'owner': '/new/selfhost', 'phase': RECOVERY_PHASE,
            'dump': self.operation.container_path, 'sha256': self.operation.digest}).encode()
        self.operation.recovery_owner = '/new/selfhost'
        self.operation.expected_target = '123'
        self.operation.no_start = self.operation.rollback = True
        with patch.object(Path, 'read_text', lambda path: self.fs.files[str(path)].decode()):
            self.assertEqual(self.operation.execute(), 0)
        self.assertIn('CHRONICLE_RESTORE_ROLLBACK=true', self.args()[4])

    def test_existing_restore_lock(self):
        self.fs.dirs.add(self.lock)
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("Another restore is running or did not finish", self.err.getvalue())
        self.assertIn("another restore is active or incomplete", self.err.getvalue())
        self.assertIn(self.lock, self.fs.dirs)

    def test_missing_mutation_store_is_not_treated_as_a_pre_mutation_failure(self):
        self.fs.dirs.discard(str(self.operation.backups))
        with self.assertRaises(FileNotFoundError):
            self.operation.mutation_started()

    def test_lock_creation_filesystem_failure_does_not_claim_an_existing_restore(self):
        import errno
        for error in (PermissionError(errno.EACCES, 'Permission denied'), OSError(errno.ENOSPC, 'No space left on device')):
            with self.subTest(error=error):
                self.setUp()
                self.fs.faults[('publish', self.lock)] = error
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn('Chronicle could not write the record', self.err.getvalue())
                self.assertIn(str(error), self.err.getvalue())
                self.assertIn('you need free space and write access in the state folder /deployment', self.err.getvalue())
                self.assertNotIn('Another restore is running', self.err.getvalue())
                self.assertNotIn(self.lock, self.fs.dirs)
                self.assertFalse(any(args[:2] == ['dc', 'stop'] for args in self.args()))
                self.doCleanups()

    def test_metadata_failures(self):
        for action, path, message in (("write", self.lock + "/.phase.123", "write restore operation metadata"),
                                     ("chmod", self.lock + "/.phase.123", "protect restore operation metadata"),
                                     ("replace", self.lock + "/phase", "publish restore operation metadata")):
            with self.subTest(action=action):
                self.setUp()
                self.fs.faults[(action, path)] = OSError("fixture")
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn(message, self.err.getvalue())
                self.assertNotIn(self.lock, self.fs.dirs)
                self.assertEqual(self.recovery(), [])
                self.doCleanups()

    def test_each_phase_write_failure(self):
        for phase in ("stopping-services", "restoring", "database-restored", "starting-services", "verified"):
            with self.subTest(phase=phase):
                self.setUp()
                original = self.operation.write_lock
                def failing(name, value):
                    if name == "phase" and value == phase:
                        raise RestoreError("could not write restore operation metadata")
                    original(name, value)
                with patch.object(self.operation, "write_lock", failing):
                    self.assertEqual(self.operation.execute(), 1)
                self.assertEqual(self.lock in self.fs.dirs, phase != "stopping-services")
                self.assertEqual(self.recovery(), [])
                self.doCleanups()

    def test_lock_release_failure_after_success_preserves_lock(self):
        self.fs.faults[("retire", self.lock)] = OSError("fixture")
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn(self.lock, self.fs.dirs)
        self.assertEqual(b"verified\n", self.fs.files[self.lock + "/phase"])
        self.assertEqual(b"123\n", self.fs.files[self.lock + "/database-id"])
        self.assertIn("The restore finished, but Chronicle could not remove the record", self.err.getvalue())
        self.assertIn("Do not start Chronicle until the interrupted restore is settled", self.err.getvalue())

    def test_lock_release_failure_before_mutation_warns(self):
        self.fs.faults[("retire", self.lock)] = OSError("fixture")
        self.runner.fail_at[3] = 42
        self.assertEqual(self.operation.execute(), 1)
        self.assertIn("Chronicle could not remove the record of the restore", self.err.getvalue())
        self.assertIn(self.lock, self.err.getvalue())

    def test_failed_directory_sync_reports_where_retired_lock_was_moved(self):
        def retire_then_fail(source, destination):
            self.fs.retire(source, destination)
            raise OSError("directory fsync failed")
        with patch('chronicle_ops.receipts.durable_replace', side_effect=retire_then_fail):
            self.assertEqual(1, self.operation.execute())
        self.assertNotIn(self.lock, self.fs.dirs)
        retired, = [name for name in self.fs.dirs if name.startswith(self.lock + '.completed-')]
        self.assertIn(retired, self.err.getvalue())
        self.assertIn('could not be synchronized', self.err.getvalue())
        self.assertNotIn('Restore state is preserved at', self.err.getvalue())
        self.assertEqual(b'123\n', self.fs.files[retired + '/database-id'])

    def test_release_missing_symlink_and_retirement_failure(self):
        self.assertTrue(self.operation.release())
        self.operation.held = True
        self.assertFalse(self.operation.release())
        self.fs.dirs.add(self.lock)
        self.fs.links[self.lock] = "/missing"
        self.assertFalse(self.operation.release())
        self.fs.links.clear()
        self.fs.files[self.lock + "/phase"] = b"prepared\n"
        self.fs.faults[("retire", self.lock)] = OSError("fixture")
        self.assertFalse(self.operation.release())

    def test_invalid_metadata_field(self):
        with self.assertRaisesRegex(RestoreError, "invalid restore lock field"):
            self.operation.write_lock("../bad", "value")

    def test_trust_digest_and_safe_framing(self):
        for content, digest, message in ((DUMP, "", "64-character"),
                                         (DUMP, "A" * 64, "digest mismatch"),
                                         (DUMP, "0" * 64, "digest mismatch"),
                                         (b"SELECT 1;\n", None, "safe pg_dump restricted framing")):
            with self.subTest(message=message):
                self.fs.files[self.dump_path] = gzip.compress(content)
                self.operation.digest = self.digest() if digest is None else digest
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn(message, self.err.getvalue())
                self.assertNotIn(self.lock, self.fs.dirs)

    def test_release_header_is_checked_before_any_service_or_database_change(self):
        from chronicle_ops.dump import backup_release_header
        from chronicle_ops.release import FRESH_INSTALL_REQUIRED, UPGRADE_FROM_MINIMUM
        self.operation.target_version = UPGRADE_FROM_MINIMUM
        for header, message in ((b"", FRESH_INSTALL_REQUIRED),
                                (backup_release_header("2026.10.9"), FRESH_INSTALL_REQUIRED),
                                (backup_release_header("2026.12.15-pg19.private"), FRESH_INSTALL_REQUIRED),
                                (backup_release_header("2027.1.1"), "newer release")):
            with self.subTest(header=header):
                self.err.seek(0)
                self.err.truncate()
                self.fs.files[self.dump_path] = (gzip.compress(header, mtime=0) if header else b"") + gzip.compress(DUMP, mtime=0)
                self.operation.digest = self.digest()
                self.assertEqual(self.operation.execute(), 1)
                self.assertIn(message, self.err.getvalue())
                self.assertEqual(self.args(), [])
                self.assertNotIn(self.lock, self.fs.dirs)
                self.assertNotIn("/deployment/backups/" + RESTORE_MUTATION_MARKER, self.fs.files)
        self.fs.files[self.dump_path] = gzip.compress(backup_release_header(UPGRADE_FROM_MINIMUM), mtime=0) + gzip.compress(DUMP, mtime=0)
        self.operation.digest = self.digest()
        self.assertEqual(self.operation.execute(), 0)
        self.assertIn(["dc", "stop", *application_services(self.runner.services.splitlines())], self.args())

    def test_mutated_archive_metadata_is_refused_before_any_service_or_database_change(self):
        from chronicle_ops.dump import BACKUP_RELEASE_PREFIX
        self.operation.target_version = "2026.10.30"
        corpus = [b"", b"not-gzip", gzip.compress(b"not a dump")] + [
            gzip.compress(BACKUP_RELEASE_PREFIX + value + b"\n", mtime=0) + gzip.compress(DUMP, mtime=0)
            for value in (b"", b"\0", b"\xff", b"2026.11.1", b"2026.10.9", b"-1", b"9" * 10_000,
                          b"2026.10.30\0", b"[2026,10,30]", b"2026.10.30/../../other")
        ]
        for index, archive in enumerate(corpus):
            with self.subTest(case=index):
                self.fs.files[self.dump_path] = archive
                self.operation.digest = self.digest()
                self.assertEqual(1, self.operation.execute())
                self.assertEqual([], self.args())
                self.assertNotIn(self.lock, self.fs.dirs)
                self.assertNotIn("/deployment/backups/" + RESTORE_MUTATION_MARKER, self.fs.files)

    def test_decompression_failure_is_rejected_before_stopping(self):
        self.fs.faults[("gzip", self.dump_path)] = EOFError()
        with self.assertRaisesRegex(RestoreError, "The backup file failed the completeness check"):
            self.operation.trust_dump(Path(self.dump_path))
        self.assertEqual(self.args(), [])

    def test_signal_recovery_before_and_after_mutation(self):
        for step, signum, preserved in ((3, signal.SIGHUP, False), (5, signal.SIGTERM, True)):
            with self.subTest(step=step):
                self.setUp()
                self.runner.fail_at[step] = Interrupted(signum)
                self.assertEqual(self.operation.execute(), 128 + signum)
                self.assertEqual(self.lock in self.fs.dirs, preserved)
                self.assertEqual(bool(self.recovery()), not preserved)
                self.doCleanups()


class RestoreArgumentsTests(unittest.TestCase):
    def test_destructive_flags_do_not_accept_abbreviations(self):
        from chronicle_ops.__main__ import argument_parser
        parser = argument_parser()
        for option in ('--replace-databas', '--ye', '--abandon-reservatio', '--supersede-sha=' + 'b' * 64,
                       '--target-proj=fixture', '--target-system=123', '--target-keyring=' + 'a' * 64):
            with self.subTest(option=option), patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(['restore', option])

    def test_replacement_confirmation_arguments_are_mandatory_and_reach_the_operation(self):
        from chronicle_ops.__main__ import main
        reviewed = '--trusted-sha256=' + 'a' * 64
        base = ['restore', '--yes', reviewed]
        with patch('chronicle_ops.__main__.Restore') as operation, patch('signal.signal'), \
                patch.dict(os.environ, CHRONICLE_OPS_STATE='/state', CHRONICLE_OPS_BACKUPS='/state/backups'):
            for flags in (['--replace-database'], ['--replace-database', '--target-project=fixture'],
                          ['--replace-database', '--target-system-id=123'], ['--abandon-reservation'],
                          ['--target-project=fixture'], ['--target-keyring-sha256=' + 'b' * 64],
                          ['--supersede-sha256=' + 'b' * 64],
                          ['--replace-database', '--target-project=fixture', '--target-system-id=empty',
                           '--abandon-reservation', '--supersede-sha256=' + 'b' * 64]):
                with self.subTest(flags=flags), self.assertRaises(ValueError):
                    main([*base, *flags])
            operation.assert_not_called()
            main([*base, '--replace-database', '--target-project=fixture', '--target-system-id=123',
                  '--target-keyring-sha256=' + 'b' * 64, '--supersede-sha256=' + 'c' * 64])
            self.assertEqual('fixture', operation.call_args.kwargs['target_project'])
            self.assertEqual('123', operation.call_args.kwargs['target_system_id'])
            self.assertEqual('b' * 64, operation.call_args.kwargs['target_keyring_sha256'])
            self.assertEqual('c' * 64, operation.call_args.kwargs['supersede_sha256'])


class RollbackRestoreTests(unittest.TestCase):
    def test_interruption_during_cleanup_leaves_no_partial_active_lock(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            backups = Path(folder) / 'backups'
            backups.mkdir()
            (backups / 'reviewed.sql.gz').write_bytes(b'synthetic')
            operation = Restore(folder, backups, '/backups/reviewed.sql.gz', 'a' * 64, '17', True, True)
            operation.acquire_restore_lock((backups / 'reviewed.sql.gz').stat())
            (operation.lock / 'database-id').write_text('123\n')
            (operation.lock / 'phase').write_text('database-restored\n')
            with patch('chronicle_ops.receipts.remove_dump_hold', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                operation.release()
            self.assertFalse(operation.lock.exists())
            retired, = Path(folder).glob(operation.lock.name + '.completed-*')
            from chronicle_ops import common, receipts
            hold = receipts.dump_hold(operation.lock)
            self.assertTrue(hold.is_file())
            descriptor = common.acquire_operation_lock(folder)
            common.release_operation_lock(descriptor)
            self.assertFalse(hold.exists())
            self.assertEqual('database-restored\n', (retired / 'phase').read_text())
            self.assertEqual('123\n', (retired / 'database-id').read_text())

    def test_rollback_preserves_and_reports_candidate_database_volumes(self):
        from chronicle_ops.restore import Rollback
        rollback = Rollback.__new__(Rollback)
        rollback.current_settings = {}
        rollback.record = dict(candidate_database_volumes=['postgres_data_18', 'postgres_tde_keyring_18'],
                               created_volumes=['candidate_secrets'])
        with patch('chronicle_ops.restore.compose') as dc, patch('chronicle_ops.common.run') as run, \
                patch('sys.stderr', io.StringIO()) as warning:
            rollback.stop_candidate()
        dc.assert_called_once_with('down', '--remove-orphans', check=True)
        run.assert_not_called()
        self.assertIn('postgres_data_18', warning.getvalue())

    def test_lock_release_removes_only_recognized_temporary_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            backups = Path(folder) / 'backups'
            backups.mkdir()
            (backups / 'reviewed.sql.gz').write_bytes(b'synthetic')
            operation = Restore(folder, backups, '/backups/reviewed.sql.gz', 'a' * 64, '17', True, True)
            operation.acquire_restore_lock((backups / 'reviewed.sql.gz').stat())
            with tempfile.NamedTemporaryFile(dir=operation.lock, prefix='.database-id-', delete=False):
                pass
            unsafe = operation.lock / '.database-id-abcdefgh'
            external = Path(folder) / 'preserve'
            external.touch()
            unsafe.symlink_to(external)
            self.assertFalse(operation.release())
            self.assertTrue((operation.lock / 'phase').exists())
            self.assertTrue(unsafe.is_symlink())
            unsafe.unlink()
            self.assertTrue(operation.release())
            self.assertTrue(external.exists())

    def test_existing_target_is_checked_before_starting_postgres(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            operation = Restore(folder, folder, '', '', '17', True, True)
            operation.lock.mkdir()
            operation.pinned = Path(folder) / 'reviewed.sql.gz'
            (operation.lock / 'database-id').write_text('456\n')
            with patch('chronicle_ops.database_identity.restore_target', side_effect=ValueError('changed')) as probe:
                with self.assertRaisesRegex(ValueError, 'changed'):
                    operation.restore_database()
            probe.assert_called_once_with(expected='456', timeout='17', verified=operation.pin_container)

    def test_rollback_never_retires_an_unrelated_restore_or_replays_a_changed_target(self):
        import tempfile
        from chronicle_ops.restore import Rollback
        for fresh in (False, True):
            for name, value in (('recovery-owner', '/another'), ('sha256', 'b' * 64), ('restore-file', '/backups/other.sql.gz'),
                                ('database-id', '456'), ('recovery-owner', None)):
                with self.subTest(fresh=fresh, name=name, value=value), tempfile.TemporaryDirectory() as folder:
                    state = Path(folder)
                    rollback = Rollback.__new__(Rollback)
                    rollback.current_settings = {}
                    rollback.state, rollback.assume_yes, rollback.current, rollback.previous = state, True, state, state / 'old'
                    rollback.record = dict(dump='/backups/reviewed.sql.gz', sha256='a' * 64, previous_database_id='123',
                                           candidate_database_id='123', phase='rollback-restore', fresh_database=fresh)
                    (state / 'backups').mkdir()
                    (state / 'backups/reviewed.sql.gz').write_bytes(b'synthetic')
                    operation = rollback.dump_restore()
                    operation.acquire_restore_lock((state / 'backups/reviewed.sql.gz').stat())
                    operation.mutation_marker.touch()
                    (operation.lock / 'database-id').write_text('123\n')
                    operation.write_lock('phase', 'restoring')
                    if value is None:
                        (operation.lock / name).unlink()
                    else:
                        (operation.lock / name).write_text(value + '\n')
                    with patch('chronicle_ops.restore.compose') as dc, \
                            patch('chronicle_ops.database_identity.restore_target') as probe, \
                            patch.object(Restore, 'execute') as replay, self.assertRaisesRegex(ValueError, 'lock|target'):
                        (rollback.restore_database if fresh else rollback.restore_dump)()
                    probe.assert_not_called()
                    dc.assert_not_called()
                    replay.assert_not_called()
                    self.assertTrue(operation.mutation_marker.exists())
                    self.assertTrue((operation.lock / 'phase').exists())

    def test_rollback_resumes_if_the_saved_archive_name_already_exists(self):
        import tempfile
        from chronicle_ops.restore import OPERATOR_RECEIPTS_DIR, Rollback
        from chronicle_ops.reconcile import RECOVERY_FILE
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            previous, current, marker = (state / name for name in ('previous', 'candidate', 'marker'))
            private = state / OPERATOR_RECEIPTS_DIR
            for directory in (previous, current, marker, private):
                directory.mkdir()
            candidate = current / '.env'
            candidate.write_bytes(b'SYNTHETIC=current\n')
            candidate.chmod(0o600)
            collision = private / '.env.rollback-123'
            collision.write_bytes(b'SYNTHETIC=keep\n')
            rollback = Rollback.__new__(Rollback)
            rollback.current_settings = {}
            rollback.state, rollback.current, rollback.previous, rollback.marker = state, current, previous, marker
            rollback.record = dict(phase='rollback-settings', settings_archive=str(collision))
            with patch('chronicle_ops.restore.time.time_ns', return_value=123):
                rollback.archive_settings()
                archive = Path(rollback.record['settings_archive'])
                rollback.archive_settings()
            self.assertEqual(archive, Path(json.loads((marker / RECOVERY_FILE).read_text())['settings_archive']))
            self.assertEqual(b'SYNTHETIC=keep\n', collision.read_bytes())
            self.assertEqual(b'SYNTHETIC=current\n', archive.read_bytes())
            self.assertEqual(0o600, archive.stat().st_mode & 0o777)
            self.assertFalse(candidate.exists())

    def test_rollback_restore_alone_requests_the_continuity_proof_and_stays_stopped(self):
        import tempfile
        from chronicle_ops.restore import Rollback
        built = []
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            rollback = Rollback.__new__(Rollback)
            rollback.current_settings = {}
            rollback.state, rollback.assume_yes, rollback.current, rollback.previous = state, True, state, state / 'old'
            rollback.marker = state / 'journal'
            rollback.marker.mkdir()
            rollback.record = dict(dump='/backups/reviewed.sql.gz', sha256='a' * 64, previous_database_id='123',
                                   phase='rollback-restore')
            with patch.object(Restore, 'execute', autospec=True, side_effect=lambda operation: built.append(operation) or 0):
                rollback.restore_dump()
        (operation,) = built
        self.assertTrue(operation.rollback)
        self.assertTrue(operation.no_start)
        self.assertEqual('123', operation.expected_target)
        self.assertFalse(Restore(folder, folder, '', 'a' * 64, '17', True, True).rollback)


class KeptFactsTests(unittest.TestCase):
    """An update's rollback keeps the facts the previous release cannot hold in the operator's state directory."""

    def rollback(self, folder, **record):
        from chronicle_ops.restore import Rollback
        rollback = Rollback.__new__(Rollback)
        rollback.current_settings = {}
        rollback.state, rollback.current, rollback.assume_yes = Path(folder), Path(folder) / 'candidate', True
        rollback.previous = Path(folder) / 'releases/2026.12.4/selfhost'
        rollback.previous.mkdir(parents=True)
        rollback.record = dict(dump='/backups/pre-upgrade-7.sql.gz', sha256='a' * 64, previous_database_id='123', **record)
        (rollback.state / 'backups').mkdir()
        return rollback

    def test_restore_sh_is_told_where_to_write_the_kept_facts(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            restore = Restore(folder, folder, '', 'a' * 64, '17', True, True, rollback=True,
                              keep_file='/backups/pre-upgrade-7.kept-facts.json', expected_target='123')
            restore.pinned = Path(folder) / 'pre-upgrade-7.sql.gz'
            restore.lock.mkdir()
            calls = []
            with patch('chronicle_ops.database_identity.restore_target', return_value='123'), \
                 patch.object(Restore, 'enter'), \
                 patch.object(Restore, 'dc', autospec=True, side_effect=lambda _self, *args: calls.append(args) or (0, '')):
                restore.restore_database()
        (args,) = calls
        self.assertIn('CHRONICLE_RESTORE_TARGET=123', args)
        self.assertIn('CHRONICLE_RESTORE_KEEP_FILE=/backups/pre-upgrade-7.kept-facts.json', args)
        self.assertIn('CHRONICLE_RESTORE_ROLLBACK=true', args)

    def test_kept_facts_move_to_operator_receipts_without_replacing_an_earlier_attempts(self):
        import tempfile
        from chronicle_ops.restore import KEPT_FACTS_DIR, OPERATOR_RECEIPTS_DIR
        with tempfile.TemporaryDirectory() as folder:
            rollback = self.rollback(folder)
            facts = dict(facts=[dict(kind='ios_battery'), dict(kind='data_collection_settings_revisions'),
                                dict(kind='ios_battery')])
            written = rollback.state / 'backups/pre-upgrade-7.kept-facts.json'
            written.write_text(json.dumps(facts))
            receipts = rollback.state / OPERATOR_RECEIPTS_DIR / KEPT_FACTS_DIR
            receipts.mkdir(parents=True)
            earlier = receipts / written.name
            earlier.write_text(json.dumps(dict(facts=[dict(kind='ios_pedometer')])))
            rollback.keep_facts()
            self.assertFalse(written.exists())
            kept = [Path(path) for path in rollback.record['kept_facts']]
            self.assertEqual(2, len(kept))
            self.assertIn(earlier, kept)
            self.assertEqual({'ios_pedometer'}, {fact['kind'] for fact in json.loads(earlier.read_text())['facts']})
            (moved,) = [path for path in kept if path != earlier]
            self.assertEqual(facts, json.loads(moved.read_text()))
            (rollback.previous.parent / 'release-manifest.json').write_text(json.dumps(dict(release_version='2026.12.4')))
            with patch('sys.stderr', io.StringIO()) as warned:
                rollback.report_kept_facts()
        shown = warned.getvalue()
        self.assertEqual(2, shown.count('Chronicle 2026.12.4 cannot store the records'))
        self.assertIn(str(moved), shown)
        self.assertIn(str(earlier), shown)
        self.assertIn('3 facts (1 data_collection_settings_revisions, 2 ios_battery)', shown)
        self.assertIn('1 fact (1 ios_pedometer)', shown)

    def test_the_operators_own_rollback_keeps_nothing_and_reports_nothing(self):
        import tempfile
        from chronicle_ops.restore import ROLLBACK_OPERATION
        with tempfile.TemporaryDirectory() as folder:
            rollback = self.rollback(folder, operation=ROLLBACK_OPERATION)
            (rollback.state / 'backups/pre-upgrade-7.kept-facts.json').write_text('{"facts": []}')
            rollback.keep_facts()
            with patch('chronicle_ops.restore.warn') as warned:
                rollback.report_kept_facts()
            self.assertNotIn('kept_facts', rollback.record)
            self.assertFalse(warned.called)
            self.assertIsNone(rollback.dump_restore().keep_file)

    def test_a_report_without_a_release_manifest_or_a_readable_file_still_names_the_path(self):
        import tempfile
        from chronicle_ops.restore import describe_kept_facts
        with tempfile.TemporaryDirectory() as folder:
            rollback = self.rollback(folder)
            unreadable = Path(folder) / 'pre-upgrade-7.kept-facts.json'
            unreadable.write_text('not json')
            rollback.record['kept_facts'] = [str(unreadable)]
            with patch('sys.stderr', io.StringIO()) as warned:
                rollback.report_kept_facts()
            shown = warned.getvalue()
            self.assertIn('the previous version cannot store the records', shown)
            self.assertIn(str(unreadable), shown)
            self.assertIn('Details: unreadable (', shown)
            unreadable.write_text(json.dumps(dict(facts=['not a fact'])))
            self.assertEqual('1 fact (1 ?)', describe_kept_facts(unreadable))


class PinnedCopyTests(unittest.TestCase):
    def test_private_copy_is_owner_only_byte_identical_and_named_for_pruning(self):
        import tempfile
        from chronicle_ops.restore import private_copy
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'reviewed.sql.gz'
            source.write_bytes(gzip.compress(DUMP))
            with patch('chronicle_ops.restore.os.fsync', wraps=os.fsync) as fsync:
                copy = private_copy(source, folder)
            fsync.assert_called_once()
            self.assertEqual(source.read_bytes(), copy.read_bytes())
            self.assertEqual(0o600, copy.stat().st_mode & 0o777)
            # backup-prune-hook.sh expires leftovers under this name after an interrupted restore.
            self.assertRegex(copy.name, r'^\.reviewed-restore\..+\.sql\.gz$')

    def test_partial_copy_is_removed_on_io_failure_and_keyboard_interrupt(self):
        import tempfile
        from chronicle_ops.restore import private_copy
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'reviewed.sql.gz'
            source.write_bytes(gzip.compress(DUMP))
            for failure in (OSError('fixture'), KeyboardInterrupt()):
                with self.subTest(failure=type(failure).__name__), patch(
                        'chronicle_ops.restore.shutil.copyfileobj', side_effect=failure):
                    with self.assertRaises(type(failure)):
                        private_copy(source, folder)
                    self.assertEqual([source], list(Path(folder).iterdir()))


class RestoreAccountTests(unittest.TestCase):
    def test_restore_container_runs_as_the_operator_who_owns_the_private_backups(self):
        import yaml
        selfhost = Path(__file__).resolve().parents[2] / "selfhost"
        launcher = subprocess.run(["bash", "-c", 'source "$1"; printf "%s:%s" "$CHRONICLE_HOST_UID" "$CHRONICLE_HOST_GID"',
                                   "bash", str(selfhost / "chronicle")], capture_output=True, text=True, check=True,
                                  timeout=60)
        self.assertEqual(launcher.stdout, "{}:{}".format(os.getuid(), os.getgid()))
        restore = yaml.safe_load((selfhost / "docker-compose.yml").read_text())["services"]["restore"]
        writer = yaml.safe_load((selfhost / "overlays/backups.yml").read_text())["services"]["db-backup"]
        # db-backup writes ./backups 0700 as this account; the restore reads it and writes the safety dump there.
        self.assertEqual(restore["user"], writer["user"])
        self.assertRegex(restore["user"], r"^\$\{CHRONICLE_HOST_UID[:}][^:]*:\$\{CHRONICLE_HOST_GID[:}]")


class PathTests(unittest.TestCase):
    def setUp(self):
        self.fs = MemoryFiles()
        for item in self.fs.patches():
            item.start()
            self.addCleanup(item.stop)

    def test_reject_path_branches(self):
        cases = (("/elsewhere/a.sql.gz", "below /backups"), ("/backups", "below /backups"),
                 ("/backups/../a.sql.gz", "unsafe component"), ("/backups/a.sql", "end in .sql.gz"),
                 ("/backups/a.sql.gz", "cannot resolve"))
        for value, message in cases:
            with self.subTest(value=value):
                with self.assertRaisesRegex(RestoreError, message):
                    resolve_host_path("/deployment/backups", value)

    def test_resolved_escape_control_directory_and_runtime_error(self):
        path = "/deployment/backups/last/chronicle-latest.sql.gz"
        for target, message in (("/outside.sql.gz", "outside the backups directory"),
                                ("/deployment/backups/bad\n.sql.gz", "control character"),
                                ("/deployment/backups/last", "not a regular file")):
            with self.subTest(target=target):
                if target not in self.fs.dirs:
                    self.fs.files[target] = b"fixture"
                self.fs.links[path] = target
                with self.assertRaisesRegex(RestoreError, message):
                    resolve_host_path("/deployment/backups", "/backups/last/chronicle-latest.sql.gz")
        self.fs.faults[("resolve", path)] = RuntimeError("symlink loop")
        with self.assertRaisesRegex(RestoreError, "cannot resolve restore path: symlink loop"):
            resolve_host_path("/deployment/backups", "/backups/last/chronicle-latest.sql.gz")


class DumpTests(unittest.TestCase):
    def test_validator_cli_returns_the_recovery_contract_on_rejected_input(self):
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
                           PYTHONPATH=str(Path(__file__).resolve().parents[2] / "selfhost"))
        result = subprocess.run([sys.executable, "-m", "chronicle_ops.dump", "/missing-restore-fixture.sql.gz"],
                                env=environment, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, EXIT_REJECTED_BEFORE_MUTATION)

    def test_restore_and_rotation_scripts_get_the_dump_policy_and_validation_from_one_cli(self):
        # restore.sh and rotate-secret.sh call `python3 -m chronicle_ops.dump`; only the exit code and output reach them.
        import tempfile
        from chronicle_ops import dump
        selfhost = Path(__file__).resolve().parents[2] / "selfhost"
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(selfhost))
        environment.pop("RELEASE_VERSION", None)
        def cli(*args):
            result = subprocess.run([sys.executable, "-s", "-m", "chronicle_ops.dump", *args], env=environment,
                                    capture_output=True, text=True, timeout=30)
            return result.returncode, result.stdout, result.stderr
        with tempfile.TemporaryDirectory() as folder:
            good, truncated = Path(folder) / "good.sql.gz", Path(folder) / "truncated.sql.gz"
            good.write_bytes(gzip.compress(DUMP))
            truncated.write_bytes(gzip.compress(DUMP)[:-6])
            digest = hashlib.sha256(good.read_bytes()).hexdigest()
            self.assertEqual((0, "\n".join(dump.DUMP_EXCLUDE_OPTIONS) + "\n", ""), cli("--dump-excludes"))
            self.assertEqual((0, dump.RESTORE_EXTENSIONS_SQL + "\n", ""), cli("--restore-extensions"))
            self.assertEqual((0, "", ""), cli(str(good), digest))
            digest_failure = cli(str(good), "0" * 64)
            self.assertEqual((EXIT_REJECTED_BEFORE_MUTATION, ""), digest_failure[:2])
            self.assertIn("The backup file does not match the SHA-256 code you gave", digest_failure[2])
            self.assertIn("Details: provenance digest mismatch", digest_failure[2])
            integrity_failure = cli(str(truncated))
            self.assertEqual((EXIT_REJECTED_BEFORE_MUTATION, ""), integrity_failure[:2])
            self.assertIn("The backup file failed the completeness check", integrity_failure[2])
            self.assertIn(str(truncated), integrity_failure[2])
            self.assertEqual((0, "", ""), cli("--stamp", "2026.10.31", str(good)))
            with gzip.open(good, "rb") as stream:
                self.assertEqual(b"-- Chronicle release: 2026.10.31\n", stream.readline())
            missing = cli("--stamp-installed", str(Path(folder) / "missing.sql.gz"), str(selfhost))
            self.assertEqual((EXIT_REJECTED_BEFORE_MUTATION, ""), missing[:2])
            self.assertIn("Details: [Errno 2] No such file or directory", missing[2])
            self.assertEqual((0, "", ""), cli("--stamp-installed", str(good), str(selfhost)))
            with patch.dict(os.environ):
                os.environ.pop("RELEASE_VERSION", None)
                installed = dump.installed_backup_version(selfhost)
            with gzip.open(good, "rb") as stream:
                self.assertEqual(dump.BACKUP_RELEASE_PREFIX + installed.encode() + b"\n", stream.readline())

    def test_backup_provenance_comes_from_the_environment_then_the_bundle_then_the_source_checkout(self):
        import tempfile
        from chronicle_ops.dump import installed_backup_version
        from chronicle_ops.release import UPGRADE_FROM_MINIMUM
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ):
            os.environ.pop("RELEASE_VERSION", None)
            selfhost = Path(folder) / "selfhost"; selfhost.mkdir()
            (selfhost / ".env.example").write_text("RELEASE_VERSION=development\n")
            self.assertEqual(UPGRADE_FROM_MINIMUM + "+development", installed_backup_version(selfhost))
            (selfhost / ".env.example").write_text("RELEASE_VERSION=2026.10.30\n")
            self.assertEqual("2026.10.30", installed_backup_version(selfhost))
            (Path(folder) / "release-manifest.json").write_text(json.dumps({"release_version": "2026.10.31"}))
            self.assertEqual("2026.10.31", installed_backup_version(selfhost))
            os.environ["RELEASE_VERSION"] = "2026.11.1"
            self.assertEqual("2026.11.1", installed_backup_version(selfhost))

    def test_a_tampered_verified_marker_or_unsafe_database_name_is_not_a_backup(self):
        import tempfile
        from chronicle_ops.dump import DumpError, publish_backup, verified_backup
        now = 1793448000
        with tempfile.TemporaryDirectory() as folder, patch('chronicle_ops.dump.time.time', return_value=now):
            backups = Path(folder)
            path = backups / "last/chronicle-20261031-020000.sql.gz"; path.parent.mkdir()
            path.write_bytes(gzip.compress(DUMP))
            publish_backup(path, "chronicle", {})
            marker = backups / "last/chronicle-verified.json"
            self.assertEqual(path, verified_backup(backups, "chronicle", "@daily").path)
            original = json.loads(marker.read_text())
            for change, message in (({"file": "../chronicle-20261031-020000.sql.gz"}, "invalid verified backup path"),
                                    ({"file": "other-20261031-020000.sql.gz"}, "invalid verified backup path"),
                                    ({"uncompressed_bytes": original["uncompressed_bytes"] + 1}, "size does not match its marker"),
                                    ({"verified_at": now - 3 * 24 * 3600}, "another database or is stale")):
                with self.subTest(change=change):
                    marker.write_text(json.dumps(dict(original, **change)))
                    with self.assertRaisesRegex(DumpError, message):
                        verified_backup(backups, "chronicle", "@daily")
            for database in ("chronicle/../other", "", "chron\nicle"):
                with self.subTest(database=database), self.assertRaisesRegex(DumpError, "unsafe backup database name"):
                    verified_backup(backups, database, "@daily")

    def framed(self, content):
        return b"-- PostgreSQL database dump\n\\restrict abc\n" + content + b"\n-- PostgreSQL database dump complete\n--\n\\unrestrict abc\n"

    def test_safe_sql_comments_quotes_and_copy_data(self):
        values = [b"SET statement_timeout = 0;", b"COMMENT ON TABLE public.t IS 'it''s; \"fine\"';",
                  b"CREATE FUNCTION public.f() RETURNS text LANGUAGE sql AS $$SELECT '\\x'$$;",
                  b"CREATE VIEW public.v AS SELECT $body$x$body$::text AS c;",
                  b"SET lock_timeout = 0 /* \\evil\n */; -- \\evil",
                  b"COPY public.events (id, \"note\") FROM stdin;\n\\evil PROGRAM lo_export\n\\.",
                  b"\n -- harmless\n\t\nSET lock_timeout = 0;"]
        for value in values:
            with self.subTest(value=value):
                self.assertTrue(safe_dump(io.BytesIO(self.framed(value))))

    def test_dump_cannot_commit_or_escape_the_restore_transaction(self):
        for statement in (b'COMMIT;', b'END;', b'BEGIN;', b'START\nTRANSACTION;',
                          b'SELECT 1; COMMIT;', b'PREPARE TRANSACTION \'escape\';'):
            with self.subTest(statement=statement):
                self.assertFalse(safe_dump(io.BytesIO(self.framed(statement))))
        self.assertTrue(safe_dump(io.BytesIO(self.framed(b'CREATE FUNCTION public.f() RETURNS void AS $$BEGIN NULL; END$$ LANGUAGE plpgsql;'))))

    def test_pg_dump_multiline_statements_are_not_transaction_control(self):
        # Verbatim pg_dump 18.6 output: keywords that open a line inside one statement.
        statements = (b"CREATE SEQUENCE public.t_id_seq\n    AS integer\n    START WITH 1\n    INCREMENT BY 1\n    CACHE 1;",
                      b"ALTER TABLE public.t ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (\n"
                      b"    SEQUENCE NAME public.t_id_seq\n    START WITH 1\n    CACHE 1\n);",
                      b"CREATE VIEW public.v AS\n SELECT\n        CASE\n            WHEN (a > 1) THEN 'x'::text\n"
                      b"            ELSE 'y'::text\n        END AS c\n   FROM public.t;")
        for statement in statements:
            with self.subTest(statement=statement):
                self.assertTrue(safe_dump(io.BytesIO(self.framed(statement))))

    def test_lexes_strings_comments_and_dollar_tags_as_psql_does(self):
        self.assertTrue(safe_dump(io.BytesIO(self.framed(b"SET lock_timeout = 0 /* a /* nested */ b */;"))))
        # A backslash ends a string at a different quote depending on E'' and
        # standard_conforming_strings, which the dump itself could change.
        refused = (b"SELECT 'x\\';", b"SELECT E'x\\'; COMMIT; --';", b"SELECT 'x\\'; COMMIT; --';",
                   b"SET standard_conforming_strings = off;\nSELECT 'a\\'b'; COMMIT; --';",
                   b"SELECT E'x'\n'y\\';junk';\nCOMMIT;\n--';",     # continuation stays an escape string
                   b"SELECT e/**/'x\\'; COMMIT; --';",              # identifier, comment, standard string
                   "SELECT \u00e9E'x\\'; COMMIT; --';".encode("latin1"),  # high-bit bytes continue identifiers
                   b"SELECT 1;\n/* outer /* inner */ still comment */\nCOMMIT;",
                   b"SELECT foo$x$;\nCOMMIT;\n$x$;",               # foo$x$ is an identifier to psql
                   b"SELECT 1;\x00 junk\nCOMMIT;",                 # psql ends the line at NUL
                   b"-- comment\rCOMMIT;",                           # CR ends a -- comment for psql
                   "SELECT $\u00e9$'$\u00e9$; COMMIT; SELECT $\u00e9$'$\u00e9$;".encode("latin1"),
                   b"PREPARE\nTRANSACTION 'x';",
                   b"COMMIT/*a/*b*/c*/WORK;",                         # a comment is whitespace to psql
                   b"COPY public.t TO/*a/*b*/c*/PROGRAM 'true';",
                   b"\xa0--comment")                                  # only ASCII whitespace is blank
        for dump in refused:
            with self.subTest(dump=dump):
                self.assertFalse(safe_dump(io.BytesIO(self.framed(dump))))

    def test_completion_marker_is_not_copy_data_or_quoted_sql(self):
        contents = (b"COPY public.events FROM stdin;\n-- PostgreSQL database dump complete\n\\.",
                    b"SELECT $$\n-- PostgreSQL database dump complete\n$$;")
        for content in contents:
            dump = b"-- PostgreSQL database dump\n\\restrict abc\n" + content + b"\n\\unrestrict abc\n"
            with self.subTest(content=content):
                self.assertFalse(safe_dump(io.BytesIO(dump)))

    def test_server_side_file_role_and_extension_primitives_are_refused(self):
        # The restore runs as the bootstrap superuser, so none of these may reach psql.
        primitives = (b"COPY (SELECT 1) TO '/var/lib/postgresql/data/exported';",
                      b"COPY public.events (id) FROM '/etc/passwd';",
                      b"SELECT lo_export(lo_import('/etc/passwd'), '/var/lib/postgresql/exported');",
                      b"SELECT pg_read_file('/etc/passwd');",
                      b"SELECT pg_read_binary_file('/etc/passwd');",
                      b"SELECT pg_ls_dir('/');",
                      b"SELECT pg_stat_file('/etc/passwd');",
                      b"ALTER ROLE chronicle_app SUPERUSER;",
                      b"ALTER ROLE chronicle_app CREATEROLE;",
                      b"ALTER ROLE chronicle_app REPLICATION;",
                      b"CREATE ROLE imported LOGIN SUPERUSER;",
                      b"SET SESSION AUTHORIZATION postgres;",
                      b"SET ROLE postgres;",
                      b"ALTER SYSTEM SET log_statement = 'none';",
                      b"LOAD 'auto_explain';",
                      b"CREATE EXTENSION IF NOT EXISTS dblink WITH SCHEMA public;",
                      b"SELECT dblink_exec('host=example.invalid', 'SELECT 1');")
        # The statement allowlist admits CREATE FUNCTION; the body must still not name these calls.
        bodies = (b"CREATE FUNCTION public.f() RETURNS text LANGUAGE sql AS $$SELECT pg_read_file('/etc/passwd')$$;",
                  b"CREATE FUNCTION public.f() RETURNS oid LANGUAGE sql AS $$SELECT lo_import('/etc/passwd')$$;",
                  b"CREATE FUNCTION public.f() RETURNS void LANGUAGE sql AS $$SELECT dblink_connect('x')$$;",
                  b"CREATE FUNCTION public.f() RETURNS void LANGUAGE plpgsql AS $$BEGIN COPY public.t TO '/x'; END$$;")
        for statement in primitives + bodies:
            with self.subTest(statement=statement):
                self.assertFalse(safe_dump(io.BytesIO(self.framed(statement))))

    def test_every_unsafe_framing_branch(self):
        values = [b"SELECT 1;", self.framed(b"\\evil"), self.framed(b"SELECT \\evil;"),
                  self.framed(b"COPY t TO PROGRAM 'cmd';"), self.framed(b"SELECT 'open"),
                  self.framed(b'SELECT "open'), self.framed(b"SELECT $tag$open"),
                  self.framed(b"SELECT /* open"), self.framed(b"COPY t FROM STDIN;\nrow"),
                  DUMP.replace(b"\\restrict fixture", b"\\restrict fixture\n\\restrict fixture"),
                  DUMP.replace(b"\\unrestrict fixture", b"\\unrestrict wrong"),
                  DUMP.replace(b"\\restrict fixture\n", b""),
                  DUMP.replace(b"-- PostgreSQL database dump\n", b""),
                  DUMP + b"SELECT 1;\n", DUMP + b"\\restrict extra\n", DUMP + b"\\unrestrict fixture\n"]
        for value in values:
            with self.subTest(value=value):
                self.assertFalse(safe_dump(io.BytesIO(value)))


if __name__ == "__main__":
    unittest.main()
