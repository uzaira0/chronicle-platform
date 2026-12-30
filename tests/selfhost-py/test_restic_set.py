import fcntl
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost/backup-image"))
import receipt_authority as authority
import restic_set as backup


class GuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT / ".work").mkdir(exist_ok=True)

    def test_keyring_check_rejects_foreign_or_missing_copy(self):
        repo = Mock()
        repo.snapshots.return_value = []
        repo.status.return_value = {"manifest_id": "a" * 64}
        part = {"name": "chronicle-keyring.per", "bytes": 4, "sha256": hashlib.sha256(b"test").hexdigest()}
        repo.load.return_value = {"system_identifier": "1", "components": [part]}
        repo.stream.return_value = [sys.executable, "-c", "print('test', end='')"]
        with patch.object(backup, "check_identity", return_value="1"), \
                patch.object(backup.selfcheck, "psql", return_value=part["sha256"]):
            backup.keyring_check(repo, "synthetic")
            part["sha256"] = hashlib.sha256(b"else").hexdigest()
            repo.stream.return_value = [sys.executable, "-c", "print('else', end='')"]
            with self.assertRaisesRegex(ValueError, "does not match"):
                backup.keyring_check(repo, "synthetic")
            repo.status.return_value = {"manifest_id": None}
            with self.assertRaisesRegex(ValueError, "does not match"):
                backup.keyring_check(repo, "synthetic")

    @patch.object(backup.selfcheck, "psql")
    def test_release_restore_binds_source_and_snapshot_before_inventory(self, sql):
        manifest = {"system_identifier": str(2**64 - 1), "timeline": 17, "boundary": "0/00000FFA"}
        for key, bad in (("timeline", True), ("timeline", 2**31), ("system_identifier", "0"),
                         ("system_identifier", str(2**64)), ("system_identifier", 7),
                         ("boundary", "0/0"), ("boundary", "0/00000000"), ("boundary", "0/1'")):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                backup.record_release_restore("scratch", "guard;", {**manifest, key: bad})
        sql.assert_not_called()
        backup.record_release_restore("scratch", "guard;", manifest)
        sql.assert_called_once()
        name, statement, output = sql.call_args.args
        self.assertEqual(("scratch", False), (name, output))
        self.assertTrue(statement.startswith("guard;SELECT public.chronicle_record_release_restore("))
        self.assertTrue(statement.endswith("-1::bigint, 17, -1::bigint, 17, '0/00000FFA'::pg_lsn);"))

    def test_secondary_integrity_shares_the_move_lock_with_primary_backup(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, BACKUP_DIR=root, CHRONICLE_OPTIONAL_REPOSITORY="/backups-copy/restic",
            RESTIC_REPOSITORY="/backups-copy/restic",
        ), patch.object(backup.signal, "signal"), patch.object(backup.os, "umask"), \
                patch.object(backup, "main") as check, (Path(root) / ".backup.lock").open("a") as publisher:
            fcntl.flock(publisher, fcntl.LOCK_SH)
            backup.entry(["integrity"])
            check.assert_called_once()
            os.environ["RESTIC_REPOSITORY"] = "/backups/restic"
            with patch("time.sleep"), self.assertRaises(BlockingIOError):
                backup.entry(["integrity"])
            fcntl.flock(publisher, fcntl.LOCK_EX)
            os.environ["RESTIC_REPOSITORY"] = "/backups-copy/restic"
            with patch("time.sleep") as sleep, self.assertRaises(BlockingIOError):
                backup.entry(["integrity"])
            sleep.assert_not_called()
            check.assert_called_once()

    def test_status_waits_for_brief_consent_lock_but_never_skips_it(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, BACKUP_DIR=root), \
                patch.object(backup.signal, "signal"), patch.object(backup.os, "umask"), \
                patch.object(backup, "main") as check, (Path(root) / ".backup.lock").open("a") as writer:
            for command in (["status"], ["keyring-check"], ["integrity"], ["verify", "a" * 64]):
                with self.subTest(command=command):
                    check.reset_mock()
                    fcntl.flock(writer, fcntl.LOCK_SH)
                    with patch("time.sleep", side_effect=lambda _: fcntl.flock(writer, fcntl.LOCK_UN)):
                        backup.entry(command)
                    check.assert_called_once_with(command)
                    fcntl.flock(writer, fcntl.LOCK_SH)
                    with patch("time.sleep") as sleep, self.assertRaises(BlockingIOError):
                        backup.entry(command)
                    self.assertEqual(sleep.call_args_list, [call(0.1)] * 600)
                    check.assert_called_once()

    def test_startup_and_rotation_wait_for_backup_but_never_bypasses_the_lock(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, BACKUP_DIR=root, BACKUP_VERIFY_TIMEOUT_SECONDS="61",
        ), patch.object(backup.signal, "signal"), patch.object(backup.os, "umask"), \
                patch.object(backup, "main") as check, (Path(root) / ".backup.lock").open("a") as publisher:
            for command in ("consent-ready", "pre-rotation", "keyring-copy"):
                with self.subTest(command=command):
                    check.reset_mock()
                    fcntl.flock(publisher, fcntl.LOCK_SH)
                    with patch("time.sleep") as sleep, self.assertRaises(BlockingIOError):
                        backup.entry([command])
                    self.assertEqual(sleep.call_args_list, [call(0.1)] * 610)
                    check.assert_not_called()

                    with patch("time.sleep", side_effect=lambda _: fcntl.flock(publisher, fcntl.LOCK_UN)) as sleep:
                        backup.entry([command])
                    sleep.assert_called_once_with(0.1)
                    check.assert_called_once_with([command])

    def test_integrity_requires_the_specific_wrong_password_exit(self):
        repo = backup.Repository("/backups/restic")
        with patch.dict(os.environ, RESTIC_PASSWORD_FILE="/primary"), patch.object(repo, "run") as run, \
                patch("chronicle_ops.storage.loose_dump", return_value=False), patch.object(subprocess, "run") as probe:
            for code in (0, 1, 10, 11, -9):
                probe.return_value.returncode = code
                with self.subTest(code=code), self.assertRaises(ValueError):
                    repo.check_integrity()
            probe.return_value.returncode = 12
            repo.check_integrity()
            self.assertIn("/dev/stdin", probe.call_args.args[0])
            run.assert_called_once_with("check", "--retry-lock", "30s")

    def test_primary_key_hint_is_per_repository_and_never_overrides_a_recovery_password(self):
        with patch.dict(os.environ, RESTIC_PASSWORD_FILE="/primary"):
            repo = backup.Repository("/backups/restic")
            repo.primary_key_hint = "a" * 64
            for operation in ("key", "snapshots", "cat", "dump"):
                self.assertEqual(["--key-hint", "a" * 64, operation], repo.command(operation)[-3:])
            self.assertNotIn("--key-hint", repo.command("key", password="/recovery"))
            self.assertNotIn("--key-hint", backup.Repository(repo.path).command("key"))
            repo.primary_key_hint = "short"
            with self.assertRaises(ValueError):
                repo.command("dump")

    def test_receipt_failure_identifies_the_check_without_logging_its_inputs(self):
        with patch.object(authority.sys, "stderr") as log:
            try:
                raise ValueError("sensitive selector")
            except ValueError as error:
                authority.report_failure(error)
        self.assertIn("ValueError at test_restic_set.py:", str(log.write.call_args_list))
        self.assertNotIn("sensitive selector", str(log.write.call_args_list))

    def test_receipt_batch_checks_once_then_revalidates_new_arrivals(self):
        source = {"system_identifier": "123", "timeline": 4}
        signed = {"generation": 1, "signing_key_id": str(uuid.uuid4()), "signing_sha256": "a" * 64}
        with tempfile.TemporaryDirectory() as work, ExitStack() as stack:
            # AF_UNIX limits the encoded path even when TMPDIR is a long checkout path.
            stack.callback(os.chdir, os.getcwd())
            os.chdir(work)
            path = Path("test.sock")
            repo = backup.Repository(Path(work, "restic").resolve())
            Path(work, ".consent.lock").touch()
            password = Path(work, "postgres-password")
            password.write_text("first\n")
            stack.enter_context(patch.dict(os.environ, RESTIC_REPOSITORY=str(repo.path),
                                           POSTGRES_PASSWORD_FILE=str(password), PGPASSWORD="first"))

            def verify_source(database):
                self.assertEqual(os.environ["PGPASSWORD"], password.read_text().strip())
                return source

            stack.enter_context(patch.object(backup, "consent_source", side_effect=verify_source))
            stack.enter_context(patch.object(authority.signal, "alarm"))
            server = stack.enter_context(authority.listener(path))
            server.settimeout(2)

            def connect(request=b"123 4 study"):
                peer = stack.enter_context(socket.socket(socket.AF_UNIX))
                peer.settimeout(2)
                peer.connect(str(path))
                peer.sendall(request)
                peer.shutdown(socket.SHUT_WR)
                return peer

            first = connect()
            wrong = connect(b"123 4 studyX")
            connect().close()
            second = connect()
            selector = hashlib.sha256(b"id\nstudy\nsubject").digest()
            query = connect(b"?" + selector + b"123 4 study")
            missing = connect(b"?" + bytes(32) + b"123 4 study")
            short = connect(b"?" + selector[:31] + b"123 4 study")
            late = []

            def check(*args, **kwargs):
                late.append(connect())
                event = [1, "DECISION", "id", "study", "subject", json.dumps({"signature_sha256": "b" * 64})]
                return {"records": [[1, "", json.dumps(event)]]}, (signed, b"synthetic")

            with repo.consent_lock(reader=True), patch.object(backup.consent_check, "_sync_primary", side_effect=check) as sync:
                authority.serve_batch(server, "study")
                sync.assert_called_once()
                self.assertTrue(sync.call_args.kwargs["signing"])
                self.assertEqual(wrong.recv(512), b"")
                self.assertEqual(short.recv(512), b"")
                self.assertEqual(missing.recv(512), b"")
                with query.makefile("rb") as result:
                    self.assertEqual(bytes.fromhex("b" * 64), result.read())
                with first.makefile("rb") as result:
                    reply = result.read()
                self.assertEqual(reply[56:], b"synthetic")
                with second.makefile("rb") as result:
                    self.assertEqual(reply, result.read())
                password.write_text("rotated\n")
                sync.side_effect = ValueError("pending consent publication")
                with self.assertRaisesRegex(ValueError, "pending consent"):
                    authority.serve_batch(server, "study")
                self.assertEqual(sync.call_count, 2)
                self.assertIsNot(sync.call_args_list[0].args[0], sync.call_args_list[1].args[0])
                self.assertEqual(late[0].recv(512), b"")

            with patch.object(backup.consent_check, "_sync_primary") as sync:
                blocked = connect()
                with repo.consent_lock(), patch.object(backup, "time") as clock, self.assertRaises(BlockingIOError):
                    clock.monotonic.side_effect = [0, 1, 10]
                    authority.serve_batch(server, "study")
                clock.sleep.assert_called_once()
                sync.assert_not_called()
                self.assertEqual(blocked.recv(512), b"")

                expired = connect()
                sync.side_effect = lambda *_args, **_kwargs: authority.timed_out()
                with self.assertRaisesRegex(RuntimeError, "receipt request timed out"):
                    authority.serve_batch(server, "study")
                self.assertEqual(expired.recv(512), b"")

                renewed = connect()
                sync.side_effect = None
                sync.return_value = {}, (dict(signed, generation=2), b"second")
                with ExitStack() as writer:
                    writer.enter_context(repo.consent_lock())
                    with patch.object(backup.time, "sleep", side_effect=lambda _: writer.close()) as wait:
                        authority.serve_batch(server, "study")
                    wait.assert_called_once()
                with renewed.makefile("rb") as result:
                    reply = result.read()
                self.assertEqual(int.from_bytes(reply[:8], "big"), 2)
                self.assertEqual(reply[56:], b"second")

    def test_ready_initializes_only_for_missing_or_interrupted_pin(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, RESTIC_REPOSITORY=root), \
                patch.object(backup, "postgres", return_value="study"), patch.object(backup, "Repository") as repo, \
                patch.object(backup, "sync_consent") as sync:
            head = Path(root) / "head.json"
            with patch.object(backup.consent_check, "pin_path", return_value=head):
                for path, initialize in ((None, True), (head, False), (head.with_name("initializing.json"), True)):
                    if path:
                        path.touch()
                    backup.main(["consent-ready"])
                    sync.assert_called_once_with(repo.return_value, "study", initialize=initialize, startup=True)
                    sync.reset_mock()

    def test_verify_reports_exact_scratch_bytes_for_verified_manifest(self):
        locator = "a" * 64
        with patch.dict(os.environ, RESTIC_REPOSITORY="/backups/restic"), \
                patch.object(backup, "Repository") as repo, patch.object(backup, "check_password_use"), \
                patch.object(backup, "postgres", return_value="study"), patch.object(backup, "verify", return_value=False) as verify, \
                patch("builtins.print") as output:
            repo.return_value.identity.return_value = "b" * 64
            for database_bytes, expected in ((10, 20), (4, 14)):
                manifest = {"database_bytes": database_bytes, "components": [{"bytes": 2}, {"bytes": 4}, {"bytes": 1}]}
                repo.return_value.load.return_value = manifest
                backup.main(["verify", locator])
                verify.assert_called_with(repo.return_value, "study", manifest)
                result = json.loads(output.call_args.args[0])
                self.assertEqual((result["manifest_id"], result["scratch_bytes"]), (locator, expected))

    def test_independent_history_alone_cannot_prove_live_consent(self):
        cursor = ["example", 3, "a" * 64]
        protected = backup.consent_check.AUTHORITIES - {"public.chronicle_participant_token_key"}
        protected = protected | {"public.participant_token_keys"}
        keys = protected | {"public.chronicle_storage_history", "public.consent_cursor", "public.android_usage_events"}
        hashes = dict.fromkeys(keys, "b" * 64)
        state = backup.consent_check.digest([(name, hashes[name]) for name in sorted(protected)])
        consent = {"cursor": cursor, "state_sha256": state, "missing": []}
        source = {"system_identifier": "123", "timeline": 2}
        manifest = dict(source, database="study", consent=consent)
        catalog = [(None, None, name, "id") for name in keys]

        def fingerprint(database, prefix, table, key):
            self.assertIn(backup.snapshot_sql("snapshot") + backup.guard_sql("123"), prefix)
            self.assertNotEqual(table, "public.android_usage_events")
            return {"sha256": hashes[table]}

        with patch.object(backup, "check_identity", return_value="123"), \
                patch.object(backup, "snapshot", side_effect=lambda *a, **kw: nullcontext(("snapshot", source))) as snap, \
                patch.object(backup, "rows", return_value=catalog), patch.object(backup, "fingerprint", fingerprint), \
                patch.object(backup.selfcheck, "psql") as sql:
            for field, value in (("database", "other"), ("system_identifier", "456"), ("timeline", 1)):
                self.assertFalse(backup.matches_live_consent("study", dict(manifest, **{field: value})))
            sql.assert_not_called()
            sql.return_value = "t"
            self.assertFalse(backup.matches_live_consent("study", manifest))
            self.assertIn("WHERE durable_at IS NULL", sql.call_args.args[1])
            for table in ("public.data_collection_settings_revisions", "public.participant_collection_acknowledgment",
                          "public.api_keys"):
                with self.subTest(table=table), patch.dict(hashes, {table: "c" * 64}):
                    sql.side_effect = ["f", "t", json.dumps(cursor)]
                    self.assertFalse(backup.matches_live_consent("study", manifest))
            for live in (["example", 4, "d" * 64], cursor):
                sql.side_effect = ["f", "t", json.dumps(live)]
                self.assertEqual(live == cursor, backup.matches_live_consent("study", manifest))
            snap.assert_called_with("study", checking=True)

    def test_scheduled_health_tracks_the_verified_repository_receipt_and_cluster(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work:
            root = Path(work)
            repo = root / "restic"
            repo.mkdir()
            marker = root / "success"
            identity = root / "system-id"
            receipt = root / ".chronicle-restic-verified.json"
            config = repo / "config"
            identity.write_text("123")
            config.write_bytes(b"encrypted")
            locator = "a" * 64
            receipt.write_text(json.dumps({"system_identifier": "123", "manifest_id": locator}))
            receipt.chmod(0o600)
            with patch.dict(os.environ, CHRONICLE_BACKUP_ENGINE="restic", RESTIC_REPOSITORY=str(repo),
                            CHRONICLE_POSTGRES_ID_FILE=str(identity), BACKUP_DIR=work, BACKUP_SUCCESS_MARKER=str(marker)):
                backup.stage_health(locator)
                marker.with_suffix(".new").replace(marker)
                self.assertEqual(0, backup.selfcheck.main(["health"]))
                stale = receipt.read_text().replace(locator, "b" * 64).encode()
                for path, replacement in ((receipt, stale), (config, b"replaced"), (identity, b"456")):
                    with self.subTest(path=path):
                        original = path.read_bytes()
                        path.write_bytes(replacement)
                        self.assertEqual(1, backup.selfcheck.main(["health"]))
                        path.write_bytes(original)
                receipt.write_bytes(stale)
                with self.assertRaisesRegex(ValueError, "receipt"):
                    backup.stage_health(locator)
                self.assertFalse(marker.with_suffix(".new").exists())

    def test_loss_of_maintenance_session_stops_remaining_publication_steps(self):
        for step in range(3):
            with self.subTest(step=step), tempfile.TemporaryDirectory(dir=ROOT / ".work") as work, \
                 patch.object(backup, "check_identity", return_value="123"), patch.object(backup, "stage_health"), \
                 patch.object(backup, "capture", return_value={"timeline": 3, "release": "pg19"}), \
                 patch.object(backup, "verify", return_value=True), patch.object(backup, "publish_coverage", return_value=True) as publish, \
                 patch.object(backup.selfcheck, "psql", return_value="123|3|1/FF|"), \
                 patch.object(backup.selfcheck, "retention_time", return_value=("stamp", 1234)):
                repo = Mock(path=Path(work, "restic"))
                repo.status.return_value = {"registered_keys": 2, "manifest_id": None}
                repo.identity.return_value = "a" * 64
                repo.save.return_value = "b" * 64
                confirm = Mock(side_effect=[None] * step + [RuntimeError("lost lock")])
                with self.assertRaisesRegex(RuntimeError, "lost lock"):
                    backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=confirm)
                self.assertEqual(repo.save.called, step > 0)
                self.assertEqual(publish.called, step > 1)
                repo.retain.assert_not_called()

    def test_busy_maintenance_prevents_backup_before_capture(self):
        with patch.dict(os.environ, RESTIC_REPOSITORY="/fixture", clear=True), \
             patch.object(backup, "Repository"), patch.object(backup, "postgres", return_value="chronicle"), \
             patch.object(backup.selfcheck, "prepare_backup"), patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup.subprocess, "Popen") as process, patch.object(backup, "backup_set") as capture:
            owner = process.return_value.__enter__.return_value
            owner.stdout.readline.return_value = ""
            for mode in ("scheduled", "pre-rotation"):
                with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "maintenance"):
                    backup.main([mode])
                self.assertIn("pg_advisory_lock_shared(83411, 0)", owner.stdin.write.call_args.args[0])
                capture.assert_not_called()

    def test_restic_retention_and_hooks_require_a_live_publisher_and_prior_success(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work:
            root = Path(work)
            repo = Mock(path=root / "restic")
            repo.path.mkdir()
            (repo.path / "config").write_bytes(b"encrypted")
            repo.status.return_value = {"registered_keys": 2, "manifest_id": None}
            repo.identity.return_value = "a" * 64
            repo.save.return_value = "b" * 64
            identity = root / "system-id"
            identity.write_text("123")
            marker = root / "success"
            staged = root / "success.new"
            receipt = root / ".chronicle-restic-verified.json"
            backup.write_json(receipt, {"system_identifier": "123", "manifest_id": "c" * 64})
            with patch.dict(os.environ, CHRONICLE_BACKUP_ENGINE="restic", RESTIC_REPOSITORY=str(repo.path),
                            CHRONICLE_POSTGRES_ID_FILE=str(identity), BACKUP_DIR=work, BACKUP_SUCCESS_MARKER=str(marker)), \
                 patch.object(backup, "Repository", return_value=repo), \
                 patch.object(backup, "postgres", return_value="chronicle"), \
                 patch.object(backup, "backup_maintenance_lock", return_value=nullcontext(Mock())), \
                 patch.object(backup.selfcheck, "prepare_backup"), \
                 patch.object(backup, "capture", return_value={"timeline": 3, "release": "test"}), \
                 patch.object(backup, "verify", return_value=False), \
                 patch.object(backup.selfcheck, "psql", return_value="123|3|1/FF|"), \
                 patch.object(backup.selfcheck, "retention_time", return_value=("stamp", 1234)), \
                 (root / ".selfcheck.lock").open("w") as lock:
                marker.write_text(backup.selfcheck.restic_marker() + "\n")
                fcntl.flock(lock, fcntl.LOCK_EX)
                publisher = root / "success.publisher"
                with publisher.open("w") as output, patch("sys.stdout", output):
                    self.assertEqual(0, backup.selfcheck.main(["scheduled-publisher"]))

                def health():
                    return backup.selfcheck.main(["health"])

                repo.retain.side_effect = lambda *_: self.assertEqual(0, health())
                backup.main(["scheduled"])
                repo.retain.assert_called_once()
                self.assertEqual(0, health())  # Post-backup hook is still running.
                current = staged.read_bytes()
                staged.write_text("wrong")
                self.assertEqual(1, health())
                staged.write_bytes(current)
                with patch.object(backup.selfcheck, "publisher_start", return_value="reused"):
                    self.assertEqual(1, health())
                fcntl.flock(lock, fcntl.LOCK_UN)
                self.assertEqual(1, health())
                fcntl.flock(lock, fcntl.LOCK_EX)
                marker.unlink()
                self.assertEqual(1, health())  # .new alone cannot publish a first success.
                staged.replace(marker)
                self.assertEqual(0, health())
                repo.retain.side_effect = lambda *_: staged.write_text("changed")
                with self.assertRaisesRegex(ValueError, "changed during retention"):
                    backup.main(["scheduled"])

    def test_rejects_malformed_snapshot_id(self):
        for invalid in ("latest", "", "abc", "--help", "a" * 63):
            with self.assertRaises(ValueError):
                backup.snapshot_id(invalid)

    def test_publishing_child_receives_complete_history_before_it_starts(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work:
            repo = backup.Repository(Path(work, "restic"))
            history = b"evidence" * 65536
            code = ("import os, sys; assert os.fstat(0).st_size == int(sys.argv[1]); "
                    "sys.stdout.buffer.write(sys.stdin.buffer.read())")
            command = [sys.executable, "-c", code, str(len(history))]
            with patch.object(repo, "command", return_value=command), repo.consent_lock():
                self.assertEqual(history, repo.run("backup", data=history))

    def test_publishing_child_holds_lock_after_writer_exits(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work:
            repo = backup.Repository(Path(work, "restic"))
            command = [sys.executable, "-c", "import sys; sys.stdin.read()"]
            with patch.object(repo, "command", return_value=command), patch.object(
                    backup, "_restic_output", side_effect=lambda args, **kw:
                    subprocess.Popen(args, stdin=subprocess.PIPE, pass_fds=kw["pass_fds"])), repo.consent_lock():
                child = repo.run("backup")
            with child, (Path(work) / ".consent.lock").open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                child.communicate(timeout=10)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_empty_replacement_keeps_verified_generation_before_rotation_publication(self):
        consent = backup.consent_check
        binding = {"system_identifier": "111", "required": "primary", "membership": {"primary": {}},
                   "signing_sha256": hashlib.sha256(b"first").hexdigest()}
        cursor = ["chain", 0, consent.GENESIS]
        history = {"authority": binding, "repository": "test", "chain": "chain", "head": cursor[1:],
                   "records": [], "bundles": {"primary": "b" * 64}}
        pin = {"authority": binding, "digest": consent.digest(history), "snapshot": "c" * 64, "signing": "b" * 64}
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work, \
             patch.dict(os.environ, BACKUP_DIR=work, RELEASE_VERSION="candidate", RESTIC_REPOSITORY="/backups/test",
                        CHRONICLE_CONSENT_AUTHORITY_DIR=work, CHRONICLE_OPTIONAL_REPOSITORY=""), \
             patch.object(backup, "check_identity", return_value="333"), \
             patch.object(consent, "authority", return_value=binding), patch.object(backup.selfcheck, "psql") as sql:
            repo = Mock(path=Path(work, "restic"))
            repo.consent_lock.return_value = nullcontext()
            repo.identity.return_value = "test"
            repo.status.return_value = {"manifest_id": "a" * 64}
            repo.load.return_value = {"database": "study", "release": "candidate", "schema_rank": "pg19-1",
                                      "system_identifier": "111", "consent": {"cursor": cursor}}
            repo.snapshots.return_value = [{"id": pin["snapshot"], "tags": ["required-head"]}]
            pending = Path(work, "publishing.json")
            backup.write_json(Path(work, "head.json"), pin)
            initializing = Path(work, "initializing.json")
            backup.write_json(initializing, {})
            with self.assertRaisesRegex(ValueError, "consent initialization"):
                backup.recover_empty(repo, "study", "a" * 64, "333", mode="offline", preview_oid="42")
            repo.load.assert_not_called()
            sql.assert_not_called()
            initializing.unlink()
            backup.write_json(pending, {"parent": pin["snapshot"], "transfer": None, "rotation": True})
            with patch.object(backup, "recovery_target", return_value=None):
                repo.run.side_effect = [json.dumps(history), b"unrelated"]
                with self.assertRaisesRegex(ValueError, "generation mismatch"):
                    backup.recover_empty(repo, "study", "a" * 64, "333")
                self.assertTrue(pending.exists())
            with patch.object(backup, "recovery_target", return_value=[42, False]):
                with self.assertRaisesRegex(ValueError, "bootstrap changed"):
                    backup.recover_empty(repo, "study", "a" * 64, "333", mode="offline", preview_oid="41")
                with self.assertRaisesRegex(ValueError, "already exists"):
                    backup.recover_empty(repo, "study", "a" * 64, "333", mode="offline")
                self.assertTrue(pending.exists())
                repo.run.side_effect = [json.dumps(history), b"first"] * 2
                proof = backup.recover_empty(repo, "study", "a" * 64, "333", mode="offline", preview_oid="42")
                self.assertEqual(proof["mode"], "offline")
                with self.assertRaisesRegex(ValueError, "recovery mode"):
                    backup.recover_empty(repo, "study", "a" * 64, "333", mode="planned", preview_oid="42")
                self.assertTrue(pending.exists())
                self.assertEqual(pin, json.loads(Path(work, "head.json").read_bytes()))
            backup.write_json(pending, {"parent": pin["snapshot"], "transfer": None, "rotation": True})
            repo.run.side_effect = [json.dumps(history), b"first"] * 2
            with patch.object(backup, "recovery_target", side_effect=[None, InterruptedError]), \
                    self.assertRaises(InterruptedError):
                backup.recover_empty(repo, "study", "a" * 64, "333")
            self.assertFalse(pending.exists())
            self.assertEqual(pin, json.loads(Path(work, "head.json").read_bytes()))
            sql.assert_not_called()

    def test_replacement_cannot_claim_an_already_transferred_consent_head(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work, \
             patch.dict(os.environ, BACKUP_DIR=work, RELEASE_VERSION="candidate",
                        CHRONICLE_CONSENT_AUTHORITY_DIR=work, CHRONICLE_OPTIONAL_REPOSITORY=""), \
             patch.object(backup, "check_identity", return_value="333"), \
             patch.object(backup.consent_check, "authority", return_value={"system_identifier": "111"}), \
             patch.object(backup.selfcheck, "psql") as sql:
            repo = Mock(path=Path(work, "restic"))
            repo.consent_lock.return_value = nullcontext()
            repo.status.return_value = {"manifest_id": "a" * 64}
            repo.load.return_value = {"database": "study", "release": "candidate", "schema_rank": "pg19-1",
                                      "system_identifier": "111"}
            backup.write_json(Path(work, "head.json"), {"authority": {"system_identifier": "111"}})
            for mode, history in (("planned", {}), ("offline", {"handoff": {}})):
                with patch.object(backup.consent_check, "load_head", return_value=history), self.assertRaisesRegex(
                        ValueError, "recovery mode"):
                    backup.recover_empty(repo, "study", "a" * 64, "333", mode=mode)
                sql.assert_not_called()
            backup.write_json(Path(work, "head.json"), {"authority": {"system_identifier": "222"}})
            with self.assertRaisesRegex(ValueError, "consent authority does not match"):
                backup.recover_empty(repo, "study", "a" * 64, "333")
            sql.assert_not_called()
            backup.write_json(Path(work, "publishing.json"), {"transfer": None})
            with self.assertRaisesRegex(ValueError, "unresolved consent publication"):
                backup.recover_empty(repo, "study", "a" * 64, "333")
            self.assertTrue(Path(work, "publishing.json").exists())
            request = {"manifest_id": "a" * 64, "target": "333", "source": {"system_identifier": "111"}}
            journal = {"request": request, "oid": 7, "timeline": 3}
            backup.write_json(Path(work, "replacement-333.json"), journal)
            backup.write_json(Path(work, "publishing.json"), {"transfer": backup.consent_check.digest(journal)})
            with patch.object(backup, "recovery_state", return_value=4), patch.object(
                    backup.consent_check, "resume_publication") as resume:
                with self.assertRaisesRegex(ValueError, "replacement data changed"):
                    backup.recover_empty(repo, "study", "a" * 64, "333")
                resume.assert_not_called()

    def test_first_replacement_backup_resumes_after_save_and_after_coverage(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work, \
             patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=work, RELEASE_VERSION="candidate"), \
             patch.object(backup, "stage_health"), patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup.selfcheck, "psql", return_value="123|3|1/FF|"), \
             patch.object(backup.selfcheck, "retention_time", return_value=None), \
             patch.object(backup, "verify", return_value=True), patch.object(backup, "capture") as capture, \
             patch.object(backup, "require_first_replacement_backup") as check, \
             patch.object(backup, "publish_coverage", side_effect=[InterruptedError, True, True, True]) as publish:
            repo = Mock(path=Path(work, "restic"))
            repo.identity.return_value = "a" * 64
            repo.save.return_value = "b" * 64
            repo.status.return_value = {"registered_keys": 2, "manifest_id": "c" * 64}
            original = {"system_identifier": "987", "database": "chronicle", "scheduled_at": "2025-01-01 00:00:00"}
            repo.load.return_value = original
            pending = Path(work, ".chronicle-scheduled.json")
            backup.write_json(pending, original)
            journal = Path(work, "replacement-123.json")
            backup.write_json(journal, {"request": {"manifest_id": "c" * 64}})
            data = {"inventory": [], "fingerprints": {"t": "hash"}}
            check.return_value = backup.consent_check.digest(data)
            capture.side_effect = lambda r, db, stamp, prev, *, advance_week: dict(data, system_identifier="123", database=db,
                                                                 scheduled_at=stamp, timeline=3, release="candidate")
            with self.assertRaises(InterruptedError):
                backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock())
            new = repo.save.call_args.args[0]
            self.assertGreater(new["scheduled_at"], original["scheduled_at"])
            repo.status.return_value["manifest_id"] = repo.save.return_value
            repo.load.return_value = new
            pending.unlink()
            check.side_effect = ValueError("login fence changed")
            with self.assertRaisesRegex(ValueError, "login fence"):
                backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock())
            publish.assert_called_once()
            check.side_effect = None
            write = backup.write_json

            def interrupted(path, value):
                if path.name == ".chronicle-restic-verified.json":
                    raise InterruptedError
                write(path, value)

            with patch.object(backup, "write_json", side_effect=interrupted), self.assertRaises(InterruptedError):
                backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock())
            self.assertTrue(pending.exists())
            with patch.object(backup, "sync_directory", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock())
            self.assertFalse(pending.exists())
            self.assertNotIn("completed", json.loads(journal.read_text()))
            self.assertEqual(backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock()), repo.save.return_value)
            self.assertFalse(pending.exists())
            self.assertEqual(json.loads(journal.read_text())["completed"], repo.save.return_value)
            self.assertEqual(check.call_count, 5)
            repo.save.assert_called_once()
            capture.assert_called_once()
            self.assertFalse(capture.call_args.kwargs["advance_week"])

    def test_only_required_read_back_set_with_confirmed_continuity_publishes(self):
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work, patch.object(backup, "stage_health"):
            repo = Mock(path=Path(work, "restic"))
            repo.status.return_value = {"registered_keys": 2, "manifest_id": None}
            repo.identity.return_value = "a" * 64
            repo.save.return_value = "b" * 64
            manifest = {"database": "chronicle", "system_identifier": "123", "timeline": 3, "release": "test", "boundary": "1/FE"}
            for required, confirmed, failure in ((False, True, False), (True, False, False),
                                                  (True, True, True), (True, True, False)):
                with self.subTest(required=required, confirmed=confirmed, failure=failure), \
                     patch.object(backup, "check_identity", return_value="123"), \
                     patch.object(backup, "capture", return_value=manifest), \
                     patch.object(backup, "verify", return_value=confirmed), \
                     patch.object(backup.selfcheck, "psql", return_value="123|3|1/FF|"), \
                     patch.object(backup.selfcheck, "retention_time", return_value=None), \
                     patch.object(backup, "publish_coverage", return_value=True) as publish:
                    repo.save.side_effect = ValueError("readback failed") if failure else None
                    if failure:
                        with self.assertRaisesRegex(ValueError, "readback failed"):
                            backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock())
                    else:
                        backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock(), required=required)
                    self.assertEqual(publish.called, required and confirmed and not failure)

    def test_consent_advancing_after_capture_keeps_receipt_and_retention_without_coverage(self):
        manifest = {"database": "chronicle", "system_identifier": "123", "timeline": 3, "release": "test",
                    "boundary": "1/FE", "consent": {"cursor": ["01234567-89ab-cdef-0123-456789abcdef", 1, "a" * 64]}}
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as work, \
             patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup, "capture", return_value=manifest), \
             patch.object(backup, "stage_health"), \
             patch.object(backup, "verify", return_value=True), \
             patch.object(backup.selfcheck, "retention_time", return_value=("stamp", 1234)):
            repo = Mock(path=Path(work, "restic"))
            repo.status.return_value = {"registered_keys": 2, "manifest_id": None}
            repo.identity.return_value = "a" * 64
            repo.save.return_value = "b" * 64
            for outcome in ("pending", "advanced", "published", "rejected", ""):
                repo.reset_mock()
                receipt = Path(work, ".chronicle-restic-verified.json")
                receipt.unlink(missing_ok=True)
                with self.subTest(outcome=outcome), patch.object(
                    backup.selfcheck, "psql", side_effect=["123|3|1/FF|", outcome]
                ):
                    if outcome in ("rejected", ""):
                        with self.assertRaisesRegex(ValueError, "rejected"):
                            backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock())
                        repo.retain.assert_not_called()
                        self.assertFalse(receipt.exists())
                        continue
                    locator = backup.backup_set(repo, "chronicle", backup.SCHEDULED, confirm_lock=Mock())
                    self.assertIs(json.loads(receipt.read_text())["phone_coverage_published"], outcome == "published")
                    self.assertFalse(Path(work, ".chronicle-scheduled.json").exists())
                    repo.retain.assert_called_once_with(locator, "123", 1234)

    def test_rejected_boundary_is_never_reported_as_covered(self):
        with patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup.selfcheck, "psql", return_value="f") as sql:
            with self.assertRaisesRegex(ValueError, "rejected"):
                backup.publish_coverage("chronicle", {"database": "chronicle", "system_identifier": "123",
                                                      "timeline": 3, "boundary": "1/FE", "consent": {
                                                          "cursor": ["01234567-89ab-cdef-0123-456789abcdef", 0, "0" * 64]}})
            statement = sql.call_args.args[1]
            self.assertIn("public.chronicle_publish_coverage(123, 3, '1/FE')", statement)
            self.assertIn("LOCK TABLE public.consent_cursor, public.consent_recovery_outbox IN SHARE MODE", statement)
            self.assertIn("WHERE durable_at IS NULL", statement)

    def test_wrong_database_or_zero_boundary_cannot_publish(self):
        manifest = {"database": "chronicle", "system_identifier": "123", "timeline": 3, "boundary": "1/FE"}
        with patch.object(backup, "check_identity", return_value="123"), patch.object(backup.selfcheck, "psql") as sql:
            for change in ({"database": "other"}, {"boundary": "000/00"}, {"timeline": True}):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "invalid coverage"):
                    backup.publish_coverage("chronicle", dict(manifest, **change))
            sql.assert_not_called()

    def test_missing_or_mislabelled_dependency_fails_readback(self):
        repo = backup.Repository(ROOT)
        part = {"name": "daily.dump", "snapshot": "c" * 64}
        manifest = {"repository_id": "b" * 64, "scheduled_at": "2026-12-01 03:00:00", "components": [part]}
        saved = {"id": "d" * 64, "tags": [backup.SCHEDULED], "paths": ["/manifest.json"]}
        component = {"id": part["snapshot"], "tags": [backup.COMPONENT], "paths": ["/daily.dump"]}
        with patch.object(repo, "identity", return_value=manifest["repository_id"]), \
             patch.object(repo, "backup", return_value=saved["id"]), patch.object(repo, "load", return_value=manifest), \
             patch.object(repo, "snapshots") as snapshots:
            for rows in ([saved], [component], [saved, dict(component, paths=["/other.dump"])],
                         [saved, dict(component, tags=["other"])], [dict(saved, tags=["other"]), component]):
                snapshots.return_value = rows
                with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "incomplete"):
                    repo.save(manifest)

    def test_mismatched_partition_metadata_blocks_restore(self):
        table = "public.android_sensor_bursts_s1_2010w02"
        part = {"name": table + ".dump", "table": table, "closed": True, "schema_rank": "pg19-1", "fingerprint": {}}
        repo = Mock()
        manifest = {"database": "chronicle", "repository_id": repo.identity(), "schema_rank": "pg19-1",
                    "fingerprints": {table: {}}}
        with patch.object(backup.selfcheck, "scratch_database") as scratch:
            for change in ({"table": "other"}, {"fingerprint": {"bytes": 1}}, {"closed": 1}, {"schema_rank": "4"}):
                manifest["components"] = [{"name": "daily.dump"}, dict(part, **change), {"name": "chronicle-keyring.per"}]
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "partition metadata"):
                    backup.verify(repo, "chronicle", manifest)
            scratch.assert_not_called()

    def test_converted_baseline_must_have_exact_approval_and_archive(self):
        with patch.object(backup.selfcheck, "psql") as sql:
            sql.return_value = "pg19-1+v17-converted+v17-cutover-approved"
            self.assertEqual(backup.storage_baseline("chronicle", "SNAPSHOT;"), sql.return_value)
            self.assertIn("SNAPSHOT;", sql.call_args.args[1])
            self.assertIn("public.v17_record_identity", sql.call_args.args[1])
            self.assertIn("chronicle_v17", sql.call_args.args[1])
            for bad in ("", "pg19-1+v17-converted", "pg19-1+v17-cutover-approved", "pg19-1+extra"):
                sql.return_value = bad
                with self.assertRaises(ValueError):
                    backup.storage_baseline("chronicle", "SNAPSHOT;")

    def test_reuse_requires_same_timeline(self):
        table = "public.android_sensor_bursts_s1_2010w02"
        now = backup.datetime.now(backup.UTC)
        part = {"table": table, "node": 1, "closed": True, "schema_rank": "pg19-1", "fingerprint": {}}
        previous = {"components": [part], "database": "chronicle", "schema_rank": "pg19-1",
                    "system_identifier": "123", "timeline": 3}
        with patch.object(backup, "check_identity", return_value="123"), \
             patch.object(backup, "leaves", return_value={table: (1, now)}), \
             patch.object(backup, "rows", return_value=[["public", "leaf", table, "id"]]), \
             patch.object(backup, "fingerprint", return_value={}), \
             patch.object(backup.selfcheck, "psql", return_value="pg19-1"), \
             patch.object(backup, "partition", return_value={"snapshot": "new"}) as dump:
            for timeline in (3, 4):
                pair = {"system_identifier": "123", "timeline": timeline}
                with patch.object(backup, "snapshot", return_value=nullcontext(("sid", pair))):
                    closed, _ = backup.closed_partitions(Mock(), "chronicle", now, previous)
                self.assertEqual(closed[table] is part, timeline == 3)
            dump.assert_called_once()

            first = {"system_identifier": "123", "timeline": 3}
            for change in ({"timeline": 4}, {"system_identifier": "456"}):
                snapshots = [nullcontext(("closed", first)), nullcontext(("daily", dict(first, **change)))]
                with self.subTest(change=change), patch.object(backup, "close_sensor_weeks", return_value=now), \
                     patch.object(backup, "snapshot", side_effect=snapshots), \
                     patch.object(backup, "inventory") as inventory, \
                     self.assertRaisesRegex(ValueError, "identity changed between"):
                    backup.capture(Mock(), "chronicle", "2026-12-01 03:00:00", previous, advance_week=True)
                inventory.assert_not_called()

    def test_rehearsal_refuses_missing_or_changed_rows_and_phone_coverage(self):
        tables = ["public." + name for name in ("consent_cursor", "consent_recovery_outbox",
                  "study_participants", "api_keys", "mobile_withdrawal_requests")]
        before = dict.fromkeys(tables, "unchanged")
        with patch.dict(os.environ, RESTIC_REPOSITORY="unused"), patch.object(backup, "Repository"), \
             patch.object(backup, "postgres"), patch.object(backup, "verified_scratch") as scratch, \
             patch.object(backup.consent_check, "rehearse_restrictions"), patch.object(backup, "rows") as rows, \
             patch.object(backup, "fingerprint") as fingerprint, patch.object(backup.selfcheck, "psql") as coverage:
            scratch.return_value = nullcontext(("guard", before))
            for case in ("missing", "changed", "coverage"):
                with self.subTest(case=case), self.assertRaisesRegex(ValueError, "roll back cleanly"):
                    names = tables[:-1] if case == "missing" else tables
                    rows.return_value = [(None, None, table, "id") for table in names]
                    fingerprint.return_value = "different" if case == "changed" else "unchanged"
                    coverage.return_value = "1" if case == "coverage" else "0"
                    backup.main(["rehearse-restrictions", "a" * 64])

    def test_incomplete_set_never_opens_a_database(self):
        repo = backup.Repository(ROOT)
        manifest = {"components": [{"name": "daily.dump"}], "database": "chronicle",
                    "repository_id": "b" * 64, "fingerprints": {"public.android_sensor_bursts_s1_2010w02": {}}}
        with patch.object(repo, "identity", return_value="b" * 64), patch("restic_set.selfcheck.psql") as sql:
            with self.assertRaisesRegex(ValueError, "incomplete"):
                backup.verify(repo, "chronicle", manifest)
            sql.assert_not_called()


@unittest.skipUnless(shutil.which("restic"), "requires restic")
class RepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = ROOT / ".work"
        directory.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.first, self.second, self.other = (self.root / name for name in ("first", "second", "other"))
        for path in (self.first, self.second, self.other):
            path.write_text(os.urandom(32).hex() + "\n")
            path.chmod(0o600)
        identity = self.root / "system-id"
        identity.write_text("123")
        env = patch.dict(os.environ, RESTIC_REPOSITORY=str(self.root / "restic"),
                         CHRONICLE_POSTGRES_ID_FILE=str(identity), CHRONICLE_EXPECTED_POSTGRES_ID="123",
                         RESTIC_PASSWORD_FILE=str(self.first), BACKUP_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.repo = backup.Repository(self.root / "restic")

    def test_integrity_refuses_untracked_dump_inside_valid_repository(self):
        self.repo.initialize(self.second)
        (self.repo.path / "untracked").write_bytes(b"PGDMPsynthetic")
        with self.assertRaisesRegex(ValueError, "unencrypted database dump"):
            self.repo.check_integrity()

    def test_integrity_checks_disposable_repository_and_refuses_missing_pack(self):
        self.repo.initialize(self.second)
        self.repo.backup("sample", backup.COMPONENT, "--stdin", data=b"synthetic")
        with patch("builtins.print") as output:
            backup.main(["integrity"])
            self.assertIs(json.loads(output.call_args.args[0])["integrity"], True)
        next((self.repo.path / "data").glob("*/*")).unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            backup.main(["integrity"])

    def test_consent_pin_precedes_sql_and_survives_interrupted_acknowledgment(self):
        consent = backup.consent_check
        enrollment = self.repo.initialize(self.second)
        separate = self.root / "authority"
        separate.mkdir(mode=0o700)
        setup = separate / "setup.json"
        mirror = backup.Repository(separate / "copy")
        copy = mirror.initialize(self.second)
        setup.write_text(json.dumps({"entries": {str(self.repo.path): enrollment, str(mirror.path): copy}}))
        setup.chmod(0o600)
        bundle = separate / "bundle"
        key_id = str(uuid.uuid4())
        backup.consent_check.write_json(bundle, backup.consent_check.initial_receipt_bundle(key_id))
        backup.consent_check.write_json(setup, {**json.loads(setup.read_bytes()), "signing_key_id": key_id,
                                               "signing_sha256": hashlib.sha256(bundle.read_bytes()).hexdigest()})
        bundle.chmod(0o600)
        source = {"database": "chronicle", "system_identifier": "123", "timeline": 3}
        cursor = ["01234567-89ab-cdef-0123-456789abcdef", 0, consent.GENESIS]
        record = json.dumps([7, "REVOKE", "test", "study", "synthetic-marker", "{}"])
        row = [record, hashlib.sha256(record.encode()).hexdigest()]
        committed = []

        def sql(database, statement, capture=True):
            if statement == consent.OUTBOX:
                self.assertIn("public.consent_cursor", statement)
                self.assertIn("WHERE durable_at IS NULL ORDER BY ordinal", statement)
                return json.dumps([cursor, "123", 3, [row]])
            if "UPDATE public.consent_cursor" in statement:
                self.assertNotIn("synthetic-marker", statement)
                committed.append(statement)
                if len(committed) == 1:
                    raise RuntimeError("interrupted")
                return ""
            self.fail("cursor and pending events must be read together")

        # The independently persisted head belongs outside both backup directories.
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as head, patch.dict(
            os.environ, CHRONICLE_OPTIONAL_REPOSITORY=str(mirror.path),
            CHRONICLE_CONSENT_AUTHORITY_DIR=head, CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=str(bundle),
            CHRONICLE_CONSENT_SETUP_FILE=str(setup)
        ), patch.object(backup.selfcheck, "psql", side_effect=sql):
            with self.assertRaisesRegex(ValueError, "lineage changed"):
                consent.sync(self.repo, "chronicle", dict(source, timeline=4), initialize=True)
            with patch.dict(os.environ, CHRONICLE_OPTIONAL_REPOSITORY=""), self.assertRaisesRegex(ValueError, "membership"):
                consent.sync(self.repo, "chronicle", source, initialize=True)
            write = consent.write_json

            def interrupt(path, data):
                if path == consent.pin_path():
                    raise InterruptedError("before pin")
                write(path, data)

            with patch.object(consent, "write_json", side_effect=interrupt), self.assertRaisesRegex(InterruptedError, "before pin"):
                consent.sync(self.repo, "chronicle", source, initialize=True)
            self.assertFalse(consent.pin_path().exists())
            pending = Path(head) / "initializing.json"
            self.assertTrue(pending.exists())
            original = cursor[0]
            cursor[0] = "another-chain"
            with self.assertRaisesRegex(ValueError, "does not match"):
                consent.sync(self.repo, "chronicle", source, initialize=True)
            cursor[0] = original
            consent.sync(self.repo, "chronicle", source, initialize=True)
            self.assertFalse(pending.exists())
            self.assertEqual(sorted(s["tags"] for s in self.repo.snapshots()), [["required-head"], ["required-signing"]])
            initial = json.loads(consent.pin_path().read_text())
            with patch.object(self.repo, "backup", side_effect=InterruptedError("before snapshot")), self.assertRaises(
                    InterruptedError):
                consent.sync(self.repo, "chronicle", source)
            with self.assertRaisesRegex(ValueError, "unresolved consent publication"):
                consent.resume_publication(self.repo, initial["authority"], transfer={"oid": 7})
            self.assertTrue(Path(head, "publishing.json").is_file())
            self.assertFalse(committed)
            with patch.object(consent, "write_json", side_effect=interrupt), self.assertRaises(InterruptedError):
                consent.sync(self.repo, "chronicle", source)
            self.assertFalse(committed)
            self.assertEqual(initial, json.loads(consent.pin_path().read_text()))
            with self.assertRaisesRegex(ValueError, "stale consent pin"):
                consent.load_head(self.repo, initial["authority"], initial)
            successor = consent.required_tip(self.repo)
            with self.assertRaisesRegex(ValueError, "consent authority changed"):
                consent.resume_publication(self.repo, dict(initial["authority"], system_identifier="999"))
            self.assertEqual(initial, json.loads(consent.pin_path().read_text()))
            self.assertTrue(Path(head, "publishing.json").is_file())
            with patch.dict(os.environ, CHRONICLE_OPTIONAL_REPOSITORY=""), self.assertRaisesRegex(RuntimeError, "interrupted"):
                consent.sync(self.repo, "chronicle", source)
            pin = json.loads(consent.pin_path().read_text())
            self.assertEqual(successor, pin["snapshot"])
            self.assertNotIn("synthetic-marker", str(pin))
            with patch.dict(os.environ, RESTIC_PASSWORD_FILE=str(self.second)):
                consent.sync(self.repo, "chronicle", source)
            self.assertEqual(committed[0], committed[1])
            consent.sync(self.repo, "chronicle", source, mirror=mirror)
            self.assertEqual(len(committed), 2)
            self.assertEqual(sorted(s["tags"] for s in mirror.snapshots()), [["optional-head"], ["required-signing"]])
            self.assertEqual(json.loads(consent.pin_path().read_text()), pin)
            with self.assertRaisesRegex(ValueError, "cannot replace"):
                consent.sync(self.repo, "chronicle", source, initialize=True)

    def test_keys_producer_failure_and_shared_dependencies(self):
        with self.assertRaises(ValueError):
            self.repo.initialize(self.first)
        enrollment = self.repo.initialize(self.second)
        self.assertEqual(self.repo.initialize(self.second), enrollment)
        self.assertNotEqual(enrollment["key1_id"], enrollment["key2_id"])
        registered = self.repo.status()
        self.assertEqual(registered["registered_keys"], 2)
        self.assertIs(registered["empty"], True)
        with patch.dict(os.environ, RESTIC_PASSWORD_FILE=str(self.other)), self.assertRaises(subprocess.CalledProcessError):
            self.repo.status()
        with patch.dict(os.environ, RESTIC_PASSWORD_FILE=str(self.second)):
            self.assertEqual(self.repo.status()["registered_keys"], 2)
            with self.assertRaises(subprocess.CalledProcessError):
                self.repo.component("daily", [sys.executable, "-c", "print('partial');raise SystemExit(1)"])
            self.assertEqual(self.repo.snapshots(), [])
            part = self.repo.component("daily", [sys.executable, "-c", "print('example')"])
            self.assertEqual(part["sha256"], hashlib.sha256(b"example\n").hexdigest())
            self.assertIs(self.repo.status()["empty"], False)
            manifest = {"system_identifier": "123", "scheduled_at": "2026-12-01 03:00:00", "repository_id": self.repo.identity(), "components": [part]}
            saved = self.repo.save(manifest)
            self.assertEqual(self.repo.load(saved), manifest)
            with self.assertRaises(ValueError):
                self.repo.save(dict(manifest, repository_id="a" * 64))
            self.assertEqual(self.repo.status()["manifest_id"], saved)
            self.assertEqual(json.loads(self.repo.run("dump", saved, "/manifest.json")), manifest)
            protected = self.repo.save(manifest, "chronicle-pre-rotation")
            newer = self.repo.component("daily", [sys.executable, "-c", "print('new rows')"])
            current = self.repo.save(dict(manifest, components=[newer], scheduled_at="2026-12-02 03:00:00"))
            with patch.dict(os.environ, BACKUP_KEEP_DAYS="1", BACKUP_KEEP_WEEKS="0", BACKUP_KEEP_MONTHS="0"):
                with patch.dict(os.environ, CHRONICLE_EXPECTED_POSTGRES_ID="456"), self.assertRaisesRegex(ValueError, "identity"):
                    self.repo.retain(current, "123")
                self.repo.retain(current, "123", elapsed=0)
                self.assertIn(saved, {s["id"] for s in self.repo.snapshots()})
                self.repo.retain(current, "123")
                self.assertEqual({s["id"] for s in self.repo.snapshots()},
                                 {newer["snapshot"], part["snapshot"], current, protected})
                self.repo.run("forget", protected)
                self.repo.retain(current, "123")
                self.assertEqual({s["id"] for s in self.repo.snapshots()}, {newer["snapshot"], current})


if __name__ == "__main__":
    unittest.main()
