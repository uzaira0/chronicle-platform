"""Synthetic launcher tests. No Compose processes or real credentials."""
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))

from chronicle_ops import backup_setup as setup
from chronicle_ops import password_replacement as replacement
from chronicle_ops.receipts import write_json


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.state = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.state)
        Path('.env').write_text('COMPOSE_FILE=docker-compose.yml:overlays/backups.yml:overlays/restic.yml:'
                                'overlays/restic-consent.yml:overlays/restic-copy.yml\nCHRONICLE_BACKUP_ENGINE=restic\n'
                                'CHRONICLE_CONSENT_AUTHORITY_DIR=.chronicle-consent\n'
                                'CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=.chronicle-receipts/signing.json\n'
                                f'CHRONICLE_OPTIONAL_BACKUP_DIR={self.state}/copy\n')
        self.settings = replacement.read_env('.env')
        self.journal = self.state / replacement.JOURNAL
        self.registration = self.journal.with_name('setup.json')
        self.pin = self.state / '.chronicle-consent/head.json'
        for parent in (self.journal.parent, self.pin.parent, self.state / '.chronicle-database'):
            parent.mkdir(mode=0o700)
        setup.write_text(self.state / '.chronicle-database/system-id', '123')
        self.second = '-'.join(['1234'] * 6)
        self.candidate = '-'.join(['WXYZ'] * 6)
        self.new_hash = setup.digest(self.candidate)
        self.original = {
            'hashes': [setup.digest('-'.join(['ABCD'] * 6)), setup.digest(self.second)],
            'entries': {setup.REPOSITORY: {'repository_id': 'a'*64, 'key1_id': 'b'*64, 'key2_id': 'c'*64},
                        setup.COPY: {'repository_id': 'd'*64, 'key1_id': 'e'*64, 'key2_id': 'f'*64}},
            'locations': {setup.REPOSITORY: str(self.state / 'backups'), setup.COPY: str(self.state / 'copy')}}
        self.proposed = {**self.original, 'hashes': [self.new_hash, setup.digest(self.second)], 'entries': {
            repo: {**entry, 'key1_id': str(i)*64}
            for i, (repo, entry) in enumerate(self.original['entries'].items(), 1)}}
        self.approval = {'intent_sha256': '3'*64, 'snapshot': '4'*64, 'digest': '5'*64}
        write_json(self.registration, self.original)
        write_json(self.pin, {'authority': {'system_identifier': '123', 'required': setup.REPOSITORY,
                                            'membership': self.original['entries']}})
        self.jobs = []
        self.nonces = set()
        self.project = 'fixture'
        stack.enter_context(patch.object(setup, 'check_storage'))
        stack.enter_context(patch.object(setup, 'check_optional'))
        stack.enter_context(patch.object(setup, 'require_terminal'))
        self.prompt = stack.enter_context(patch.object(setup, 'getpass', return_value=self.second))
        self.generate = stack.enter_context(patch.object(setup, 'generate', return_value=self.candidate))
        self.copies = Mock(return_value='verified')
        self.location = stack.enter_context(patch.object(setup, 'recovery_location'))
        stack.enter_context(patch.dict(os.environ, CHRONICLE_OPS_PROJECT=self.project))
        self.invoke = stack.enter_context(patch.object(setup, 'invoke', side_effect=self.handoff))
        self.save = stack.enter_context(patch.object(replacement.delivery, 'acknowledge', return_value=True))

    def transaction(self):
        raw = self.journal.read_text()
        self.assertNotIn(self.candidate, raw)
        self.assertNotIn(self.second, raw)
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        tx = json.loads(raw)
        self.nonces.add(tx['nonce'])
        return tx

    def private(self):
        return self.state / replacement.PRIVATE / self.transaction()['nonce']

    def handoff(self, *args, password, dc=None):
        if args[-1] == '--refresh-backup-password':
            self.assertEqual(password, self.new_hash)
            self.assertEqual(self.transaction()['phase'], 'complete')
            return ''
        if args[-1] == 'verify-password-copies':
            return self.copies(password)
        tx = self.transaction()
        self.assertEqual(args[-2], 'secrets-init')
        self.assertNotIn(self.candidate, repr(args))
        self.assertEqual(password.splitlines(), [tx['nonce'], self.original['hashes'][0],
                                                 self.new_hash, self.candidate])
        if args[-1] == '--stage-backup-password':
            self.assertEqual(tx['phase'], 'staging')
            self.assertEqual(json.loads(self.registration.read_text()), self.original)
        else:
            self.assertEqual(args[-1], '--commit-backup-password')
            self.assertIn(tx['phase'], ('prepared', 'retiring'))
            self.assertEqual(json.loads(self.registration.read_text()), self.proposed)

    def job(self, phase, nonce, original, password2, candidate):
        self.jobs.append(phase)
        tx = self.transaction()
        self.assertEqual(tx['nonce'], nonce)
        self.assertEqual(tx['binding']['system'], '123')
        self.assertEqual(tx['binding']['project'], self.project)
        self.assertIs(tx['confirmed_saved'], True)
        self.assertEqual((original, password2, candidate), (self.original, self.second, self.candidate))
        current = json.loads(self.registration.read_text())
        if phase == 'prepare':
            self.assertEqual(tx['phase'], 'preparing')
            self.assertEqual(current, self.original)
            write_json(self.pin, {'authority': {'system_identifier': '123', 'required': setup.REPOSITORY,
                                                     'membership': self.proposed['entries']},
                                      'digest': self.approval['digest'], 'snapshot': self.approval['snapshot']})
        else:
            self.assertEqual((phase, tx['phase']), ('retire', 'retiring'))
            self.assertEqual(current, self.proposed)
            self.assertEqual(tx['approval'], self.approval)
            self.assertTrue(self.copies.called)
        return self.proposed, self.approval

    def replace(self, job=None):
        return replacement.replace_password(self.state, self.settings, job or self.job)

    def finish(self):
        self.assertIs(self.replace(), True)
        self.assertEqual(json.loads(self.registration.read_text()), self.proposed)
        self.assertFalse(self.journal.exists())
        self.assertEqual(list((self.state / replacement.PRIVATE).iterdir()), [])
        self.assertEqual(len(self.nonces), 1)
        self.generate.assert_called_once()
        for repo, entry in self.proposed['entries'].items():
            self.location.assert_any_call(repo, entry)

    def test_two_locations(self):
        self.finish()
        self.assertEqual(self.jobs, ['prepare', 'retire'])
        self.save.assert_called_once()
        self.assertEqual([call.args[-1] for call in self.invoke.call_args_list if call.args[-1].startswith('--')],
                         ['--stage-backup-password', '--commit-backup-password'])
        self.copies.assert_called_with(self.new_hash)

    def test_quit_then_resume_with_same_private_file(self):
        self.save.side_effect = (False, True)
        self.assertIs(self.replace(), False)
        self.assertFalse(self.jobs)
        self.assertFalse(self.transaction()['confirmed_saved'])
        self.assertEqual(self.private().read_text(), self.candidate)
        self.assertEqual(self.private().stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.private().parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(self.journal.parent, self.private().parents)
        self.finish()
        self.assertEqual(self.prompt.call_count, 2)

    def test_wrong_second_or_overlapping_restore_refused(self):
        self.prompt.return_value = self.candidate
        with self.assertRaises(ValueError):
            self.replace()
        write_json(self.state / replacement.PASSWORD_REPAIR, {})
        with self.assertRaises(ValueError):
            self.replace()
        self.prompt.assert_called_once()
        self.assertFalse(self.journal.exists())
        self.invoke.assert_not_called()

    def test_changed_private_file_or_project_blocks_work(self):
        self.save.return_value = False
        self.assertFalse(self.replace())
        self.save.return_value = True
        self.private().chmod(0o644)
        with self.assertRaises(ValueError):
            self.replace()
        self.private().chmod(0o600)
        self.private().write_text(self.second)
        with self.assertRaises(ValueError):
            self.replace()
        self.private().write_text(self.candidate)
        os.environ['CHRONICLE_OPS_PROJECT'] = 'other'
        with self.assertRaises(ValueError):
            self.replace()
        self.assertEqual(self.invoke.call_count, 1)
        self.assertFalse(self.jobs)

    def test_crash_after_candidate_written(self):
        def interrupted(path, data):
            if data['phase'] == 'staging':
                raise InterruptedError
            write_json(path, data)
        with patch.object(replacement, 'write_json', side_effect=interrupted), self.assertRaises(InterruptedError):
            self.replace()
        self.assertEqual(self.transaction()['phase'], 'creating')
        self.finish()

    def test_short_write_retries_before_staging_without_orphans(self):
        original_write = os.write

        def short_write(fd, data):
            return original_write(fd, data[:9] if data == self.candidate.encode() else data)

        with patch.object(os, 'write', short_write), self.assertRaises(ValueError):
            self.replace()
        self.assertEqual(self.transaction()['phase'], 'creating')
        self.assertEqual(self.private().read_text(), self.candidate[:9])
        self.assertEqual(list(self.private().parent.iterdir()), [self.private()])
        self.invoke.assert_not_called()
        self.save.assert_not_called()
        self.generate.reset_mock()
        self.finish()

    def test_crash_after_successor_published(self):
        def interrupted(*args):
            self.job(*args)
            raise InterruptedError
        with self.assertRaises(InterruptedError):
            self.replace(interrupted)
        self.assertEqual(self.transaction()['phase'], 'preparing')
        self.finish()
        self.save.assert_called_once()
        self.assertEqual(self.jobs, ['prepare', 'prepare', 'retire'])

    def test_crash_after_registration_switch(self):
        def interrupted(path, data):
            write_json(path, data)
            if path == self.registration:
                raise InterruptedError
        with patch.object(replacement, 'write_json', side_effect=interrupted), self.assertRaises(InterruptedError):
            self.replace()
        self.assertEqual(self.transaction()['phase'], 'prepared')
        self.finish()
        self.assertEqual(self.jobs, ['prepare', 'retire'])

    def test_missing_server_copy_or_changed_pin_blocks_retirement(self):
        self.copies.return_value = 'missing'
        with self.assertRaises(ValueError):
            self.replace()
        self.copies.return_value = 'verified'
        write_json(self.pin, {**json.loads(self.pin.read_text()), 'digest': '9'*64})
        with self.assertRaises(ValueError):
            self.replace()
        self.assertEqual(self.jobs, ['prepare'])
        self.location.assert_not_called()

    def test_changed_second_key_rejected_even_with_matching_pin(self):
        self.proposed['entries'][setup.COPY]['key2_id'] = '9'*64
        with self.assertRaises(ValueError):
            self.replace()
        self.assertEqual(json.loads(self.registration.read_text()), self.original)
        self.assertEqual(self.jobs, ['prepare'])

    def test_crash_after_retiring_reproves_without_preparing_again(self):
        def interrupted(*args):
            result = self.job(*args)
            if args[0] == 'retire':
                raise InterruptedError
            return result
        with self.assertRaises(InterruptedError):
            self.replace(interrupted)
        self.location.assert_not_called()
        self.assertEqual(self.transaction()['phase'], 'retiring')
        self.finish()
        self.assertEqual(self.jobs, ['prepare', 'retire', 'retire'])
        self.save.assert_called_once()

    def test_interrupted_cleanup_after_private_unlink(self):
        original = Path.unlink
        def interrupted(path, *args, **kwargs):
            if path == self.journal:
                raise InterruptedError
            original(path, *args, **kwargs)
        with patch.object(Path, 'unlink', interrupted), self.assertRaises(InterruptedError):
            self.replace()
        self.assertEqual(self.transaction()['phase'], 'complete')
        self.assertFalse(self.private().exists())
        self.finish()
        self.assertEqual(self.jobs, ['prepare', 'retire'])
