"""Release signer credential selection using only synthetic keys and a fake Keychain."""
import os
from pathlib import Path
import pty
import secrets
import subprocess
import tempfile
import unittest

from host_tools import modern_bash
from test_publish_promotion import Promotion

ROOT = Path(__file__).resolve().parents[2]
SIGN = ROOT / 'scripts/sign-slh-checksum.sh'


class PublishSlhSigningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.key = self.root / 'fixture.key'
        self.public = self.root / 'fixture.pub'
        self.checksum = self.root / 'bundle.sha256'
        self.checksum.write_bytes(b'synthetic checksum\n')
        self.output = self.root / 'bundle.sha256.slh-dsa'
        self.trace = self.root / 'calls'
        self.secret = secrets.token_urlsafe(36).encode() + b'\n'
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('CHRONICLE_RELEASE_SLH_')}
        self.env.update(PATH=str(self.root) + os.pathsep + self.env['PATH'], TRACE=str(self.trace),
                        PLATFORM='Darwin', CHRONICLE_RELEASE_SLH_KEYCHAIN_ACCOUNT='fixture-account')
        self.stub('uname', 'echo "$PLATFORM"')
        self.stub('security', """
printf '%s\\n' "$*" >>"$TRACE"
test -z "${MISSING:-}" || exit 44
if test "${!#}" = -w; then
    cat <&"$STORE_FD"
    test -z "${DENIED:-}" || exit 1
fi""")
        self.generate(encrypted=True)

    def stub(self, name, script):
        path = self.root / name
        path.write_text('#!/usr/bin/env bash\n' + script + '\n')
        path.chmod(0o700)

    def generate(self, encrypted):
        args = ['openssl', 'genpkey', '-algorithm', 'SLH-DSA-SHAKE-256s', '-out', self.key, '-outpubkey', self.public]
        if encrypted:
            args.extend(['-aes-256-cbc', '-pass', 'fd:0'])
        subprocess.run(args, input=self.secret, check=True, capture_output=True, timeout=15)

    def sign(self, *, explicit=None, stdin=subprocess.DEVNULL, **env):
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, self.secret if explicit is None else explicit)
        finally:
            os.close(write_fd)
        try:
            if explicit is not None:
                env['CHRONICLE_RELEASE_SLH_PASSPHRASE_FD'] = str(read_fd)
            # publish-images.sh runs the signer with the bash on PATH.
            result = subprocess.run([modern_bash(), SIGN, self.key, self.checksum, self.output], stdin=stdin,
                                    env=dict(self.env, STORE_FD=str(read_fd), **env), pass_fds=(read_fd,),
                                    capture_output=True, timeout=15)
        finally:
            os.close(read_fd)
        self.assertNotIn(self.secret.strip(), result.stdout + result.stderr)
        return result

    def verify(self):
        subprocess.run(['openssl', 'pkeyutl', '-verify', '-rawin', '-pubin', '-inkey', self.public,
                        '-in', self.checksum, '-sigfile', self.output], check=True, capture_output=True, timeout=60)

    def test_macos_keychain_password_signs(self):
        result = self.sign()
        self.assertEqual(0, result.returncode, result.stderr)
        self.verify()
        self.assertIn('find-generic-password -a fixture-account -s chronicle-release-slh-dsa-passphrase -w',
                      self.trace.read_text().splitlines())

    def test_descriptor_takes_precedence_on_macos_and_linux(self):
        for platform in ('Darwin', 'Linux'):
            with self.subTest(platform=platform):
                self.assertEqual(0, self.sign(explicit=self.secret, PLATFORM=platform).returncode)
                self.verify()
                self.output.unlink()
                self.assertNotEqual(0, self.sign(explicit=b'wrong\n', PLATFORM=platform).returncode)
                self.assertFalse(self.output.exists())
                self.assertFalse(self.trace.exists())

    def test_missing_and_denied_keychain_leave_no_signature(self):
        for error in ('MISSING', 'DENIED'):
            with self.subTest(error=error):
                self.assertNotEqual(0, self.sign(**{error: '1'}).returncode)
                self.assertFalse(self.output.exists())

    def test_unencrypted_key_and_interactive_fallback(self):
        self.generate(encrypted=False)
        self.assertEqual(0, self.sign(PLATFORM='Linux').returncode)
        self.assertFalse(self.trace.exists())
        self.verify()
        self.output.unlink()
        self.stub('openssl', 'for option in "$@"; do [[ "$option" != "-passin" ]] || exit 2; done\n'
                             'printf synthetic > "${!#}"')
        master, terminal = pty.openpty()
        try:
            result = self.sign(MISSING='1', stdin=terminal)
        finally:
            os.close(terminal)
            os.close(master)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_dry_run_lists_signer_without_querying_keychain(self):
        result = subprocess.run(['bash', ROOT / 'scripts/publish-images.sh', '9999.1.1', '--dry-run'],
                                env=self.env, capture_output=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(b'sign-slh-checksum.sh', result.stdout)
        self.assertFalse(self.trace.exists())

    def test_promotion_uses_only_public_keys(self):
        checkout = self.root / 'promotion'
        checkout.mkdir()
        promotion = Promotion(checkout)
        self.addCleanup(promotion.api.close)
        env = promotion.environment
        result = promotion.promote(PATH=str(self.root) + os.pathsep + env['PATH'],
                                   TRACE=str(self.trace), PLATFORM='Darwin')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(promotion.promoted)
        self.assertFalse(self.trace.exists())
