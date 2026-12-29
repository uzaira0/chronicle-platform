"""Drive the installed parser, operation lock and durable journal with isolated job doubles."""
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))
from chronicle_ops import common, replacement as operation
from chronicle_ops.__main__ import main
from chronicle_ops.receipts import write_json


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        self.state = Path(folder).resolve()
        stack.enter_context(patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state), CHRONICLE_OPS_PROJECT='study'))
        self.journal = self.state / operation.JOURNAL
        directory = self.state / '.chronicle-passwords'
        directory.mkdir(mode=0o700)
        write_json(directory / 'setup.json', dict(entries={'/backups/restic': {}}, hashes=['a'*64, 'b'*64]))
        for name in ('jobs', 'target', 'source'):
            setattr(self, name, stack.enter_context(patch.object(operation, name, autospec=True)))
        for name in ('require_terminal', 'require_fresh_registration', 'supplied', 'fresh_restic_supported'):
            stack.enter_context(patch.object(operation.setup, name, return_value=True))
        self.config = {'services': {'postgres': {'image': 'pg'}, 'db-backup': {
            'image': 'backup', 'environment': {'RELEASE_VERSION': 'v1'}}}}
        stack.enter_context(patch.object(operation.db, 'config_json', return_value=self.config))
        manifest = dict(images=dict(postgres='pg', backup='backup'), release_version='v1')
        stack.enter_context(patch.object(operation.db, 'read_manifest', return_value=(manifest, None)))
        stack.enter_context(patch.object(operation.db, 'require_no_restore'))
        self.target._database.return_value = 'chronicle'
        self.target.prepare_target.return_value = dict(system_id='22', bootstrap_oid='88')
        self.target.verify_target.return_value = '77'
        self.source.preflight_source.return_value = ('pg', '88', 'a'*64)
        self.manifest = 'f'*64
        self.jobs.status.return_value = dict(manifest_id=self.manifest)
        self.jobs.isolated_backup.return_value = dict(manifest_id='1'*64)
        self.jobs.recover_empty.return_value = dict(timeline=1)
        self.jobs.replacement_record.return_value = dict(oid=77, timeline=1)
        self.jobs.grant.return_value = dict(timeline=1)

    def step(self, action, *args):
        fd = common.acquire_operation_lock(self.state, replacement=True)
        try:
            return main(['replacement', action, 'study', '11', *args])
        finally:
            common.release_operation_lock(fd)

    def test_grant_resume_after_activation_and_wrong_approval(self):
        self.step('prepare')
        with self.assertRaisesRegex(ValueError, 'Encrypted recovery'):
            common.acquire_operation_lock(self.state)
        self.jobs.grant.side_effect = InterruptedError
        with self.assertRaises(InterruptedError):
            self.step('restore', '22', self.manifest)
        with self.assertRaises(ValueError):
            self.step('restore', '22', '2'*64)
        self.jobs.grant.side_effect = None
        self.step('restore', '22', self.manifest)
        self.jobs.activate.assert_called_once()
        self.assertEqual([c.kwargs for c in self.jobs.recover_empty.call_args_list],
                         [dict(planned=True, preview_oid='88'), dict(planned=True)])
        self.jobs.isolated_backup.assert_called_once()
        self.assertEqual(self.jobs.verify_saved_copy.call_count, 2)
        self.assertFalse(self.journal.exists())
        self.assertFalse(operation.ingress.fence_path(self.state).exists())
        common.release_operation_lock(common.acquire_operation_lock(self.state))

    def test_wrong_backup_image_stops_before_seal(self):
        self.config['services']['db-backup']['image'] = 'old'
        with self.assertRaises(ValueError):
            self.step('seal', '22')
        self.source.preflight_source.assert_not_called()
        self.assertFalse(self.journal.exists())

    def test_preexisting_ingress_fence_survives_grant(self):
        operation.ingress.close_ingress(self.state)
        self.step('prepare')
        self.step('restore', '22', self.manifest)
        self.assertTrue(operation.ingress.fence_path(self.state).exists())

    def test_newer_consent_keeps_offline_copy_quarantined_on_retry(self):
        pin = 'c'*64
        self.jobs.recover_empty.return_value = dict(timeline=1, quarantine_pin=pin)
        self.jobs.replacement_record.return_value = dict(oid=77, timeline=1, origin_pin=pin, quarantine_pin=pin)
        self.step('prepare')
        for _ in range(2):
            self.step('offline', '22', self.manifest)
            self.assertTrue(operation.ingress.fence_path(self.state).exists())
            self.assertTrue(self.journal.exists())
        self.assertEqual([c.kwargs for c in self.jobs.verify_saved_copy.call_args_list],
                         [dict(live_consent=False, quarantine_pin=pin)] * 2)
        self.assertEqual([c.kwargs for c in self.jobs.recover_empty.call_args_list],
                         [dict(planned=False, preview_oid='88')] + [dict(planned=False, quarantine_pin=pin)] * 2)
        self.jobs.isolated_backup.assert_not_called()
        self.jobs.grant.assert_not_called()
        self.jobs.activate.assert_not_called()

    def test_loss_cannot_switch_to_planned_or_admit_access(self):
        self.step('prepare')
        for _ in range(2):
            self.step('offline', '22', self.manifest)
        with self.assertRaises(ValueError):
            self.step('restore', '22', self.manifest)
        self.jobs.activate.assert_not_called()
        self.jobs.grant.assert_not_called()
        self.assertTrue(operation.ingress.fence_path(self.state).exists())
        self.assertTrue(self.journal.exists())

    def test_offline_refreshes_only_a_stale_preview_then_checks_both_saved_passwords(self):
        self.step('prepare')
        reason = 'Encrypted backup check failed: no verified server copy of backup password 1 at a required location'
        stale = subprocess.CompletedProcess([], 1, stderr='private detail\n' + reason + '\n')
        ok = subprocess.CompletedProcess([], 0, stdout='')
        def recover(*args, **kwargs):
            if 'preview_oid' in kwargs:
                operation.setup.invoke('/restic_set.py', 'recover-empty', 'preview')
            return dict(timeline=1)
        self.jobs.recover_empty.side_effect = recover
        with patch.object(operation.setup, 'compose', side_effect=[stale, ok, ok]) as dc:
            self.step('offline', '22', self.manifest)
        preview, refresh, retry = dc.call_args_list
        self.assertEqual(preview, retry)
        self.assertEqual(refresh.args, ('run', '--rm', '--no-deps', '-T', 'secrets-init', '--refresh-backup-password'))
        self.assertEqual(refresh.kwargs['input'], 'a' * 64 + '\n')
        self.assertEqual(2, self.jobs.verify_saved_copy.call_count)
        self.target.preserve_bootstrap.assert_called_once()
        self.jobs.activate.assert_not_called()
        self.jobs.grant.assert_not_called()

    def test_offline_refuses_unverified_copies_and_never_retries_other_errors(self):
        self.step('prepare')
        before = self.journal.read_bytes()
        reason = 'Encrypted backup check failed: no verified server copy of backup password 1 at a required location'
        self.jobs.recover_empty.side_effect = lambda *a, **kw: operation.setup.invoke('/restic_set.py', 'recover-empty')
        for failures, expected in (([reason + ' private detail'], 'Backup check did not finish'),
                                   ([reason, '  ✖ Check every configured server copy of backup password 1'], 'backup password 1'),
                                   ([reason, None, reason], 'backup password 1')):
            results = [subprocess.CompletedProcess([], int(bool(line)), stdout='', stderr='private detail\n' + (line or ''))
                       for line in failures]
            with self.subTest(attempts=len(results)), patch.object(operation.setup, 'compose', side_effect=results) as dc:
                with self.assertRaisesRegex(ValueError, expected) as error:
                    self.step('offline', '22', self.manifest)
                self.assertNotIn('private detail', str(error.exception))
                self.assertEqual(len(results), dc.call_count)
                self.assertEqual(before, self.journal.read_bytes())
                self.target.preserve_bootstrap.assert_not_called()
                self.jobs.verify_saved_copy.assert_not_called()
                self.assertTrue(operation.ingress.fence_path(self.state).exists())

    def test_lost_seal_reply_never_takes_another_backup(self):
        self.source.prepare_source.side_effect = [False, False, True, True]
        self.jobs.seal_source.side_effect = [InterruptedError, {}]
        with self.assertRaises(InterruptedError):
            self.step('seal', '22')
        with self.assertRaises(ValueError):
            self.step('seal', '33')
        self.step('seal', '22')
        self.jobs.isolated_backup.assert_called_once()
        self.assertTrue(self.journal.exists())

    def test_changed_target_oid_refuses_backup(self):
        self.step('prepare')
        self.target.verify_target.return_value = '999'
        with self.assertRaises(ValueError):
            self.step('restore', '22', self.manifest)
        self.jobs.isolated_backup.assert_not_called()
        self.assertTrue(self.journal.exists())
