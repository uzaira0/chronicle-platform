"""Recover a release signer using an independently authenticated public key."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from chronicle_ops import release, slh_signature, update
from chronicle_ops.dump import file_sha256
from slh_fixture import slh_keygen, slh_sign
from test_release import complete_update_fixture
from update_fixture import prepare_update


class SlhRecoveryTests(unittest.TestCase):
    version = '2099.1.2'

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.fixture = prepare_update(self.root, self.version)
        (self.fixture.release / 'release-manifest.json').write_text(json.dumps(
            {'release_version': release.UPGRADE_FROM_MINIMUM}))
        self.installed = self.fixture.host / slh_signature.PUBLIC_KEY
        self.replacement = self.root / 'replacement.pub'
        # The published candidate already has the replacement key. The old server pins another.
        shutil.copyfile(self.installed, self.replacement)
        slh_keygen(self.root / 'old-fixture-signer', self.installed)
        self.old_pem = self.installed.read_bytes()
        self.recover = ('--recover-slh-key', str(self.replacement), file_sha256(self.replacement))
        self.handoff = self.root / 'handoff'

    def refused(self, *args):
        result = self.fixture.invoke(*args)
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertFalse(self.handoff.exists(), result.stdout)
        self.assertEqual(self.old_pem, self.installed.read_bytes())
        return result.stderr

    def test_recover_only_for_named_release_and_keep_both_installation_pins(self):
        self.assertIn('invalid SLH-DSA release signature', self.refused(self.version))
        result = self.fixture.invoke(self.version, *self.recover)
        self.assertEqual(0, result.returncode, result.stderr)
        launcher, command, mode, previous = self.handoff.read_text().splitlines()
        candidate = Path(launcher).parent
        self.assertEqual(('update', '--apply-from', str(self.fixture.host)), (command, mode, previous))
        self.assertEqual(self.replacement.read_bytes(), (candidate / slh_signature.PUBLIC_KEY).read_bytes())
        self.assertEqual(self.old_pem, self.installed.read_bytes())

        # The fixture launcher recorded the verified handoff. Run its packaged updater as
        # the active installation, performing an ordinary signed repair without a recovery key.
        state = self.root / 'deployment-state'
        (state / update.HANDOFF_FILE).unlink()
        self.handoff.unlink()
        self.replacement.unlink()
        shutil.copy2(self.fixture.host / '.env', candidate / '.env')
        release.set_current_owner(candidate, state)
        result = subprocess.run([sys.executable, '-m', 'chronicle_ops', 'update', self.version],
                                cwd=candidate, env=self.fixture.environment, capture_output=True,
                                text=True, timeout=20)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(str(candidate), self.handoff.read_text().splitlines()[-1])
        self.assertEqual(self.old_pem, self.installed.read_bytes())

    def test_fingerprint_and_new_slh_signature_are_both_required(self):
        self.assertIn('fingerprint mismatch',
                      self.refused(self.version, '--recover-slh-key', str(self.replacement), '0' * 64))
        slh_sign(self.root / 'old-fixture-signer', self.fixture.checksum)
        self.assertIn('invalid SLH-DSA release signature', self.refused(self.version, *self.recover))

    def test_recovery_reads_only_an_absolute_bounded_regular_public_file(self):
        symlink = self.root / 'untrusted-link'
        symlink.symlink_to(self.replacement)
        for source in (self.replacement.name, symlink):
            with self.subTest(source=source):
                self.assertIn('absolute path to a regular', self.refused(
                    self.version, '--recover-slh-key', str(source), file_sha256(self.replacement)))
        self.replacement.write_bytes(b'x' * (slh_signature.MAX_PUBLIC_KEY_BYTES + 1))
        self.assertIn('oversized', self.refused(self.version, '--recover-slh-key',
                                               str(self.replacement), file_sha256(self.replacement)))

    def sign_ed(self, signer):
        self.fixture.signature.unlink()
        subprocess.run(['ssh-keygen', '-Y', 'sign', '-n', release.RELEASE_SIGNER, '-f',
                        str(self.root / signer), str(self.fixture.checksum)], check=True, capture_output=True,
                       timeout=60)

    def test_even_an_endorsed_ed_rotation_cannot_accompany_slh_recovery(self):
        self.sign_ed('other-signing-key')
        self.assertIn('invalid release signature', self.refused(self.version, *self.recover))
        http = self.root / 'http'
        key = http / update.ROTATED_KEY_ASSET
        shutil.copyfile(self.root / 'other-signing-key.pub', key)
        subprocess.run(['ssh-keygen', '-Y', 'sign', '-n', update.KEY_ROTATION_NAMESPACE, '-f',
                        str(self.root / 'fixture-signing-key'), str(key)], check=True, capture_output=True,
                       timeout=60)
        catalog = http / 'latest.json'
        rows = json.loads(catalog.read_text())
        for name in (update.ROTATED_KEY_ASSET, update.ROTATION_ENDORSEMENT_ASSET):
            rows[0]['assets'].append({'name': name, 'browser_download_url': 'https://updates.invalid/' + name})
        catalog.write_text(json.dumps(rows))
        self.assertIn('installed Ed25519', self.refused(self.version, *self.recover))

    def test_both_embedded_anchors_must_match_before_handoff(self):
        for slh, ed, message in (
                (self.installed, self.fixture.host / 'release-signing.pub', 'SLH-DSA public key'),
                (self.replacement, self.root / 'other-signing-key.pub', 'key that signed it')):
            with self.subTest(message=message):
                complete_update_fixture(self.root, self.version, slh, ed)
                self.sign_ed('fixture-signing-key')
                slh_sign(self.root / 'fixture-slh-key', self.fixture.checksum)
                self.assertIn(message, self.refused(self.version, *self.recover))

    def test_recovery_needs_an_explicit_target_and_no_pending_operation(self):
        for args in ((), (self.version, '--check'), (self.version, '--apply-from', str(self.fixture.host))):
            with self.subTest(args=args):
                self.assertIn('explicit version', self.refused(*args, *self.recover))
        state = self.root / 'deployment-state'
        (state / update.HANDOFF_FILE).write_text(json.dumps({
            'owner': str(self.fixture.host), 'previous': str(self.fixture.host)}))
        self.assertIn('An earlier update has not finished', self.refused(self.version, *self.recover))
