"""Synthetic PG19 keyring backup and missing-file recovery, without Docker or live keys."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "selfhost/backup-image"))
import restic_set as backup


class KeyringProofTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.stage = self.root / "stage"
        self.stage.mkdir(mode=0o700)
        self.nonce = "c" * 32
        self.locator = "a" * 64
        self.repo = Mock(path=self.root / "restic")
        self.repo.identity.return_value = "b" * 64
        self.repo.save.return_value = self.locator
        self.data = b"synthetic file"
        self.repo.run.return_value = self.data
        self.key = {"name": "chronicle-keyring.per", "snapshot": "d" * 64, "bytes": len(self.data),
                    "sha256": hashlib.sha256(self.data).hexdigest()}
        self.generation = {
            "database": "study", "database_oid": 12345, "system_identifier": "123", "timeline": 3,
            "database_key": {"provider_id": 1, "provider_name": "chronicle_keyring", "key_name": "rotated_key",
                             "key_creation_time": "1234567890.123456"},
            "server_key": {"provider_id": -1, "provider_name": "chronicle_wal", "key_name": "chronicle_wal_key",
                           "key_creation_time": "1234567889.654321"}}
        self.proof = dict(self.generation, sha256=self.key["sha256"])
        self.manifest = {"repository_id": self.repo.identity(), "system_identifier": "123", "database": "study",
                         "timeline": 3, "scheduled_at": "2026-12-15 04:00:00", "release": "private",
                         "schema_rank": "pg19-1", "components": [{"name": "daily.dump"}, self.key]}
        self.repo.status.return_value = {"manifest_id": None, "registered_keys": 2}
        stack.enter_context(patch.dict(os.environ, BACKUP_DIR=str(self.root), RESTIC_REPOSITORY=str(self.repo.path)))
        stack.enter_context(patch.object(backup, "check_identity", return_value="123"))
        stack.enter_context(patch.object(backup, "check_password_use"))
        stack.enter_context(patch.object(backup, "capture", side_effect=self.capture))
        stack.enter_context(patch.object(backup, "stage_health"))
        stack.enter_context(patch.object(backup.selfcheck, "retention_time", return_value=None))
        self.verify = stack.enter_context(patch.object(backup, "verify", return_value=False))
        self.sql = stack.enter_context(patch.object(backup.selfcheck, "psql", side_effect=self.query))

    def capture(self, repo, database, stamp, previous, *, advance_week):
        self.assertTrue(advance_week)
        self.manifest["scheduled_at"] = stamp
        return self.manifest

    def query(self, database, sql):
        self.assertEqual(database, "study")
        if sql == backup.PAIR:
            return "123|3|1/FF|"
        self.assertIn("pg_tde_server_key_info()", sql)
        self.assertIn("pg_tde_key_info()", sql)
        self.assertIn("pg_tde_list_all_global_key_providers()", sql)
        self.assertIn("pg_tde_list_all_database_key_providers()", sql)
        self.assertIn("key_creation_time", sql)
        self.assertIn("current_database()", sql)
        self.assertIn("chronicle_coverage()", sql)
        if "pg_read_binary_file" in sql:
            self.assertIn("pg_tde_verify_key()", sql)
            self.assertIn("pg_tde_verify_server_key()", sql)
            return json.dumps(self.proof)
        self.assertNotIn("pg_tde_verify_", sql)
        return json.dumps(self.generation)

    def schedule(self):
        backup.backup_set(self.repo, "study", backup.SCHEDULED, confirm_lock=Mock())
        self.assertEqual(self.repo.save.call_args.args[0]["keyring_proof"], self.proof)
        self.repo.load.return_value = self.manifest
        self.repo.status.return_value = {"manifest_id": self.locator, "registered_keys": 2}

    def stage_candidate(self):
        with patch.object(backup, "KEYRING_STAGE", self.stage), patch.object(backup, "Repository", return_value=self.repo), \
                patch.object(backup, "postgres", return_value="study"), patch("builtins.print") as output:
            backup.main(["keyring-stage", self.locator, self.nonce])
            backup.check_password_use.assert_called_with(self.repo, supplied=False)
            return json.loads(output.call_args.args[0])

    def test_unmatched_keyring_reports_recovery_action_before_publication(self):
        for verified in (False, True):
            with self.subTest(verified=verified), patch.object(backup, "check_identity", return_value="123"), \
                    patch.object(backup.selfcheck, "psql", return_value="\n"):
                with self.assertRaisesRegex(ValueError, "keyring.*Keep PostgreSQL running"):
                    backup.keyring_generation("study", verify=verified)

    def test_verified_capture_and_exclusive_stage_after_key_loss(self):
        self.schedule()
        self.assertEqual(sum("pg_tde_verify_key" in call.args[1] for call in self.sql.call_args_list), 2)
        self.sql.reset_mock()
        self.assertEqual(self.stage_candidate(), {"manifest_id": self.locator, "repository_id": self.repo.identity(),
                                                   "keyring_proof": self.proof, "bytes": len(self.data)})
        self.assertTrue(all("pg_read_binary_file" not in call.args[1] for call in self.sql.call_args_list))
        candidate = self.stage / "candidate"
        self.assertEqual(candidate.read_bytes(), self.data)
        self.assertEqual(candidate.stat().st_mode & 0o777, 0o600)
        with self.assertRaises((ValueError, FileExistsError)):
            self.stage_candidate()
        self.assertEqual(candidate.read_bytes(), self.data)

    def test_changed_file_or_generation_during_verification_blocks_publication(self):
        for change in ({"sha256": "e" * 64}, {"timeline": 4}, {"database_oid": 789},
                       {"server_key": dict(self.proof["server_key"], key_creation_time="1234567891.123456")}):
            self.sql.side_effect = [json.dumps(self.proof), json.dumps(dict(self.proof, **change))]
            with self.subTest(change=change), self.assertRaises(ValueError):
                backup.backup_set(self.repo, "study", backup.SCHEDULED, confirm_lock=Mock())
        self.repo.save.assert_not_called()

    def test_no_proof_foreign_generation_or_damaged_file_never_stages(self):
        self.schedule()
        for change in ({"keyring_proof": None}, {"schema_rank": "old"}, {"database": "other"},
                       {"system_identifier": "456"}, {"timeline": 2}, {"components": [self.key, self.key]},
                       {"keyring_proof": dict(self.proof, database_oid=True)},
                       {"keyring_proof": dict(self.proof, database_key=dict(self.generation["database_key"], provider_id=2))}):
            with self.subTest(change=change), patch.dict(self.manifest, change), self.assertRaises(ValueError):
                self.stage_candidate()
        self.repo.run.return_value = b"wrong contents"
        with self.assertRaises(ValueError):
            self.stage_candidate()
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_fail_closed_when_live_authority_changes_during_readback(self):
        self.schedule()
        with patch.object(backup, "keyring_generation", side_effect=[
                self.generation, dict(self.generation, database_oid=987)]), self.assertRaisesRegex(ValueError, "changed"):
            self.stage_candidate()
        self.repo.status.side_effect = [{"manifest_id": self.locator}, {"manifest_id": "f" * 64}]
        with self.assertRaisesRegex(ValueError, "changed"):
            self.stage_candidate()
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_unsupported_or_incomplete_proofs_never_stage(self):
        self.schedule()
        del self.manifest["keyring_proof"]
        with self.assertRaisesRegex(ValueError, "proof"):
            self.stage_candidate()
        self.manifest["keyring_proof"] = self.proof
        for field, value in (("key_name", ""), ("provider_id", True), ("provider_name", "wrong"),
                             ("key_creation_time", "0"), ("key_creation_time", None), ("key_name", 7)):
            with self.subTest(field=field), patch.dict(self.proof["server_key"], {field: value}), \
                    self.assertRaisesRegex(ValueError, "generation"):
                self.stage_candidate()
        self.repo.run.assert_not_called()

    def test_generation_must_be_verified_before_scratch_and_after_readback(self):
        for answers in ([ValueError("verification failed")], [json.dumps(self.proof), ValueError("verification failed")]):
            self.verify.reset_mock()
            self.sql.side_effect = answers
            with self.assertRaisesRegex(ValueError, "verification failed"):
                backup.backup_set(self.repo, "study", backup.SCHEDULED, confirm_lock=Mock())
            self.assertEqual(self.verify.call_count, len(answers) - 1)
        self.repo.save.assert_not_called()

    def test_stale_receipt_latest_manifest_and_directory_guards(self):
        self.schedule()
        with patch.dict(self.repo.status.return_value, manifest_id="f" * 64), self.assertRaises(ValueError):
            self.stage_candidate()
        self.stage.chmod(0o755)
        with self.assertRaises(ValueError):
            self.stage_candidate()
        self.stage.chmod(0o700)
        receipt = self.root / ".chronicle-restic-verified.json"
        backup.write_json(receipt, dict(json.loads(receipt.read_text()), manifest_id="f" * 64))
        with self.assertRaises(ValueError):
            self.stage_candidate()
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_malformed_nonce_and_symlink_stage_are_refused(self):
        self.schedule()
        with patch.object(self, "nonce", "invalid"), self.assertRaises(ValueError):
            self.stage_candidate()
        self.repo.run.assert_not_called()
        sibling = self.root / "sibling"
        sibling.symlink_to(self.stage, target_is_directory=True)
        with patch.object(self, "stage", sibling), self.assertRaises(OSError):
            self.stage_candidate()
        self.assertEqual(list(self.stage.iterdir()), [])
