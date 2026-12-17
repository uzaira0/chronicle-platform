import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost/backup-image"))
import handoff
import restic_set as backup

consent = backup.consent_check


class PlannedHandoffTests(unittest.TestCase):
    """Use real pin and publication code with a disposable repository and PostgreSQL stand-ins."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT / ".work"))).resolve()
        directory = root / "backups"
        directory.mkdir()
        self.repo = backup.Repository(directory / "restic")
        self.repo._identity = "1" * 64
        authority = root / "authority"
        authority.mkdir(mode=0o700)
        stack.enter_context(patch.dict(os.environ, RESTIC_REPOSITORY=str(self.repo.path), BACKUP_DIR=str(directory),
                                       CHRONICLE_CONSENT_AUTHORITY_DIR=str(authority), RELEASE_VERSION="test",
                                       CHRONICLE_OPTIONAL_REPOSITORY=""))
        self.pin = consent.pin_path()
        self.pending = authority / "handoff.json"
        self.locator = "2" * 64
        self.source = {"database": "study", "timeline": 1, "system_identifier": "123",
                       "membership": {str(self.repo.path): {}}, "required": str(self.repo.path),
                       "signing_sha256": consent.hashlib.sha256(b"synthetic").hexdigest()}
        self.leaf = "public.android_sensor_bursts_s17_2026w11"
        self.manifest = dict(self.source, release="test", schema_rank="pg19-1", inventory=[[self.leaf, "r"]],
                             fingerprints={self.leaf: {"sha256": "8" * 64, "bytes": 35}},
                             consent={"cursor": ["chain", 0, consent.GENESIS], "state_sha256": "3" * 64, "missing": []})
        self.history = {"repository": self.repo.identity(), "chain": "chain", "head": [0, consent.GENESIS],
                        "records": [], "authority": self.source, "bundles": {str(self.repo.path): "4" * 64}}
        self.snapshots = [{"id": "5" * 64, "tags": ["required-head"]}]
        self.objects = {"5" * 64: json.dumps(self.history).encode(), "4" * 64: b"synthetic"}
        stack.enter_context(patch.object(self.repo, "snapshots", return_value=self.snapshots))
        stack.enter_context(patch.object(self.repo, "run", side_effect=lambda cmd, key, name: self.objects[key]))
        self.save = stack.enter_context(patch.object(self.repo, "backup", side_effect=self.append_history))
        self.status = stack.enter_context(patch.object(self.repo, "status", return_value={"manifest_id": self.locator}))
        stack.enter_context(patch.object(self.repo, "load", return_value=self.manifest))
        stack.enter_context(patch.object(consent, "authority", return_value=self.source))
        consent.publish_pin(self.repo, self.source, self.history, "5" * 64)
        stack.enter_context(patch.object(backup, "check_identity", return_value="123"))
        self.target = stack.enter_context(patch.object(backup, "recovery_target", return_value=[47, True]))
        self.catalog = stack.enter_context(patch.object(backup, "checked_catalog", return_value="pg19-1"))
        self.verify = stack.enter_context(patch.object(backup, "verify", return_value=True))
        self.live = stack.enter_context(patch.object(backup, "matches_live_consent", return_value=True))
        self.inventory = stack.enter_context(patch.object(backup, "inventory", return_value={
            key: self.manifest[key] for key in ("inventory", "fingerprints")
        }))
        self.allowed, self.marker, self.idle, self.timeline = True, None, True, 1
        self.psql = stack.enter_context(patch.object(backup.selfcheck, "psql", side_effect=self.sql))
        self.owner = MagicMock()
        self.owner.__enter__.return_value = self.owner
        self.owner.stdout.readline.return_value = "[71, \"48\"]\n"
        self.owner.poll.return_value = None
        self.owner.returncode = 0
        stack.enter_context(patch.object(handoff.subprocess, "Popen", return_value=self.owner))
        stack.enter_context(patch.object(handoff.select, "select", return_value=([self.owner.stdout], [], [])))

    def append_history(self, name, tag, *args, data):
        self.assertFalse(self.allowed)
        self.assertTrue(self.pending.exists())
        key = "6" * 64
        self.objects[key] = data
        self.snapshots.append({"id": key, "tags": [tag, args[1]]})
        return key

    def sql(self, database, statement, *args, **kwargs):
        self.assertEqual(database, "postgres")
        self.assertIn("pg_control_system", statement)
        if "ALTER DATABASE" in statement:
            self.assertTrue(self.pending.exists())
            self.assertIn('ALTER DATABASE "study" ALLOW_CONNECTIONS false', statement)
            self.assertIn("synchronous_commit", statement)
            self.assertIn("backend_xid", statement)
            self.assertIn("pg_prepared_xacts", statement)
            self.assertIn("COMMIT", statement)
            proof = re.search(r"chronicle\.handoff_sha256 = '([a-f0-9]{64})'", statement)
            if proof is None:
                self.fail("missing durable handoff digest")
            self.marker = proof[1]
            self.allowed = False
            return ""
        self.assertIn("pg_db_role_setting", statement)
        self.assertIn("xmin", statement)
        self.assertIn("pg_stat_activity", statement)
        return json.dumps([self.allowed, self.marker, self.idle, self.timeline])

    def seal(self, target="456"):
        return handoff.seal_source(self.repo, "study", self.locator, target)

    def test_only_exact_transfer_is_published_after_durable_close(self):
        self.assertEqual(self.seal(), {"sealed": True, "activated": False, "manifest_id": self.locator,
                                       "system_identifier": "123", "target": "456"})
        self.verify.assert_called_once_with(self.repo, "study", self.manifest)
        self.live.assert_called_once_with("study", self.manifest)
        self.inventory.assert_called_once_with("study", backup.guard_sql("123"))
        locks = self.owner.stdin.write.call_args_list[0].args[0]
        self.assertIn(backup.APP_RELATIONS_SQL, locks)
        self.assertIn("IN SHARE MODE", locks)
        self.assertNotIn(self.leaf, locks)
        proof = consent.load_head(self.repo, self.source, json.loads(self.pin.read_text()))["handoff"]
        self.assertEqual(proof, {"request": {"source": self.source, "manifest_id": self.locator, "target": "456"},
                                 "origin_pin": consent.digest(self.history), "oid": 47,
                                 "consent_sha256": consent.digest(self.manifest["consent"])})
        self.assertEqual(self.marker, consent.digest(proof))
        self.assertFalse(self.pending.exists())
        self.seal()
        self.save.assert_called_once()
        self.live.assert_called_once()
        with self.assertRaises(ValueError):
            self.seal("999")

    def test_later_research_rows_or_partitions_survive_even_when_consent_is_unchanged(self):
        actual = self.inventory.return_value
        changed = {self.leaf: {"sha256": "9" * 64, "bytes": 70}}
        for field, value in (("fingerprints", changed),
                             ("inventory", [*actual["inventory"], ["public.android_sensor_bursts_s17_2026w12", "r"]])):
            with self.subTest(field=field), patch.dict(actual, {field: value}), \
                    self.assertRaisesRegex(ValueError, "source data"):
                self.seal()
        self.assertTrue(self.allowed)
        self.assertFalse(self.pending.exists())
        self.save.assert_not_called()

    def test_pending_withdrawal_or_changed_consent_cannot_disable_the_source(self):
        self.live.return_value = False
        with self.assertRaisesRegex(ValueError, "running study"):
            self.seal()
        self.verify.assert_called_once()
        self.assertTrue(self.allowed)
        self.assertFalse(self.pending.exists())
        self.save.assert_not_called()

    def test_source_and_independent_history_must_both_be_current(self):
        self.verify.return_value = False
        with self.assertRaisesRegex(ValueError, "verified scheduled"):
            self.seal()
        self.verify.return_value = True
        self.history["records"].append([1, consent.GENESIS, "another event"])
        self.history["head"] = [1, consent.digest(self.history["records"][0])]
        self.objects["5" * 64] = json.dumps(self.history).encode()
        consent.publish_pin(self.repo, self.source, self.history, "5" * 64)
        with self.assertRaisesRegex(ValueError, "current active"):
            self.seal()
        self.live.assert_not_called()
        self.save.assert_not_called()
        self.assertTrue(self.allowed)

    def test_ineligible_source_or_set_cannot_seal(self):
        for target in ("123", "0", "00456", "999;"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.seal(target)
        for name, change in (("optional", patch.dict(os.environ, CHRONICLE_OPTIONAL_REPOSITORY="/opt/restic")),
                             ("release", patch.dict(self.manifest, release="other")),
                             ("converted", patch.dict(self.manifest, schema_rank=backup.CONVERTED)),
                             ("foreign", patch.dict(self.manifest, system_identifier="777")),
                             ("old set", patch.dict(self.status.return_value, manifest_id="f" * 64)),
                             ("open", patch.object(backup, "recovery_target", return_value=[47, False])),
                             ("absent", patch.object(backup, "recovery_target", return_value=None)),
                             ("busy", patch.object(self, "idle", False)),
                             ("timeline", patch.object(self, "timeline", 2)),
                             ("conversion", patch.object(backup, "checked_catalog", return_value=backup.CONVERTED))):
            with self.subTest(reason=name), change, self.assertRaises(ValueError):
                self.seal()
        self.assertTrue(self.allowed)
        self.live.assert_not_called()
        self.save.assert_not_called()

    def test_interruption_before_close_rechecks_the_actual_study(self):
        def interrupted(database, statement, *args, **kwargs):
            if "ALTER DATABASE" in statement:
                raise InterruptedError("before ban")
            return self.sql(database, statement)

        self.psql.side_effect = interrupted
        with self.assertRaises(InterruptedError):
            self.seal()
        self.assertTrue(self.allowed)
        self.assertTrue(self.pending.exists())
        self.psql.side_effect = self.sql
        self.live.return_value = False
        with self.assertRaisesRegex(ValueError, "running study"):
            self.seal()
        self.assertEqual(self.live.call_count, 2)
        self.save.assert_not_called()
        self.assertTrue(self.pending.exists())
        with self.assertRaises(ValueError):
            self.seal("777")
        self.live.return_value = True
        self.seal()
        self.assertFalse(self.pending.exists())

    def test_interruption_after_close_retries_only_the_exact_durable_proof(self):
        with patch.object(consent, "commit_head", side_effect=InterruptedError("after ban")), \
                self.assertRaises(InterruptedError):
            self.seal()
        self.assertFalse(self.allowed)
        self.assertTrue(self.pending.exists())
        for name, change in (("changed oid", patch.object(backup, "recovery_target", return_value=[99, True])),
                             ("reopened", patch.object(self, "allowed", True)),
                             ("different transaction", patch.object(self, "marker", "changed")),
                             ("missing marker", patch.object(self, "marker", None)),
                             ("busy", patch.object(self, "idle", False)),
                             ("different consent", patch.dict(self.manifest["consent"], state_sha256="b" * 64))):
            with self.subTest(reason=name), change, self.assertRaises(ValueError):
                self.seal()
        with self.assertRaises(ValueError):
            self.seal("555")
        self.save.assert_not_called()
        self.seal()
        self.save.assert_called_once()
        self.verify.assert_called_once()
        self.live.assert_called_once()
        self.assertFalse(self.pending.exists())

    def test_interrupted_pin_needs_durable_ban_and_original_request(self):
        initial_pin = self.pin.read_bytes()
        with patch.object(consent, "publish_pin", side_effect=InterruptedError("before pin")), \
                self.assertRaises(InterruptedError):
            self.seal()
        publishing = self.pending.with_name("publishing.json")
        self.assertTrue(publishing.exists())
        self.assertTrue(self.pending.exists())
        self.assertFalse(self.allowed)
        with self.assertRaises(ValueError):
            self.seal("999")
        with patch.object(self, "marker", "changed"), self.assertRaises(ValueError):
            self.seal()
        with patch.object(backup, "recovery_target", return_value=[91, True]), self.assertRaises(ValueError):
            self.seal()
        with patch.dict(self.manifest["consent"], state_sha256="d" * 64), self.assertRaises(ValueError):
            self.seal()
        self.assertEqual(initial_pin, self.pin.read_bytes())
        self.seal()
        self.assertNotEqual(initial_pin, self.pin.read_bytes())
        self.assertFalse(self.pending.exists())
        self.assertFalse(publishing.exists())
        self.save.assert_called_once()
        self.live.assert_called_once()

    def test_a_disabled_database_or_interrupted_rotation_is_not_a_handoff(self):
        self.allowed = False
        self.marker = "a" * 64
        with self.assertRaises(ValueError):
            self.seal()
        self.allowed, self.marker = True, None
        consent.write_json(self.pending.with_name("publishing.json"), {"rotation": True})
        with self.assertRaisesRegex(ValueError, "unresolved"):
            self.seal()
        self.live.assert_not_called()
        self.save.assert_not_called()
