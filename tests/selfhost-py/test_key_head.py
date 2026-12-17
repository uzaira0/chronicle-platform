import fcntl
import hashlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost/backup-image"))
import consent_check as consent
import key_head
import key_transition
import restic_set as backup
from chronicle_ops.receipts import json_text, write_json


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def password(letter):
    return "-".join([letter * 4] * 6)


class Vault(backup.Repository):
    """Synthetic transports only. Use the actual serialization, journal, locks and publication."""

    def __init__(self, path):
        super().__init__(path)
        self.store = self.stores[str(path)]

    def identity(self):
        return self.store.identity

    def keys(self, password=None):
        return list(self.store.keys.values())

    def snapshots(self):
        return self.store.snapshots

    def run(self, *args, **kwargs):
        command, key, name = args
        assert command == "dump"
        return self.store.objects[key, name]

    def backup(self, name, tag, *tags, data=None):
        assert name == "current-consent" and tag == "required-head"
        assert len(self._consent_fds) == 2
        if self.store.fail_before:
            raise InterruptedError("before upload")
        locator = f"{len(self.store.snapshots) + 1:064x}"
        self.store.snapshots.append({"id": locator, "tags": [tag, tags[1]]})
        self.store.objects[locator, "/" + name] = data
        return locator

    def load(self, locator):
        return self.store.manifests[locator]


class KeyHeadTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("subprocess.Popen", side_effect=AssertionError("external command")))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=ROOT / ".work"))).resolve()
        self.required = str(self.root / "primary/restic")
        self.optional = str(self.root / "secondary/restic")
        self.directory = self.root / ("d" * 32)
        self.directory.mkdir(mode=0o700)
        self.setup = self.root / "setup.json"
        authority = self.root / "authority"
        authority.mkdir(mode=0o700)
        stack.enter_context(patch.dict(os.environ, RESTIC_REPOSITORY=self.required,
                                       BACKUP_DIR=str(Path(self.required).parent),
                                       CHRONICLE_OPTIONAL_REPOSITORY=self.optional,
                                       CHRONICLE_CONSENT_AUTHORITY_DIR=str(authority),
                                       CHRONICLE_CONSENT_SETUP_FILE=str(self.setup)))
        self.pin = consent.pin_path()
        self.publishing = authority / "publishing.json"
        self.pending = authority / "slot1-optional.json"
        self.source: dict[str, Any] = {"system_identifier": "123", "database": "study", "timeline": 7}
        self.args = {"password2": password("B"), "candidate": password("C")}
        self.keys = {self.required: "c" * 64, self.optional: "d" * 64}
        self.enrolled = b"synthetic original bundle"
        self.rotated = b"synthetic rotated bundle"
        self.bundle = stack.enter_context(patch.object(consent, "signing_bundle", return_value=self.enrolled))
        stack.enter_context(patch.object(consent, "initial_receipt_bundle"))
        stack.enter_context(patch.object(key_transition, "_run", side_effect=self.restic))
        stack.enter_context(patch.object(key_transition, "_add", side_effect=self.add_key))
        self.sql = stack.enter_context(patch.object(key_head.selfcheck, "psql", return_value=""))

    def install(self, *, optional=True, rotated=True, extra=None):
        paths = [self.required, self.optional] if optional else [self.required]
        if not optional:
            os.environ["CHRONICLE_OPTIONAL_REPOSITORY"] = ""
        entries = {}
        Vault.stores = {}
        for i, path in enumerate(paths):
            Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)
            entries[path] = {"repository_id": str(2 + i) * 64, "key1_id": str(4 + i) * 64, "key2_id": str(6 + i) * 64}
            keys = {entries[path][slot]: {"id": entries[path][slot], "current": slot == "key2_id"}
                    for slot in ("key1_id", "key2_id")}
            objects = {("8" * 64, "/consent-signing"): self.enrolled, ("9" * 64, "/consent-signing"): self.rotated}
            Vault.stores[path] = SimpleNamespace(identity=entries[path]["repository_id"], keys=keys, objects=objects,
                                                snapshots=[], manifests={}, fail_before=False)
        self.repo = Vault(self.required)
        self.old = {"hashes": [checksum(password(c).encode()) for c in "AB"], "entries": entries,
                    "locations": {p: str(Path(p).parent) for p in paths}, "date": "2026-12-15",
                    "signing_key_id": "bead3a15-fd6b-4b2f-bcab-c40861ad3d36", "signing_sha256": checksum(self.enrolled)}
        write_json(self.setup, self.old)
        binding = consent.authority(self.repo, self.source)
        event = json.dumps([1, "DECISION", "key", "study", "participant",
                            '{"signature_sha256":"' + "a" * 64 + '","exact":12345678912345678.3456789}'])
        record = [1, consent.GENESIS, event]
        history = {"authority": binding, "repository": self.repo.identity(), "chain": "study-chain",
                   "head": [1, consent.digest(record)], "records": [record],
                   "bundles": {p: "8" * 64 for p in paths}}
        if rotated:
            history["receipt"] = {"generation": 2, "signing_key_id": "5e4e9eac-0252-41f3-99cc-cd4da93bf574",
                                  "predecessor": checksum(self.enrolled), "signing_sha256": checksum(self.rotated),
                                  "bundles": {p: "9" * 64 for p in paths}}
        history.update(extra or {})
        self.history = history
        self.repo.store.snapshots.append({"id": "1" * 64, "tags": ["required-head"]})
        self.repo.store.objects["1" * 64, "/current-consent"] = json.dumps(history).encode()
        consent.publish_pin(self.repo, binding, history, "1" * 64)
        self.parent = self.pin.read_bytes()

    def restic(self, repo, lock, supplied, key, *args):
        if args == ("cat", "config"):
            return json.dumps({"id": repo.identity()}).encode()
        self.assertEqual(args, ("key", "list", "--json"))
        self.assertIn(supplied, self.args.values())
        rows = [dict(row, current=row["id"] == key) for row in repo.keys()]
        return json.dumps(rows).encode()

    def add_key(self, repo, lock, password2, candidate, journal):
        key = self.keys[str(repo.path)]
        self.assertNotIn(key, repo.store.keys)
        repo.store.keys[key] = {"id": key, "current": False, "hostName": "chronicle",
                                "userName": "chronicle-" + journal["label"]}

    def change(self, **kwargs):
        return key_head.locked(self.repo, self.source, self.old, self.directory, **self.args, **kwargs)

    def prepare(self, change):
        for path in change.changing:
            key_transition.prepare_location(change.members[path], change.proof_enrollment, self.directory, **self.args)
        change.prepare_parent()
        for path in change.changing:
            key_transition.prove_location(change.members[path], change.proof_enrollment, self.directory, **self.args)
        return change.prepare_change()

    def test_one_successor_preserves_everything_else_and_does_not_activate_passwords(self):
        for optional, rotated in ((False, False), (True, True)):
            with self.subTest(optional=optional, rotated=rotated):
                self.directory = self.root / (("1" if optional else "2") * 32)
                self.directory.mkdir(mode=0o700)
                os.environ["CHRONICLE_OPTIONAL_REPOSITORY"] = self.optional if optional else ""
                self.install(optional=optional, rotated=rotated)
                with self.change() as change:
                    proposed, intent = self.prepare(change)
                    self.assertEqual(intent["parent_digest"], consent.digest(self.history))
                    self.assertEqual(intent["parent"], "1" * 64)
                    self.assertEqual(intent["proposed_sha256"], checksum(json_text(proposed).encode()))
                    self.assertEqual(intent["original_sha256"], checksum(json_text(self.old).encode()))
                    self.assertEqual(set(intent["repositories"]), set(self.old["entries"]))
                    self.assertEqual(self.pin.read_bytes(), self.parent)
                    first = change.publish_change()
                with self.change() as retry:
                    self.assertEqual(retry.publish_change(), first)
                self.assertEqual(first[0], proposed)
                self.assertEqual(len(self.repo.snapshots()), 2)
                self.assertEqual(json.loads(self.setup.read_text()), self.old)
                self.assertFalse(self.publishing.exists())
                self.assertFalse(self.pending.exists())
                self.assertTrue(all(len(s.keys) == 3 for s in Vault.stores.values()))
                with self.assertRaises(ValueError):
                    consent.authority(self.repo, self.source)
                pin = json.loads(self.pin.read_text())
                binding = dict(self.history["authority"], membership=proposed["entries"])
                history = consent.load_head(self.repo, binding, pin)
                self.assertEqual(history, dict(self.history, authority=binding))
                self.assertEqual(consent.decision_digest(history, hashlib.sha256(b"key\nstudy\nparticipant").digest()),
                                 bytes.fromhex("a" * 64))
                for path, old in self.old["entries"].items():
                    self.assertEqual(proposed["entries"][path], dict(old, key1_id=self.keys[path]))
                self.assertEqual(proposed["hashes"][1], self.old["hashes"][1])

    def test_interrupted_before_snapshot_never_accepts_another_intent(self):
        self.install()
        with self.change() as change:
            _, intent = self.prepare(change)
            self.repo.store.fail_before = True
            with self.assertRaises(InterruptedError):
                change.publish_change()
        self.assertEqual(self.parent, self.pin.read_bytes())
        self.assertEqual(json.loads(self.publishing.read_text())["transfer"], consent.digest(intent))
        self.repo.store.fail_before = False
        with self.change() as retry:
            saved = json.loads(self.publishing.read_text())
            for changed in (dict(saved, transfer=None), dict(saved, parent="0" * 64), dict(saved, rotation=0)):
                write_json(self.publishing, changed)
                with self.assertRaises(ValueError):
                    retry.publish_change()
                self.assertEqual(len(self.repo.snapshots()), 1)
            write_json(self.publishing, saved)
            retry.publish_change()
        self.assertEqual(len(self.repo.snapshots()), 2)

    def test_lost_snapshot_reply_and_lost_local_pin_ack_resume_once(self):
        self.install()
        with self.change() as change:
            self.prepare(change)
            with patch.object(consent, "publish_pin", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                change.publish_change()
        self.assertEqual(len(self.repo.snapshots()), 2)
        self.assertEqual(self.parent, self.pin.read_bytes())
        original = consent.publish_pin

        def interrupt(*args):
            original(*args)
            raise InterruptedError("pin saved")

        with self.change() as retry, patch.object(consent, "publish_pin", side_effect=interrupt):
            with self.assertRaises(InterruptedError):
                retry.publish_change()
        self.assertNotEqual(self.parent, self.pin.read_bytes())
        with self.change() as retry:
            retry.publish_change()
        self.assertFalse(self.publishing.exists())
        self.assertEqual(len(self.repo.snapshots()), 2)

    def test_changed_parent_tip_or_sibling_never_published(self):
        self.install()
        with self.change() as change:
            self.prepare(change)
            with patch.object(consent, "publish_pin", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                change.publish_change()
            parent = self.repo.store.objects["1" * 64, "/current-consent"]
            self.repo.store.objects["1" * 64, "/current-consent"] = b"{}"
            with self.assertRaises((ValueError, KeyError)):
                change.publish_change()
            self.repo.store.objects["1" * 64, "/current-consent"] = parent
            tip = consent.required_tip(self.repo)
            remote = json.loads(self.repo.store.objects[tip, "/current-consent"])
            self.repo.store.objects[tip, "/current-consent"] = json.dumps(dict(remote, records=[])).encode()
            with self.assertRaises(ValueError):
                change.publish_change()
            self.repo.store.objects[tip, "/current-consent"] = json.dumps(remote).encode()
            self.repo.store.snapshots.append({"id": "f" * 64, "tags": ["required-head", "after-" + tip]})
            with self.assertRaises(ValueError):
                change.publish_change()
        self.assertEqual(self.pin.read_bytes(), self.parent)

    def test_handoff_unplanned_restore_pending_publication_or_missing_head_never_rekey(self):
        extra: dict[str, Any]
        for extra in ({"handoff": {}}, {"replacement": {}}, {"activation": {"system_identifier": "123"}}):
            self.install(extra=extra)
            with self.change() as change, self.assertRaises(ValueError):
                change.prepare_parent()
        self.install()
        for name in ("handoff.json", "publishing.json", "initializing.json"):
            path = self.pin.with_name(name)
            write_json(path, {})
            with self.change() as change, self.assertRaises(ValueError):
                change.prepare_parent()
            path.unlink()
        self.pin.unlink()
        with self.change() as change, self.assertRaises(ValueError):
            change.prepare_parent()
        self.assertEqual(len(self.repo.snapshots()), 1)

    def test_pending_grant_refused_and_exact_completed_grant_preserved(self):
        record = {"oid": 47, "timeline": 7}
        manifest = "e" * 64
        decision = {"manifest_id": manifest, "source_manifest_id": "a" * 64, "system_identifier": "123",
                    "transfer_sha256": consent.digest(record)}
        self.install(optional=False, extra={"activation": decision})
        write_json(self.pin.with_name("replacement-123.json"), dict(record, completed=manifest))
        receipt = {"repository_id": self.repo.identity(), "manifest_id": manifest, "system_identifier": "123",
                   "database": "study", "release": "test", "scheduled_at": "2026-12-15", "phone_coverage_published": True}
        self.repo.store.manifests[manifest] = dict(receipt, components=[{"sha256": "5" * 64}])
        with self.change() as change:
            with self.assertRaises(ValueError):
                change.prepare_parent()
            self.sql.return_value = consent.digest([decision, "1" * 64, consent.digest(self.history), "5" * 64, receipt])
            self.prepare(change)
            change.publish_change()
        self.assertEqual(json.loads(self.repo.store.objects[consent.required_tip(self.repo), "/current-consent"])
                         ["activation"], decision)

    def test_offline_optional_preserved_then_only_that_location_changes(self):
        self.install()
        os.environ["CHRONICLE_OPTIONAL_REPOSITORY"] = ""
        with self.assertRaises(ValueError):
            with self.change():
                pass
        with self.change(recover_without_optional=True) as change:
            self.prepare(change)
            first, _ = change.publish_change()
        self.assertTrue(self.pending.is_file())
        self.assertEqual(first["entries"][self.optional], self.old["entries"][self.optional])
        self.assertEqual(len(Vault.stores[self.optional].keys), 2)
        self.assertEqual(len(self.repo.snapshots()), 2)
        # Simulate the launcher's separately authorized mandatory cutover and retirement.
        del self.repo.store.keys[self.old["entries"][self.required]["key1_id"]]
        self.old = first
        write_json(self.setup, first)
        self.directory = self.root / ("e" * 32)
        self.directory.mkdir(mode=0o700)
        os.environ["CHRONICLE_OPTIONAL_REPOSITORY"] = self.optional
        with self.assertRaises(ValueError):
            with self.change():
                pass
        pending = json.loads(self.pending.read_text())
        for mismatch in (dict(pending, intent_sha256="0" * 64), dict(pending, snapshot="f" * 64)):
            write_json(self.pending, mismatch)
            with self.change(finish_optional=True) as change, self.assertRaises(ValueError):
                change.prepare_parent()
        write_json(self.pending, pending)
        with self.change(finish_optional=True) as change:
            self.prepare(change)
            second, _ = change.publish_change()
        self.assertEqual(second["hashes"], first["hashes"])
        self.assertEqual(second["entries"][self.required], first["entries"][self.required])
        self.assertEqual(second["entries"][self.optional]["key1_id"], self.keys[self.optional])
        self.assertEqual(len(self.repo.snapshots()), 3)
        self.assertTrue(self.pending.exists())

    def test_reject_setup_key_receipt_or_rotated_bundle_change(self):
        self.install()
        with self.change() as change:
            self.prepare(change)
            write_json(self.setup, dict(self.old, date="other"))
            with self.assertRaises(ValueError):
                change.publish_change()
            write_json(self.setup, self.old)
            store = Vault.stores[self.optional]
            store.objects["9" * 64, "/consent-signing"] = b"changed"
            with self.assertRaises(ValueError):
                change.publish_change()
            store.objects["9" * 64, "/consent-signing"] = self.rotated
            store.keys[self.keys[self.optional]]["userName"] = "wrong"
            with self.assertRaises((ValueError, RuntimeError)):
                change.publish_change()
        self.assertEqual(len(self.repo.snapshots()), 1)

    def test_different_nonce_or_swapped_enrollment_cannot_claim_existing_intent(self):
        self.install()
        with self.change() as change:
            _, intent = self.prepare(change)
            for changed in (dict(intent, nonce="0" * 32), dict(intent, original_sha256=intent["proposed_sha256"]),
                            dict(intent, parent_digest="f" * 64), dict(intent, repositories={})):
                write_json(change.intent, changed)
                with self.assertRaisesRegex(ValueError, "transition intent"):
                    change.publish_change()
            write_json(change.intent, intent)
            self.assertEqual(len(self.repo.snapshots()), 1)
            self.assertEqual(self.parent, self.pin.read_bytes())
            self.repo.store.fail_before = True
            with self.assertRaises(InterruptedError):
                change.publish_change()
        # Recovery can reload setup keys in a different order. It must produce the same transfer.
        self.old["entries"] = dict(reversed(list(self.old["entries"].items())))
        self.repo.store.fail_before = False
        with self.change() as retry:
            retry.publish_change()
        self.assertEqual(len(self.repo.snapshots()), 2)

    def test_every_enrolled_location_and_its_unchanged_second_key_are_mandatory(self):
        self.install()
        with self.change() as change:
            self.prepare(change)
            optional = Vault.stores[self.optional]
            original = self.old["entries"][self.optional]
            del optional.keys[original["key2_id"]]
            with self.assertRaises((RuntimeError, ValueError)):
                change.publish_change()
        self.assertFalse(self.publishing.exists())
        self.assertEqual(self.pin.read_bytes(), self.parent)
        self.assertEqual(len(self.repo.snapshots()), 1)

    def test_lock_ownership_and_changed_source(self):
        self.install()
        with self.change() as change:
            with self.assertRaises(BlockingIOError), self.repo.consent_lock(reader=True):
                pass
            with (self.repo.path.parent / ".backup.lock").open("a") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.source["timeline"] += 1
            with self.assertRaises(ValueError):
                change.prepare_parent()
        with self.assertRaises(ValueError):
            change.prepare_parent()
