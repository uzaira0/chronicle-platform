"""Exercise installed replacement commands at the Compose boundary."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))

from chronicle_ops import backup_setup
from chronicle_ops import replacement_jobs as jobs
from chronicle_ops.receipts import write_json

RUN = ('run', '--rm', '--no-deps', '-T')
PYTHON = ('--entrypoint', 'python3', 'db-backup', '/restic_set.py')
SOURCE = {'repository_id': 'a' * 64, 'manifest_id': 'b' * 64, 'database': 'chronicle', 'system_identifier': '101',
          'release': '1.0', 'scheduled_at': '2026-12-15 12:00:00', 'phone_coverage_published': True}
TARGET = dict(SOURCE, manifest_id='c' * 64, system_identifier='202', scheduled_at='2026-12-15 12:01:00')


def status(receipt, **changes):
    live = dict(receipt, receipt=receipt, key_ids=['d' * 64, 'e' * 64], password_hash_prefix='fffff')
    return json.dumps(dict(live, **changes))


class ReplacementJobsTests(unittest.TestCase):
    def setUp(self):
        version = patch.dict(os.environ, CHRONICLE_OPS_VERSION='1.0')
        version.start()
        self.addCleanup(version.stop)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.state = Path(root.name)
        setup = self.state / '.chronicle-passwords/setup.json'
        setup.parent.mkdir(mode=0o700)
        entry = {'repository_id': SOURCE['repository_id'], 'key1_id': 'd' * 64, 'key2_id': 'e' * 64}
        write_json(setup, {'entries': {backup_setup.REPOSITORY: entry}, 'hashes': ['f' * 64, '1' * 64],
                           'locations': {backup_setup.REPOSITORY: '/backups'}})
        self.journal = self.state / '.chronicle-consent/replacement-202.json'
        self.journal.parent.mkdir(mode=0o700)
        self.record = {'request': {'target': '202', 'manifest_id': SOURCE['manifest_id']}, 'oid': 42, 'timeline': 1}
        mock = patch.object(backup_setup, 'invoke')
        self.invoke = mock.start()
        self.addCleanup(mock.stop)

    def test_lost_source_uses_registered_repository_without_source_connection(self):
        self.invoke.return_value = status(SOURCE)
        self.assertEqual(jobs.status(self.state, None, 'chronicle'), SOURCE)
        self.invoke.assert_called_once_with(*RUN, *PYTHON, 'status', dc=None, timeout=120)
        mismatches: list[dict[str, object]] = [
            {'key_ids': ['d' * 64]}, {'manifest_id': 'f' * 64}, {'release': '2.0'},
            {'database': 'other'}, {'system_identifier': '202'},
        ]
        for changes in mismatches:
            self.invoke.return_value = status(SOURCE, **changes)
            with self.assertRaises(ValueError):
                jobs.status(self.state, '101', 'chronicle')
        for invalid in (dict(SOURCE, release='2.0'), dict(SOURCE, unexpected='extra'),
                        dict(SOURCE, phone_coverage_published=1)):
            self.invoke.return_value = status(invalid)
            with self.assertRaises(ValueError):
                jobs.status(self.state, None, 'chronicle')

    def test_only_key_recovery_accepts_unpublished_verified_backup(self):
        for published in (False, True):
            receipt = dict(SOURCE, phone_coverage_published=published)
            self.invoke.return_value = status(receipt)
            self.assertEqual(jobs.status(self.state, '101', 'chronicle', key_only=True), receipt)
            if not published:
                with self.assertRaises(ValueError):
                    jobs.status(self.state, '101', 'chronicle')
            self.invoke.return_value = status(receipt, manifest_id='f' * 64)
            with self.assertRaises(ValueError):
                jobs.status(self.state, '101', 'chronicle', key_only=True)
        for invalid in (None, 0, 1, 'false'):
            self.invoke.return_value = status(dict(SOURCE, phone_coverage_published=invalid))
            with self.assertRaises(ValueError):
                jobs.status(self.state, '101', 'chronicle', key_only=True)

    def test_saved_password_only_on_stdin_and_proof_matches_project(self):
        password = backup_setup.generate()
        result = {'repository_id': SOURCE['repository_id'], 'manifest_id': SOURCE['manifest_id'],
                  'restored': True, 'continuity': True, 'live_consent': False}
        self.invoke.return_value = json.dumps(result)
        self.assertEqual(jobs.verify_saved_copy(SOURCE, password, live_consent=False), result)
        self.invoke.assert_called_once_with(*RUN, '-e', 'RESTIC_PASSWORD_FILE=/dev/stdin', *PYTHON,
                                            'verify', SOURCE['manifest_id'], password=password, timeout=3600)
        mismatches: list[dict[str, object]] = [
            {'live_consent': True}, {'restored': 1}, {'continuity': False},
            {'repository_id': '0' * 64}, {'manifest_id': '1' * 64},
        ]
        for changes in mismatches:
            self.invoke.return_value = json.dumps(dict(result, **changes))
            with self.assertRaises(ValueError):
                jobs.verify_saved_copy(SOURCE, password, live_consent=False)
        self.invoke.reset_mock()
        for invalid in ['', None, password + '\n']:
            with self.assertRaises(ValueError):
                jobs.verify_saved_copy(SOURCE, invalid, live_consent=True)
        self.invoke.assert_not_called()

    def test_source_sync_backup_and_seal(self):
        sealed = {'manifest_id': SOURCE['manifest_id'], 'system_identifier': '101', 'target': '202',
                  'sealed': True, 'activated': False}
        self.invoke.side_effect = ['', '', status(SOURCE), json.dumps(sealed)]
        jobs.consent_sync()
        receipt = jobs.isolated_backup(self.state, '101', 'chronicle')
        self.assertEqual(jobs.seal_source(receipt, '202'), sealed)
        self.assertEqual(self.invoke.call_args_list, [
            call(*RUN, *PYTHON, 'consent-sync', timeout=3600),
            call(*RUN, '--entrypoint', '/bin/bash', 'db-backup', '/backup.sh', timeout=3600),
            call(*RUN, *PYTHON, 'status', dc=None, timeout=120),
            call(*RUN, *PYTHON, 'seal-source', SOURCE['manifest_id'], '202', timeout=3600)])

    def test_stale_receipt_and_incomplete_source_seal_are_refused(self):
        self.invoke.side_effect = ['', status(SOURCE), json.dumps({
            'manifest_id': SOURCE['manifest_id'], 'system_identifier': '101', 'target': '202',
            'activated': False, 'sealed': False})]
        with self.assertRaises(ValueError):
            jobs.isolated_backup(self.state, '101', 'chronicle', previous=SOURCE['manifest_id'])
        with self.assertRaises(ValueError):
            jobs.seal_source(SOURCE, '202')

    def test_preview_pins_the_confirmed_bootstrap(self):
        proof = dict(manifest_id=SOURCE['manifest_id'], target='202', mode='offline')
        self.invoke.return_value = json.dumps(proof)
        self.assertEqual(jobs.recover_empty(SOURCE, '202', planned=False, preview_oid='42'), proof)
        self.invoke.assert_called_once_with(*RUN, *PYTHON, 'recover-empty', SOURCE['manifest_id'],
                                            '202', 'offline', 'preview', '42', timeout=3600)

    def test_unpublished_coverage_requires_quarantine_throughout(self):
        receipt = dict(SOURCE, phone_coverage_published=False)
        pin = 'c' * 64
        preview = dict(manifest_id=receipt['manifest_id'], target='202', mode='offline')
        self.invoke.return_value = json.dumps(preview)
        with self.assertRaisesRegex(ValueError, 'published coverage'):
            jobs.recover_empty(receipt, '202', planned=False, preview_oid='42')
        self.invoke.return_value = json.dumps(dict(preview, quarantine_pin=pin))
        jobs.recover_empty(receipt, '202', planned=False, preview_oid='42')
        proof = dict(manifest_id=receipt['manifest_id'], repository_id=receipt['repository_id'],
                     restored=True, continuity=False, live_consent=False, quarantine_pin=pin)
        self.invoke.return_value = json.dumps(proof)
        password = backup_setup.generate()
        jobs.verify_saved_copy(receipt, password, live_consent=False, quarantine_pin=pin)
        self.invoke.assert_called_with(*RUN, '-e', 'RESTIC_PASSWORD_FILE=/dev/stdin', *PYTHON,
                                       'verify-prefix', receipt['manifest_id'], pin, password=password, timeout=3600)
        self.invoke.return_value = json.dumps(dict(proof, system_identifier='202', timeline=1,
                                                   activated=False, phone_coverage_published=False))
        jobs.recover_empty(receipt, '202', planned=False, quarantine_pin=pin)
        self.invoke.reset_mock()
        for planned in (True, False):
            with self.assertRaisesRegex(ValueError, 'published coverage'):
                jobs.recover_empty(receipt, '202', planned=planned)
        self.invoke.assert_not_called()

    def test_recovery_only_returns_an_isolated_target(self):
        result = {'manifest_id': SOURCE['manifest_id'], 'system_identifier': '202', 'timeline': 1,
                  'restored': True, 'activated': False, 'phone_coverage_published': False}
        self.invoke.return_value = json.dumps(result)
        self.assertEqual(jobs.recover_empty(SOURCE, '202', planned=True), result)
        self.invoke.assert_called_once_with(*RUN, *PYTHON, 'recover-empty', SOURCE['manifest_id'], '202', 'planned', timeout=3600)
        mismatches: list[dict[str, object]] = [
            {'activated': True}, {'phone_coverage_published': True}, {'timeline': False},
            {'system_identifier': '101'},
        ]
        for changes in mismatches:
            self.invoke.return_value = json.dumps(dict(result, **changes))
            with self.assertRaises(ValueError):
                jobs.recover_empty(SOURCE, '202', planned=True)

    def test_target_backup_resumes_until_journal_complete_then_reuses_first_set(self):
        def invoke(*args, **kwargs):
            if args[-1] == '/backup.sh':
                write_json(self.journal, dict(self.record, completed=TARGET['manifest_id']))
                return ''
            return status(TARGET)

        self.invoke.side_effect = invoke
        write_json(self.journal, self.record)
        for _ in range(2):
            self.assertEqual(jobs.isolated_backup(self.state, '202', 'chronicle', previous=SOURCE['manifest_id'],
                                                  replacement=True), TARGET)
        self.assertEqual([c.args[-1] for c in self.invoke.call_args_list], ['/backup.sh', 'status', 'status'])
        for previous in ['1' * 64, None]:
            with self.assertRaises(ValueError):
                jobs.isolated_backup(self.state, '202', 'chronicle', previous=previous, replacement=True)
        self.invoke.side_effect = None
        self.invoke.return_value = status(dict(TARGET, manifest_id='2' * 64))
        with self.assertRaises(ValueError):
            jobs.isolated_backup(self.state, '202', 'chronicle', previous=SOURCE['manifest_id'], replacement=True)

    def test_lost_source_cannot_activate_or_grant(self):
        for planned in [False, None, 1, 'yes']:
            with self.assertRaises(ValueError):
                jobs.activate(TARGET, planned=planned)
            with self.assertRaises(ValueError):
                jobs.grant(TARGET, 42, planned=planned)
        for target in ['101', '--help', '']:
            with self.assertRaises(ValueError):
                jobs.seal_source(SOURCE, target)
            with self.assertRaises(ValueError):
                jobs.recover_empty(SOURCE, target, planned=False)
        self.invoke.assert_not_called()

    def test_activation_and_grant_are_separate_and_bound_to_the_first_target_set(self):
        target = {'manifest_id': TARGET['manifest_id'], 'system_identifier': '202'}
        activation = dict(target, activated=True)
        granted = dict(target, database='chronicle', oid=42, timeline=1, role='chronicle_app', connect=True)
        self.invoke.side_effect = [json.dumps(activation), '', json.dumps(granted)]
        self.assertEqual(jobs.activate(TARGET, planned=True), activation)
        self.assertEqual([c.args[-1] for c in self.invoke.call_args_list], ['202', 'consent-ready'])
        self.assertEqual(jobs.grant(TARGET, 42, planned=True), granted)
        self.assertEqual(self.invoke.call_args_list, [
            call(*RUN, *PYTHON, 'activate-replacement', TARGET['manifest_id'], '202', timeout=3600),
            call(*RUN, *PYTHON, 'consent-ready', timeout=3600),
            call(*RUN, *PYTHON, 'grant-replacement', TARGET['manifest_id'], '202', timeout=3600)])
        self.invoke.side_effect = None
        mismatches: list[dict[str, object]] = [
            {'oid': 43}, {'role': 'chronicle_admin'}, {'connect': 1}, {'database': 'other'},
        ]
        for changes in mismatches:
            self.invoke.return_value = json.dumps(dict(granted, **changes))
            with self.assertRaises(ValueError):
                jobs.grant(TARGET, 42, planned=True)
