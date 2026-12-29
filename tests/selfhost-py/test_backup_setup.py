"""Password UI with Docker Compose replaced at the process boundary."""
import hashlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))

from chronicle_ops import backup_setup as setup
from chronicle_ops.envfile import read_env, value


class PasswordTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name).resolve() / 'selfhost'
        self.state.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.state)
        self.directory = self.state / '.chronicle-passwords'
        (self.state / '.chronicle-database').mkdir(mode=0o700)
        setup.write_text(self.state / '.chronicle-database/system-id', setup.FRESH)
        Path('.env').write_text('COMPOSE_FILE=docker-compose.yml:overlays/backups.yml\nCHRONICLE_BACKUP_ENGINE=\n')
        self.keys = {'repository_id': 'a'*64, 'key1_id': 'b'*64, 'key2_id': 'c'*64}
        self.answers = ['-'.join(['ABCD']*6), '-'.join(['WXYZ']*6)]
        self.live = {'repository_id': 'a'*64, 'key_ids': ['b'*64, 'c'*64], 'manifest_id': 'd'*64,
                         'password_hash_prefix': setup.digest(self.answers[0])[:5]}
        self.proof = {'repository_id': 'a'*64, 'manifest_id': 'd'*64, 'restored': True}
        self.calls = []
        for context in (patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state), NO_COLOR='1'),
                        patch.object(setup, 'fresh_restic_supported', return_value=True),
                        patch('chronicle_ops.storage_move.run', return_value=subprocess.CompletedProcess([], 0, '[true]', '')),
                        patch.object(setup, 'compose', side_effect=self.compose)):
            context.start()
            self.addCleanup(context.stop)

    def test_fresh_legacy_install_keeps_working_backups(self):
        before = Path('.env').read_bytes()
        with patch.object(setup, 'fresh_restic_supported', return_value=False), self.assertRaisesRegex(
                ValueError, 'new database'):
            self.enroll()
        self.assertEqual(self.calls, [])
        self.assertFalse(self.directory.exists())
        self.assertEqual(Path('.env').read_bytes(), before)

    def compose(self, *args, **kwargs):
        self.calls.append((args, kwargs['input']))
        self.assertFalse(any(password in str(args) for password in self.answers))
        if args[-1] == '--install-backup-password':
            self.assertEqual(kwargs['input'], self.answers[0] + '\n')
            reply = None
        elif args[-1] == 'secrets-init':
            reply = None
        elif args[-2:] == ('init', '-'):
            self.assertEqual(kwargs['input'], self.answers[1] + '\n')
            reply = {setup.REPOSITORY: self.keys}
            if 'overlays/restic-copy.yml' in args and hasattr(self, 'copy_keys'):
                reply[setup.COPY] = self.copy_keys
        elif args[-1] in ('status', 'integrity'):
            reply = {**self.live}
            if args[-1] == 'integrity':
                reply['integrity'] = True
            marker = self.state / 'backups/.chronicle-restic-verified.json'
            reply['receipt'] = json.loads(marker.read_text()) if marker.is_file() else None
            if 'RESTIC_REPOSITORY=' + setup.COPY in args:
                reply.update(repository_id=self.copy_keys['repository_id'],
                             key_ids=[self.copy_keys['key1_id'], self.copy_keys['key2_id']])
        elif args[-1] == 'keyring-check':
            reply = None
        else:
            self.assertIn('RESTIC_PASSWORD_FILE=/dev/stdin', args)
            self.assertEqual(args[-2:], ('verify', 'd'*64))
            reply = {**self.proof}
            if 'RESTIC_REPOSITORY=' + setup.COPY in args:
                reply.update(repository_id=self.copy_keys['repository_id'])
        return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

    def enroll(self):
        with patch.object(setup, 'save_files', return_value=self.answers), redirect_stdout(io.StringIO()):
            setup.setup(read_env('.env'), self.state, self.directory)

    def recovery_fixture(self, mirror=True):
        for context in (patch.dict(os.environ, CHRONICLE_OPS_PROJECT='fixture'),
                        patch.object(setup, 'check_storage'), patch.object(setup, 'check_optional'),
                        patch.object(setup, 'getpass', return_value=self.answers[0]),
                        patch.object(setup.ui, 'show')):
            context.start()
            self.addCleanup(context.stop)
        self.directory.mkdir(mode=0o700)
        self.mirror = self.state / 'disk/.chronicle-passwords'
        self.mirror.mkdir(mode=0o700, parents=True)
        data = self.state / 'disk/postgres'
        data.mkdir()
        self.entries = {setup.REPOSITORY: self.keys,
                        setup.COPY: dict(repository_id='d'*64, key1_id='e'*64, key2_id='f'*64)}
        self.journal = self.directory / 'restore-1.json'
        setup.write_json(self.directory / 'setup.json',
                         dict(hashes=list(map(setup.digest, self.answers)), entries=self.entries,
                              locations={setup.REPOSITORY: str(self.state / 'backups'),
                                         setup.COPY: str(self.state / 'copy')}))
        setup.write_text(self.state / '.chronicle-database/system-id', '123')
        self.head = self.state / '.chronicle-consent/head.json'
        self.head.parent.mkdir(mode=0o700)
        setup.write_json(self.head, dict(authority=dict(required=setup.REPOSITORY, system_identifier='123',
                                                       membership=self.entries)))
        Path('.env').write_text('COMPOSE_FILE=docker-compose.yml:overlays/backups.yml:overlays/restic.yml:'
                                'overlays/restic-consent.yml:overlays/restic-copy.yml\nCHRONICLE_BACKUP_ENGINE=restic\n'
                                'CHRONICLE_CONSENT_AUTHORITY_DIR=.chronicle-consent\n'
                                'CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=.chronicle-receipts/signing.json\n'
                                f'CHRONICLE_OPTIONAL_BACKUP_DIR={self.state}/copy\n'
                                + (f'CHRONICLE_DATA_DIR={data}\n' if mirror else ''))
        self.fault = None
        self.installs = []
        self.snapshots = {repo: [] for repo in self.entries}
        self.snapshot_checks = []

        def recovery_compose(*args, **kwargs):
            self.assertTrue(all(answer not in str(args) for answer in self.answers))
            self.assertNotEqual(kwargs['input'], self.answers[1] + '\n')
            if '--restore-backup-password' in args:
                if args[-1] == '--check':
                    self.assertFalse(self.journal.exists())
                    self.assertEqual(kwargs['input'], self.answers[0] + '\n')
                    return subprocess.CompletedProcess(args, int(self.fault == 'conflict'), '')
                self.assertEqual(args[-3:-1], ('secrets-init', '--restore-backup-password'))
                self.assertEqual(kwargs['input'], self.answers[0] + '\n')
                self.assertEqual(any('/mirror-password:' in a for a in args), mirror)
                self.installs.append(args[-1])
                if self.fault == 'interrupted':
                    raise InterruptedError('interrupted')
                if self.fault == 'source-loss':
                    for target in (self.directory, self.mirror):
                        copy = target / 'backup-password-1'
                        if not copy.exists():
                            setup.write_text(copy, self.answers[0])
                return subprocess.CompletedProcess(args, 0, '')
            repo = args[args.index('--repo') + 1]
            supplied = args[args.index('--password-file') + 1] == '/dev/stdin'
            self.assertEqual(kwargs['input'], self.answers[0] + '\n' if supplied else None)
            self.calls.append((repo, supplied))
            chosen = self.entries[repo]
            fault = self.fault if repo == setup.COPY else None
            if fault == 'offline' or (fault == 'cache' and not supplied):
                return subprocess.CompletedProcess(args, 1, '')
            if args[-2:] == ('cat', 'config'):
                reply = dict(id='0'*64 if fault == 'repository' else chosen['repository_id'])
            elif args[-2:] == ('snapshots', '--json'):
                self.snapshot_checks.append((repo, supplied))
                reply = self.snapshots[repo]
            else:
                self.assertEqual(args[-3:], ('key', 'list', '--json'))
                if fault == 'source-loss' and not supplied:
                    (self.mirror / 'backup-password-1').unlink()
                reply = [dict(id=chosen['key1_id'], current=fault != 'wrong-slot'),
                         dict(id=chosen['key2_id'], current=fault == 'wrong-slot')]
                if fault == 'extra':
                    reply.append(dict(id='0'*64, current=False))
            return subprocess.CompletedProcess(args, 0, json.dumps(reply))

        setup.compose.side_effect = recovery_compose

    def pending_consent_fixture(self):
        self.recovery_fixture()
        self.head.unlink()
        self.bundle = self.state / '.chronicle-receipts/signing.json'
        self.bundle.parent.mkdir(mode=0o700)
        key_id = '00000000-0000-4000-8000-000000000001'
        setup.write_json(self.bundle, dict(generation=1, signingKeyId=key_id, retired=[]))
        record = self.directory / 'setup.json'
        setup.write_json(record, dict(json.loads(record.read_text()), signing_key_id=key_id,
                                      signing_sha256=hashlib.sha256(self.bundle.read_bytes()).hexdigest()))

    def test_repair_before_first_consent_publication_preserves_startup_identity(self):
        self.pending_consent_fixture()
        reservation = 'starting-' + 'a'*64 + ' ' + 'b'*64 + ' fixture_postgres_data_19'
        marker = self.state / '.chronicle-database/system-id'
        for identity in (setup.FRESH, reservation, reservation + ' ' + 'a'*12 + ' 123', '123'):
            with self.subTest(identity=identity):
                setup.write_text(marker, identity)
                self.snapshot_checks.clear()
                setup.restore_password(self.state, read_env('.env'))
                self.assertEqual(self.snapshot_checks, [(repo, supplied) for supplied in (True, False)
                                                        for repo in self.entries])
                self.assertEqual(marker.read_text(), identity)
                self.assertFalse(self.head.exists())
                self.assertFalse(self.journal.exists())

    def test_repair_refuses_lost_or_unprovable_first_consent_head(self):
        self.pending_consent_fixture()
        for repo in self.entries:
            with self.subTest(repo=repo), patch.dict(self.snapshots, {repo: [{'tags': ['required-head']}]}), \
                    self.assertRaisesRegex(ValueError, 'independent consent'):
                setup.restore_password(self.state, read_env('.env'))
        for name in ('initializing.json', 'publishing.json', 'head.json'):
            pending = self.head.with_name(name)
            setup.write_text(pending, '')
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'independent consent'):
                setup.restore_password(self.state, read_env('.env'))
            pending.unlink()
        setup.write_json(self.bundle, dict(json.loads(self.bundle.read_text()), generation=2))
        with self.assertRaisesRegex(ValueError, 'independent consent'):
            setup.restore_password(self.state, read_env('.env'))
        self.assertFalse(self.installs)
        self.assertFalse(self.journal.exists())

    def test_replacement_blocks_start_original_repair_and_other_disks(self):
        from chronicle_ops import database_identity as db
        self.recovery_fixture()
        setup.write_text(self.state / db.PASSWORD_REPLACEMENT, '{}')
        with self.assertRaisesRegex(ValueError, 'passwords replace 1'):
            db.require_no_restore(self.state)
        with self.assertRaisesRegex(ValueError, 'passwords replace 1'):
            setup.restore_password(self.state, read_env('.env'))
        setup.recovery_plan(self.state, read_env('.env'), replacing=True)
        setup.write_text(self.journal, '{}')
        with self.assertRaisesRegex(ValueError, 'passwords restore 1'):
            setup.recovery_plan(self.state, read_env('.env'), replacing=True)

    def test_offline_replacement_starts_only_the_verified_original_postgres(self):
        from chronicle_ops import database_identity as db, password_replacement
        self.recovery_fixture()
        with patch.object(setup, 'invoke', side_effect=['', '', 'postgres']), \
                patch.object(db, 'config_json', return_value={}), patch.object(db, 'verify_container', return_value='exited'), \
                patch.object(db, 'volume_identity', side_effect=['456', '123']), \
                patch.object(setup, 'postgres_container', return_value='a'*64), \
                patch.object(db, 'live_identity', return_value='123'), patch.object(db, 'start_pinned') as start, \
                patch.object(password_replacement, 'replace_password') as replace:
            with self.assertRaisesRegex(ValueError, 'original PostgreSQL'):
                setup.replace_first(self.state, read_env('.env'))
            start.assert_not_called()
            replace.assert_not_called()
            setup.replace_first(self.state, read_env('.env'))
            start.assert_called_once_with('a'*64, '3600')
            replace.assert_called_once()

    def test_replacement_guard_and_private_job(self):
        from chronicle_ops import database_identity as db, password_replacement
        from chronicle_ops.__main__ import argument_parser
        self.recovery_fixture()
        settings = read_env('.env')
        self.assertEqual(argument_parser().parse_args(['passwords', 'replace', '1']).action, 'replace')
        replies = ['postgres\nbackend', 'postgres', 'postgres', 'postgres']
        def compose(*args, **kwargs):
            if 'ps' in args:
                return replies.pop(0)
            self.assertEqual(args[-4:], ('replace-password-1', 'prepare', 'a'*32, 'fixture'))
            self.assertNotIn(self.answers[0], str(args))
            self.assertNotIn(self.answers[1], str(args))
            self.assertEqual(kwargs['password'], self.answers[1] + '\n' + self.answers[0])
            return json.dumps([{'entries': self.entries}, {}])

        with patch.object(setup, 'invoke', side_effect=compose), patch.object(db, 'config_json', return_value={}), \
                patch.object(setup, 'postgres_container', return_value='pg'), \
                patch.object(db, 'live_identity', side_effect=['456', '123', '123']), \
                patch.object(password_replacement, 'replace_password') as replace:
            for _ in range(2):
                with self.assertRaises(ValueError):
                    setup.replace_first(self.state, settings)
                replace.assert_not_called()
            setup.replace_first(self.state, settings)
            job = replace.call_args.args[2]
            self.assertEqual(job('prepare', 'a'*32, {'entries': self.entries}, self.answers[1], self.answers[0]),
                             ({'entries': self.entries}, {}))

    def test_interrupted_repair_blocks_start_and_storage_move_until_original_retry(self):
        from chronicle_ops import database_identity as db, storage_move
        self.pending_consent_fixture()
        setup.write_text(self.state / '.chronicle-database/system-id', setup.FRESH)
        for fault, phase in (('interrupted', 'prepared'), ('cache', 'installed')):
            self.fault = fault
            with self.assertRaises((InterruptedError, ValueError)):
                setup.restore_password(self.state, read_env('.env'))
            self.assertEqual(json.loads(self.journal.read_text())['phase'], phase)
            with patch.object(db, 'config_json') as config, patch.object(storage_move, 'move') as move:
                with self.assertRaisesRegex(ValueError, 'passwords restore 1'):
                    db.command(self.state, 'check')
                for location in ('database', 'backups'):
                    with self.assertRaisesRegex(ValueError, 'passwords restore 1'):
                        storage_move.dispatch(self.state, read_env('.env'), ['move', location, str(self.state)])
                config.assert_not_called()
                move.assert_not_called()
        self.fault = None
        setup.restore_password(self.state, read_env('.env'))
        db.require_no_restore(self.state)
        self.assertEqual(setup.recorded(self.state), setup.FRESH)

    def test_repair_rechecks_both_server_copies_after_final_cached_repository_check(self):
        self.recovery_fixture()
        self.fault = 'source-loss'
        setup.restore_password(self.state, read_env('.env'))
        for target in (self.directory, self.mirror):
            self.assertEqual((target / 'backup-password-1').read_text(), self.answers[0])
        self.assertFalse(self.journal.exists())

    def test_restore_password_1_checks_both_locations_before_install_and_again_from_cache(self):
        from chronicle_ops.__main__ import run_cli
        self.recovery_fixture(mirror=False)
        original = (self.directory / 'setup.json').read_bytes(), self.head.read_bytes()
        with patch.object(setup, 'require_terminal') as terminal, patch('chronicle_ops.__main__.signal.signal'), \
                patch.object(setup, 'acquire_operation_lock', return_value=17), \
                patch.object(setup, 'release_operation_lock') as release:
            self.assertEqual(run_cli(['passwords', 'restore', '1']), 0)
            terminal.assert_called_once()
            release.assert_called_once_with(17)
        self.assertEqual(self.calls, [(repo, supplied) for supplied in (True, False)
                                      for repo in self.entries for _ in range(2)])
        self.assertEqual(self.installs, [self.installs[0]] * 2)
        self.assertFalse(self.journal.exists())
        self.assertEqual(original, ((self.directory / 'setup.json').read_bytes(), self.head.read_bytes()))

    def test_restore_refuses_the_other_password_a_changed_key_or_an_unavailable_location(self):
        self.recovery_fixture()
        with patch.object(setup, 'getpass', return_value=self.answers[1]), self.assertRaises(ValueError):
            setup.restore_password(self.state, read_env('.env'))
        self.assertFalse(self.calls)
        for self.fault in ('repository', 'wrong-slot', 'extra', 'offline'):
            with self.subTest(fault=self.fault), self.assertRaises(ValueError):
                setup.restore_password(self.state, read_env('.env'))
        saved = json.loads(self.head.read_text())
        saved['authority']['membership'][setup.COPY]['key1_id'] = '0'*64
        setup.write_json(self.head, saved)
        with self.assertRaisesRegex(ValueError, 'independent consent'):
            setup.restore_password(self.state, read_env('.env'))
        self.assertFalse(self.installs)
        self.assertFalse(self.journal.exists())

    def test_interrupted_repair_rechecks_repositories_and_refuses_a_moved_target(self):
        self.recovery_fixture()
        self.fault = 'interrupted'
        with self.assertRaises(InterruptedError):
            setup.restore_password(self.state, read_env('.env'))
        self.assertEqual(json.loads(self.journal.read_text())['phase'], 'prepared')
        self.assertTrue(all(answer not in self.journal.read_text() for answer in self.answers))
        self.fault = 'extra'
        with self.assertRaises(ValueError):
            setup.restore_password(self.state, read_env('.env'))
        self.assertEqual(len(self.installs), 1)
        self.fault = 'cache'
        with self.assertRaises(ValueError):
            setup.restore_password(self.state, read_env('.env'))
        self.assertEqual(json.loads(self.journal.read_text())['phase'], 'installed')
        with patch.dict(os.environ, CHRONICLE_OPS_PROJECT='other'), self.assertRaisesRegex(ValueError, 'Resume'):
            setup.restore_password(self.state, read_env('.env'))
        self.fault = None
        setup.restore_password(self.state, read_env('.env'))
        self.assertEqual(self.installs, [self.installs[0]] * 4)
        self.assertFalse(self.journal.exists())

    def test_root_repair_stages_both_copies_resumes_and_preserves_every_existing_file(self):
        self.recovery_fixture()
        source = (Path(__file__).resolve().parents[2] / 'selfhost/secrets-init.sh').read_text()
        functions = source[source.index('backup_source_stamp()'):source.index('# The backup operator')]
        for folder in ('/install-password', '/backup-source'):
            functions = functions.replace(folder, '"$STATE"')
        for folder in ('/mirror-password', '/run/chronicle-password-mirror'):
            functions = functions.replace(folder, '"$MIRROR"')
        # Exercise the real helper with synthetic files, reporting only the owner field as root.
        script = r'''set -euo pipefail
umask 077
export LC_ALL=C
stat() {
    # Substitute only the owner format. Avoid a second process per probe and preserve stat failures.
    if [[ $1 == -c && $2 == %u:* ]]; then set -- -c "0:${2#%u:}" "${@:3}"; fi
    "$STAT" "$@"
}
sync() { :; }
mv() { "$MV" "$@" || return 1; if [[ $STOP == yes ]]; then exit 83; fi; }
''' + functions + r'''
IFS= read -r first
restore_backup_password "$1" "${2:-}"
'''
        primary, mirror = (p / 'backup-password-1' for p in (self.directory, self.mirror))
        nonce = '1' * 32
        stage = self.mirror / ('.restore-' + nonce) / 'password'

        def repair(stop='no', *options):
            env = dict(os.environ, STATE=str(self.directory), MIRROR=str(self.mirror), STOP=stop,
                       CHRONICLE_PASSWORD_SOURCES='state-mirror', STAT=shutil.which('gstat') or 'stat',
                       MV=shutil.which('gmv') or 'mv')
            result = subprocess.run(['bash', '-c', script, 'fixture', nonce, *options], env=env,
                                    input=self.answers[0] + '\n', text=True, capture_output=True, timeout=10)
            self.assertNotIn(self.answers[0], result.stdout + result.stderr)
            return result.returncode

        self.assertEqual(repair('no', '--check'), 0)
        self.assertFalse(primary.exists() or mirror.exists() or stage.parent.exists())
        mirror.symlink_to(self.directory / 'missing')
        self.assertNotEqual(repair(), 0)
        self.assertNotEqual(repair('no', '--check'), 0)
        self.assertTrue(mirror.is_symlink())
        mirror.unlink()
        mirror.write_text('wrong')
        mirror.chmod(0o600)
        self.assertNotEqual(repair(), 0)
        self.assertEqual(mirror.read_text(), 'wrong')
        self.assertFalse(primary.exists())
        mirror.unlink()
        stage.parent.mkdir(mode=0o700)
        stage.write_text(self.answers[0][:7])
        stage.chmod(0o600)
        self.assertEqual(repair('yes'), 83)
        self.assertEqual(stage.read_text(), self.answers[0])
        self.assertEqual(primary.read_text(), self.answers[0])
        self.assertFalse(mirror.exists())
        before = primary.stat().st_ino
        self.assertEqual(repair(), 0)
        self.assertEqual(primary.stat().st_ino, before)
        self.assertFalse(stage.parent.exists())
        self.assertEqual(mirror.read_text(), self.answers[0])
        self.assertEqual(mirror.stat().st_mode & 0o777, 0o600)
        mirror.chmod(0o644)
        self.assertNotEqual(repair(), 0)
        self.assertEqual(mirror.stat().st_mode & 0o777, 0o644)

    def test_upgrade_registers_only_empty_candidate_repository_without_touching_legacy_files(self):
        candidate = self.state / 'candidate'
        candidate.mkdir()
        active = Path('.env').read_bytes()
        settings = candidate / '.env'
        settings.write_bytes(active + b'POSTGRES_USER=chronicle_owner\n')
        before = settings.read_bytes()
        files = ['docker-compose.yml', 'overlays/backups.yml', setup.OVERLAY]
        legacy = self.state / 'backups/last/study.sql.gz'
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b'preserve')
        setup.write_text(self.state / '.chronicle-database/system-id', '123')
        self.live.update(empty=True, manifest_id=None)
        def enroll():
            setup.enroll_upgrade(candidate, self.state, files, self.compose)

        with patch.object(setup, 'compose', side_effect=AssertionError('used active deployment')), \
             patch.object(setup, 'postgres_container', side_effect=AssertionError('queried legacy schema')), \
             patch.object(setup, 'save_files', return_value=None) as save, redirect_stdout(io.StringIO()) as output:
            with patch.object(sys.stdin, 'isatty', return_value=False), self.assertRaisesRegex(ValueError, 'private terminal'):
                enroll()
            save.assert_not_called()
            self.assertEqual(self.calls, [])
            with patch.object(setup, 'require_terminal'):
                with self.assertRaisesRegex(ValueError, 'cancel'):
                    enroll()
                self.assertEqual(settings.read_bytes(), before)
                save.return_value = self.answers
                enroll()
            self.assertEqual(value(read_env(settings), 'POSTGRES_USER'), 'chronicle_owner')
            self.assertEqual(value(read_env(settings), 'CHRONICLE_BACKUP_ENGINE'), 'restic')
            self.assertEqual(value(read_env(settings), 'COMPOSE_FILE').split(':'), files)
            settings.write_bytes(before)
            with patch.dict(self.live, empty=False), self.assertRaisesRegex(ValueError, 'empty'):
                enroll()
            self.assertEqual(settings.read_bytes(), before)
            enroll()
            self.assertEqual(save.call_count, 2)
            for password in self.answers:
                self.assertNotIn(password, output.getvalue() + settings.read_text())
        self.assertEqual(Path('.env').read_bytes(), active)
        self.assertEqual(legacy.read_bytes(), b'preserve')
        self.assertEqual(setup.recorded(self.state), '123')

    def test_fresh_receipt_key_is_private_and_reused_after_setup_interruption(self):
        initial = read_env('.env')
        with patch.object(setup, 'write_text', side_effect=OSError), self.assertRaises(OSError):
            self.enroll()
        signing_id = json.loads((self.directory / 'setup.json').read_text())['signing_key_id']
        with self.assertRaisesRegex(ValueError, 'another setup'):
            setup.provision_receipts(self.state, initial, '00000000-0000-4000-8000-000000000000')
        paths = setup.receipt_paths(initial)
        key = Path(paths['CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE'])
        saved = key.read_bytes()
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        with patch.object(setup, 'getpass', side_effect=self.answers):
            self.enroll()
        self.assertTrue(value(read_env('.env'), 'COMPOSE_FILE').endswith(':overlays/restic-consent.yml'))
        self.assertEqual(key.read_bytes(), saved)
        bundle = json.loads(saved)
        self.assertEqual(bundle['generation'], 1)
        self.assertEqual(bundle['retired'], [])
        self.assertNotIn(bundle['privateKeyPkcs8'], Path('.env').read_text())
        self.assertNotIn(bundle['recoveryKey'], Path('.env').read_text())
        setup.write_json(key, {**bundle, 'privateKeyPkcs8': bundle['privateKeyPkcs8'] + 'AAAA'})
        with self.assertRaisesRegex(ValueError, 'PKCS#8'):
            setup.provision_receipts(self.state, initial, signing_id)
        bundle['publicKeySpki'] = 'different'
        setup.write_json(key, bundle)
        with self.assertRaisesRegex(ValueError, 'key changed'):
            setup.provision_receipts(self.state, initial, signing_id)
        authority = Path(paths['CHRONICLE_CONSENT_AUTHORITY_DIR'])
        setup.write_json(authority / 'head.json', {})
        with self.assertRaisesRegex(ValueError, 'existing consent history'):
            setup.provision_receipts(self.state, initial, signing_id)

    def test_prepare_rotation_retains_only_the_ordered_public_history_without_switching(self):
        self.enroll()
        key = Path('.chronicle-receipts/signing.json')
        active = key.read_bytes()
        first = json.loads(active)

        def prepare(bundle, **overrides):
            raw = setup.json_text(bundle).encode()
            decision = dict(generation=bundle['generation'], signing_id=bundle['signingKeyId'],
                            expected_sha256=hashlib.sha256(raw).hexdigest())
            return setup.prepare_receipt_rotation(raw, **{**decision, **overrides})

        seed = setup.base64.b64decode(first['privateKeyPkcs8'])[-32:]
        with self.assertRaises(ValueError):
            prepare({**first, 'recoveryKey': setup.base64.b64encode(seed).decode('ascii')})
        second = prepare(first)
        third = prepare(second)
        self.assertEqual(3, third['generation'])
        self.assertEqual(first['recoveryKey'], second['recoveryKey'])
        self.assertEqual(first['recoveryKey'], third['recoveryKey'])
        for name in ('privateKeyPkcs8', 'recoveryKey'):
            for bad in ('', None, {}, 42):
                with self.assertRaises(ValueError):
                    prepare({**first, name: bad})
            with self.assertRaises(ValueError):
                prepare({k: v for k, v in first.items() if k != name})
        self.assertEqual([{k: v for k, v in bundle.items() if k not in ('privateKeyPkcs8', 'recoveryKey', 'retired')}
                          for bundle in (first, second)], third['retired'])
        self.assertEqual(active, key.read_bytes())
        for decision in ({'generation': 2}, {'signing_id': second['signingKeyId']}, {'expected_sha256': '0'*64}):
            with self.assertRaises(ValueError):
                prepare(first, **decision)
        for update in ({'generation': True}, {'generation': 2}, {'privateKeyPkcs8': first['privateKeyPkcs8']},
                       {'publicKeySpki': second['publicKeySpki']}, {'signingKeyId': second['signingKeyId']}):
            changed = {**second, 'retired': [{**second['retired'][0], **update}]}
            with self.assertRaises(ValueError):
                prepare(changed)
        self.assertEqual(active, key.read_bytes())

    def test_missing_or_redirected_consent_configuration_blocks_first_start(self):
        self.enroll()
        settings = Path('.env').read_text()
        for original in (':overlays/restic-consent.yml', '.chronicle-consent', '.chronicle-receipts'):
            with self.subTest(original=original), self.assertRaisesRegex(ValueError, 'passwords setup'):
                Path('.env').write_text(settings.replace(original, ''))
                setup.require_fresh_registration()
        Path('.env').write_text(settings)
        key = Path('.chronicle-receipts/signing.json')
        setup.write_json(key, {**json.loads(key.read_text()), 'publicKeySpki': 'damaged'})
        with self.assertRaisesRegex(ValueError, 'passwords setup'):
            setup.require_fresh_registration()
        key.unlink()
        with self.assertRaisesRegex(ValueError, 'passwords setup'):
            setup.require_fresh_registration()

    def test_consent_activation_precedes_writers_and_failure_stops_startup(self):
        from chronicle_ops.services import start_split

        for status in (0, 1):
            calls = []

            def dc(*args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, status if args[-1] == 'consent-ready' else 0)

            def start():
                start_split(dc, ['backend', 'migrate', 'db-backup'], [], 60,
                            options=('--no-deps',), verify_started=lambda: None)

            with patch.dict(os.environ, COMPOSE_FILE='docker-compose.yml:overlays/restic.yml:overlays/restic-consent.yml'):
                if status:
                    with self.assertRaises(subprocess.CalledProcessError):
                        start()
                else:
                    start()
            self.assertEqual([call[-1] for call in calls], ['migrate', 'consent-ready'] +
                             ([] if status else ['backend', 'db-backup']))
            self.assertEqual(calls[1][:3], ('run', '--rm', '--no-deps'))

    def test_first_start_requires_registered_repository_and_both_keys(self):
        with self.assertRaisesRegex(ValueError, 'passwords setup'):
            setup.require_fresh_registration()
        self.assertFalse(self.calls)
        self.enroll()
        setup.require_fresh_registration()
        self.assertEqual(self.calls[-1][0], ('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python3',
                                            'db-backup', '/restic_set.py', 'status'))
        for change in ({'key_ids': ['b'*64]}, {'key_ids': ['b'*64, 'd'*64]}, {'repository_id': 'd'*64},
                       {'password_hash_prefix': '00000'}):
            with self.subTest(change=change), patch.dict(self.live, change), self.assertRaises(ValueError):
                setup.require_fresh_registration()
        (self.directory / 'setup.json').unlink()
        with self.assertRaisesRegex(ValueError, 'passwords setup'):
            setup.require_fresh_registration()
        with patch.object(setup, 'fresh_restic_supported', return_value=False):
            setup.require_fresh_registration()

    def test_installed_launcher_can_complete_pending_setup_in_a_private_terminal(self):
        from chronicle_ops.images import SOURCE_IMAGES
        from selfhost_fixture import copy_selfhost_fixture

        copy_selfhost_fixture(self.state)
        migrations = ['V17__index_foreign_keys.sql']
        (self.state.parent / 'release-manifest.json').write_text(json.dumps({
            'schema_version': 1, 'release_version': '2026.12.13', 'upgrade_from_minimum': '2026.12.12',
            'source_revision': 'f' * 40, 'migrations': dict.fromkeys(migrations, 'a' * 64),
            'files': {'selfhost/chronicle': hashlib.sha256(Path('chronicle').read_bytes()).hexdigest()},
        }))
        setup.write_text('.env', 'COMPOSE_FILE=docker-compose.yml:overlays/backups.yml\nCHRONICLE_BACKUP_ENGINE=restic\n'
                         + ''.join(f'{image.variable}=fixture/image\n' for image in SOURCE_IMAGES))
        docker = self.state / 'docker'
        docker.write_text('#!/bin/sh\ncase "$*" in\n'
                          '  "compose ls "*) echo "[]" ;;\n'
                          '  *"--install-backup-password") read -r password ;;\n'
                          '  *"init -") read -r password && echo \'' + json.dumps({setup.REPOSITORY: self.keys}) + '\' ;;\n'
                          '  *) exit 91 ;;\nesac\n')
        docker.chmod(0o700)
        env = dict(os.environ, PATH=str(self.state) + os.pathsep + os.environ['PATH'], TERM='dumb', LC_ALL='C')
        driver = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'smoke/selfhost_release_setup.py'))
        with self.assertRaisesRegex(ValueError, 'isolated'):
            driver['register_fixture_backups'](self.state, env)
        smoke = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'smoke/selfhost_smoke.py'))
        plan = smoke['allocate']([{'name': 'base'}], 'chronicle-release-smoke-123-456abc', [])
        project = plan[0]['resources']['project']
        with Path('.env').open('a') as settings:
            settings.write(f'COMPOSE_PROJECT_NAME={project}\n')
        registered_env = dict(env, COMPOSE_PROJECT_NAME=project)
        original = Path('.env').read_text()
        for key in ('CHRONICLE_STATE_DIR', 'CHRONICLE_KEYRING_DIR', 'CHRONICLE_DATA_DIR', 'CHRONICLE_BACKUP_DIR'):
            Path('.env').write_text(original + f'{key}=../other-study\n')
            with self.assertRaisesRegex(ValueError, 'isolated'):
                driver['register_fixture_backups'](self.state, registered_env)
        Path('.env').write_text(original)
        driver['register_fixture_backups'](self.state, registered_env)
        self.assertIn(setup.OVERLAY, value(read_env('.env'), 'COMPOSE_FILE'))
        schedule = value(read_env('.env'), 'BACKUP_SCHEDULE')
        self.assertEqual(schedule, 'TZ=UTC 0 3 * * *')
        self.assertEqual(setup.backup_max_age_seconds(schedule), 36 * 3600)

    def test_accidental_enter_back_reopen_and_cancel(self):
        one, two = self.answers
        with patch.object(setup, 'generate', side_effect=[one, one, two]), redirect_stdout(io.StringIO()) as output, \
                patch('builtins.input', side_effect=['', '', 's', 'b', 's', 's', '', '1', 's', 's', '2', 's', 'y']):
            self.assertEqual(setup.save_files('/backups/restic'), self.answers)
        text = output.getvalue()
        self.assertEqual(text.count(one), 4)
        self.assertEqual(text.count(two), 4)
        self.assertEqual(text.count('\x1b[?1049h'), text.count('\x1b[?1049l'))
        with patch('builtins.input', side_effect=['', 's', 's', 'q']), redirect_stdout(io.StringIO()):
            setup.setup(read_env('.env'), self.state, self.directory)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.directory / 'setup.json').exists())
        self.assertEqual(value(read_env('.env'), 'CHRONICLE_BACKUP_ENGINE'), '')

    def test_interrupted_enrollment_reuses_saved_files_without_holding_plaintext(self):
        with patch.object(setup, 'invoke', side_effect=ValueError), self.assertRaises(ValueError):
            self.enroll()
        self.assertEqual(value(read_env('.env'), 'CHRONICLE_BACKUP_ENGINE'), '')
        with patch.object(setup, 'getpass', side_effect=self.answers), patch.object(setup, 'save_files') as save, \
                redirect_stdout(io.StringIO()):
            setup.setup(read_env('.env'), self.state, self.directory)
            save.assert_not_called()
        self.assertEqual(value(read_env('.env'), 'CHRONICLE_BACKUP_ENGINE'), 'restic')
        self.assertIn('overlays/restic.yml', value(read_env('.env'), 'COMPOSE_FILE'))
        for path in (Path('.env'), self.directory / 'setup.json'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for pw in self.answers:
                self.assertNotIn(pw, path.read_text())
        with self.assertRaises(ValueError):
            self.enroll()

    def test_restic_doctor_reports_loose_dumps_even_when_the_sidecar_is_offline(self):
        script = """
source "$1/chronicle"
source ./doctor.sh
DOCTOR_ROWS=()
DOCTOR_FAILED=0
STATE_ROOT="$2"
BACKUPS_HOST_DIR="$2/backups"
CHRONICLE_OPTIONAL_BACKUP_DIR="$2/copy"
CHRONICLE_BACKUP_ENGINE=restic
COMPOSE_FILE=overlays/backups.yml:overlays/restic.yml:overlays/restic-copy.yml
dc() { :; }
xargs() { if [[ "$OFFLINE" != missing ]]; then printf '%s' 'running healthy'; fi; }
ops_python() {
  case "$1" in
    -c)
      if [[ "$2" == *'loose-dump'* && "$3" == "$SCAN_ERROR" ]]; then
        return 1
      elif [[ "$2" == *'keyring_status'* || "$2" == *'keyring-check'* ]]; then
        if [[ "$3" == "$MISMATCH" ]]; then
          printf mismatch
        elif [[ "busy$3" == "$MISMATCH" ]]; then
          printf unchecked
        else
          printf verified
        fi
      elif [[ "$2" == *'backup_setup import'* ]]; then
        if [[ "$OFFLINE" == missing ]]; then
          printf 'fail\\037no copy\\037restore'
          return 0
        elif [[ "$OFFLINE" == unverified ]]; then
          printf 'warn\\037Check administrator access'
          return 0
        fi
        [[ "$3" != "$OFFLINE" ]] || return 1
        printf 'ok\\037registered'
      else
        shift
        python3 -B -m chronicle_ops.run "$@"
      fi ;;
    -) printf 'database-disk\\037ok\\037healthy\\037none' ;;
  esac
}
doctor_check_backups
doctor_render true
"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            primary = root / 'backups'
            secondary = root / 'copy'
            (primary / 'restic').mkdir(parents=True)
            (primary / 'restic/encrypted').write_bytes(b'PGDMP')
            (primary / 'daily.dump.age').write_bytes(b'encrypted')
            (secondary / 'old').mkdir(parents=True)
            os.mkfifo(secondary / 'pipe')
            (root / 'elsewhere.sql').write_text('private')
            (secondary / 'outside').symlink_to(root / 'elsewhere.sql')
            def inspect(offline='', scan_error='', mismatch=''):
                package = Path(setup.__file__).resolve().parents[1]
                result = subprocess.run(['bash', '-c', script, 'doctor', str(package), str(root)],
                                        env=dict(os.environ, CHRONICLE_OPS_STATE=str(root), OFFLINE=offline, MISMATCH=mismatch, SCAN_ERROR=str(scan_error), PYTHONPATH=str(package)),
                                        capture_output=True, text=True, timeout=15, check=True)
                self.assertNotIn('private', result.stdout + result.stderr)
                return json.loads(result.stdout)
            self.assertEqual('ok', inspect()['overall'])
            from chronicle_ops.receipts import write_json
            from chronicle_ops.storage import upgrade_dump_identity
            primary.chmod(0o700)
            safety = primary / ('pre-upgrade-123-' + 'b' * 32 + '.sql.gz')
            safety.write_bytes(b'compressed')
            safety.chmod(0o600)
            receipt = root / '.chronicle-database' / (safety.name + '.json')
            receipt.parent.mkdir(mode=0o700)
            write_json(receipt, upgrade_dump_identity(safety, safety.stat()))
            report = inspect()
            self.assertEqual('ok', report['overall'])
            self.assertIn(('backup-dump-1', 'warn'), [(r['check'], r['status']) for r in report['checks']])
            receipt.unlink()
            self.assertEqual('fail', inspect()['overall'])
            safety.unlink()
            warnings = [row for row in inspect('unverified')['checks'] if row['check'].startswith('backup-passwords-')]
            self.assertEqual([(row['status'], row['recoveryCommand']) for row in warnings],
                             [('warn', 'chronicle doctor')] * 2)
            checks = inspect('missing')['checks']
            issue = checks[0]
            self.assertEqual('backup-passwords-1', issue['check'])
            self.assertEqual('fail', issue['status'])
            self.assertEqual('chronicle passwords restore 1', issue['recoveryCommand'])
            [service] = [row for row in checks if row['check'] == 'service-db-backup']
            self.assertEqual('fail', service['status'])
            self.assertIn('no container', service['likelyCause'])
            self.assertNotIn('chronicle up', service['recoveryCommand'])
            self.assertIn('recovery', service['recoveryCommand'])
            for number in ('1', '2'):
                with self.subTest(keyring=number):
                    report = inspect(mismatch=number)
                    self.assertEqual('fail', report['overall'])
                    self.assertIn(('backup-keyring-' + number, 'fail'),
                                  [(r['check'], r['status']) for r in report['checks']])
                    report = inspect(mismatch='busy' + number)
                    self.assertEqual('fail' if number == '1' else 'ok', report['overall'])
                    self.assertEqual([('backup-keyring-' + number, 'fail' if number == '1' else 'warn')],
                                     [(r['check'], r['status']) for r in report['checks'] if r['status'] != 'ok'])
                report = inspect(number)
                self.assertIn(('backup-passwords-' + number, 'fail'),
                              [(r['check'], r['status']) for r in report['checks']])
            for location, path, data in (
                    ('1', primary / 'private.sql.gz.partial', b'compressed'),
                    ('2', secondary / 'old/private', b'PGDMP'),
                    ('1', primary / 'private', b'--\n-- PostgreSQL database dump\n'),
                    ('2', secondary / 'old/private.sql', b'SELECT 1;')):
                with self.subTest(location=location, filename=path.name):
                    path.write_bytes(data)
                    report = inspect(location if not path.suffix else '')
                    self.assertEqual('fail', report['overall'])
                    failures = [row['check'] for row in report['checks'] if row['status'] == 'fail']
                    expected = ['backup-dump-' + location]
                    if not path.suffix:
                        expected.append('backup-passwords-' + location)
                    self.assertEqual(expected, failures)
                    self.assertEqual(data, path.read_bytes())
                    path.unlink()
            report = inspect('2', secondary)
            self.assertIn(('backup-passwords-2', 'fail'), [(r['check'], r['status']) for r in report['checks']])
            secondary.rename(root / 'unmounted')
            report = inspect('2')
            self.assertEqual('ok', report['overall'])
            self.assertIn(('backup-dump-2', 'warn'), [(r['check'], r['status']) for r in report['checks']])

    def test_update_keeps_enrolled_consent_mounts_and_checks_the_original_backup(self):
        from chronicle_ops.env_migration import merge_env

        self.enroll()
        prior = read_env('.env')
        names = value(prior, 'COMPOSE_FILE').split(':')
        mounts = setup.receipt_paths(prior)
        target = self.state.parent / 'next release'
        target.mkdir()
        template = 'COMPOSE_FILE=\nCHRONICLE_STATE_DIR=.\n' + ''.join(f'{key}=\n' for key in mounts)
        for preserve in (False, True):
            with self.subTest(preserve_images=preserve):
                merge_env(prior, template, target / '.env', self.state, names, preserve_images=preserve)
                current = read_env(target / '.env')
                self.assertEqual(value(current, 'CHRONICLE_STATE_DIR'), str(self.state))
                for key, original in mounts.items():
                    path = Path(value(current, key))
                    self.assertEqual(str(path), setup.receipt_paths(current)[key])
                    self.assertTrue((target / path).samefile(self.state / original))
                setup.check_update_repositories(self.state, current, names, self.compose)
                self.assertEqual(self.calls[-1][0][-1], 'integrity')
                prior = current

    def test_update_rejects_incomplete_or_redirected_consent_mounts(self):
        from chronicle_ops.env_migration import merge_env

        self.enroll()
        prior = read_env('.env')
        names = value(prior, 'COMPOSE_FILE').split(':')
        for key in setup.receipt_paths(prior):
            for invalid in ('', '/another/install'):
                with self.subTest(key=key, invalid=invalid), self.assertRaisesRegex(ValueError, 'consent'):
                    merge_env({**prior, key: invalid}, '', Path('candidate.env'), self.state, names)
        self.assertFalse(Path('candidate.env').exists())

    def test_backup_start_reports_docker_bind_failure_without_private_paths(self):
        for number, repo in enumerate((setup.REPOSITORY, setup.COPY), 1):
            for leaf in ('.chronicle-consent', '.chronicle-receipts/signing.json', 'private-other'):
                stderr = ('Error response from daemon: invalid mount config for type "bind": '
                          f'bind source path does not exist: /private/old release/{leaf}\n')
                failed = subprocess.CompletedProcess([], 1, '', stderr)
                with self.subTest(repo=repo, leaf=leaf), patch.object(setup, 'compose', return_value=failed):
                    with self.assertRaises(setup.RepositoryCheckFailed) as error:
                        setup.repository_status({}, repo, startup=True, integrity=True)
                    self.assertIn(f'location {number}', str(error.exception))
                    self.assertIn('bind source path does not exist', str(error.exception))
                    self.assertEqual(leaf in str(error.exception), leaf != 'private-other')
                    self.assertNotIn('private', str(error.exception))

    def test_integrity_errors_name_the_location_without_repeating_raw_output(self):
        self.enroll()
        for number, reason in ((1, 'possible unencrypted database dump inside backup repository'),
                               (2, 'repository failed')):
            with self.subTest(number=number):
                failed = subprocess.CompletedProcess([], 1, '', reason + ' private fixture path')
                with patch.object(setup, 'compose', return_value=failed):
                    repo = setup.REPOSITORY if number == 1 else setup.COPY
                    with self.assertRaisesRegex(setup.RepositoryCheckFailed, f'location {number}') as error:
                        setup.query(repo, 'integrity')
                    self.assertNotIn('private', str(error.exception))
                    if number == 1:
                        with redirect_stdout(io.StringIO()) as out:
                            self.assertEqual(0, setup.doctor())
                        self.assertIn('fail\x1f', out.getvalue())
                        self.assertIn('unencrypted', out.getvalue())
                        self.assertNotIn('private', out.getvalue())

    def test_doctor_explains_unverified_copy_without_raw_output(self):
        self.enroll()
        diagnostic = 'Encrypted backup check failed: missing server copy check'
        failure = subprocess.CompletedProcess([], 1, '', diagnostic + '\nprivate fixture output')
        for locale, guidance in (('en', 'Ask your administrator'), ('es', 'Pida al administrador')):
            with self.subTest(locale=locale), patch.dict(os.environ, LC_ALL=locale), \
                    patch.object(setup, 'compose', return_value=failure), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(setup.doctor(), 0)
                self.assertTrue(output.getvalue().startswith('fail\x1f'))
                self.assertIn(guidance, output.getvalue())
                self.assertIn('0600', output.getvalue())
                self.assertNotIn('private fixture output', output.getvalue())

    def test_doctor_distinguishes_registration_from_proof_and_rejects_another_repository(self):
        self.enroll()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup.doctor(), 0)
            self.assertIn('ok\x1f', output.getvalue())
            self.assertIn('present', output.getvalue())
            self.assertNotIn('restored', output.getvalue())
        self.assertEqual('integrity', self.calls[-1][0][-1])
        setup.status(self.state, setup.REPOSITORY)
        self.assertEqual('status', self.calls[-1][0][-1])
        for reply in (self.live, dict(self.live, integrity=False), dict(self.live, integrity=1)):
            with patch.object(setup, 'query', return_value=json.dumps(reply)):
                self.assertEqual(setup.doctor(), 1)
        self.live['key_ids'] = ['b'*64, 'e'*64]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup.doctor(), 0)
            self.assertIn('fail\x1f', output.getvalue())
            self.assertIn('missing', output.getvalue())
        self.live['repository_id'] = 'e'*64
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup.doctor(), 1)
            self.assertEqual(output.getvalue(), '')

    def test_server_password_copies_check_full_contents_and_private_regular_files(self):
        from chronicle_ops import storage_files
        database = self.state / 'mounted/chronicle/postgres'
        database.mkdir(parents=True)
        mirror = database.parent / '.chronicle-passwords'
        for directory in (self.directory, mirror):
            directory.mkdir(parents=True)
        password = self.answers[0]
        primary, second = [d / 'backup-password-1' for d in (self.directory, mirror)]
        primary.write_text(password)
        primary.chmod(0o600)
        expected = setup.digest(password)

        # Exercise real opens and directory checks without requiring a root test runner.
        real_stat = os.fstat

        def owner(fd, uid=0):
            fields = list(real_stat(fd))
            fields[4] = uid
            return os.stat_result(fields)

        def check():
            return storage_files.password_copies(str(self.state), str(database), expected)

        with patch.object(os, 'fstat', side_effect=owner):
            self.assertEqual(storage_files.password_copies(str(self.state), '', expected), [True])
            self.assertEqual(check(), [True, False])
            second.write_text(password)
            second.chmod(0o600)
            self.assertEqual(check(), [True, True])
            primary.unlink()
            self.assertEqual(storage_files.password_copies(str(self.state), '', expected), [False])
            primary.write_text(password)
            primary.chmod(0o600)
            for changed in (self.answers[1], password + '\n', ''):
                second.write_text(changed)
                self.assertEqual(check(), [True, False])
            second.write_text(password)
            second.chmod(0o640)
            self.assertEqual(check(), [True, False])
            second.unlink()
            second.symlink_to(primary)
            self.assertEqual(check(), [True, False])
            second.unlink()
            os.link(primary, second)
            self.assertEqual(check(), [False, False])
            second.unlink()
            os.mkfifo(second)
            self.assertEqual(check(), [True, False])
            second.unlink()
            mirror.rmdir()
            mirror.symlink_to(self.directory, target_is_directory=True)
            self.assertEqual(check(), [True, False])
        with patch.object(os, 'fstat', side_effect=lambda fd: owner(fd, 501)):
            self.assertEqual(check(), [False, False])

    def test_local_password_conflict_cannot_hide_a_dump_or_start_a_repair(self):
        self.recovery_fixture()
        target = self.mirror / 'backup-password-1'
        target.write_text('damaged')
        self.fault = 'conflict'
        with patch('chronicle_ops.storage_move.files', return_value=[False, False]), \
                patch('chronicle_ops.storage.check_database'), \
                patch.object(setup, 'query', side_effect=setup.RepositoryCheckFailed('unencrypted dump')) as probe, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup.doctor(), 0)
            probe.assert_called_once_with(setup.REPOSITORY, 'integrity')
            self.assertIn('unencrypted dump', output.getvalue())
            self.assertTrue(output.getvalue().endswith('\x1fconflict\n'))
            with self.assertRaisesRegex(ValueError, 'conflicting'):
                setup.restore_password(self.state, read_env('.env'))
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.installs)
        self.assertEqual(target.read_text(), 'damaged')

    def test_doctor_reports_missing_local_password_even_with_service_offline(self):
        self.enroll()
        for valid in (False, True):
            with self.subTest(valid=valid), patch('chronicle_ops.storage_move.files', return_value=[valid]), \
                    patch.object(setup, 'query', side_effect=setup.RepositoryCheckFailed('unavailable')), \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(setup.doctor(), 0)
                text = output.getvalue()
                self.assertTrue(text.startswith('fail\x1f'))
                self.assertEqual(not valid, text.endswith('\x1frestore\n'))
                self.assertNotIn(self.answers[0], text)
                self.assertNotIn(setup.digest(self.answers[0]), text)
                if not valid:
                    self.assertIn('password 1', text)

    def test_doctor_checks_live_keys_even_after_local_copy_loss(self):
        self.enroll()
        self.live['key_ids'].pop()
        with patch('chronicle_ops.storage_move.files', return_value=[False]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(setup.doctor(), 0)
        self.assertEqual('integrity', self.calls[-1][0][-1])
        self.assertTrue(output.getvalue().endswith('\x1fconflict\n'))
        self.assertIn('location 1', output.getvalue())
        self.assertIn('differ from setup', output.getvalue())
        self.assertNotIn(self.live['key_ids'][0], output.getvalue())

    def test_default_disk_doctor_rechecks_the_only_server_copy_despite_cached_status(self):
        from chronicle_ops import storage_move
        self.enroll()
        primary = self.directory / 'backup-password-1'
        primary.write_text(self.answers[0])
        primary.chmod(0o600)
        with patch.object(storage_move, 'run') as helper:
            for response, level in (('[true]', 'ok'), ('[false]', 'fail'), ('[true, true]', 'warn'), ('[1]', 'warn')):
                helper.reset_mock()
                helper.return_value = subprocess.CompletedProcess([], 0, response, '')
                with self.subTest(response=response), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(setup.doctor(), 0)
                    self.assertTrue(output.getvalue().startswith(level + '\x1f'))
                    self.assertNotIn(self.answers[0], output.getvalue())
                    self.assertNotIn(setup.digest(self.answers[0]), output.getvalue())
                    helper.assert_called_once()
                    self.assertEqual(json.loads(helper.call_args.kwargs['input']),
                                     ['password_copies', str(self.state), '', setup.digest(self.answers[0])])
            helper.return_value = subprocess.CompletedProcess([], 1, '', 'unavailable')
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(setup.doctor(), 0)
                self.assertTrue(output.getvalue().startswith('warn\x1f'))
                self.assertIn('could not verify backup password 1', output.getvalue())
                self.assertIn('backup service opened the repository', output.getvalue())
                self.assertNotIn(str(self.directory), output.getvalue())
            primary.unlink()
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(setup.doctor(), 0)
                self.assertTrue(output.getvalue().startswith('fail\x1f'))
                self.assertTrue(output.getvalue().rstrip().endswith('\x1frestore'))
            with self.assertRaises(ValueError):
                setup.require_fresh_registration()

    def test_default_disk_nonroot_operator_uses_privileged_copy_check(self):
        from chronicle_ops import storage_move
        with patch.object(os, 'geteuid', return_value=501), patch.object(storage_move, 'run') as helper:
            helper.return_value = subprocess.CompletedProcess([], 0, '[false]', '')
            level, _ = setup.server_password_copies(self.state, {}, setup.digest(self.answers[0]))
            self.assertEqual(level, 'fail')
            self.assertEqual(helper.call_args.args[0][:2], ['sudo', '-n'])

    def test_doctor_and_startup_check_both_server_copies_without_exposing_passwords(self):
        from chronicle_ops import storage, storage_move
        self.enroll()
        database = self.state / 'mounted/chronicle/postgres'
        with patch.object(storage_move, 'files') as files, patch.object(storage, 'check_database') as mounted:
            with Path('.env').open('a') as settings:
                settings.write(f'CHRONICLE_DATA_DIR={database}\n')
            for copies, level in (([True, True], 'ok'), ([True, False], 'warn'),
                                  ([False, True], 'warn'), ([False, False], 'fail')):
                files.return_value = copies
                with self.subTest(copies=copies), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(setup.doctor(), 0)
                    self.assertTrue(output.getvalue().startswith(level + '\x1f'))
                    files.assert_called_with('password_copies', str(self.state), str(database), setup.digest(self.answers[0]))
                    for password in self.answers:
                        self.assertNotIn(password, output.getvalue())
                        self.assertNotIn(setup.digest(password), output.getvalue())
                    with patch.object(setup, 'warn') as warning:
                        if any(copies):
                            setup.require_fresh_registration()
                            self.assertEqual(warning.called, level == 'warn')
                        else:
                            with self.assertRaises(ValueError):
                                setup.require_fresh_registration()
            files.reset_mock()
            mounted.side_effect = ValueError('wrong database disk')
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(setup.doctor(), 0)
                self.assertTrue(output.getvalue().startswith('warn\x1f'))
            files.assert_not_called()

    def test_legacy_database_cannot_switch_before_storage_upgrade(self):
        setup.write_text(self.state / '.chronicle-database/system-id', '123')
        with patch.object(setup, 'postgres_container', return_value='db'), \
                patch.object(setup, 'postgres_sql', side_effect=['', '456', '123']):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    self.enroll()
                self.assertEqual(self.calls, [])
            self.enroll()

    def test_declared_restic_without_overlay_and_canceled_setup(self):
        with Path('.env').open('a') as file:
            file.write('ENABLE_ENCRYPTION=false\n')
        with self.assertRaises(ValueError):
            self.enroll()
        self.assertEqual(self.calls, [])
        Path('.env').write_text('COMPOSE_FILE=docker-compose.yml:overlays/backups.yml\nCHRONICLE_BACKUP_ENGINE=restic\n')
        self.enroll()
        self.assertEqual(value(read_env('.env'), 'COMPOSE_FILE').split(':').count(setup.OVERLAY), 1)

    def test_private_secret_volume_only_in_opted_in_render(self):
        from test_egress import MODES, render

        for extra, consumers in (([], set()), ([setup.OVERLAY], {'secrets-init', 'db-backup'})):
            services = render(MODES[0], 'overlays/backups.yml', *extra)['services']
            users = {name: v for name, service in services.items() for v in service.get('volumes', ())
                     if v.get('source') == 'backup_password'}
            self.assertEqual(set(users), consumers)
            if extra:
                self.assertTrue(users['db-backup']['read_only'])
                self.assertEqual(services['secrets-init']['network_mode'], 'none')
                self.assertEqual(services['db-backup']['environment']['RESTIC_PASSWORD_FILE'],
                                 users['db-backup']['target'] + '/backup-password-1')

    def test_scheduled_backup_must_match_encrypted_manifest_cluster_and_schedule(self):
        self.enroll()
        setup.write_text(self.state / '.chronicle-database/system-id', '123')
        backups = self.state / 'backups'
        receipt = backups / '.chronicle-restic-verified.json'
        self.live.update(system_identifier='123', database='study', release='v1',
                         scheduled_at=time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime()))
        setup.write_json(receipt, self.live)
        setup.verified_restic_backup(backups, 'study', '@daily')
        for change in ({'manifest_id': 'e'*64}, {'scheduled_at': '2020-01-01 00:00:00'}, {'system_identifier': '124'}):
            setup.write_json(receipt, {**self.live, **change})
            with self.assertRaises(ValueError):
                setup.verified_restic_backup(backups, 'study', '@daily')
            if 'manifest_id' not in change:
                with patch.dict(self.live, change), self.assertRaises(ValueError):
                    setup.verified_restic_backup(backups, 'study', '@daily')

    def test_both_locations_need_separate_matching_keys_and_restore_checks(self):
        with Path('.env').open('a') as f:
            f.write(f'CHRONICLE_OPTIONAL_BACKUP_DIR={self.state}/other\n')
        with patch.object(setup, 'check_optional') as mounted:
            with self.assertRaises(ValueError):
                self.enroll()
            self.assertNotIn(setup.OVERLAY, value(read_env('.env'), 'COMPOSE_FILE'))
            self.copy_keys = {'repository_id': '9'*64, 'key1_id': '8'*64, 'key2_id': '7'*64}
            with patch.object(setup, 'getpass', side_effect=self.answers):
                self.enroll()
            mounted.assert_called()
        self.assertIn('overlays/restic-copy.yml', value(read_env('.env'), 'COMPOSE_FILE'))
        settings = read_env('.env')
        files = value(settings, 'COMPOSE_FILE').split(':')
        setup.check_update_repositories(self.state, settings, files, self.compose)
        self.assertEqual(['integrity', 'integrity'], [args[-1] for args, _ in self.calls[-2:]])
        self.assertIn('RESTIC_REPOSITORY=' + setup.COPY, self.calls[-1][0])
        with patch.dict(self.copy_keys, repository_id='0'*64), self.assertRaises(ValueError):
            setup.check_update_repositories(self.state, settings, files, self.compose)
        self.proof.update(continuity=True, live_consent=True)
        with patch.object(setup, 'getpass', return_value=self.answers[1]) as ask, redirect_stdout(io.StringIO()) as output:
            setup.check(self.state, '2')
            ask.assert_called_once()
            self.assertEqual(output.getvalue().count('restored'), 2)
            self.assertEqual(output.getvalue().count('matched the independent record'), 1)
            self.assertEqual(output.getvalue().count('Verify consent and withdrawals'), 1)
            self.assertEqual(setup.doctor(setup.COPY), 0)
            self.assertIn('Location 2', output.getvalue())

    def test_optional_keyring_mismatch_is_not_an_offline_copy(self):
        for diagnostic, expected in (
            ('Encrypted backup check failed: verified keyring does not match this database', 'mismatch'),
            ('another backup operation is running', 'unchecked'),
        ):
            with patch.object(setup, 'compose', return_value=subprocess.CompletedProcess([], 1, '', diagnostic)):
                self.assertEqual(expected, setup.keyring_status(setup.COPY))

    def test_verify_rejects_a_foreign_secondary_key_even_when_primary_is_valid(self):
        from chronicle_ops import verify

        self.enroll()
        settings = read_env('.env')
        settings['CHRONICLE_OPTIONAL_BACKUP_DIR'] = str(self.state / 'copy')
        for error, warning in ((setup.RepositoryCheckFailed('foreign key'), False), (ValueError('busy'), True)):
            answers = []
            def report(ok, message, **fields):
                if fields.get('number') == 2:
                    answers.append((ok, fields.get('warning', False), fields['say']))
            with patch.dict(os.environ, CHRONICLE_OPS_BACKUPS=str(self.state / 'backups')), \
                    patch.object(verify, 'compose', side_effect=[subprocess.CompletedProcess([], 0, n) for n in ('1', '0')]), \
                    patch.object(setup, 'query', side_effect=[None, error]), redirect_stdout(io.StringIO()):
                verify.verify_encryption(settings, report)
            expected = 'verify.restic.key-unchecked' if warning else 'verify.restic.key-mismatch'
            self.assertEqual(answers, [(False, warning, expected)])

    def test_verify_encrypted_keyring_and_capacity_do_not_use_legacy_files(self):
        from chronicle_ops import verify

        self.enroll()
        settings = read_env('.env')
        answers = []
        def report(ok, message, **fields):
            answers.append((ok, fields.get('say')))
        data = json.dumps({'database_bytes': 10, 'max_wal_bytes': 100, 'wal_bytes': 10})
        stats = subprocess.CompletedProcess([], 0, 'fs 1 2 30000000 20% /\n' + data)
        encrypted = subprocess.CompletedProcess([], 0, '1')
        plain = subprocess.CompletedProcess([], 0, '0')
        with patch.dict(os.environ, CHRONICLE_OPS_BACKUPS=str(self.state / 'backups')), \
                patch.object(verify, 'compose', side_effect=[encrypted, plain, stats]), \
                patch.object(verify, 'cached_verified_backup') as legacy, redirect_stdout(io.StringIO()):
            verify.verify_encryption(settings, report)
            self.assertIn((True, 'verify.restic.key-checked'), answers)
            self.assertIn('keyring-check', self.calls[-1][0])
            rows = verify.capacity_checks(settings, self.state / 'backups')
            self.assertIn(('backup', 'fail'), [r[:2] for r in rows])
            legacy.assert_not_called()
        with patch.object(verify, 'verified_backup') as legacy:
            self.assertEqual(verify.verify_backup(self.state / 'backups', 'study', '@daily',
                                                 report=report, restic=True), 1)
            legacy.assert_not_called()

    def test_password_recovery_needs_separate_consent_confirmation(self):
        self.enroll()
        for proof in ({}, {'continuity': False}, {'continuity': True}, {'live_consent': True},
                      {'continuity': 'true', 'live_consent': True}, {'continuity': True, 'live_consent': 'true'},
                      {'continuity': True, 'live_consent': False}, {'continuity': True, 'live_consent': True}):
            with self.subTest(proof=proof), patch.dict(self.proof, proof), \
                    patch.object(setup, 'getpass', return_value=self.answers[0]), redirect_stdout(io.StringIO()) as output:
                setup.check(self.state, '1')
                verified = proof.get('continuity') is True and proof.get('live_consent') is True
                self.assertIn('restored', output.getvalue())
                self.assertEqual('matched the independent record' in output.getvalue(), verified)
                self.assertEqual('Verify consent and withdrawals' in output.getvalue(), not verified)

    def test_supplied_copy_must_restore_exact_scheduled_backup(self):
        self.enroll()
        for index, password in enumerate(self.answers, 1):
            with patch.object(setup, 'getpass', return_value=password.lower().replace('-', '')), \
                    redirect_stdout(io.StringIO()) as output:
                setup.check(self.state, str(index))
                self.assertEqual(self.calls[-1][1], password + '\n')
                self.assertIn('restored', output.getvalue())
                self.assertNotIn(password, output.getvalue())
        for change in ({'manifest_id': 'e'*64}, {'repository_id': 'e'*64}, {'restored': False}):
            with patch.dict(self.proof, change), patch.object(setup, 'getpass', return_value=self.answers[1]), \
                    redirect_stdout(io.StringIO()) as output, self.assertRaises(ValueError):
                setup.check(self.state, '2')
            self.assertNotIn('restored', output.getvalue())
        self.live['manifest_id'] = None
        with patch.object(setup, 'getpass') as ask, self.assertRaises(ValueError):
            setup.check(self.state, '1')
        ask.assert_not_called()


if __name__ == '__main__':
    unittest.main()
