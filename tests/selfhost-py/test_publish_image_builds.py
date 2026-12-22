"""Exercise the publisher and the release image gate without a registry or real keys."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from host_tools import modern_bash
from test_publish_promotion import Promotion, git

COMPONENTS = ('backup', 'postgres', 'frontend', 'caddy', 'grafana', 'fluentbit', 'backend')
DOCKER = r"""#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
root = Path(os.environ['ASSETS'])
with (root / 'docker-calls').open('a') as log:
    log.write(json.dumps(args) + '\n')
if args[0] == 'build':
    sys.stdin.buffer.read()
    tag = args[args.index('-t') + 1]
    digest = 'sha256:' + hashlib.sha256(tag.encode()).hexdigest()
    labels = dict(args[index + 1].split('=', 1) for index, arg in enumerate(args) if arg == '--label')
    (root / tag.replace(':', '_')).write_text(json.dumps(
        [{'Id': digest, 'Os': 'linux', 'Architecture': 'amd64', 'Config': {'Labels': labels}}]))
    if '--metadata-file' in args:
        Path(args[args.index('--metadata-file') + 1]).write_text(json.dumps({
            'containerimage.config.digest': digest, 'buildx.build.provenance': {'fixture': True}}))
elif args[:2] == ['image', 'inspect']:
    inspected = root / args[-1].replace(':', '_')
    if not inspected.exists():
        sys.exit(1)
    print(inspected.read_text())
elif args[0] == 'tag' and args[2].startswith('ghcr.io/'):
    (root / args[1].replace(':', '_')).write_text(json.dumps(
        [args[2].rsplit(':', 1)[0] + '@' + args[1]]))
elif args[0] == 'inspect':
    print((root / args[-1].replace(':', '_')).read_text())
elif args[0] in ('login', 'push', 'logout') and os.environ.get('FIXTURE_SIGN') == '1':
    sys.stdin.buffer.read()
elif args[0] == 'ps':
    pass
elif args[0] not in ('tag', 'rm') and args[:2] != ['image', 'rm']:
    sys.exit('unexpected fixture Docker command: ' + ' '.join(args))
"""


class ReleaseImageBuildTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.promotion = Promotion(self.root)
        self.addCleanup(self.promotion.api.close)
        checkout = self.promotion.checkout
        local_ci = checkout / 'scripts/local-ci.sh'
        shebang, body = local_ci.read_text().split('\n', 1)
        local_ci.write_text(shebang + '\nif [[ "${1:-}" == fresh-pg19 ]]; then exit 0; fi\n' + body)
        self.install(checkout / 'scripts/publish.sh', 'git rev-parse HEAD')
        self.install(checkout / 'scripts/deps-sandbox.sh',
                     'set -u\ntest -z "${GHCR_TOKEN+x}${CHRONICLE_IMAGE_SIGNING_KEY+x}" || exit 50\n'
                     'echo fixture-source-scan\nexit "${SOURCE_STATUS:-0}"')
        for name in ('check-dependency-age.py', 'check-runtime-images.py', 'check-image-policy.py'):
            (checkout / 'scripts' / name).write_text('pass\n')
        for name in ('check-image-no-ssh-server.sh', 'scan-selfhost-release-images.sh'):
            self.install(checkout / 'scripts' / name, 'exit 0')
        self.install(checkout / 'scripts/check-image-listeners.sh', '''
printf 'fixture-listener %s\n' "$1"
[[ "${FAIL_LISTENERS:-0}" != 1 ]]
''')
        (checkout / 'tests/security/lib').mkdir(parents=True)
        (checkout / 'tests/security/lib/selfhost-python.sh').write_text(
            'selfhost_python() { PYTHONPATH="$ROOT_DIR/selfhost" python3 "$@"; }\n')
        (checkout / 'tests/security/check-trivy-waivers.py').write_text('pass\n')
        for name in ('backup', 'caddy', 'fluentbit', 'frontend', 'grafana'):
            (checkout / 'selfhost' / f'Dockerfile.{name}').write_text('FROM scratch\n')
        (checkout / 'docker').mkdir()
        (checkout / 'docker/Dockerfile.backend').write_text('FROM scratch\n')
        git(checkout, 'tag', 'published-fixture')
        git(checkout, 'add', '.')
        git(checkout, 'commit', '-qm', 'fixture image checks')
        # The source check can run before a public tag exists.
        git(self.promotion.public, 'tag', '-d', self.promotion.release)
        self.calls = self.root / 'docker-calls'
        tools = self.root / 'bin'
        (tools / 'docker').write_text(DOCKER)
        (tools / 'gh').rename(tools / 'fixture-gh')
        self.install(tools / 'gh',
                     'if [[ "$1 $2" == "api user" ]]; then echo example; else exec fixture-gh "$@"; fi')
        for tool in ('bun', 'trivy', 'container-structure-test'):
            self.install(tools / tool, 'exit 0')
        self.env = dict(self.promotion.environment, GHCR_TOKEN='fixture-value-never-sent',
                        CHRONICLE_PUBLIC_ANDROID_APK=str(self.promotion.apk),
                        RELEASE_CATALOG_FILE=self.promotion.catalog_file([self.promotion.published_rows]),
                        CHRONICLE_RELEASE_SLH_SIGNING_KEY=str(self.root / 'release-slh-key'),
                        CHRONICLE_RELEASE_SIGNING_KEY=str(self.root / 'release-key'),
                        CHRONICLE_IMAGE_SIGNING_KEY=str(self.root / 'release-key'),
                        XDG_CACHE_HOME=str(self.root / 'cache'))

    @staticmethod
    def install(path, body):
        path.write_text('#!/usr/bin/env bash\n' + body + '\n')
        path.chmod(0o700)

    def run_script(self, script, *args, **env):
        result = subprocess.run([modern_bash(), f'scripts/{script}.sh', *args], cwd=self.promotion.checkout,
                                env=dict(self.env, **env), stdin=subprocess.DEVNULL, text=True,
                                capture_output=True, timeout=90, check=False)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []
        self.calls.unlink(missing_ok=True)
        return result, calls

    @staticmethod
    def builds(calls):
        return {Path(args[args.index('-f') + 1]).name.split('.')[-1]: args
                for args in calls if args[0] == 'build'}

    def gate(self):
        result, calls = self.run_script('local-ci', 'image-gate', CHRONICLE_IMAGE_GATE_COMPONENTS='backup',
                                        CHRONICLE_IMAGE_GATE_RELEASE=self.promotion.release)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(set(COMPONENTS), set(self.builds(calls)))
        return self.builds(calls)

    def test_failed_source_scan_never_starts_a_build(self):
        result, calls = self.run_script('publish-images', self.promotion.release, SOURCE_STATUS='41')
        self.assertEqual(41, result.returncode, result.stderr)
        self.assertIn('fixture-source-scan', result.stdout)
        self.assertFalse(self.builds(calls))

    def test_unverified_android_download_stops_before_any_image_build(self):
        changed = self.root / 'different.apk'
        changed.write_bytes(b'not the approved fixture')
        self.env.pop('CHRONICLE_PUBLIC_ANDROID_APK')
        self.env['HOME'] = str(self.root)
        for path, reason in ((None, 'missing or unsafe APK'), (self.root / 'missing.apk', 'missing or unsafe APK'),
                             (changed, 'does not match the approved APK')):
            with self.subTest(apk=path):
                env = {} if path is None else {'CHRONICLE_PUBLIC_ANDROID_APK': str(path)}
                result, calls = self.run_script('publish-images', self.promotion.release, **env)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(reason, result.stderr)
                self.assertFalse(calls)

    def test_failed_image_is_named_after_all_seven_checks_and_before_push(self):
        self.install(self.promotion.checkout / 'scripts/check-image-listeners.sh', '''
printf 'fixture-listener %s\n' "$1"
[[ "$1" != "$FAILING_ID" ]]
''')
        git(self.promotion.checkout, 'commit', '-qam', 'one failing listener')
        # The Docker stand-in's IDs are deterministic from the image tag.
        revision = git(self.promotion.checkout, 'rev-parse', 'HEAD')
        tag = f'chronicle-release-caddy:{self.promotion.release}-{revision[:16]}'
        failed_id = 'sha256:' + hashlib.sha256(tag.encode()).hexdigest()
        result, calls = self.run_script('publish-images', self.promotion.release, FAILING_ID=failed_id)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(set(COMPONENTS), set(self.builds(calls)))
        self.assertEqual(7, (result.stdout + result.stderr).count('fixture-listener '))
        self.assertIn(f'chronicle-selfhost-caddy:{self.promotion.release}: listeners', result.stderr)
        self.assertIn('error: 1 image checks failed; nothing was pushed:', result.stderr)
        self.assertFalse(any(args[0] in ('login', 'push') for args in calls))

    def test_gate_and_publisher_use_identical_builds_and_reject_mismatched_handoffs(self):
        result, calls = self.run_script('publish-images', self.promotion.release, FAIL_LISTENERS='1')
        self.assertIn('error: 7 image checks failed; nothing was pushed:', result.stderr)
        expected = self.builds(calls)
        self.assertEqual(expected, self.gate())
        backup = expected['backup']
        image_file = self.root / backup[backup.index('-t') + 1].replace(':', '_')
        image = json.loads(image_file.read_text())
        metadata = Path(backup[backup.index('--metadata-file') + 1])
        another = expected['postgres']
        other_metadata = Path(another[another.index('--metadata-file') + 1]).read_text()
        result, calls = self.run_script('publish-images', self.promotion.release, FAIL_LISTENERS='1')
        self.assertFalse(self.builds(calls), result.stderr)
        self.assertEqual(7, result.stderr.count('take over '))
        for changed in ('revision', 'tree', 'platform', 'release', 'missing metadata', 'other image metadata'):
            with self.subTest(changed=changed):
                altered = json.loads(json.dumps(image))
                if changed == 'platform':
                    altered[0]['Os'] = 'windows'
                elif changed == 'missing metadata':
                    metadata.unlink()
                elif changed == 'other image metadata':
                    metadata.write_text(other_metadata)
                else:
                    label = {'revision': 'org.opencontainers.image.revision',
                             'tree': 'io.chronicle.source.inputs-tree',
                             'release': 'org.opencontainers.image.version'}[changed]
                    altered[0]['Config']['Labels'][label] = 'wrong'
                image_file.write_text(json.dumps(altered))
                result, calls = self.run_script('publish-images', self.promotion.release, FAIL_LISTENERS='1')
                self.assertIn('error: 7 image checks failed; nothing was pushed:', result.stderr)
                self.assertEqual({'backup': backup}, self.builds(calls))

    def test_all_signing_sequences_finish_before_reporting_one_failure(self):
        key = self.root / 'image-fixture.key'
        public = self.promotion.checkout / 'selfhost/image-signing.pub'
        password = 'fixture-image-passphrase'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'EC', '-pkeyopt', 'ec_paramgen_curve:P-256',
                        '-aes-256-cbc', '-pass', 'env:COSIGN_PASSWORD', '-out', key, '-outpubkey', public],
                       env=dict(self.env, COSIGN_PASSWORD=password), check=True, capture_output=True, timeout=10)
        git(self.promotion.checkout, 'commit', '-qam', 'fixture image signing public key')
        self.install(self.root / 'bin/cosign', '''
set -euo pipefail
[[ "$SIGSTORE_NO_CACHE" == true && -n "$COSIGN_PASSWORD" && "$*" != *"$COSIGN_PASSWORD"* ]]
ref=${!#}
name=${ref##*/}
message="$ASSETS/$name"
printf '%s' "$ref" >"$message"
printf 'fixture-cosign %s %s\n' "$1" "$name"
command=$1
shift
while [[ "$1" != --key ]]; do shift; done
case "$command" in
  sign|attest)
    openssl dgst -sha256 -sign "$2" -passin env:COSIGN_PASSWORD -out "$message.$command" "$message" ;;
  verify|verify-attestation)
    [[ "$command" != verify ]] && signature=attest || signature=sign
    openssl dgst -sha256 -verify "$2" -signature "$message.$signature" "$message"
    [[ "$command" != verify || "$name" != chronicle-selfhost-caddy@* ]] ;;
esac
''')
        result, _ = self.run_script('publish-images', self.promotion.release, FIXTURE_SIGN='1',
                                    COSIGN_PASSWORD=password, CHRONICLE_IMAGE_SIGNING_KEY=str(key))
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(28, result.stderr.count('fixture-cosign '))
        self.assertEqual(14, result.stderr.count('Verified OK'))
        self.assertIn('error: 1 image signing checks failed:', result.stderr)
        self.assertRegex(result.stderr, r'chronicle-selfhost-caddy@sha256:[0-9a-f]{64}: cosign verify\n')
        self.assertNotIn(password, result.stdout + result.stderr)
        self.assertNotIn('bundle and GitHub release', result.stderr)
