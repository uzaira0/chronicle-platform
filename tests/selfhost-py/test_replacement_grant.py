import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost/backup-image"))
import handoff
import restic_set as backup
from chronicle_ops.receipts import json_text, write_json, write_text

consent = backup.consent_check


class ReplacementGrantTests(unittest.TestCase):
    """Real transfer, activation, receipt and pin checks with synthetic Restic and SQL transports."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT / ".work"))).resolve()
        folder, authority = root / "backups", root / "authority"
        folder.mkdir(mode=0o700)
        authority.mkdir(mode=0o700)
        self.repo = backup.Repository(folder / "restic")
        self.repo._identity = "1" * 64
        self.locator, self.original = "2" * 64, "3" * 64
        self.receipt = folder / ".chronicle-restic-verified.json"
        self.journal = authority / "replacement-456.json"
        stack.enter_context(patch.dict(os.environ, RESTIC_REPOSITORY=str(self.repo.path), BACKUP_DIR=str(folder),
                                       CHRONICLE_CONSENT_AUTHORITY_DIR=str(authority), RELEASE_VERSION="test",
                                       CHRONICLE_OPTIONAL_REPOSITORY="", CHRONICLE_PASSWORD_SOURCES="state",
                                       CHRONICLE_CONSENT_SETUP_FILE=str(root / "setup.json"),
                                       RESTIC_PASSWORD_FILE=str(root / "backup-password-1"),
                                       CHRONICLE_POSTGRES_ID_FILE=str(root / "target"),
                                       CHRONICLE_EXPECTED_POSTGRES_ID="456"))
        self.pin = consent.pin_path()
        write_text(root / "target", "456")
        write_text(root / "backup-password-1", "p" * 29)
        write_text(root / "backup-password-1.sources", "checked")
        self.password = stack.enter_context(patch.object(backup, "matches_checked_copy", return_value=True))
        self.keys: list[dict[str, Any]] = [{"id": "a" * 64, "current": True}, {"id": "b" * 64}]
        stack.enter_context(patch.object(self.repo, "keys", return_value=self.keys))
        signing_id = "12345678-1234-4234-8234-123456789abc"
        secret = json_text(consent.initial_receipt_bundle(signing_id)).encode()
        self.bundle = stack.enter_context(patch.object(consent, "signing_bundle", return_value=secret))
        write_json(root / "setup.json", {
            "entries": {str(self.repo.path): {"repository_id": self.repo.identity(),
                                              "key1_id": self.keys[0]["id"], "key2_id": self.keys[1]["id"]}},
            "hashes": [hashlib.sha256(b"p" * 29).hexdigest(), "0" * 64],
            "signing_key_id": signing_id, "signing_sha256": hashlib.sha256(secret).hexdigest(),
        })
        self.key: dict[str, Any] = {"name": "chronicle-keyring.per", "bytes": 42,
                                    "sha256": "f" * 64, "snapshot": "d" * 64}
        self.keyring = stack.enter_context(patch.object(backup, "digest", return_value={"bytes": 42, "sha256": "f" * 64}))
        self.data = {"inventory": [["public.studies", "r"]], "fingerprints": {"public.studies": {"bytes": 100}}}
        self.source = dict(self.data, repository_id=self.repo.identity(), release="test", database="study",
                           schema_rank="pg19-1", timeline=1, system_identifier="123", scheduled_at="2026-12-15 11:59:00",
                           consent={"cursor": ["chain", 0, consent.GENESIS], "state_sha256": "6" * 64, "missing": []})
        self.target = dict(self.source, replaces=self.original, system_identifier="456", timeline=2, boundary="0/ABC",
                           components=[self.key], scheduled_at="2026-12-15 12:00:00")
        write_json(self.receipt, {**{k: self.target[k] for k in ("system_identifier", "database", "release",
                                                                  "scheduled_at", "repository_id")},
                                  "manifest_id": self.locator, "phone_coverage_published": True})
        self.snapshots = [{"id": self.locator, "tags": [backup.SCHEDULED], "paths": ["/manifest.json"], "time": 1},
                          {"id": self.key["snapshot"], "tags": [backup.COMPONENT], "paths": ["/" + self.key["name"]]},
                          {"id": "4" * 64, "tags": ["required-head"]}]
        self.files = {"5" * 64: secret}
        stack.enter_context(patch.object(self.repo, "snapshots", return_value=self.snapshots))
        stack.enter_context(patch.object(self.repo, "run", side_effect=self.dump))
        self.publish = stack.enter_context(patch.object(self.repo, "backup", side_effect=self.save))
        source = consent.authority(self.repo, self.source)
        self.binding = consent.authority(self.repo, self.target)
        self.history = {"repository": self.repo.identity(), "chain": "chain", "head": [0, consent.GENESIS],
                        "records": [], "authority": source, "bundles": {str(self.repo.path): "5" * 64}}
        self.files["4" * 64] = json.dumps(self.history).encode()
        consent.publish_pin(self.repo, source, self.history, "4" * 64)
        self.request = {"source": source, "manifest_id": self.original, "target": "456"}

        self.state = "closed"
        self.psql = stack.enter_context(patch.object(backup.selfcheck, "psql", side_effect=self.sql))
        self.catalog = stack.enter_context(patch.object(backup, "checked_catalog", return_value="pg19-1"))
        self.inventory = stack.enter_context(patch.object(backup, "inventory", return_value=self.data))
        self.live = stack.enter_context(patch.object(backup, "matches_live_consent", return_value=True))
        self.owner = MagicMock()
        self.owner.__enter__.return_value = self.owner
        self.owner.stdout.readline.return_value = '[71, "48"]\n'
        self.owner.poll.return_value = None
        self.owner.returncode = 0
        self.owner.stdin.write.side_effect = self.write
        actual = handoff.subprocess.Popen
        stack.enter_context(patch.object(handoff.subprocess, "Popen", side_effect=lambda cmd, **kw:
                                         self.owner if cmd[0] == "psql" else actual(cmd, **kw)))
        stack.enter_context(patch.object(handoff.select, "select", return_value=([self.owner.stdout], [], [])))
        self.grants = []
        self.marker = None
        self.lost = False

    def dump(self, command, snapshot, name):
        self.assertEqual(command, "dump")
        if name == "/manifest.json":
            return json.dumps({self.original: self.source, self.locator: self.target}[snapshot]).encode()
        return self.files[snapshot]

    def save(self, name, tag, *args, data):
        self.assertFalse(self.grants)
        key = f"{len(self.snapshots):064x}"
        self.files[key] = data
        self.snapshots.append({"id": key, "tags": [tag, args[1]]})
        return key

    def sql(self, database, statement, *args, **kwargs):
        self.assertIn("pg_control_system", statement)
        self.assertNotIn("GRANT CONNECT", statement)
        if database == "postgres":
            self.assertIn("has_database_privilege", statement)
            return json.dumps([47, self.state == "closed"])
        self.assertEqual(database, "study")
        if "replacement_grant_sha256" in statement:
            if self.state == "granted" and (not self.marker or self.marker not in statement):
                return ""
            return self.state
        if "SELECT b.backed_up_through" in statement or "SELECT backed_up_through FROM" in statement:
            return self.target["boundary"]
        if backup.PAIR in statement:
            return "456|2|0/ABC|"
        return "t"

    def write(self, statement):
        if "COMMIT;" not in statement:
            self.assertIn("pg_advisory_xact_lock_shared", statement)
            self.assertIn(backup.APP_RELATIONS_SQL, statement)
            self.assertIn("IN SHARE MODE", statement)
            return
        self.assertIn("IN SHARE ROW EXCLUSIVE MODE", statement)
        self.assertIn("SET LOCAL synchronous_commit = on", statement)
        if "GRANT CONNECT" in statement:
            self.assertEqual(self.state, "closed")
            self.assertEqual(re.findall(r"GRANT CONNECT .+;", statement),
                             ['GRANT CONNECT ON DATABASE "study" TO chronicle_app;'])
            self.assertLess(statement.index("IS DISTINCT FROM 'closed'"), statement.index("GRANT CONNECT"))
            self.assertLess(statement.index("GRANT CONNECT"), statement.index("IS DISTINCT FROM 'granted'"))
            self.assertLess(statement.index("IS DISTINCT FROM 'granted'"), statement.index("COMMIT;"))
            self.grants.append(statement)
            self.marker, = re.findall(r"SET chronicle.replacement_grant_sha256 = '([0-9a-f]{64})'", statement)
            self.state = "granted"
            if self.lost:
                raise BrokenPipeError("reply lost")

    def transfer(self, *, planned=True):
        if planned:
            proof = {"request": self.request, "oid": 32, "consent_sha256": consent.digest(self.source["consent"]),
                     "origin_pin": consent.digest(self.history)}
            self.history = dict(self.history, handoff=proof)
            consent.commit_head(self.repo, self.request["source"], self.history, transfer=proof)
        record = {"request": self.request, "origin_pin": consent.digest(self.history), "oid": 47,
                  "scratch": "chronicle_restore_selfcheck_" + "d" * 24,
                  "timeline": 2, "inventory": consent.digest(self.data)}
        write_json(self.journal, dict(record, completed=self.locator))
        consent.commit_head(self.repo, self.binding, dict(self.history, replacement=record), transfer=record)

    def activate(self):
        result = backup.activate_replacement(self.repo, "study", self.locator, "456")
        self.assertTrue(result["activated"])
        self.assertFalse(self.grants)
        self.owner.stdin.write.assert_not_called()

    def grant(self):
        return handoff.grant_replacement(self.repo, "study", self.locator, "456")

    def refuse(self):
        before = self.publish.call_count
        with self.assertRaises((ValueError, KeyError)):
            self.grant()
        self.assertEqual(before, self.publish.call_count)
        self.assertFalse(self.grants)

    def test_published_activation_precedes_access_and_exact_retry_does_not_regrant(self):
        self.transfer()
        self.refuse()
        self.activate()
        before = self.publish.call_count
        expected = {"manifest_id": self.locator, "system_identifier": "456", "database": "study",
                    "oid": 47, "timeline": 2, "role": "chronicle_app", "connect": True}
        self.assertEqual(self.grant(), expected)
        self.assertEqual(self.grant(), expected)
        self.assertEqual(len(self.grants), 1)
        self.assertEqual(before, self.publish.call_count)
        for required in ("d.xmin = s.xmin", "r.oid NOT IN (d.datdba, app.oid)", "pg_auth_members",
                         "has_database_privilege(r.oid, d.oid, 'CONNECT')", "CONNECT WITH GRANT OPTION",
                         "app.rolbypassrls", "m.rolcanlogin", "pg_prepared_xacts", "pg_stat_activity",
                         "pg_tde_key_info", self.key["sha256"], "c.timeline = 2", "'0/ABC'::pg_lsn",
                         "d.oid = 47", "consent_recovery_outbox"):
            self.assertIn(required, self.grants[0])

    def test_lost_reply_requires_exact_database_marker(self):
        self.transfer()
        self.activate()
        self.lost = True
        with self.assertRaises(BrokenPipeError):
            self.grant()
        self.assertTrue(self.grant()["connect"])
        self.marker = "0" * 64
        with self.assertRaises(ValueError):
            self.grant()
        self.assertEqual(len(self.grants), 1)

    def test_offline_transfer_never_qualifies_even_with_an_unrelated_old_activation(self):
        self.history["activation"] = {"manifest_id": self.original}
        self.transfer(planned=False)
        with self.assertRaisesRegex(ValueError, "sealed source"):
            self.activate()
        self.refuse()

    def test_unfinished_publication_or_later_head_cannot_authorize_access(self):
        self.transfer()
        self.activate()
        for name in ("publishing.json", "initializing.json", "handoff.json"):
            path = self.pin.with_name(name)
            write_json(path, {})
            self.refuse()
            path.unlink()
        history = consent.load_head(self.repo, self.binding, json.loads(self.pin.read_text()))
        consent.commit_head(self.repo, self.binding, history)
        self.refuse()

    def test_changed_keys_enrollment_password_or_tde_snapshot(self):
        self.transfer()
        self.activate()
        self.keys[1]["id"] = "e" * 64
        self.refuse()
        self.keys[1]["id"] = "b" * 64
        self.password.return_value = False
        self.refuse()
        self.password.return_value = True
        self.keyring.return_value = {"bytes": 42, "sha256": "0" * 64}
        self.refuse()
        self.keyring.return_value["sha256"] = "f" * 64
        self.files["5" * 64] += b" "
        self.refuse()

    def test_approved_rotated_key_and_its_recovery_secret_are_required(self):
        source = self.request["source"]
        current = self.files["5" * 64]
        successor = consent.prepare_receipt_rotation(current, 1, source["signing_key_id"], source["signing_sha256"])
        data = json_text(successor).encode()
        self.files["7" * 64] = data
        self.history["receipt"] = {"signing_key_id": successor["signingKeyId"], "generation": 2,
                                   "predecessor": source["signing_sha256"], "bundles": {str(self.repo.path): "7" * 64},
                                   "signing_sha256": hashlib.sha256(data).hexdigest()}
        consent.commit_head(self.repo, source, self.history)
        self.transfer()
        self.activate()
        self.files["7" * 64] = current
        self.refuse()
        self.files["7" * 64] = data
        self.assertTrue(self.grant()["connect"])

    def test_wrong_receipt_or_unverified_transfer(self):
        self.transfer()
        self.activate()
        receipt = json.loads(self.receipt.read_text())
        for field, value in (("phone_coverage_published", 1), ("phone_coverage_published", False),
                             ("system_identifier", "123"), ("manifest_id", self.original), ("database", "other")):
            write_json(self.receipt, dict(receipt, **{field: value}))
            self.refuse()
        write_json(self.receipt, receipt)
        journal = json.loads(self.journal.read_text())
        write_json(self.journal, dict(journal, oid=99))
        self.refuse()
        write_json(self.journal, dict(journal, completed=self.original))
        self.refuse()

    def test_changed_live_state_unmarked_or_extra_login_and_unsafe_boundary(self):
        self.transfer()
        self.activate()
        self.state = "granted"
        self.refuse()
        self.state = ""
        self.refuse()
        self.state = "closed"
        self.live.return_value = False
        self.refuse()
        self.live.return_value = True
        self.catalog.return_value = backup.CONVERTED
        self.refuse()
        self.catalog.return_value = "pg19-1"
        self.inventory.return_value = dict(self.data, fingerprints={"public.studies": {"bytes": 101}})
        self.refuse()
        self.inventory.return_value = self.data
        self.target["boundary"] = "0/1'"
        self.refuse()

    def test_receipt_lost_during_inventory_scan_stops_before_grant(self):
        self.transfer()
        self.activate()

        def scan(*args):
            self.receipt.unlink()
            return self.data

        self.inventory.side_effect = scan
        with self.assertRaisesRegex(ValueError, "approval changed"):
            self.grant()
        self.assertFalse(self.grants)

    def test_missing_terminal_proof_never_reports_success(self):
        self.transfer()
        self.activate()
        receipt = json.loads(self.receipt.read_text())
        self.owner.wait.side_effect = lambda **kw: write_json(self.receipt, dict(receipt, phone_coverage_published=1))
        with self.assertRaisesRegex(ValueError, "approval changed"):
            self.grant()
        self.owner.wait.side_effect = None
        write_json(self.receipt, receipt)
        self.assertTrue(self.grant()["connect"])
        self.assertEqual(len(self.grants), 1)

    def test_dispatch_requires_server_credential_and_explicit_grant(self):
        self.transfer()
        self.activate()
        with patch.object(backup, "Repository", return_value=self.repo), patch.object(backup, "postgres", return_value="study"):
            args = ["grant-replacement", self.locator, "456"]
            with self.assertRaises(ValueError):
                backup.main(args, supplied=True)
            with patch.dict(os.environ, CHRONICLE_PASSWORD_SOURCES=""):
                self.refuse()
            with patch("builtins.print") as output:
                backup.main(args)
            self.assertTrue(json.loads(output.call_args.args[0])["connect"])
