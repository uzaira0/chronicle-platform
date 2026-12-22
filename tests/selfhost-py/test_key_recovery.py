import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "selfhost"))
sys.path.insert(0, str(ROOT / "selfhost/backup-image"))
import consent_check as consent
import key_recovery
import key_transition
import test_key_head as fixture
from chronicle_ops import common, replacement_target
from chronicle_ops import key_recovery as op
from chronicle_ops.__main__ import main
from chronicle_ops.receipts import write_json


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.KeyHeadTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.install()

    def recover(self, mode="all"):
        case = self.case
        return key_recovery.prove_successor(case.repo, case.source, case.old, case.directory, **case.args, mode=mode)

    def test_single_call_and_replay_keep_both_old_keys_setup_and_signing_material(self):
        case = self.case
        proposed, receipt = self.recover()
        self.assertEqual(self.recover(), (proposed, receipt))
        self.assertEqual(json.loads(case.setup.read_bytes()), case.old)
        self.assertEqual(receipt["snapshot"], consent.required_tip(case.repo))
        self.assertEqual(len(case.repo.snapshots()), 2)
        pin = json.loads(case.pin.read_bytes())
        self.assertEqual(receipt["digest"], pin["digest"])
        actual = consent.load_head(case.repo, pin["authority"], pin)
        self.assertEqual(actual, dict(case.history, authority=dict(case.history["authority"], membership=proposed["entries"])))
        for path, entry in case.old["entries"].items():
            self.assertEqual(set(fixture.Vault.stores[path].keys), {entry["key1_id"], entry["key2_id"], case.keys[path]})
        for path in case.directory.iterdir():
            for password in case.args.values():
                self.assertNotIn(password, path.read_text())

    def test_all_locations_have_durable_intents_before_first_add_and_torn_add_recovers(self):
        case = self.case
        original = case.add_key

        def interrupted(*args):
            self.assertTrue((case.directory / "consent-parent.json").is_file())
            for entry in case.old["entries"].values():
                self.assertTrue((case.directory / (entry["repository_id"] + ".json")).is_file())
            original(*args)
            raise InterruptedError("installed before journal readback")

        with patch.object(key_transition, "_add", side_effect=interrupted), self.assertRaises(InterruptedError):
            self.recover()
        self.assertEqual(case.pin.read_bytes(), case.parent)
        self.assertEqual(sorted(len(store.keys) for store in fixture.Vault.stores.values()), [2, 3])
        with patch.object(key_transition, "_add", side_effect=original) as add:
            self.recover()
        add.assert_called_once()
        self.assertEqual(len(case.repo.snapshots()), 2)

    def test_missing_location_intent_does_not_authorize_recreation_or_add(self):
        case = self.case
        with patch.object(key_transition, "_add", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.recover()
        location = case.old["entries"][case.optional]["repository_id"]
        (case.directory / (location + ".json")).unlink()
        with patch.object(key_transition, "_add") as add, self.assertRaisesRegex(ValueError, "location intent"):
            self.recover()
        add.assert_not_called()
        self.assertEqual(case.pin.read_bytes(), case.parent)

    def test_parent_changed_between_locations_refuses_before_another_add(self):
        case = self.case
        with patch.object(key_transition, "_add", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.recover()
        case.repo.store.snapshots.append({"id": "f" * 64, "tags": ["required-head", "after-" + "1" * 64]})
        with patch.object(key_transition, "_add") as add, self.assertRaisesRegex(ValueError, "stale consent pin"):
            self.recover()
        add.assert_not_called()

    def test_lost_remote_reply_uses_only_original_publication(self):
        case = self.case
        with patch.object(consent, "publish_pin", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.recover()
        self.assertEqual(len(case.repo.snapshots()), 2)
        with patch.object(key_transition, "prove_location", side_effect=AssertionError("extra key change")):
            _, receipt = self.recover()
        self.assertEqual(receipt["snapshot"], consent.required_tip(case.repo))
        self.assertFalse(case.publishing.exists())
        self.assertEqual(len(case.repo.snapshots()), 2)

    def test_partial_requests_and_setup_drift_stop_before_keys_change(self):
        case = self.case
        original = key_transition.prepare_location
        calls = []

        def interrupt(member, *args, **kwargs):
            calls.append(str(member.path))
            original(member, *args, **kwargs)
            raise InterruptedError("partial preparation")

        with patch.object(key_transition, "prepare_location", side_effect=interrupt), self.assertRaises(InterruptedError):
            self.recover()
        self.assertEqual(len(calls), 1)
        with patch.dict(case.args, candidate=fixture.password("D")), self.assertRaises(ValueError):
            self.recover()
        write_json(case.setup, dict(case.old, date="changed"))
        with self.assertRaises(ValueError):
            self.recover()
        self.assertTrue(all(len(store.keys) == 2 for store in fixture.Vault.stores.values()))
        write_json(case.setup, case.old)
        self.recover()
        self.assertEqual(len(case.repo.snapshots()), 2)

    def test_missing_request_after_preparation_refuses_reconstruction(self):
        case = self.case
        with patch.object(key_transition, "_add", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.recover()
        (case.directory / "recovery-request.json").unlink()
        with self.assertRaisesRegex(ValueError, "original recovery request"):
            self.recover()

    def test_explicit_recovery_defers_optional_and_preserves_it_on_replay(self):
        case = self.case
        os.environ["CHRONICLE_OPTIONAL_REPOSITORY"] = ""
        with self.assertRaises(ValueError):
            self.recover()
        result = self.recover("recover-required")
        self.assertEqual(self.recover("recover-required"), result)
        self.assertEqual(result[0]["entries"][case.optional], case.old["entries"][case.optional])
        self.assertEqual(len(fixture.Vault.stores[case.optional].keys), 2)
        self.assertTrue(case.pending.is_file())
        self.assertEqual(len(case.repo.snapshots()), 2)

    def test_later_optional_only_resume_requires_the_approved_primary_pair(self):
        case = self.case
        os.environ["CHRONICLE_OPTIONAL_REPOSITORY"] = ""
        case.old, _ = self.recover("recover-required")
        case.directory = case.root / ("a" * 32)
        case.directory.mkdir(mode=0o700)
        write_json(case.setup, case.old)
        os.environ["CHRONICLE_OPTIONAL_REPOSITORY"] = case.optional
        # Model an operator presenting the independently completed primary pair. This
        # coordinator never retires keys, including in the disposable transport.
        entry = case.old["entries"][case.required]
        pair = [{"id": entry["key1_id"], "current": False}, {"id": entry["key2_id"], "current": True}]
        with patch.object(case.repo, "keys", return_value=pair), patch.object(
                key_transition, "_add", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.recover("optional-only")
        with patch.object(key_transition, "_add") as add, self.assertRaisesRegex(ValueError, "membership"):
            self.recover("optional-only")
        add.assert_not_called()
        with patch.object(case.repo, "keys", return_value=pair):
            result = self.recover("optional-only")
            self.assertEqual(self.recover("optional-only"), result)
        expected = result[0]
        self.assertEqual(expected["entries"][case.required], entry)
        self.assertEqual(expected["entries"][case.optional]["key1_id"], case.keys[case.optional])
        self.assertEqual(expected["hashes"], case.old["hashes"])
        self.assertEqual(len(case.repo.snapshots()), 3)
        self.assertTrue(case.pending.exists())

    def test_retirement_requires_all_proofs_and_resumes_without_republishing(self):
        case = self.case
        proposed, approval = self.recover()
        inputs = dict(case.args, proposed_enrollment=proposed, approval=approval,
                      confirmed_saved=True, copies_verified=True, verified_locations=set(case.old["entries"]))

        def finish(**overrides):
            return key_recovery.retire_successor(case.repo, case.source, case.old, case.directory,
                                                 **{**inputs, **overrides})

        with self.assertRaises(ValueError):
            finish()
        write_json(case.setup, proposed)
        for changed in (dict(verified_locations={case.required}), dict(copies_verified=False),
                        dict(confirmed_saved=False), dict(approval={}), dict(mode="invalid")):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                finish(**changed)
        removed = []

        def run(repo, lock, supplied, key, *args):
            if args[:2] != ("key", "remove"):
                return case.restic(repo, lock, supplied, key, *args)
            path = str(repo.path)
            self.assertEqual(supplied, case.args["candidate"])
            self.assertEqual(key, case.keys[path])
            self.assertEqual(args[-1], case.old["entries"][path]["key1_id"])
            del repo.store.keys[args[-1]]
            removed.append(path)
            if len(removed) == 1:
                raise InterruptedError("lost retirement confirmation")
            return b""

        with patch.object(key_transition, "_run", side_effect=run):
            with self.assertRaises(InterruptedError):
                finish()
            self.assertEqual(finish(), proposed)
            self.assertEqual(finish(), proposed)
        self.assertEqual(removed, sorted(case.old["entries"]))
        self.assertEqual(len(case.repo.snapshots()), 2)

    def test_torn_request_allows_only_private_first_write_remnants(self):
        path = self.case.directory / '.recovery-request.json-ab_d1234'
        path.symlink_to(self.case.setup)
        with self.assertRaisesRegex(ValueError, 'empty directory'):
            self.recover()
        path.unlink()
        path.write_bytes(b'{')
        path.chmod(0o600)
        self.recover()
        self.assertEqual(len(self.case.repo.snapshots()), 2)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.state = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state)))
        self.journal = self.state / op.JOURNAL
        self.journal.parent.mkdir(mode=0o700)
        self.binding = {"project": 'study', "system": '123', "container": 'c'*64, "database": 'study', "keyring": 'ring',
                        "release": {'backup': 'backup'}}
        self.generation = {"system_identifier": '123', "database": 'study', "database_oid": 100, "timeline": 1,
                           "database_key": {'key_name': 'generation2'}, "server_key": {'key_name': 'wal1'}}
        self.proof = {"keyring_proof": dict(self.generation, sha256='d'*64), "bytes": 40,
                      "manifest_id": 'a'*64, "repository_id": 'b'*64}
        self.receipt = {"manifest_id": 'a'*64, "repository_id": 'b'*64}
        self.services = {'backend': 'e'*64, 'db-backup': 'f'*64}
        self.active = self.services.copy()
        self.status = 'running'
        self.health = 'healthy'
        self.started = False

        def mock(obj, name, **kwargs):
            return stack.enter_context(patch.object(obj, name, **kwargs))

        mock(op.db, 'config_json')
        self.binding_check = mock(op, '_binding', side_effect=lambda *_: (self.binding, self.status))
        self.file_probe = mock(op, 'run', return_value=subprocess.CompletedProcess([], 0))
        mock(op.setup, 'require_fresh_registration')
        self.lookup = mock(op.jobs, 'status', return_value=self.receipt)
        self.invoke = mock(op.setup, 'invoke', return_value=json.dumps(self.proof))
        self.key = mock(op, '_key_file', return_value=41)
        self.live = mock(op, '_live', side_effect=lambda *_, verified=False: (
            ('new', self.proof['keyring_proof']) if verified and self.started else ('original', self.generation)))
        self.services_probe = mock(op, '_services', side_effect=lambda *_: self.active.copy())
        mock(replacement_target, 'require_isolated')
        self.shutdown = mock(op, '_shutdown')
        self.docker = mock(op, '_docker', side_effect=self.engine)
        mock(op.db, 'verify_container', side_effect=lambda *_: self.status)
        self.start = mock(op.db, 'start_pinned', side_effect=self.start_postgres)
        self.consent = mock(op.jobs, '_job')

    def start_postgres(self, *_):
        self.status = 'running'
        self.started = True

    def engine(self, *args, **kwargs):
        if args[0] == 'inspect':
            if '.State.Health' in args[2]:
                self.assertEqual(set(args[3:]), {self.binding['container'], self.services['backend']})
                return 'running healthy\nrunning ' + self.health
            return 'original-start'
        if args[0] == 'run':
            return '9'*64
        if args[0] == 'stop':
            if args[-1] == self.binding['container']:
                self.assertEqual(args[2], '-1')
                self.assertFalse(self.active)
                self.status = 'exited'
            elif args[-1] in self.services.values():
                self.active.clear()
        if args[0] == 'start':
            self.consent.assert_called_with('consent-ready')
            name, = [key for key, value in self.services.items() if args[1] == value]
            self.active[name] = args[1]

    def recover(self):
        fd = common.acquire_operation_lock(self.state, key_recovery=True)
        try:
            main(['keys', 'restore-from-backup'])
        finally:
            common.release_operation_lock(fd)

    def test_requires_lock_and_missing_file(self):
        with self.assertRaisesRegex(ValueError, 'lock'):
            op.restore()
        self.file_probe.return_value.returncode = 1
        with self.assertRaisesRegex(ValueError, 'missing file'):
            self.recover()
        self.docker.assert_not_called()
        self.assertFalse(self.journal.exists())

    def test_mismatch_refused_before_fence(self):
        for change in ({"manifest_id": '1'*64}, {"repository_id": '2'*64}, {"bytes": False},
                       {"keyring_proof": dict(self.proof['keyring_proof'], timeline=2)}):
            with self.subTest(change=change):
                self.invoke.return_value = json.dumps(dict(self.proof, **change))
                with self.assertRaisesRegex(ValueError, 'generation2, wal1'):
                    self.recover()
                self.assertFalse(self.journal.exists())
                self.assertFalse(op.ingress.fence_path(self.state).exists())
                self.assertEqual(self.active, self.services)
                self.key.assert_not_called()
                self.assertEqual(self.docker.call_args.args[:2], ('volume', 'rm'))

    def test_resume_after_lost_stop_and_publish(self):
        self.shutdown.side_effect = OSError('reply lost')
        with self.assertRaisesRegex(ValueError, 'retry'):
            self.recover()
        self.assertEqual(self.status, 'exited')
        self.assertEqual(json.loads(self.journal.read_text())['phase'], 'stopping')
        self.assertTrue(op.ingress.fence_path(self.state).exists())
        with self.assertRaisesRegex(ValueError, 'keys restore'):
            common.acquire_operation_lock(self.state)
        self.shutdown.side_effect = None
        self.key.side_effect = OSError('reply lost')
        with self.assertRaisesRegex(ValueError, 'retry'):
            self.recover()
        self.start.assert_not_called()
        self.key.side_effect = None
        self.recover()
        self.lookup.assert_called_once_with(self.state, '123', 'study', key_only=True)
        self.invoke.assert_called_once()
        self.assertIn('keyring-stage', self.invoke.call_args.args)
        self.assertFalse(self.journal.exists())
        self.assertFalse(op.ingress.fence_path(self.state).exists())
        self.assertEqual(self.active, self.services)

    def test_restart_proof_and_consent_gate_service_resume(self):
        op.ingress.close_ingress(self.state)
        self.start.side_effect = None
        with self.assertRaisesRegex(ValueError, 'retry'):
            self.recover()
        self.assertFalse(self.active)
        self.consent.assert_not_called()
        self.start_postgres()
        self.consent.side_effect = ValueError('blocked')
        with self.assertRaisesRegex(ValueError, 'retry'):
            self.recover()
        self.assertFalse(self.active)
        self.consent.side_effect = None
        self.recover()
        self.assertEqual(self.active, self.services)
        self.assertTrue(op.ingress.fence_path(self.state).is_file())

    def test_unhealthy_service_keeps_fence_and_journal_until_ready(self):
        for health in ('unhealthy', ''):
            self.health = health
            with self.assertRaisesRegex(ValueError, 'retry'):
                self.recover()
            self.assertEqual(json.loads(self.journal.read_text())['phase'], 'resuming')
            self.assertTrue(op.ingress.fence_path(self.state).is_file())
        self.health = 'starting'
        with patch('time.sleep', side_effect=lambda _: setattr(self, 'health', 'healthy')) as wait:
            self.recover()
        wait.assert_called_once()
        self.assertFalse(self.journal.exists())
        self.assertFalse(op.ingress.fence_path(self.state).exists())

    def test_stale_closing_retry_leaves_ingress_and_services_untouched(self):
        original = self.live.side_effect
        with patch.object(op.ingress, 'close_ingress', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(ValueError, 'retry'):
                self.recover()
        saved = self.journal.read_bytes()
        self.assertEqual(json.loads(saved)['phase'], 'closing')
        for boot, generation in [('new', self.generation), ('original', dict(self.generation, timeline=2))]:
            with self.subTest(boot=boot):
                self.live.side_effect = [(boot, generation)]
                with self.assertRaisesRegex(ValueError, 'retry'):
                    self.recover()
                self.assertFalse(op.ingress.fence_path(self.state).exists())
                self.assertEqual(self.active, self.services)
                self.assertEqual(self.journal.read_bytes(), saved)
                self.shutdown.assert_not_called()
        self.live.side_effect = original
        self.recover()
        self.assertTrue(self.started)
        self.assertEqual(self.active, self.services)
        self.assertFalse(self.journal.exists())
        self.assertFalse(op.ingress.fence_path(self.state).exists())

    def test_changed_boot_or_binding_never_stops_postgres(self):
        self.live.side_effect = [('old', self.generation), ('old', self.generation), ('new', self.generation)]
        with self.assertRaisesRegex(ValueError, 'retry'):
            self.recover()
        self.binding['container'] = '8'*64
        with self.assertRaisesRegex(ValueError, 'retry'):
            self.recover()
        self.assertEqual(self.status, 'running')
        self.shutdown.assert_not_called()

    def test_file_helper_resumes_only_same_inode(self):
        root = self.state / 'ring'
        root.mkdir(mode=0o700)
        data = b'fixture'
        sha = hashlib.sha256(data).hexdigest()
        staged = root / ('.restore-' + sha)
        live = root / Path(op.KEYRING_FILE).name
        staged.write_bytes(data)
        staged.chmod(0o600)
        args = (sha, len(data), staged.stat().st_ino, 26)
        # Model the container UID without changing ownership on the developer's machine.
        real_stat = os.fstat
        def uid26(info):
            return os.stat_result((*info[:4], 26, *info[5:]))
        with patch.object(Path, 'lstat', return_value=uid26(root.lstat())), \
                patch.object(os, 'fstat', side_effect=lambda fd: uid26(real_stat(fd))):
            self.assertEqual(op._files('check', *args, directory=root), args[2])
            live.write_bytes(data)
            live.chmod(0o600)
            with self.assertRaises(ValueError):
                op._files('publish', *args, directory=root)
            self.assertNotEqual(live.stat().st_ino, args[2])
            live.unlink()
            live.symlink_to(staged)
            with self.assertRaises((OSError, ValueError)):
                op._files('publish', *args, directory=root)
            live.unlink()
            os.link(staged, live)
            for _ in range(2):
                self.assertEqual(op._files('publish', *args, directory=root), args[2])
            self.assertFalse(staged.exists())
            self.assertEqual(live.read_bytes(), data)


class PostgresProofTests(unittest.TestCase):
    def test_offline_optional_repository_still_counts_as_enrolled(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = Path(temporary.name)
        setup = state / '.chronicle-passwords/setup.json'
        setup.parent.mkdir(mode=0o700)
        write_json(setup, {'entries': {op.setup.REPOSITORY: {}, 'optional': {}}, 'hashes': ['a'*64, 'b'*64]})
        with patch.dict(os.environ, CHRONICLE_OPS_PROJECT='study'), patch.object(op.db, 'require_no_restore'), \
                patch.object(op.db, 'recorded', return_value='123'), patch.object(op.setup, 'fresh_restic_supported', return_value=True), \
                patch.object(op.db, 'postgres_container') as probe, self.assertRaisesRegex(ValueError, 'one enrolled'):
            op._binding(state, {'services': {'db-backup': {'environment': {}}}})
        probe.assert_not_called()

    def test_source_recovery_pins_both_images_to_the_same_checkout(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve() / 'selfhost'
        revision, tree = 'a' * 40, 'b' * 40
        labels = {'org.opencontainers.image.revision': revision, 'io.chronicle.source.inputs-tree': tree}
        postgres = 'chronicle-selfhost-postgres:source-' + revision[:16]
        backup = 'chronicle-selfhost-backup:source-' + revision[:16]
        images = {postgres: {'id': 'sha256:' + '1' * 64, 'labels': labels.copy()},
                  backup: {'id': 'sha256:' + '2' * 64, 'labels': labels.copy()}}
        services = {'postgres': {'image': postgres},
                    'db-backup': {'image': backup, 'environment': {'RELEASE_VERSION': 'development'}}}
        config = {'services': services}
        git = subprocess.CompletedProcess([], 0, stdout=revision + '\n' + tree)
        with patch.object(Path, 'cwd', return_value=root), patch.object(op.db, 'run', return_value=git), \
                patch.object(op.db, 'image_info', side_effect=images.__getitem__):
            release = op._release(config)
            self.assertEqual(release['backup'], images[backup]['id'])
            self.assertEqual(release['postgres'], images[postgres]['id'])
            for image in images.values():
                for label in labels:
                    with patch.dict(image['labels'], {label: 'c' * 40}), self.assertRaises(ValueError):
                        op._release(config)
            with patch.dict(services['db-backup']['environment'], RELEASE_VERSION='1.0'), self.assertRaises(ValueError):
                op._release(config)
            (root.parent / 'release-manifest.json').write_text('{}')
            with self.assertRaises(ValueError):
                op._release(config)

    def test_stopped_cluster_must_have_clean_shutdown_on_same_boot(self):
        binding = {'container': 'c'*64, 'system': '123'}
        state = subprocess.CompletedProcess([], 0, stdout='Database cluster state: shut down')
        with patch.object(op.db, 'verify_container', return_value='exited'), \
                patch.object(op.db, 'volume_identity', return_value='123'), \
                patch.object(op.db, 'volume_probe', return_value=state), \
                patch.object(op, '_docker', return_value='original 0 false'):
            op._shutdown(binding, {}, 'original')
            with self.assertRaises(ValueError):
                op._shutdown(binding, {}, 'changed')
            state.stdout = 'Database cluster state: in production'
            with self.assertRaises(ValueError):
                op._shutdown(binding, {}, 'original')

    def test_missing_file_probe_only_uses_cached_generation(self):
        query = op.generation_sql()
        self.assertNotIn('pg_read_binary_file', query)
        self.assertNotIn('pg_tde_verify_', query)
        verified = op.generation_sql(verify=True)
        for function in ('pg_tde_verify_key()', 'pg_tde_verify_server_key()', 'sha256(pg_read_binary_file('):
            self.assertIn(function, verified)
