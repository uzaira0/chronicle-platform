"""Real disposable Restic recovery. Delivery, root-owned copies and PostgreSQL backup proofs are simulated."""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

HERE = Path(__file__).resolve()
WORK = HERE.parents[2] / '.work/storage-key-recovery'
spec = importlib.util.spec_from_file_location('transition_fixture', HERE.with_name('storage-key-transition.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)

import consent_check as consent
import key_head
import key_recovery
import key_retire
import key_transition
from chronicle_ops.backup_setup import initial_receipt_bundle
from chronicle_ops.receipts import write_json, write_text
from restic_set import Repository

ACTIVE = None


def disposable_only(event, args):
    if event != 'subprocess.Popen':
        return
    exe, argv, _, env = args
    if ACTIVE is None or any(p in str((argv, env)) for p in (fixture.OLD, fixture.SECOND, fixture.CANDIDATE)):
        raise RuntimeError('Unexpected process or secret transport')
    if exe == 'openssl' and argv in (['openssl', 'genpkey', '-algorithm', 'ED25519', '-outform', 'DER'],
                                     ['openssl', 'pkey', '-inform', 'DER', '-pubout', '-outform', 'DER']):
        return
    if (exe != 'restic' or argv[:3] != ['restic', '--no-cache', '-r'] or argv[3] not in ACTIVE.online
            or not Path(argv[3]).resolve().is_relative_to(ACTIVE.root)
            or {'passwd', 'rm', 'forget', 'prune'} & set(argv)):
        raise RuntimeError('Only the registered local test repositories may be opened')
    if 'remove' in argv:
        if argv != ACTIVE.allowed_removals.pop(argv[3], None) or argv[3] in ACTIVE.removed:
            raise RuntimeError('Unexpected or repeated retirement')
        ACTIVE.removed.add(argv[3])


class Supplied(Repository):
    """Give the existing repository commands a fresh anonymous pipe for the synthetic saved slot 2."""
    hints: ClassVar[dict[str, str]] = {}

    def run(self, *args, data=None, password=None):
        if password is not None:
            raise AssertionError('Unexpected password source')
        reader, writer = os.pipe()
        held = self._consent_fds
        try:
            with os.fdopen(writer, 'wb') as stream:
                stream.write((fixture.SECOND + '\n').encode())
            self._consent_fds = (*held, reader)
            return super().run('--key-hint', self.hints[str(self.path)], *args, data=data,
                               password=f'/dev/fd/{reader}')
        finally:
            self._consent_fds = held
            os.close(reader)


class Recovery(unittest.TestCase):
    def setUp(self):
        for module in (key_head, key_recovery, key_retire, key_transition):
            expected = fixture.SELFHOST / 'backup-image' / (module.__name__ + '.py')
            self.assertEqual(Path(module.__file__).resolve(), expected.resolve())
        WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.assertEqual(WORK.resolve(strict=True), WORK)
        work = tempfile.TemporaryDirectory(dir=WORK)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.required = str(self.root / 'primary/restic')
        self.optional = str(self.root / 'secondary/restic')
        self.authority = self.root / 'authority'
        self.setup = self.root / 'setup.json'
        self.bundle = self.root / 'signing.json'
        self.cache = self.root / 'backup-password-1'
        self.pending = self.authority / 'slot1-optional.json'
        self.pin = self.authority / 'head.json'
        self.online = {self.required, self.optional}
        self.removed, self.allowed_removals = set(), {}
        for path in (self.authority, Path(self.required).parent, Path(self.optional).parent):
            path.mkdir(mode=0o700)
        settings = {'PATH': os.environ['PATH'], 'TMPDIR': str(self.root), 'HOME': str(self.root), 'TZ': 'UTC',
                    'RESTIC_REPOSITORY': self.required, 'CHRONICLE_OPTIONAL_REPOSITORY': self.optional,
                    'RESTIC_PASSWORD_FILE': str(self.cache), 'BACKUP_DIR': str(Path(self.required).parent),
                    'CHRONICLE_CONSENT_AUTHORITY_DIR': str(self.authority),
                    'CHRONICLE_CONSENT_SETUP_FILE': str(self.setup),
                    'CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE': str(self.bundle)}
        for context in (patch.dict(os.environ, settings, clear=True), patch.object(tempfile, 'tempdir', str(self.root)),
                        patch.object(sys.modules[__name__], 'ACTIVE', self)):
            context.start()
            self.addCleanup(context.stop)
        self.source = {'system_identifier': '204', 'timeline': 1, 'database': 'synthetic'}
        enrolled = {path: fixture.enroll(Repository(path)) for path in (self.required, self.optional)}
        self.original = {path: item[0] for path, item in enrolled.items()}
        self.snapshots = {path: item[1] for path, item in enrolled.items()}
        Supplied.hints = {p: entry['key2_id'] for p, entry in self.original.items()}
        key_id = '00000000-0000-4000-8000-000000000204'
        write_json(self.bundle, initial_receipt_bundle(key_id))
        self.initial = {'entries': self.original, 'hashes': list(map(key_transition.digest, (fixture.OLD, fixture.SECOND))),
                        'signing_key_id': key_id, 'signing_sha256': hashlib.sha256(self.bundle.read_bytes()).hexdigest(),
                        'locations': {p: str(Path(p).parent) for p in enrolled}, 'date': '2026-12-15'}
        write_json(self.setup, self.initial)
        write_text(self.cache, fixture.OLD)
        repo = Repository(self.required)
        event = [1, 'DECISION', 'decision', 'study', 'participant', json.dumps({'signature_sha256': 'a'*64})]
        record = [1, consent.GENESIS, json.dumps(event)]
        history = {'repository': repo.identity(), 'chain': 'fixture', 'head': [1, consent.digest(record)],
                   'records': [record]}
        with repo.consent_lock():
            consent.commit_head(repo, consent.authority(repo, self.source), history)
        self.cache.unlink()  # Model a lost service copy. The old password remains test input only.
        self.first_pin = key_head._read(self.pin)
        self.history = consent.load_head(Supplied(self.required), self.first_pin['authority'], self.first_pin)

    def recover(self, mode, changed, nonce):
        directory = self.root / (nonce*32)
        directory.mkdir(mode=0o700)
        old = key_head._read(self.setup)
        original_pin = key_head._read(self.pin)
        request = dict(fixture.INPUTS, mode=mode)

        def prove():
            return key_recovery.prove_successor(Supplied(self.required), self.source, old, directory, **request)

        if mode == 'all':
            with patch.object(consent, 'publish_pin', side_effect=InterruptedError), self.assertRaises(InterruptedError):
                prove()
            self.assertEqual(key_head._read(self.pin), original_pin)
            self.assertTrue((self.authority / 'publishing.json').is_file())
        new, approval = prove()
        self.assertEqual(key_head._read(self.setup), old)
        self.assertEqual(new['locations'], self.initial['locations'])
        self.assertEqual(new['hashes'], [key_transition.digest(fixture.CANDIDATE), self.initial['hashes'][1]])
        self.assertEqual({p for p in self.original if old['entries'][p] != new['entries'][p]}, changed)
        self.assertFalse((self.authority / 'publishing.json').exists())
        saved_pin = key_head._read(self.pin)
        self.assertNotEqual(saved_pin['snapshot'], original_pin['snapshot'])
        self.assertEqual(saved_pin['snapshot'], approval['snapshot'])
        self.assertEqual(saved_pin['authority']['membership'], new['entries'])

        # The outer UI and root copy handoff are simulated. This test really switches the private
        # mounted enrollment and cache and proves a fresh encrypted file, not a PostgreSQL restore.
        claims = dict(request, proposed_enrollment=new, approval=approval, confirmed_saved=True,
                      copies_verified=True, verified_locations=set(changed))

        def retire(**overrides):
            return key_recovery.retire_successor(Repository(self.required), self.source, old, directory,
                                                 **dict(claims, **overrides))

        with self.assertRaisesRegex(ValueError, 'setup changed'):
            retire()
        write_json(self.setup, new)
        write_text(self.cache, fixture.CANDIDATE)
        for blocked in ({'confirmed_saved': False}, {'copies_verified': False}, {'verified_locations': set()},
                        {'verified_locations': changed | {'/unregistered'}}, {'approval': dict(approval, digest='0'*64)}):
            with self.assertRaisesRegex(ValueError, 'verify the original request'):
                retire(**blocked)
        for path in sorted(changed):
            entry = new['entries'][path]
            member = Repository(path)
            rows = member.keys()
            self.assertEqual([row['id'] for row in rows if row['current']], [entry['key1_id']])
            self.assertEqual({row['id'] for row in rows},
                             {entry['key1_id'], entry['key2_id'], self.original[path]['key1_id']})
            snapshot = member.backup('proof', 'test-replacement', '--stdin', data=fixture.DATA)
            self.assertEqual(member.run('dump', snapshot, '/proof'), fixture.DATA)
            self.assertEqual(fixture.cli(member, fixture.SECOND, '--key-hint', entry['key2_id'],
                                         'dump', snapshot, '/proof'), fixture.DATA)
            self.allowed_removals[path] = member.command('--key-hint', entry['key1_id'], 'key', 'remove',
                                                          self.original[path]['key1_id'], password='/dev/stdin')
        actual = key_transition._run
        last = max(changed)

        def interrupt(member, lock, password, hint, *command, **kwargs):
            result = actual(member, lock, password, hint, *command, **kwargs)
            if command[:2] == ('key', 'remove') and str(member.path) == last:
                raise InterruptedError('after the final old key is removed and before recording retirement')
            return result

        with patch.object(key_transition, '_run', side_effect=interrupt), self.assertRaises(InterruptedError):
            retire()
        for path in changed:
            receipt = directory / (self.original[path]['repository_id'] + '.json')
            self.assertEqual(key_head._read(receipt)['phase'], 'retiring' if path == last else 'retired')
        self.assertFalse(self.allowed_removals)
        self.assertEqual(retire(), new)
        self.assertEqual(key_head._read(self.setup), new)
        self.assertEqual(key_head._read(self.pin), saved_pin)
        for path in changed:
            receipt = directory / (self.original[path]['repository_id'] + '.json')
            self.assertEqual(key_head._read(receipt)['phase'], 'retired')
            member = Repository(path)
            with self.assertRaises(subprocess.CalledProcessError) as failed:
                fixture.cli(member, fixture.OLD, 'key', 'list', '--json')
            self.assertEqual(failed.exception.returncode, 12)
            for password, key in ((fixture.CANDIDATE, 'key1_id'), (fixture.SECOND, 'key2_id')):
                self.assertEqual(fixture.cli(member, password, '--key-hint', new['entries'][path][key],
                                             'dump', self.snapshots[path], '/synthetic'), fixture.DATA)
        return new

    def completed(self, new, count):
        self.assertEqual(self.removed, set(self.original))
        repo = Repository(self.required)
        binding = consent.authority(repo, self.source)
        self.assertEqual(binding['membership'], new['entries'])
        history = consent.load_head(repo, binding, key_head._read(self.pin))
        self.assertEqual(history, dict(self.history, authority=binding))
        heads = [s for s in repo.snapshots() if 'required-head' in (s.get('tags') or [])]
        self.assertEqual(len(heads), count)
        for path in self.root.rglob('*'):
            if path.is_file() and path != self.cache:
                data = path.read_bytes()
                self.assertFalse(any(p.encode() in data for p in (fixture.OLD, fixture.SECOND, fixture.CANDIDATE)))

    def test_both_locations_resume_after_setup_switch_and_second_retirement(self):
        self.completed(self.recover('all', {self.required, self.optional}, '1'), 2)
        self.assertFalse(self.pending.exists())

    def test_disconnected_optional_requires_its_own_successor(self):
        offline = self.root / 'offline'
        Path(self.optional).parent.rename(offline)
        self.online.remove(self.optional)
        del os.environ['CHRONICLE_OPTIONAL_REPOSITORY']
        intermediate = self.recover('recover-required', {self.required}, '2')
        self.assertEqual(self.removed, {self.required})
        self.assertEqual(intermediate['entries'][self.optional], self.original[self.optional])
        pending = key_head._read(self.pending)
        self.assertEqual(pending['original'], self.initial)
        offline.rename(Path(self.optional).parent)
        self.online.add(self.optional)
        os.environ['CHRONICLE_OPTIONAL_REPOSITORY'] = self.optional
        self.assertEqual(fixture.cli(Repository(self.optional), fixture.OLD, 'dump',
                                     self.snapshots[self.optional], '/synthetic'), fixture.DATA)
        new = self.recover('optional-only', {self.optional}, '3')
        self.assertEqual(new['entries'][self.required], intermediate['entries'][self.required])
        self.completed(new, 3)


if __name__ == '__main__':
    os.umask(0o077)
    sys.addaudithook(disposable_only)
    unittest.main(verbosity=2)
