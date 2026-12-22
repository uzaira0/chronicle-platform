"""Every bundle path the release smoke names must exist in the bundle.

In tests/smoke/selfhost-release-smoke.sh, BUNDLE is the extracted release's selfhost/ directory, whose
shipped files come from this repository's selfhost/. The monitoring check joined
BUNDLE / "selfhost/monitoring/grafana-dashboards", found nothing, and failed the 2026.11.12 smoke with
"the bundle ships 0 Grafana dashboards" although the bundle ships six. Paths the installation creates at
run time (.env, backups/, tls/, the restore lock and consent head) are not in the source tree and are listed here."""
import re
import runpy
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SMOKE = ROOT / 'tests/smoke/selfhost-release-smoke.sh'
CREATED_AT_RUN_TIME = ('.env', '.chronicle-restore.lock', 'backups/', 'tls/')
PATTERN = re.compile(r'Path\(os\.environ\["BUNDLE"\]\) / "([^"]+)"|\$\{?BUNDLE\}?/([A-Za-z0-9_./-]+)')


def bundle_paths(text):
    return sorted({first or second for first, second in PATTERN.findall(text)})


class SmokeBundlePathTests(unittest.TestCase):
    def test_android_download_matches_the_candidate_and_requires_separated_types(self):
        builder = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        compatibility = builder['ANDROID_COMPATIBILITY']
        minimum = compatibility['minimum_version_code']
        self.assertGreaterEqual(minimum, 106)
        self.assertGreaterEqual(builder['ANDROID_APK_CODE'], minimum)
        controller = ROOT / 'chronicle-server/src/main/kotlin/com/openlattice/chronicle/controllers/StudyV4Controller.kt'
        self.assertIn(f'private const val MIN_ANDROID_ENROLLMENT_BUILD = {minimum}', controller.read_text().splitlines())
        api = ' '.join((ROOT / 'chronicle-api/chronicle.yaml').read_text().split())
        self.assertIn(f'android/<versionCode> header with a decimal build number of at least {minimum}.', api)
        gradle = {line.strip() for line in (ROOT / 'chronicle/app/build.gradle').read_text().splitlines()}
        self.assertIn(f"versionCode {builder['ANDROID_APK_CODE']}", gradle)
        self.assertIn(f'versionName "{builder["ANDROID_APK_VERSION"]}"', gradle)
        properties = (ROOT / 'chronicle/store/play/privacy.properties').read_text().splitlines()
        self.assertIn(f"version_code={builder['ANDROID_APK_CODE']}", properties)
        self.assertIn(f"version_name={builder['ANDROID_APK_VERSION']}", properties)
        if builder['ANDROID_APK_CODE'] == compatibility['minimum_version_code']:
            self.assertEqual(compatibility['version_name'], builder['ANDROID_APK_VERSION'])

    def test_every_bundle_path_in_the_smoke_ships_or_is_created_at_run_time(self):
        paths = bundle_paths(SMOKE.read_text())
        self.assertIn('monitoring/grafana-dashboards', paths)
        # The first consent publication belongs to the new database.
        head = '.chronicle-consent/head.json'
        self.assertIn(head, paths)
        self.assertFalse((ROOT / 'selfhost' / head).exists())
        paths.remove(head)
        # The publisher adds the verified APK only while assembling the release.
        include = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))['include_android_download']
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder)
            caddy = bundle / 'selfhost/caddy'
            caddy.mkdir(parents=True)
            shutil.copyfile(ROOT / 'selfhost/caddy/snippets.caddy', caddy / 'snippets.caddy')
            apk = bundle / 'fixture.apk'
            apk.write_bytes(b'fixture')
            with patch.dict(include.__globals__, verify_android_apk=lambda path: self.assertEqual(
                    apk.read_bytes(), path.read_bytes()) or include.__globals__['ANDROID_APK_CODE']):
                include(bundle, apk)
            self.assertIn('caddy/download-app/chronicle.apk', paths)
            missing = [path for path in paths if not path.startswith(CREATED_AT_RUN_TIME)
                       and not (ROOT / 'selfhost' / path).exists() and not (bundle / 'selfhost' / path).exists()]
        self.assertEqual([], missing, 'the smoke names bundle paths that the bundle does not ship')

    def test_the_check_catches_the_doubled_selfhost_component(self):
        # Negative control: the 2026.11.12 line is reported.
        line = 'shipped = sorted((Path(os.environ["BUNDLE"]) / "selfhost/monitoring/grafana-dashboards").glob("*.json"))'
        [path] = bundle_paths(line)
        self.assertFalse((ROOT / 'selfhost' / path).exists())


if __name__ == '__main__':
    unittest.main()
