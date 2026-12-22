import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import test_backup_password_use as fixture
import key_job
from chronicle_ops.receipts import write_json


class ReplacementJob(unittest.TestCase):
    def setUp(self):
        case = fixture.PasswordUseTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.nonce = 'd' * 32
        self.authority = case.setup.parent.parent / 'authority'
        self.authority.mkdir(mode=0o700)
        self.source = dict(system_identifier='123', timeline=1, database='study')
        self.path = case.setup.with_name('replace-1.json')
        write_json(case.setup, case.record)
        self.result = (case.record, {'snapshot': 'a'*64})
        self.attempt = dict(nonce=self.nonce, phase='retiring', binding=dict(system='123', project='study'),
                            original_setup=case.record, proposed_setup=case.record, approval=self.result[1],
                            confirmed_saved=True, candidate_sha256=case.record['hashes'][0])
        write_json(self.path, self.attempt)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, CHRONICLE_CONSENT_AUTHORITY_DIR=str(self.authority)))
        stack.enter_context(patch.object(key_job.backup, 'postgres', return_value='study'))
        self.source_check = stack.enter_context(patch.object(key_job.backup, 'consent_source', return_value=self.source))
        stack.enter_context(patch.object(key_job.backup, 'repositories', side_effect=lambda: iter([case.required, case.optional])))
        self.check = stack.enter_context(patch.object(key_job.backup, 'check_password_use'))
        self.retire = stack.enter_context(patch.object(key_job.key_recovery, 'retire_successor'))
        self.proofs = Mock()
        self.proofs.verify_backups.return_value = set(case.members)

    def job(self, phase='retire'):
        try:
            return key_job.run(phase, self.nonce, 'study', self.case.second, self.case.first, self.proofs, 7)
        finally:
            self.assertEqual(os.environ['RESTIC_PASSWORD_FILE'], str(self.case.cached))

    def test_missing_mirror_or_changed_source_never_retires(self):
        with patch.object(self.source_check, 'side_effect', [self.source, dict(self.source, timeline=2)]):
            with self.assertRaises(ValueError):
                self.job()
        self.source_check.side_effect = None
        self.case.mirror.unlink()
        with self.assertRaisesRegex(ValueError, 'server copy'):
            self.job()
        self.retire.assert_not_called()

    def test_missing_backup_or_acknowledgment_never_retires(self):
        self.proofs.verify_backups.return_value = set()
        with self.assertRaisesRegex(ValueError, 'every location'):
            self.job()
        write_json(self.path, dict(self.attempt, confirmed_saved=False))
        with self.assertRaisesRegex(ValueError, 'confirmed'):
            self.job()
        self.retire.assert_not_called()

    def test_verifies_before_removal_and_checks_final_ordinary_membership(self):
        self.assertEqual(self.job(), self.result)
        self.proofs.verify_backups.assert_called_once()
        self.retire.assert_called_once()
        self.assertEqual(self.retire.call_args.kwargs['backup_fd'], 7)
        self.assertEqual(self.check.call_count, 2)

    def test_prepare_uses_separate_private_files_for_successor_and_backup(self):
        write_json(self.path, dict(self.attempt, phase='preparing'))
        seen = []

        def check_file(expected, result):
            def check(*args, **kwargs):
                path = Path(os.environ['RESTIC_PASSWORD_FILE'])
                self.assertEqual(path.read_text(), expected)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                seen.append(path)
                return result
            return check

        self.proofs.prove_backups.side_effect = check_file(self.case.first, set(self.case.members))
        with patch.object(key_job.key_recovery, 'prove_successor', side_effect=check_file(self.case.second, self.result)), \
                patch.object(key_job.consent_check, 'sync', side_effect=check_file(self.case.second, None)) as sync:
            self.assertEqual(self.job('prepare'), self.result)
            sync.assert_called_once_with(self.case.required, 'study', self.source, startup=True)
            write_json(self.authority / self.nonce / 'consent-parent.json', {})
            self.assertEqual(self.job('prepare'), self.result)
            sync.assert_called_once()
        self.assertEqual(len(set(seen)), 4)
        self.assertFalse(any(p.exists() for p in seen))
        self.retire.assert_not_called()
