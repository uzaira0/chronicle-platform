import hashlib
import json
import os
import sys
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost/backup-image"))
import consent_check as consent
import key_backup
import key_recovery
import restic_set as backup
import selfcheck
import test_key_head as fixture
from chronicle_ops.receipts import write_json, write_text


class CandidateBackupTests(unittest.TestCase):
    """Exercise capture, scratch validation and actual journals with disposable synthetic transports."""

    def setUp(self):
        case = self.case = fixture.KeyHeadTests()
        self.addCleanup(case.doCleanups)
        stack = ExitStack()
        self.addCleanup(stack.close)
        case.setUp()
        case.install()
        self.proposed, self.approval = key_recovery.prove_successor(
            case.repo, case.source, case.old, case.directory, **case.args)
        self.input = dict(case.args, proposed_enrollment=self.proposed, approval=self.approval)
        self.paths = {case.required, case.optional}
        self.credential = case.root / "job/password"
        self.credential.parent.mkdir(mode=0o700)
        write_text(self.credential, case.args["candidate"])
        write_text(case.root / "cluster", "123")
        stack.enter_context(patch.dict(os.environ, RELEASE_VERSION="scratch",
                                       CHRONICLE_POSTGRES_ID_FILE=str(case.root / "cluster"),
                                       CHRONICLE_EXPECTED_POSTGRES_ID="123", RESTIC_PASSWORD_FILE=str(self.credential),
                                       POSTGRES_DBS="study", BACKUP_ON_START="TRUE"))
        self.parts: list[tuple[str, str]] = []
        self.restores: list[str] = []
        self.hidden: set[str] = set()
        self.opened_wrong = False
        self.interrupt = False
        self.pending = False
        self.keyring = b"synthetic keyring"
        self.live_keyring = self.keyring
        self.restore_cursor = [case.history["chain"], *case.history["head"]]
        self.outbox = fixture.checksum(case.history["records"][0][2].encode())
        tables = (consent.AUTHORITIES - {"public.chronicle_participant_token_key"}) | {
            "public.chronicle_storage_history", "public.participant_token_keys", "public.consent_cursor",
            "public.consent_recovery_outbox"}
        self.fingerprints = {name: {"bytes": 100, "sha256": "4" * 64} for name in sorted(tables)}
        self.data = {"inventory": [["public.studies", "r"]], "fingerprints": self.fingerprints}
        self.confirm = Mock()
        case.sql.side_effect = self.sql
        stack.enter_context(patch.object(backup, "backup_maintenance_lock", self.maintenance))
        stack.enter_context(patch.object(backup, "snapshot", self.snapshot))
        stack.enter_context(patch.object(backup, "closed_partitions", return_value=({}, None)))
        stack.enter_context(patch.object(backup, "leaves", return_value={}))
        stack.enter_context(patch.object(backup, "checked_catalog", return_value="pg19-1"))
        stack.enter_context(patch.object(backup, "inventory", return_value=self.data))
        stack.enter_context(patch.object(backup, "rows", return_value=[("", "", k, "") for k in self.fingerprints]))
        stack.enter_context(patch.object(backup, "fingerprint", side_effect=lambda db, prefix, key, _: self.fingerprints[key]))
        stack.enter_context(patch.object(backup, "restore_part", side_effect=lambda repo, part, *_: self.stream(repo.stream(part))))
        stack.enter_context(patch.object(backup, "digest", side_effect=self.stream))
        stack.enter_context(patch.object(selfcheck, "scratch_database", self.scratch))
        stack.enter_context(patch.object(selfcheck, "prepare_scratch", return_value="tde_heap"))
        stack.enter_context(patch.object(selfcheck, "prepare_backup"))
        for name in ("publish_coverage", "stage_health", "backup_set"):
            stack.enter_context(patch.object(backup, name, side_effect=AssertionError("scheduled publication")))
        stack.enter_context(patch.object(fixture.Vault, "retain", side_effect=AssertionError("retention")))
        original = fixture.Vault.run

        def run(member, *args, **kwargs):
            if args == ("cat", "config"):
                return json.dumps({"id": member.identity()}).encode()
            return original(member, *args, **kwargs)

        def keys(member, password=None):
            expected = self.proposed["entries"][str(member.path)]
            selected = expected["key2_id"] if self.opened_wrong else expected["key1_id"]
            return [dict(row, current=row["id"] == selected) for row in member.store.keys.values()
                    if row["id"] not in self.hidden]

        def put(member, name, tag, *args, data=None):
            self.assertIn(tag, [backup.COMPONENT, backup.PRE_ROTATION])
            self.assertEqual(member.primary_key_hint, self.proposed["entries"][str(member.path)]["key1_id"])
            self.assertEqual(member.path.parent, Path(os.environ["BACKUP_DIR"]))
            self.assertEqual(os.environ["BACKUP_ON_START"], "FALSE")
            self.assertEqual(Path(os.environ["RESTIC_PASSWORD_FILE"]).read_text(), case.args["candidate"])
            self.assertEqual(len(member._consent_fds), 2)
            locator = f"{len(member.snapshots()) + 32:064x}"
            member.store.snapshots.append({"id": locator, "tags": [tag], "paths": ["/" + name]})
            member.store.objects[locator, "/" + name] = data or b"synthetic pg_dump bytes"
            self.parts.append((str(member.path), name))
            if tag == backup.PRE_ROTATION:
                member.store.manifests[locator] = json.loads(data)
                if self.interrupt:
                    raise InterruptedError("lost manifest reply")
            return locator

        stack.enter_context(patch.object(fixture.Vault, "run", run))
        stack.enter_context(patch.object(fixture.Vault, "keys", keys))
        stack.enter_context(patch.object(fixture.Vault, "backup", put))
        stack.enter_context(patch.object(fixture.Vault, "command", lambda member, *args, **kw: (member, *args)))

    @contextmanager
    def maintenance(self, database):
        self.assertEqual(database, "study")
        yield self.confirm

    @contextmanager
    def snapshot(self, database, *, checking=False):
        self.assertEqual(database, "study")
        yield "1-2-3", {"system_identifier": "123", "timeline": 7, "boundary": "0/ABC"}

    @contextmanager
    def scratch(self, database, source, size, *, ownership_record=None):
        self.assertIsNone(ownership_record)
        self.assertGreater(size, 0)
        self.restores.append(source["repository_id"])
        yield backup.guard_sql("123")

    def sql(self, database, query, *args, **kwargs):
        if query == backup.PAIR:
            return "123|7|0/ABC|"
        if "pg_database_size" in query:
            return "12345"
        if "pg_read_binary_file" in query:
            return fixture.checksum(self.live_keyring) if "sha256" in query else self.keyring.hex()
        if "to_regnamespace" in query:
            return "t"
        if "json_build_array(chain, seq, digest)" in query:
            return json.dumps(self.restore_cursor)
        if "FROM public.consent_recovery_outbox" in query:
            if database == selfcheck.SCRATCH:
                return self.outbox
            return "t" if self.pending else "f"
        if "SELECT count(*) FROM public.backup_coverage" in query:
            return "0"
        if "REVOKE CONNECT" in query or backup.SESSION_CUTOFF_SQL in query:
            return ""
        self.fail("unexpected synthetic database call")

    def stream(self, args):
        member, operation, locator, name = args
        self.assertEqual(operation, "dump")
        raw = member.store.objects[locator, name]
        return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}

    def prove(self, *, retry=False):
        fn = key_backup.verify_backups if retry else key_backup.prove_backups
        case = self.case
        return fn(case.repo, case.source, case.old, case.directory, **self.input)

    def proof(self, path):
        return self.case.directory / ("backup-" + self.proposed["entries"][path]["repository_id"] + ".json")

    def test_captures_once_per_location_and_restores_each_time_without_coverage(self):
        case = self.case
        self.assertEqual(self.prove(), self.paths)
        self.assertEqual(self.prove(), self.paths)
        for path in self.paths:
            self.assertEqual([name for target, name in self.parts if target == path],
                             ["daily.dump", "chronicle-keyring.per", "manifest.json"])
            member = fixture.Vault(path)
            self.assertEqual(member.status()["manifest_id"], None)
            saved = json.loads(self.proof(path).read_bytes())
            self.assertEqual(saved["approval"], self.approval)
            self.assertEqual(saved["location"], path)
            self.assertEqual(saved["key1_id"], self.proposed["entries"][path]["key1_id"])
            self.assertEqual(len(member.keys()), 3)
            self.assertEqual(self.restores.count(member.identity()), 2)
            self.assertFalse((member.path.parent / ".chronicle-restic-verified.json").exists())
            self.assertFalse((member.path.parent / ".chronicle-scheduled.json").exists())
        self.assertEqual(os.environ["BACKUP_ON_START"], "TRUE")
        self.assertEqual(json.loads(case.setup.read_bytes()), case.old)
        with self.assertRaises(ValueError):
            consent.authority(case.repo, case.source)

    def test_remote_save_survives_a_lost_reply_without_duplicate_manifests(self):
        self.interrupt = True
        with self.assertRaises(InterruptedError):
            self.prove()
        self.assertEqual(len(self.parts), 3)
        self.interrupt = False
        self.assertEqual(self.prove(), self.paths)
        self.assertEqual(len(self.parts), 6)
        self.assertEqual(len(self.restores), 3)

    def test_foreign_scheduled_set_refuses_capture(self):
        with patch.object(fixture.Vault, "status", return_value={"manifest_id": "a" * 64, "database": "study",
                                                                 "system_identifier": "999"}):
            with self.assertRaisesRegex(ValueError, "different study or cluster"):
                self.prove()
        self.assertFalse(self.parts)

    def test_scheduled_retention_keeps_trial_and_all_of_its_components(self):
        self.prove()
        member = self.case.repo
        for snapshot in member.snapshots():
            snapshot.setdefault("paths", ["/current-consent"])
        current, old, part, orphan = (letter * 64 for letter in "abcd")
        for locator, component in ((current, part), (old, orphan)):
            member.store.snapshots.extend([
                {"id": locator, "tags": [backup.SCHEDULED], "paths": ["/manifest.json"]},
                {"id": component, "tags": [backup.COMPONENT], "paths": ["/daily.dump"]},
            ])
            member.store.manifests[locator] = {"system_identifier": "123", "components": [{"snapshot": component}]}
        removed: list[str] = []

        def simulate(command, *args):
            if command == "forget" and "--dry-run" in args:
                self.assertIn(backup.SCHEDULED, args)
                return json.dumps([{"remove": [{"id": old}]}])
            if command == "forget":
                removed.extend(args)
            else:
                self.assertEqual(command, "prune")

        with patch.dict(os.environ, BACKUP_KEEP_DAYS="1", BACKUP_KEEP_WEEKS="0", BACKUP_KEEP_MONTHS="0"), \
                patch.object(member, "run", side_effect=simulate):
            backup.Repository.retain(member, current, "123")
        self.assertEqual(removed, [old, orphan])

    def test_restore_refuses_pending_or_changed_consent_and_unapproved_keyring(self):
        original = self.outbox
        for attr, changed in (("pending", True), ("live_keyring", b"other"), ("outbox", "pending"),
                              ("outbox", "b" * 64), ("restore_cursor", ["other", 0, consent.GENESIS])):
            old = getattr(self, attr)
            setattr(self, attr, changed)
            with self.subTest(field=attr), self.assertRaises(ValueError):
                self.prove()
            self.assertFalse(any(name == "manifest.json" for _, name in self.parts))
            setattr(self, attr, old)
        self.assertEqual(self.outbox, original)

    def test_candidate_credential_and_membership_must_match_approval_before_capture(self):
        write_text(self.credential, self.case.args["password2"])
        with self.assertRaises(ValueError):
            self.prove()
        write_text(self.credential, self.case.args["candidate"])
        self.opened_wrong = True
        with self.assertRaises(ValueError):
            self.prove()
        self.opened_wrong = False
        with patch.dict(self.input, approval=dict(self.approval, digest="0" * 64)), self.assertRaises(ValueError):
            self.prove()
        self.assertFalse(self.parts)

    def test_retirement_retries_restore_the_same_set_when_one_old_key_is_gone(self):
        case = self.case
        self.prove()
        write_json(case.setup, self.proposed)
        self.assertEqual(self.prove(retry=True), self.paths)
        entry = case.old["entries"][case.required]
        self.hidden.add(entry["key1_id"])
        with self.assertRaises((ValueError, RuntimeError)):
            self.prove(retry=True)
        journal = case.directory / (entry["repository_id"] + ".json")
        for phase in ("retiring", "retired"):
            write_json(journal, dict(json.loads(journal.read_text()), phase=phase))
            self.assertEqual(self.prove(retry=True), self.paths)
        self.assertEqual(len(self.parts), 6)
        self.assertEqual(len(self.restores), 8)
        with self.assertRaises(ValueError):
            self.prove()

    def test_missing_or_swapped_receipts_never_create_new_backups_after_switch(self):
        case = self.case
        self.prove()
        write_json(case.setup, self.proposed)
        path = self.proof(case.required)
        path.write_bytes(self.proof(case.optional).read_bytes())
        with self.assertRaises((ValueError, KeyError)):
            self.prove(retry=True)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "missing original"):
            self.prove(retry=True)
        self.assertEqual(len(self.parts), 6)

    def test_corrupt_component_or_lost_maintenance_lock_never_returns_success(self):
        self.confirm.side_effect = RuntimeError("maintenance lost")
        with self.assertRaises(RuntimeError):
            self.prove()
        self.confirm.side_effect = None
        self.prove()
        path = self.case.required
        locator = json.loads(self.proof(path).read_bytes())["manifest_id"]
        part = self.case.repo.load(locator)["components"][0]
        self.case.repo.store.objects[part["snapshot"], "/" + part["name"]] = b"changed"
        with self.assertRaisesRegex(ValueError, "component failed"):
            self.prove()
        self.assertEqual(len(self.parts), 6)
