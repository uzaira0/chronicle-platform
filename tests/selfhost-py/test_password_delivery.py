"""Private launcher handoff with disposable files and a synthetic Compose seam."""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))

from chronicle_ops import backup_setup as setup
from chronicle_ops import password_delivery as delivery


class PasswordDeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.targets = []
        for name in ('state', 'mirror'):
            folder = self.root / name / '.chronicle-passwords'
            folder.mkdir(mode=0o700, parents=True)
            self.targets.append([str(folder), folder.stat().st_dev, folder.stat().st_ino])
        self.binding = {'project': 'fixture', 'targets': self.targets}
        self.nonce = '1' * 32
        self.original, self.second, self.candidate = ('-'.join([code] * 6) for code in ('ABCD', '1234', 'WXYZ'))
        self.hashes = [setup.digest(p) for p in (self.original, self.second)]
        self.expected = setup.digest(self.candidate)
        env = patch.dict(os.environ, TERM='xterm', NO_COLOR='1', CHRONICLE_OPS_PROJECT='fixture')
        env.start()
        self.addCleanup(env.stop)

    def show(self):
        return delivery.acknowledge('/backups/restic', self.candidate, self.hashes,
                                    expected_digest=self.expected, created=date(2026, 12, 15))

    def test_candidate_rejects_either_registered_code_and_has_canonical_format(self):
        with patch.object(setup, 'generate', side_effect=[self.original, self.second, self.candidate]):
            self.assertEqual(delivery.generate_candidate(self.hashes), self.candidate)
        self.assertRegex(delivery.generate_candidate(self.hashes), r'^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){5}$')

    def test_requires_private_terminal_and_exact_candidate_before_display(self):
        with redirect_stdout(io.StringIO()) as output, patch('builtins.input') as prompt:
            with patch.object(sys.stdin, 'isatty', return_value=False), self.assertRaises(ValueError):
                self.show()
            with patch.object(setup, 'require_terminal'):
                for wrong in ('lowercase', self.original, self.second, self.candidate + '\n'):
                    with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                        delivery.acknowledge('/backups/restic', wrong, self.hashes, expected_digest=self.expected)
            prompt.assert_not_called()
        self.assertEqual(output.getvalue(), '')

    def test_only_explicit_s_acknowledges_and_resume_never_generates(self):
        with patch.object(setup, 'require_terminal'), patch.object(setup, 'generate', side_effect=AssertionError), \
                patch('socket.gethostname', return_value='server#1'), redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()) as errors, \
                patch('builtins.input', side_effect=['', '', 'Y', 'B', '', 'Q', '', ' S ']):
            self.assertFalse(self.show())
            self.assertTrue(self.show())
        text = output.getvalue()
        self.assertEqual(text.count(self.candidate), 5)
        self.assertEqual(text.count('\x1b[?1049h'), text.count('\x1b[?1049l'))
        self.assertIn(f'server_1 backup password 1 ({setup.code(self.expected[:5])}).txt', text)
        self.assertIn('2026-12-15', text)
        self.assertIn('/backups/restic', text)
        for private in (self.original, self.second, self.expected, *self.hashes):
            self.assertNotIn(private, text)
        self.assertEqual(errors.getvalue(), '')

    def test_interruption_returns_to_original_screen_and_cannot_confirm(self):
        for interruption in (EOFError, KeyboardInterrupt):
            with patch.object(setup, 'require_terminal'), redirect_stdout(io.StringIO()) as output, \
                    patch('builtins.input', side_effect=['', interruption]), self.assertRaises(interruption):
                self.show()
            self.assertTrue(output.getvalue().endswith('\x1b[?1049l'))

    def test_plain_terminal_cancel_before_showing_candidate(self):
        with patch.object(setup, 'require_terminal'), patch.dict(os.environ, TERM='dumb'), \
                patch('builtins.input', side_effect=['S', 'q']), redirect_stdout(io.StringIO()) as output:
            self.assertFalse(self.show())
        self.assertNotIn(self.candidate, output.getvalue())
        self.assertNotIn('\x1b', output.getvalue())

    def deliver(self, dc, commit=False):
        delivery.deliver(self.binding, self.nonce, self.hashes[0], self.candidate,
                         expected_digest=self.expected, commit=commit, dc=dc)

    def test_both_phases_send_four_fields_only_via_stdin(self):
        for count in (1, 2):
            self.binding['targets'] = self.targets[:count]
            for commit, action in ((False, '--stage-backup-password'), (True, '--commit-backup-password')):
                dc = Mock(return_value=subprocess.CompletedProcess([], 0, 'private', 'private'))
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    self.deliver(dc, commit)
                dc.assert_called_once()
                args, kwargs = dc.call_args
                self.assertEqual(args[:4], ('run', '--rm', '--no-deps', '-T'))
                self.assertEqual(args[-2:], ('secrets-init', action))
                self.assertEqual(args[4:-2], tuple(item for row, mount in zip(self.targets[:count],
                                 ('/install-password', '/mirror-password')) for item in ('-v', f'{row[0]}:{mount}:z')))
                expected = '\n'.join((self.nonce, self.hashes[0], self.expected, self.candidate, ''))
                self.assertEqual(kwargs.pop('input'), expected)
                self.assertEqual(len(expected), 193)
                self.assertTrue(kwargs['capture'])
                self.assertEqual(kwargs['stderr'], subprocess.PIPE)
                for private in (self.candidate, self.original, self.second, self.expected, self.nonce, *self.hashes):
                    self.assertNotIn(private, str((args, kwargs)))
                self.assertEqual(output.getvalue() + errors.getvalue(), '')

    def test_staged_candidate_reopens_unchanged_and_the_service_accepts_the_handoff(self):
        from test_backup_key_stage import PasswordStageTests

        # Drive the real shell helper on its synthetic writable trees instead of launching Compose.
        service = PasswordStageTests()
        self.addCleanup(service.doCleanups)
        service.setUp()
        self.nonce = service.nonce

        def dc(*args, **options):
            service.invoke(args[-1], message=options['input'])
            return subprocess.CompletedProcess(args, 0, '', '')

        self.deliver(dc)
        self.assertEqual(service.cached.read_text(), self.original)
        self.assertEqual((service.work(service.state) / 'password').read_text(), self.candidate)
        with patch.object(setup, 'require_terminal'), patch.object(setup, 'generate', side_effect=AssertionError), \
                redirect_stdout(io.StringIO()), patch('builtins.input', side_effect=['', 'Q', '', 'S']):
            self.assertFalse(self.show())
            self.deliver(dc)
            self.assertTrue(self.show())
        service.register(self.candidate)
        self.deliver(dc, commit=True)
        service.check_cache(service.primary, service.second)

    def test_refuses_changed_target_hash_nonce_or_project_before_running(self):
        dc = Mock()
        for attribute, wrong in (('nonce', self.nonce + '\n'), ('expected', self.hashes[1]),
                                 ('candidate', self.candidate.lower())):
            with patch.object(self, attribute, wrong), self.assertRaises(ValueError):
                self.deliver(dc)
        with patch.dict(self.binding, project='another'), self.assertRaises(ValueError):
            self.deliver(dc)
        self.targets[1][2] += 1
        with self.assertRaises(ValueError):
            self.deliver(dc)
        dc.assert_not_called()

    def test_compose_errors_do_not_echo_private_input(self):
        for dc in (Mock(side_effect=subprocess.TimeoutExpired([self.candidate], 1)),
                   Mock(return_value=subprocess.CompletedProcess([], 1, self.expected, self.candidate))):
            with self.assertRaises(ValueError) as error:
                self.deliver(dc)
            self.assertNotIn(self.candidate, str(error.exception))
            self.assertNotIn(self.expected, str(error.exception))
