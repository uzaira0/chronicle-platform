import hashlib
import runpy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load_builder():
    with patch.object(sys, 'path', sys.path[:]):
        return runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))


builder = load_builder()


class AndroidDownloadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.caddy = self.root / 'selfhost/caddy'
        self.caddy.mkdir(parents=True)
        self.snippets = self.caddy / 'snippets.caddy'
        shutil.copyfile(ROOT / 'selfhost/caddy/snippets.caddy', self.snippets)
        self.source = self.root / 'input.apk'
        self.source.write_bytes(b'test universal APK')
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        digest = patch.dict(builder['verify_android_apk'].__globals__, ANDROID_APK_SHA256=self.digest)
        digest.start()
        self.addCleanup(digest.stop)
        self.version = builder['ANDROID_APK_VERSION']
        self.code = builder['ANDROID_APK_CODE']
        self.badging = (f"package: name='com.bcm.chronicle' versionCode='{self.code}' "
                        f"versionName='{self.version}'")
        self.signer = 'Signer #1 certificate SHA-256 digest: ' + builder['PLAY_SIGNING_SHA256']

    def test_missing_apk_blocks_the_release(self):
        with self.assertRaisesRegex(SystemExit, 'regular APK'):
            builder['include_android_download'](self.root, self.root / 'missing.apk')
        self.assertIn('respond /download-app/chronicle.apk 404', self.snippets.read_text())
        self.assertFalse((self.caddy / 'download-app/chronicle.apk').exists())

    def test_release_defaults_to_the_pinned_build_outside_git(self):
        with patch.dict('os.environ', HOME=str(self.root), CHRONICLE_PUBLIC_ANDROID_APK=''):
            release = load_builder()
        self.assertEqual(release['DEFAULT_ANDROID_APK'], self.root / f'.config/chronicle/chronicle-{self.code}.apk')

    def test_download_must_meet_server_minimum(self):
        with patch.dict(builder['ANDROID_COMPATIBILITY'], minimum_version_code=self.code + 1):
            with self.assertRaisesRegex(SystemExit, 'minimum supported build'):
                builder['verify_android_apk'](self.source)

    def test_rejects_unapproved_bytes(self):
        self.source.write_bytes(b'different APK')
        with self.assertRaisesRegex(SystemExit, 'SHA-256'):
            builder['include_android_download'](self.root, self.source)

    def test_only_the_compatible_play_signed_apk_is_served(self):
        with patch('subprocess.check_output', side_effect=[self.signer, self.badging]):
            builder['include_android_download'](self.root, self.source)
        self.assertEqual((self.caddy / 'download-app/chronicle.apk').read_bytes(), self.source.read_bytes())
        text = self.snippets.read_text()
        self.assertIn(self.digest, text)
        self.assertIn(self.version, text)
        self.assertNotIn('respond /download-app/chronicle.apk 404', text)

    def test_refuse_play_installer_check_even_with_matching_hash_and_signer(self):
        # Build 101 installs over Play, then exits to the Play Store on first launch.
        protected = self.badging + "\nuses-permission: name='com.android.vending.CHECK_LICENSE'"
        with patch('subprocess.check_output', side_effect=[self.signer, protected]), self.assertRaisesRegex(SystemExit, "Play licensing"):
            builder['verify_android_apk'](self.source)

    def test_rejects_upload_key_and_wrong_or_split_builds(self):
        for signer, badging in [
            (self.signer.replace(builder['PLAY_SIGNING_SHA256'], '0' * 64), self.badging),
            (self.signer, self.badging.replace('com.bcm.chronicle', 'other')),
            (self.signer, self.badging.replace(f"versionCode='{self.code}'", f"versionCode='{self.code - 1}'")),
            (self.signer, self.badging.replace(self.version, 'older')),
            (self.signer, self.badging + " split='config.en'"),
            (self.signer, self.badging + '\napplication-debuggable'),
        ]:
            with self.subTest(badging=badging), patch('subprocess.check_output', side_effect=[signer, badging]), self.assertRaises(SystemExit):
                builder['verify_android_apk'](self.source)
