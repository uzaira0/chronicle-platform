"""Run with python3 -I -B storage-key-transition.py. Only local disposable repositories are accepted."""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / '.work' / 'storage-key-transition'
SELFHOST = ROOT / 'selfhost'
sys.path[:0] = [str(SELFHOST), str(SELFHOST / 'backup-image')]

import consent_check
from chronicle_ops.receipts import write_json
from restic_set import Repository

import key_transition as kt
import key_head as head
import key_retire as retire

OLD, SECOND, CANDIDATE, OTHER = ('-'.join([s] * 6) for s in ('AAAA', 'BBBB', 'CCCC', 'DDDD'))
INPUTS = {'password2': SECOND, 'candidate': CANDIDATE}
DATA = b'this is synthetic study data\n'


def cli(repo, password, *args, data=None, extra=None):
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(write_fd, 'wb') as stream:
            stream.write((password + '\n').encode())
        command = repo.command(*args, password=f'/dev/fd/{read_fd}')
        fds = (read_fd,)
        if extra:
            command.extend(('--new-password-file', '/dev/stdin'))
            data = (extra + '\n').encode()
        return subprocess.check_output(command, input=data, pass_fds=fds, timeout=120, stderr=subprocess.PIPE,
                                       env={'PATH': os.environ['PATH'], 'TMPDIR': os.environ['TMPDIR'], 'TZ': 'UTC'})
    finally:
        os.close(read_fd)


def enroll(repo):
    cli(repo, OLD, 'init')
    cli(repo, OLD, 'key', 'add', '--host', 'chronicle', '--user', 'saved', extra=SECOND)
    second = json.loads(cli(repo, SECOND, 'key', 'list', '--json'))
    first_id, = [r['id'] for r in second if not r['current']]
    second_id, = [r['id'] for r in second if r['current']]
    identifier = json.loads(cli(repo, SECOND, '--key-hint', second_id, 'cat', 'config'))['id']
    snapshot = cli(repo, OLD, '--key-hint', first_id, 'backup', '--stdin', '--stdin-filename', 'synthetic',
                   '--tag', 'fixture', '--json', data=DATA)
    entry = {'repository_id': identifier, 'key1_id': first_id, 'key2_id': second_id}
    return entry, json.loads(snapshot.splitlines()[-1])['snapshot_id']


class Locations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        HERE.mkdir(mode=0o700, parents=True, exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=HERE)
        cls.addClassCleanup(work.cleanup)
        cls.base = Path(work.name)
        environment = patch.dict(os.environ, TMPDIR=str(cls.base))
        environment.start()
        cls.addClassCleanup(environment.stop)
        cls.originals = [enroll(Repository(cls.base / name)) for name in ('one', 'two')]

    def setUp(self):
        HERE.mkdir(mode=0o700, parents=True, exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=self.base)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.directory = self.root / ('a' * 32)
        self.directory.mkdir(mode=0o700)
        self.repos = [Repository(Path(shutil.copytree(self.base / name, self.root / name))) for name in ('one', 'two')]
        self.repo, self.other = self.repos
        self.entries = {str(repo.path): item[0].copy() for repo, item in zip(self.repos, self.originals)}
        self.enrollment = {'entries': self.entries, 'hashes': [kt.digest(OLD), kt.digest(SECOND)]}
        self.original = copy.deepcopy(self.enrollment)
        write_json(self.root / 'setup.json', self.original)
        write_json(self.root / 'head.json', {'authority': {'membership': self.entries}})
        self.receipt = self.directory / (self.entries[str(self.repo.path)]['repository_id'] + '.json')
        self.addCleanup(self.assert_unchanged)

    def assert_unchanged(self):
        self.assertEqual(self.original, self.enrollment)
        self.assertEqual(json.loads((self.root / 'setup.json').read_bytes()), self.original)
        expected = {'authority': {'membership': self.original['entries']}}
        self.assertEqual(json.loads((self.root / 'head.json').read_bytes()), expected)
        for path in self.root.rglob('*'):
            if path.is_file() and not path.is_symlink():
                raw = path.read_bytes()
                self.assertFalse(any(text.encode() in raw for text in (OLD, SECOND, CANDIDATE, OTHER)))

    def test_add_interrupt_and_resume_with_independent_ids(self):
        pending = self.other.path.with_name('offline')
        self.other.path.rename(pending)
        with self.assertRaises(FileNotFoundError):
            kt.prepare_location(self.other, self.enrollment, self.directory, **INPUTS)
        original = self.entries[str(self.repo.path)]
        args = self.repo, self.enrollment, self.directory
        intent = kt.prepare_location(*args, **INPUTS)
        self.assertEqual(intent['phase'], 'prepared')
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(ValueError, 'No installed'):
            kt.verify_location(*args, **INPUTS)
        add = kt._add

        def interruption(*call):
            add(*call)
            raise InterruptedError('after durable key add, before installed receipt')

        with self.repo.consent_lock(), patch.object(kt, '_add', side_effect=interruption), self.assertRaises(InterruptedError):
            kt.prove_location(*args, **INPUTS)
        self.assertEqual(json.loads(self.receipt.read_bytes()), intent)

        def installed(path, data):
            write_json(path, data)
            raise InterruptedError('after durable installed receipt')

        with patch.object(kt, '_add', side_effect=AssertionError('unexpected second add')):
            self.assertEqual(kt.prepare_location(*args, **INPUTS), intent)
            with patch.object(kt, 'write_json', side_effect=installed), self.assertRaises(InterruptedError):
                kt.prove_location(*args, **INPUTS)
            proposed = kt.verify_location(*args, **INPUTS)
            self.assertEqual(kt.prove_location(*args, **INPUTS), proposed)
        self.assertEqual(json.loads(self.receipt.read_bytes()), dict(intent, phase='installed', proposed=proposed))
        pending.rename(self.other.path)
        kt.prepare_location(self.other, self.enrollment, self.directory, **INPUTS)
        second = kt.prove_location(self.other, self.enrollment, self.directory, **INPUTS)
        self.assertNotEqual(proposed['key1_id'], second['key1_id'])
        for repo, (entry, snapshot), new in zip(self.repos, self.originals, (proposed, second)):
            self.assertEqual(new, dict(entry, key1_id=new['key1_id']))
            self.assertNotIn(new['key1_id'], entry.values())
            rows = json.loads(cli(repo, OLD, '--key-hint', entry['key1_id'], 'key', 'list', '--json'))
            self.assertEqual([r['id'] for r in rows if r['current']], [entry['key1_id']])
            self.assertEqual({r['id'] for r in rows}, {entry['key1_id'], entry['key2_id'], new['key1_id']})
            self.assertEqual(cli(repo, CANDIDATE, '--key-hint', new['key1_id'], 'dump', snapshot, '/synthetic'), DATA)
            current = json.loads(cli(repo, SECOND, '--key-hint', entry['key2_id'], 'snapshots', '--json'))
            self.assertEqual([s['id'] for s in current], [snapshot])
            # The normal consent path must still reject three keys, including this exact proposal.
            with patch.object(repo, 'keys', return_value=rows), \
                    patch.object(repo, 'identity', return_value=entry['repository_id']), \
                    self.assertRaisesRegex(ValueError, 'membership'):
                consent_check.check_member(repo, self.entries)
        self.assertEqual(original, self.originals[0][0])
        # Present a copy of the original pair after an installed receipt. No re-add is allowed.
        self.repo.path.rename(self.root / 'retained')
        shutil.copytree(self.base / 'one', self.repo.path)
        with patch.object(kt, '_add', side_effect=AssertionError('unexpected re-add')), \
                self.assertRaisesRegex(ValueError, 'replacement is missing'):
            kt.prove_location(*args, **INPUTS)

    def test_refuse_unrecognized_extra_even_with_candidate_password(self):
        args = self.repo, self.enrollment, self.directory
        intent = kt.prepare_location(*args, **INPUTS)
        cli(self.repo, SECOND, '--key-hint', intent['original']['key2_id'], 'key', 'add',
            '--host', 'chronicle', '--user', 'unrelated', extra=CANDIDATE)
        with patch.object(kt, '_add', side_effect=AssertionError('unexpected add')):
            for operation in (kt.prepare_location, kt.prove_location):
                with self.assertRaisesRegex(ValueError, 'unregistered'):
                    operation(*args, **INPUTS)
            foreign = self.directory.with_name('b' * 32)
            foreign.mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError, 'unregistered'):
                kt.prepare_location(self.repo, self.enrollment, foreign, **INPUTS)
            self.assertEqual(list(foreign.iterdir()), [])
        self.assertEqual(json.loads(self.receipt.read_bytes()), intent)

    def test_refuse_right_label_but_wrong_opening_password(self):
        args = self.repo, self.enrollment, self.directory
        intent = kt.prepare_location(*args, **INPUTS)
        cli(self.repo, SECOND, '--key-hint', intent['original']['key2_id'], 'key', 'add',
            '--host', 'chronicle', '--user', 'chronicle-' + intent['label'], extra=OTHER)
        with patch.object(kt, '_add', side_effect=AssertionError('unexpected add')), self.assertRaises(ValueError):
            kt.prove_location(*args, **INPUTS)
        self.assertEqual(json.loads(self.receipt.read_bytes()), intent)

    def test_foreign_repository_wrong_slot_and_changed_candidate(self):
        original = self.entries[str(self.repo.path)]
        args = self.repo, self.enrollment, self.directory
        with patch.dict(original, repository_id='f'*64), self.assertRaisesRegex(ValueError, 'repository changed'):
            kt.prepare_location(*args, **INPUTS)
        with patch.dict(original, key1_id=original['key2_id'], key2_id=original['key1_id']), \
                self.assertRaisesRegex(ValueError, 'unexpected key'):
            kt.prepare_location(*args, **INPUTS)
        self.assertFalse(self.receipt.exists())
        with kt._locked(self.repo), self.assertRaises(BlockingIOError):
            kt.prepare_location(*args, **INPUTS)
        with self.assertRaisesRegex(ValueError, 'Prepare this location'):
            kt.prove_location(*args, **INPUTS)
        intent = kt.prepare_location(*args, **INPUTS)
        with patch.object(kt, '_run', side_effect=AssertionError('unexpected process')):
            for inputs in (dict(INPUTS, password2=OLD), dict(INPUTS, candidate=OLD), dict(INPUTS, candidate=SECOND),
                           dict(INPUTS, candidate=OTHER), dict(INPUTS, password2=OTHER)):
                with self.assertRaises(ValueError):
                    kt.prove_location(*args, **inputs)
            with patch.dict(self.enrollment, signing_key_id='changed'), self.assertRaisesRegex(ValueError, 'same transaction'):
                kt.prove_location(*args, **INPUTS)
            self.assertEqual(json.loads(self.receipt.read_bytes()), intent)
            write_json(self.receipt, dict(intent, phase='retired'))
            with self.assertRaises(ValueError):
                kt.prove_location(*args, **INPUTS)
            self.receipt.chmod(0o644)
            with self.assertRaises(ValueError):
                kt.prove_location(*args, **INPUTS)


def only_disposable_restic(event, args):
    if event != 'subprocess.Popen':
        return
    exe, argv, _, env = args
    if (exe != 'restic' or not Path(argv[argv.index('-r')+1]).resolve().is_relative_to(HERE)
            or {'passwd', 'remove', 'rm', 'forget', 'prune'} & set(argv)
            or any(p in str((argv, env)) for p in (SECOND, CANDIDATE, OLD, OTHER))):
        raise RuntimeError('Only a disposable local Restic operation is allowed')


PERMITTED = None
REMOVED = []


def disposable_only(event, args):
    if event != 'subprocess.Popen':
        return
    _, argv, _, env = args
    if not Path(argv[argv.index('-r') + 1]).resolve().is_relative_to(HERE):
        raise RuntimeError('This test accepts only its own synthetic repository.')
    if 'remove' in argv:
        if not PERMITTED or argv != PERMITTED or REMOVED or any(p in str((argv, env)) for p in INPUTS.values()):
            raise RuntimeError('Unexpected removal or credential source.')
        REMOVED.append(True)
        return
    only_disposable_restic(event, args)


class Retirement(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.directory = self.root / ('1'*32)
        self.authority = self.root / 'authority'
        self.directory.mkdir(mode=0o700)
        self.authority.mkdir(mode=0o700)
        self.primary = str(self.root / 'primary/restic')
        self.optional = str(self.root / 'optional/restic')
        for path in (self.primary, self.optional):
            Path(path).parent.mkdir(mode=0o700)
        self.setup = self.root / 'setup.json'
        env = patch.dict(os.environ, clear=True, PATH=os.environ['PATH'], HOME=str(self.root), TMPDIR=str(self.root),
                         TZ='UTC', RESTIC_REPOSITORY=self.primary,
                         CHRONICLE_CONSENT_AUTHORITY_DIR=str(self.authority),
                         CHRONICLE_CONSENT_SETUP_FILE=str(self.setup))
        env.start()
        self.addCleanup(env.stop)
        self.pending = self.authority / 'slot1-optional.json'
        self.hashes = list(map(kt.digest, (OLD, SECOND)))
        self.new_hashes = [kt.digest(CANDIDATE), self.hashes[1]]
        self.source = {'system_identifier': '203', 'timeline': 1, 'database': 'fixture'}

    def enrollment(self, entries):
        return {'entries': entries, 'hashes': self.hashes, 'locations': {p: str(Path(p).parent) for p in entries}}

    def committed(self, old, new, mode='all', optional_hash=None):
        # Model only the already-verified approval supplied by the head coordinator.
        authority = {'membership': old['entries'], 'required': self.primary, **self.source}
        original = {'authority': authority, 'snapshot': '1'*64, 'digest': '2'*64, 'signing': '3'*64}
        parent = {'type': 'chronicle-key1-parent-v1', 'nonce': self.directory.name, 'mode': mode,
                  'source': self.source, 'original_sha256': head._sha(old), 'candidate_sha256': self.new_hashes[0],
                  'optional_sha256': optional_hash, 'pin': original}
        intent = head._intent(self.directory.name, mode, original, old, new, optional_hash)
        current = dict(original, authority=dict(authority, membership=new['entries']), snapshot='4'*64, digest='5'*64)
        approval = {'snapshot': current['snapshot'], 'digest': current['digest'], 'intent_sha256': consent_check.digest(intent)}
        write_json(self.directory / 'consent-parent.json', parent)
        write_json(self.directory / 'consent-change.json', intent)
        write_json(self.directory / 'consent-committed.json', approval)
        write_json(consent_check.pin_path(), current)
        write_json(self.setup, new)
        return approval

    def test_real_removal_interrupt_and_exact_retry(self):
        global PERMITTED
        repo = Repository(self.primary)
        old, snapshot = enroll(repo)
        original = self.enrollment({self.primary: old})
        args = repo, original, self.directory
        kt.prepare_location(*args, **INPUTS)
        new = kt.prove_location(*args, **INPUTS)
        proposed = dict(original, hashes=self.new_hashes, entries={self.primary: new})
        approval = self.committed(original, proposed)
        receipt = self.directory / (old['repository_id'] + '.json')
        installed = head._read(receipt)
        accepted = dict(INPUTS, proposed_enrollment=proposed, approval=approval,
                        confirmed_saved=True, copies_verified=True, backup_verified=True)
        PERMITTED = repo.command('--key-hint', new['key1_id'], 'key', 'remove', old['key1_id'], password='/dev/stdin')
        before = self.setup.read_bytes(), consent_check.pin_path().read_bytes()

        def perform(**changes):
            return retire.retire_location(*args, **dict(accepted, **changes))

        with patch.object(kt, '_run', side_effect=AssertionError('unexpected repository access')):
            for field in ('confirmed_saved', 'copies_verified', 'backup_verified'):
                for invalid in (False, 1):
                    with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'Confirm file'):
                        perform(**{field: invalid})
            for wrong in ({'approval': dict(approval, snapshot='9'*64)}, {'candidate': OTHER},
                          {'password2': OLD}, {'proposed_enrollment': original}):
                with self.assertRaises(ValueError):
                    perform(**wrong)
            write_json(self.setup, original)
            with self.assertRaisesRegex(ValueError, 'enrollment switch'):
                perform()
            write_json(self.setup, proposed)
            publishing = self.authority / 'publishing.json'
            write_json(publishing, {})
            with self.assertRaises(ValueError):
                perform()
            publishing.unlink()
            write_json(receipt, dict(installed, proposed=dict(new, key1_id='0'*64)))
            with self.assertRaisesRegex(ValueError, 'exact installed'):
                perform()
            write_json(receipt, installed)
        # Simulate a different, unapproved third entry. Neither survivor may be removed.
        ids = {old['key1_id']: {}, old['key2_id']: {}, '0'*64: {'userName': 'unrelated'}}
        with patch.object(kt, '_keys', return_value=ids), self.assertRaisesRegex(ValueError, 'unregistered'):
            perform()
        actual = kt._run
        stage = 'new-login'

        def interrupt(member, lock, password, hint, *command, **kwargs):
            if stage == 'new-login' and hint == new['key1_id']:
                raise ValueError('new login unavailable')
            if command[:2] != ('key', 'remove'):
                return actual(member, lock, password, hint, *command, **kwargs)
            self.assertEqual(head._read(receipt)['phase'], 'retiring')
            self.assertEqual(hint, new['key1_id'])
            if stage == 'before':
                raise InterruptedError('before removal')
            actual(member, lock, password, hint, *command, **kwargs)
            raise InterruptedError('after removal, before marking retired')

        with patch.object(kt, '_run', side_effect=interrupt):
            with self.assertRaisesRegex(ValueError, 'new login'):
                perform()
            self.assertEqual(head._read(receipt), installed)
            stage = 'before'
            with self.assertRaises(InterruptedError):
                perform()
            self.assertEqual(head._read(receipt), dict(installed, phase='retiring'))
            self.assertEqual(REMOVED, [])
            self.assertEqual(cli(repo, OLD, 'dump', snapshot, '/synthetic'), DATA)
            stage = 'after'
            with self.assertRaises(InterruptedError):
                perform()
        self.assertEqual(head._read(receipt), dict(installed, phase='retiring'))
        self.assertEqual(REMOVED, [True])
        self.assertEqual(perform(), new)
        self.assertEqual(head._read(receipt), dict(installed, phase='retired'))
        self.assertEqual(perform(), new)
        self.assertEqual(REMOVED, [True])
        self.assertEqual(before, (self.setup.read_bytes(), consent_check.pin_path().read_bytes()))
        for password, key in ((SECOND, new['key2_id']), (CANDIDATE, new['key1_id'])):
            self.assertEqual(cli(repo, password, '--key-hint', key, 'dump', snapshot, '/synthetic'), DATA)
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            cli(repo, OLD, 'key', 'list', '--json')
        self.assertEqual(failure.exception.returncode, 12)
        for path in self.root.rglob('*'):
            if path.is_file():
                data = path.read_bytes()
                self.assertFalse(any(p.encode() in data for p in (OLD, SECOND, CANDIDATE)))

    def test_optional_approval_cannot_authorize_a_different_location(self):
        first = {'repository_id': 'a'*64, 'key1_id': 'b'*64, 'key2_id': 'c'*64}
        second = {'repository_id': 'd'*64, 'key1_id': 'e'*64, 'key2_id': 'f'*64}
        old = self.enrollment({self.primary: first, self.optional: second})
        updated = dict(old, hashes=self.new_hashes, entries={self.primary: dict(first, key1_id='0'*64),
                                                            self.optional: second})
        approval = self.committed(old, updated, 'recover-required')
        pending = dict(approval, type='chronicle-key1-optional-v1', nonce=self.directory.name, original=old,
                       proposed_sha256=head._sha(updated), path=self.optional, source=self.source)
        write_json(self.pending, pending)

        def check(location):
            binding = {'location': location, 'candidate_sha256': self.new_hashes[0]}
            return retire._approved(self.directory, binding, old, updated, approval)

        self.assertEqual(check(self.primary), updated['entries'][self.primary])
        with self.assertRaises(ValueError):
            check(self.optional)
        self.directory = self.root / ('2'*32)
        self.directory.mkdir(mode=0o700)
        os.environ['CHRONICLE_OPTIONAL_REPOSITORY'] = self.optional
        previous = updated
        updated = dict(previous, entries={**previous['entries'], self.optional: dict(second, key1_id='7'*64)})
        approval = self.committed(previous, updated, 'optional-only', head._sha(pending))
        self.assertEqual(check(self.optional), updated['entries'][self.optional])
        with self.assertRaises(ValueError):
            check(self.primary)
        write_json(self.pending, dict(pending, nonce='9'*32))
        with self.assertRaises(ValueError):
            check(self.optional)


if __name__ == '__main__':
    os.umask(0o077)
    HERE.mkdir(mode=0o700, parents=True, exist_ok=True)
    sys.addaudithook(disposable_only)
    unittest.main(verbosity=2)
