import hashlib
import json
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost/backup-image"))
import consent_check as consent


class ConsentCheckpointTests(unittest.TestCase):
    def test_decision_requires_one_exact_original(self):
        def lookup(*events):
            history = {"records": [[i, "", json.dumps(event)] for i, event in enumerate(events, 1)]}
            return consent.decision_digest(history, hashlib.sha256(b"id\nstudy\nsubject").digest())

        record = [7, "DECISION", "id", "study", "subject", json.dumps({"signature_sha256": "a" * 64})]
        self.assertEqual(bytes.fromhex("a" * 64), lookup(record))
        for index, value in ((1, "REVOKE"), (2, "other"), (3, "other"), (4, "other"), (5, "{}")):
            with self.subTest(index=index), self.assertRaises(ValueError):
                lookup(record[:index] + [value] + record[index + 1:])
        with self.assertRaises(ValueError):
            lookup(record, record)

    def setUp(self):
        env = patch.dict(os.environ, RESTIC_REPOSITORY="/backups/restic")
        env.start()
        self.addCleanup(env.stop)
        sql = patch.object(consent.selfcheck, "psql")
        self.psql = sql.start()
        self.addCleanup(sql.stop)
        self.psql.return_value = "t"
        self.repo = Mock(path=Path("/backups/restic"))
        self.repo.identity.return_value = "1" * 64
        self.tables = {name: {"sha256": "a" * 64} for name in consent.AUTHORITIES}

    def test_signing_allows_unrelated_outbox_work_but_never_advances_the_pin(self):
        source = {"system_identifier": "123", "timeline": 1}
        cursor = [str(uuid.uuid4()), 0, consent.GENESIS]
        history = {"repository": self.repo.identity(), "chain": cursor[0], "head": cursor[1:], "records": []}
        self.psql.return_value = json.dumps([cursor, "123", 1])
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as root, \
             patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=root), \
             patch.object(consent, "authority"), patch.object(consent, "verified_head", return_value=(history, "active")), \
             patch.object(consent, "resume_publication", side_effect=AssertionError("signer must not publish")):
            path = consent.pin_path()
            path.write_text("{}")
            path.chmod(0o600)
            self.assertEqual((history, "active"), consent._sync_primary(self.repo, "db", source, False, True, signing=True))
            self.psql.assert_called_once_with("db", consent.SIGNING_CURSOR)
            self.assertNotIn("consent_recovery_outbox", consent.SIGNING_CURSOR)
            self.psql.return_value = json.dumps([cursor, "123", 2])
            with self.assertRaisesRegex(ValueError, "lineage changed"):
                consent._sync_primary(self.repo, "db", source, False, True, signing=True)
            self.psql.return_value = json.dumps([cursor, "123", 1])
            pending = path.with_name("publishing.json")
            pending.write_text("{}")
            pending.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "pending consent publication"):
                consent._sync_primary(self.repo, "db", source, False, True, signing=True)

    def test_handoff_blocks_source_and_preserves_first_target_backup(self):
        source = {"system_identifier": "123", "timeline": 1}
        cursor = [str(uuid.uuid4()), 0, consent.GENESIS]
        history = {"repository": self.repo.identity(), "chain": cursor[0], "head": cursor[1:], "records": [],
                   "handoff": {"target": "123"}}
        self.psql.return_value = json.dumps([cursor, "123", 1, []])
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as root, \
             patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=root), \
             patch.object(consent, "authority"), patch.object(consent, "verified_head", return_value=(history, "active")), \
             patch.object(consent, "resume_publication"):
            path = consent.pin_path()
            consent.write_json(path, {})
            intent = path.with_name("handoff.json")
            consent.write_json(intent, {})
            for mode in ("startup", "signing", "rotation"):
                with self.assertRaisesRegex(ValueError, "source handoff pending"):
                    consent._sync_primary(self.repo, "db", source, False, False, **{mode: True})
            self.psql.assert_not_called()
            intent.unlink()
            with self.assertRaisesRegex(ValueError, "pending activation"):
                consent._sync_primary(self.repo, "db", source, False, False)
            history["replacement"] = {"oid": 2}
            consent._sync_primary(self.repo, "db", source, False, False)
            consent.write_json(path.with_name("replacement-123.json"), {"completed": "a" * 64})
            with self.assertRaisesRegex(ValueError, "pending activation"):
                consent._sync_primary(self.repo, "db", source, False, False)

    def test_offline_transfer_allows_backup_but_refuses_startup_and_signing(self):
        source = {"system_identifier": "123", "timeline": 1}
        cursor = [str(uuid.uuid4()), 0, consent.GENESIS]
        history = {"repository": self.repo.identity(), "chain": cursor[0], "head": cursor[1:], "records": [],
                   "replacement": {"completed": "a" * 64}}
        self.psql.return_value = json.dumps([cursor, "123", 1, []])
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as root, \
             patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=root), \
             patch.object(consent, "authority"), patch.object(consent, "verified_head", return_value=(history, "active")), \
             patch.object(consent, "resume_publication"):
            path = consent.pin_path()
            path.write_text("{}")
            path.chmod(0o600)
            consent._sync_primary(self.repo, "db", source, False, False)
            for mode in ("startup", "signing", "rotation"):
                self.psql.return_value = json.dumps([cursor, "123", 1] + ([] if mode == "signing" else [[]]))
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "independent consent reconciliation"):
                    consent._sync_primary(self.repo, "db", source, False, False, **{mode: True})

    def test_missing_rotated_bundle_stops_mirror_even_with_original_key(self):
        copy = Mock(path=Path("/copy/restic"))
        path = str(copy.path)
        original, active = "1" * 64, "2" * 64
        history = {
            "authority": {"membership": {path: {}}, "signing_sha256": consent.hashlib.sha256(b"old").hexdigest()},
            "bundles": {path: original},
            "receipt": {"bundles": {path: active}, "signing_sha256": consent.hashlib.sha256(b"new").hexdigest()},
        }
        copy.run.return_value = b"old"
        self.repo.consent_lock.return_value = nullcontext()
        with patch.object(consent, "_sync_primary", return_value=history), patch.object(consent, "check_member"), \
                self.assertRaisesRegex(ValueError, "differs from activation"):
            consent.sync(self.repo, "chronicle", {}, mirror=copy)
        copy.run.assert_called_with("dump", active, "/consent-signing")
        copy.backup.assert_not_called()

    def checkpoint(self):
        return consent.capture("source", "SNAPSHOT;", self.tables)

    def verify(self, checkpoint):
        return consent.verify("scratch", "GUARD;", checkpoint, self.tables, self.repo)

    def test_source_snapshot_and_scratch_match_never_authorizes_cleanup(self):
        checkpoint = self.checkpoint()
        self.assertEqual(checkpoint["missing"], [])
        self.assertFalse(self.verify(checkpoint))
        reads = [args for args, _ in self.psql.call_args_list]
        self.assertEqual([database for database, _ in reads], ["source", "scratch"])
        for (_, sql), prefix in zip(reads, ("SNAPSHOT;", "GUARD;")):
            self.assertTrue(sql.startswith("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n" + prefix))
            self.assertTrue(sql.endswith("COMMIT;"))
        self.repo.run.assert_not_called()
        self.tables["public.mobile_withdrawal_requests"]["sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "checkpoint differs"):
            self.verify(checkpoint)
        del self.tables["public.mobile_withdrawal_requests"]
        self.assertIn("public.mobile_withdrawal_requests", self.checkpoint()["missing"])
        with self.assertRaisesRegex(ValueError, "checkpoint differs"):
            self.verify(checkpoint)

    def test_fresh_pg19_uses_its_encrypted_participant_key_table(self):
        self.tables["public.chronicle_storage_history"] = {"sha256": "a" * 64}
        self.tables["public.participant_token_keys"] = self.tables.pop("public.chronicle_participant_token_key")
        checkpoint = self.checkpoint()
        self.assertEqual(checkpoint["missing"], [])
        self.tables["public.participant_token_keys"]["sha256"] = "d" * 64
        with self.assertRaisesRegex(ValueError, "checkpoint differs"):
            self.verify(checkpoint)
        del self.tables["public.participant_token_keys"]
        self.assertEqual(self.checkpoint()["missing"], ["public.participant_token_keys"])

    def test_unfinished_reconciliation_is_excluded_from_dump(self):
        self.psql.return_value = "f"
        with self.assertRaisesRegex(ValueError, "unfinished"):
            self.checkpoint()

    def history(self):
        self.tables["public.consent_cursor"] = {"sha256": "c" * 64}
        records = []
        previous = consent.GENESIS
        for index in range(1, 12):
            records.append([index, previous, {"operation": index}])
            previous = consent.digest(records[-1])
        self.cursor = ["chain", 10, records[-1][1]]
        self.psql.side_effect = lambda _, sql: json.dumps(self.cursor) if "consent_cursor" in sql else "t"
        history = {"records": records, "head": [11, previous], "chain": "chain", "repository": self.repo.identity()}
        heads = [{"id": "d" * 64, "tags": ["required-head"]}]
        self.repo.snapshots.return_value = heads
        self.repo.run.side_effect = lambda command, *_: json.dumps(history)
        return history

    def test_only_exact_durable_prefix_permits_rehearsal(self):
        history = self.history()
        self.tables["public.consent_recovery_outbox"] = {"sha256": "f" * 64}
        checkpoint = self.checkpoint()
        for row in history["records"]:
            row[2] = json.dumps(row[2])
        events = [consent.hashlib.sha256(row[2].encode()).hexdigest() for row in history["records"][:-1]]

        def query(_, sql):
            if "consent_cursor" in sql:
                return json.dumps(self.cursor)
            return "\n".join(reversed(events)) if "consent_recovery_outbox" in sql else "t"

        self.psql.side_effect = query
        args = (consent.selfcheck.SCRATCH, "GUARD;", checkpoint, self.tables, self.repo, {"timeline": 1})
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as directory, \
                patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=directory), \
                patch.object(consent, "authority"), patch.object(consent, "load_head", return_value=history), \
                patch.object(consent, "validate_history"):
            consent.write_json(consent.pin_path(), {})
            pending = Path(directory) / "initializing.json"
            consent.write_json(pending, {})
            self.assertIsNone(consent.authenticated_suffix(*args))
            pending.unlink()
            self.assertFalse(consent.verify(*args))
            self.assertEqual(consent.authenticated_suffix(*args), [history["records"][-1][2]])
            events.append(events[0])
            self.assertIsNone(consent.authenticated_suffix(*args))
            events.pop()
            events[-1] = "pending"
            self.assertIsNone(consent.authenticated_suffix(*args))
            with self.assertRaisesRegex(ValueError, "authenticated consent suffix"):
                consent.rehearse_restrictions(*args[1:])

    def test_replay_requires_a_scratch_target_and_supported_timestamped_events(self):
        key = "00000000-0000-4000-8000-000000000001"
        request = "00000000-0000-4000-8000-000000000002"
        payload = {"api_key_id": key, "is_already_withdrawn": False}

        def event(kind):
            return json.dumps([10, kind, request, "study", "private subject", json.dumps(payload)])

        with patch.object(consent.subprocess, "run") as run:
            for kind in ("ERASURE", "CANCEL", "ENROLLMENT", "DECISION", "WITHDRAWAL"):
                with self.subTest(kind=kind), self.assertRaises(ValueError):
                    consent.replay_restrictions(consent.selfcheck.SCRATCH, "GUARD;", [event(kind)])
            payload["created_at"] = "2026-01-01T19:32:03.004500Z"
            with self.assertRaisesRegex(ValueError, "pre-withdrawal"):
                consent.replay_restrictions(consent.selfcheck.SCRATCH, "GUARD;", [event("WITHDRAWAL")])
            payload["prior_capture_sha256"] = "a" * 64
            with self.assertRaisesRegex(ValueError, "scratch"):
                consent.replay_restrictions("chronicle", "GUARD;", [event("WITHDRAWAL")])
            run.assert_not_called()
            run.return_value.stdout = "0"
            consent.replay_restrictions(consent.selfcheck.SCRATCH, "GUARD;", [event("WITHDRAWAL")])
            sql = run.call_args.kwargs["input"]
            self.assertTrue(sql.startswith("GUARD;"))
            self.assertNotIn("private subject", sql)
            self.assertTrue(sql.rstrip().endswith("ROLLBACK;"))
            run.return_value.stdout = "unsupported-withdrawal-schema"
            with self.assertRaisesRegex(ValueError, "original request time"):
                consent.replay_restrictions(consent.selfcheck.SCRATCH, "GUARD;", [event("WITHDRAWAL")])

    def test_optional_copy_and_missing_head_cannot_prove_continuity(self):
        self.history()
        checkpoint = self.checkpoint()
        self.repo.path = Path("/optional")
        self.assertFalse(self.verify(checkpoint))
        with patch.dict(os.environ, RESTIC_REPOSITORY="/optional", CHRONICLE_OPTIONAL_REPOSITORY="/optional"):
            self.assertFalse(self.verify(checkpoint))
        self.repo.run.assert_not_called()
        self.repo.path = Path("/backups/restic")
        self.repo.run.side_effect = None
        self.repo.snapshots.return_value = []
        self.assertFalse(self.verify(checkpoint))

    def test_restored_cursor_and_history_are_checked_independently(self):
        history = self.history()
        checkpoint = self.checkpoint()
        self.assertFalse(self.verify(checkpoint))
        self.repo.run.assert_called_with("dump", "d" * 64, "/current-consent")
        self.cursor[2] = "e" * 64
        with self.assertRaisesRegex(ValueError, "checkpoint differs"):
            self.verify(checkpoint)
        with self.assertRaisesRegex(ValueError, "cursor digest"):
            self.verify(self.checkpoint())
        self.cursor[2] = history["records"][-1][1]
        history["records"][-1][2]["operation"] = 12
        with self.assertRaisesRegex(ValueError, "head digest"):
            self.verify(checkpoint)
        history["records"][5][1] = consent.GENESIS
        with self.assertRaisesRegex(ValueError, "broken"):
            self.verify(checkpoint)

    def test_required_tip_uses_predecessors_and_rejects_forks_or_gaps(self):
        a, b, c = ("a" * 64, "b" * 64, "c" * 64)
        root = {"id": a, "tags": ["required-head"]}
        child = {"id": b, "tags": ["after-" + a, "required-head"]}
        fork = dict(child, id=c)
        self.repo.snapshots.return_value = [child, root]
        self.assertEqual(b, consent.required_tip(self.repo))
        for rows in ([child], [root, child, fork], [root, dict(root, id=c)]):
            self.repo.snapshots.return_value = rows
            with self.assertRaises(ValueError):
                consent.required_tip(self.repo)

    def test_interrupted_initial_publication_reuses_verified_bundles_and_never_replaces_a_pin(self):
        path = str(self.repo.path)
        locator = "b" * 64
        key = b"x" * 32
        self.repo.keys.return_value = [{"id": "a"}, {"id": "b"}]
        binding = {"required": path, "signing_sha256": consent.hashlib.sha256(key).hexdigest(),
                   "membership": {path: {"repository_id": self.repo.identity(), "key1_id": "a", "key2_id": "b"}}}
        prepared = {"authority": binding, "chain": "chain", "repository": self.repo.identity(),
                    "head": [0, consent.GENESIS], "records": [], "bundles": {path: locator}}
        stored = {locator: key}
        head = "c" * 64
        self.repo.run.side_effect = lambda command, snapshot, name: stored[snapshot]
        self.repo.snapshots.return_value = []

        def save(name, tag, *args, data):
            self.assertEqual((name, tag), ("current-consent", "required-head"))
            stored[head] = data
            self.repo.snapshots.return_value = [{"id": head, "tags": [tag]}]
            return head

        self.repo.backup.side_effect = save
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as directory, patch.dict(
                os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=directory):
            pending = Path(directory) / "initializing.json"
            consent.write_json(pending, prepared)
            stored[locator] = b"changed"
            with self.assertRaisesRegex(ValueError, "readback"):
                consent.initialize_head(self.repo, binding, "chain", None)
            self.repo.backup.assert_not_called()
            stored[locator] = key
            with patch.object(Path, "unlink", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                consent.initialize_head(self.repo, binding, "chain", None)
            saved = consent.pin_path().read_text()
            self.assertTrue(pending.exists())
            with self.assertRaisesRegex(ValueError, "cannot replace"):
                consent.initialize_head(self.repo, binding, "chain", '{"snapshot":"other"}')
            consent.initialize_head(self.repo, binding, "chain", saved)
            self.assertEqual(consent.pin_path().read_text(), saved)
            self.assertFalse(pending.exists())
            with self.assertRaisesRegex(ValueError, "cannot replace"):
                consent.initialize_head(self.repo, binding, "chain", None)
            self.repo.backup.assert_called_once()

    def test_independent_pin_requires_exact_cursor_keys_membership_and_signing_generation(self):
        history = self.history()
        self.tables["public.consent_recovery_outbox"] = {"sha256": "d" * 64}
        previous = consent.GENESIS
        for entry in history["records"]:
            entry[1:] = [previous, json.dumps(entry[2])]
            previous = consent.digest(entry)
        history["head"][1] = previous
        self.cursor[1:] = history["head"]
        events = [consent.hashlib.sha256(e[2].encode()).hexdigest() for e in history["records"]]

        def query(_, sql):
            if "consent_cursor" in sql:
                return json.dumps(self.cursor)
            return "\n".join(events) if "consent_recovery_outbox" in sql else "t"

        self.psql.side_effect = query
        self.repo.keys.return_value = [{"id": "a" * 64}, {"id": "b" * 64}]
        source = {"database": "chronicle", "system_identifier": "123", "timeline": 1}
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as folder:
            root = Path(folder)
            bundle = root / "signing"
            key_id = str(uuid.uuid4())
            consent.write_json(bundle, consent.initial_receipt_bundle(key_id))
            bundle.chmod(0o600)
            setup = root / "setup.json"
            entries = {"/backups/restic": {"repository_id": self.repo.identity(), "key1_id": "a" * 64,
                                     "key2_id": "b" * 64}}
            setup.write_text(json.dumps({"entries": entries}))
            setup.chmod(0o600)
            with patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=folder,
                            CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=str(bundle),
                            CHRONICLE_CONSENT_SETUP_FILE=str(setup)):
                checkpoint = self.checkpoint()
                def verify():
                    return consent.verify("scratch", "GUARD;", checkpoint, self.tables, self.repo, source)

                self.assertFalse(verify())
                stored = {}
                self.repo.snapshots.return_value = []
                def save(name, tag, *args, data):
                    locator = consent.digest(name)
                    stored[locator] = data
                    self.repo.snapshots.return_value.append({"id": locator, "tags": [tag]})
                    return locator

                self.repo.backup.side_effect = save
                self.repo.run.side_effect = lambda command, locator, _: stored[locator]
                with self.assertRaisesRegex(ValueError, "signing bundle changed"):
                    consent.authority(self.repo, source)
                registration = {"entries": entries, "signing_key_id": key_id}
                setup.write_text(json.dumps(registration))
                with self.assertRaisesRegex(ValueError, "signing bundle changed"):
                    consent.authority(self.repo, source)
                registration["signing_sha256"] = consent.hashlib.sha256(bundle.read_bytes()).hexdigest()
                setup.write_text(json.dumps(registration))
                with patch.object(consent, "signing_bundle", return_value=b"x" * 32), self.assertRaisesRegex(
                        ValueError, "signing bundle changed"):
                    consent.authority(self.repo, source)
                setup.write_text(json.dumps(dict(registration, signing_key_id=str(uuid.uuid4()))))
                with self.assertRaisesRegex(ValueError, "another setup"):
                    consent.authority(self.repo, source)
                setup.write_text(json.dumps(registration))
                authority = consent.authority(self.repo, source)
                self.assertEqual("a" * 64, self.repo.primary_key_hint)
                self.assertEqual(key_id, authority["signing_key_id"])
                with patch.object(self.repo, "identity", return_value="e" * 64), self.assertRaisesRegex(
                        ValueError, "membership or recovery keys changed"):
                    consent.authority(self.repo, source)
                with patch.object(self.repo, "keys", return_value=[{"id": "a" * 64}]), self.assertRaisesRegex(
                        ValueError, "membership or recovery keys changed"):
                    consent.authority(self.repo, source)
                with patch.object(consent, "signing_bundle", return_value=b"x" * 32), self.assertRaisesRegex(
                        ValueError, "changed before publication"):
                    consent.commit_head(self.repo, authority, history)
                self.repo.backup.assert_not_called()
                consent.commit_head(self.repo, authority, history)
                self.assertTrue(verify())
                events.append("pending")
                self.assertFalse(verify())
                events.pop()
                self.cursor[1:] = [10, history["records"][-1][1]]
                checkpoint = self.checkpoint()
                self.assertFalse(verify())
                self.cursor[1:] = history["head"]
                checkpoint = self.checkpoint()
                for change in ({"system_identifier": "456"}, {"timeline": 2}, {"database": "other"}):
                    with patch.dict(source, change), self.assertRaises(ValueError):
                        verify()
                with patch.dict(os.environ, CHRONICLE_OPTIONAL_REPOSITORY="/other/restic"), self.assertRaises(ValueError):
                    verify()
                with patch.object(self.repo, "keys", return_value=[{"id": "a" * 64}]), self.assertRaises(ValueError):
                    verify()
                with patch.dict(stored, {consent.digest("consent-signing"): b"wrong"}), self.assertRaises(ValueError):
                    verify()
                with patch.dict(stored, {consent.digest("current-consent"): b"{}"}), self.assertRaises(ValueError):
                    verify()
                bundle.write_bytes(os.urandom(32))
                with self.assertRaises(ValueError):
                    verify()

    def test_publication_lists_snapshots_twice_and_reads_the_signing_bundle_once(self):
        # Every Restic command derives the repository key again; enrollment waits for this publication.
        path = str(self.repo.path)
        bundle = b"k" * 32
        signing = "5" * 64
        binding = {"required": path, "signing_sha256": hashlib.sha256(bundle).hexdigest(),
                   "membership": {path: {"repository_id": self.repo.identity(), "key1_id": "a", "key2_id": "b"}}}
        stored = {signing: bundle}
        snapshots = []
        reads = []

        def save(name, tag, *args, data):
            locator = hashlib.sha256(data).hexdigest()
            stored[locator] = data
            snapshots.append({"id": locator, "tags": [tag, *(a for a in args if a.startswith("after-"))]})
            return locator

        def dump(command, locator, name):
            self.assertEqual("dump", command)
            reads.append((locator, name))
            return stored[locator]

        self.repo.backup.side_effect = save
        self.repo.snapshots.side_effect = lambda: list(snapshots)
        self.repo.run.side_effect = dump
        chain = str(uuid.uuid4())
        history = {"chain": chain, "repository": self.repo.identity(), "head": [0, consent.GENESIS],
                   "records": [], "bundles": {path: signing}}
        event = json.dumps(["ENROLLMENT", "e"])
        outbox = json.dumps([[chain, 0, consent.GENESIS], "123", 1, [[event, hashlib.sha256(event.encode()).hexdigest()]]])
        self.psql.side_effect = lambda database, sql, *acknowledge: "" if acknowledge else outbox
        source = {"system_identifier": "123", "timeline": 1, "database": "db"}
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as folder, \
             patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=folder), \
             patch.object(consent, "authority", return_value=binding):
            consent.commit_head(self.repo, binding, history)
            first = snapshots[-1]["id"]
            self.repo.snapshots.reset_mock()
            reads.clear()
            consent._sync_primary(self.repo, "db", source, False, False)
            head = snapshots[-1]
            self.assertEqual(["required-head", "after-" + first], head["tags"])
            self.assertEqual(head["id"], json.loads(consent.pin_path().read_text())["snapshot"])
            self.assertEqual(2, self.repo.snapshots.call_count)
            self.assertEqual(1, reads.count((signing, "/consent-signing")))
            # The new head is still read back from the repository before its pin is published.
            self.assertEqual([(first, "/current-consent"), (signing, "/consent-signing"), (head["id"], "/current-consent")],
                             reads)
            self.assertFalse(consent.pin_path().with_name("publishing.json").exists())

    def test_rejects_wrong_repository_wrong_chain_and_truncated_history(self):
        history = self.history()
        checkpoint = self.checkpoint()
        for key in ("repository", "chain"):
            with patch.dict(history, {key: "other"}), self.assertRaisesRegex(ValueError, "foreign"):
                self.verify(checkpoint)
        del history["records"][9:]
        with self.assertRaisesRegex(ValueError, "behind"):
            self.verify(checkpoint)


if __name__ == "__main__":
    unittest.main()
