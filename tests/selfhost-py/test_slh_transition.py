"""Check pre-reset updater refusals and exercise a supported dual-signature update and rollback."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from chronicle_ops import release, restore, update, upgrade
from chronicle_ops.images import SOURCE_IMAGES
from test_forward_update import FakeStack
from test_release import complete_manifest_fixture
from update_fixture import prepare_update


class SigningTransitionTests(unittest.TestCase):
    def test_legacy_updaters_refuse_the_post_reset_candidate(self):
        for tag in ('2026.11.2', '2026.11.12', '2026.11.16', '2026.11.28'):
            with self.subTest(tag=tag), tempfile.TemporaryDirectory() as folder:
                self.check_transition(Path(folder).resolve(), tag)

    def test_supported_update_and_return_to_previous_release(self):
        with tempfile.TemporaryDirectory() as folder:
            self.check_transition(Path(folder).resolve(), release.UPGRADE_FROM_MINIMUM)

    def check_transition(self, root, tag):
        future = '2099.1.2'
        fixture = prepare_update(root, future)
        prior = root / 'releases' / ('chronicle-selfhost-' + tag)
        prior.mkdir()
        previous = prior / 'selfhost'
        legacy = tag != release.UPGRADE_FROM_MINIMUM
        if legacy:
            source = subprocess.check_output(['git', '-C', str(Path(__file__).resolve().parents[2]),
                                              'archive', '--format=tar', tag, 'selfhost'], timeout=120)
            with tarfile.open(fileobj=io.BytesIO(source)) as archive:
                archive.extractall(prior, filter='data')
            shutil.copy2(fixture.host / 'release-signing.pub', previous / 'release-signing.pub')
        else:
            # No released tag at the reset floor. Use today's launcher with the fixture's two trust anchors.
            shutil.copytree(fixture.host, previous, ignore=shutil.ignore_patterns('.env'))
            mode = 'overlays/mode-local-https.yml'
            shutil.copy2(Path(__file__).resolve().parents[2] / 'selfhost' / mode, previous / mode)
        (prior / 'release-manifest.json').write_text(json.dumps({'release_version': tag}))
        pins = {image.component: 'fixture/' + image.component + '@sha256:' + 'a' * 64 for image in SOURCE_IMAGES}
        complete_manifest_fixture(prior, pins)
        if legacy:
            # The fixture adds today's missing files. Keep the archived release's pre-identity inventory.
            manifest_path = prior / 'release-manifest.json'
            manifest = json.loads(manifest_path.read_text())
            manifest['files'].pop('selfhost/record-init.sql', None)
            (previous / 'record-init.sql').unlink(missing_ok=True)
            manifest_path.write_text(json.dumps(manifest))
            self.assertFalse((previous / 'release-signing-slh-dsa.pub').exists())
        state = root / 'deployment-state'
        (state / 'backups').mkdir()
        if not legacy:
            from chronicle_ops.database_identity import store_identity
            store_identity(state, '123456789')
        (previous / '.env').write_text(
            f"RELEASE_VERSION={tag}\nCOMPOSE_PROJECT_NAME=fixture\nCHRONICLE_STATE_DIR='{state}'\n"
            "MIN_FREE_DISK_GIB=0\nCOMPOSE_FILE=docker-compose.yml:overlays/mode-local-https.yml\n"
            "DASHBOARD_PASSWORD_HASH='$2b$12$fixturefixturefixturefixtu'\n"
            "POSTGRES_PASSWORD=fixture-owner\nPOSTGRES_APP_PASSWORD=fixture-app\n")
        (previous / '.env').chmod(0o600)
        before = (previous / '.env').read_bytes()
        result = subprocess.run(['bash', str(previous / 'chronicle'), 'update'], env=fixture.environment,
                                capture_output=True, text=True, timeout=60)
        if legacy:
            self.assertNotEqual(0, result.returncode)
            self.assertIn(release.FRESH_INSTALL_REQUIRED, result.stderr)
            self.assertEqual(before, (previous / '.env').read_bytes())
            self.assertFalse((root / 'handoff').exists())
            self.assertFalse(list((state / 'backups').iterdir()))
            return
        self.assertEqual(0, result.returncode, result.stderr)
        launcher, command, flag, old_path = (root / 'handoff').read_text().splitlines()
        self.assertEqual(('update', '--apply-from', str(previous)), (command, flag, old_path))
        candidate = Path(launcher).parent
        self.assertEqual((fixture.host / 'release-signing-slh-dsa.pub').read_bytes(),
                         (candidate / 'release-signing-slh-dsa.pub').read_bytes())

        # The old launcher handed off to this exact operator package. Exercise its transaction
        # with Docker, the database and the system crontab represented by the service fixtures.
        self.assertEqual(Path(update.__file__).read_bytes(), (candidate / 'chronicle_ops/update.py').read_bytes())
        stack = FakeStack()
        stack.previous_dir = previous

        def save_dump(_command, partial, **_kwargs):
            partial.write_bytes(b'synthetic database snapshot')
            return hashlib.sha256(partial.read_bytes()).hexdigest()

        origin = Path.cwd()
        try:
            os.chdir(candidate)
            with patch.dict(os.environ, CHRONICLE_RECONCILE_ENABLED='false', CHRONICLE_OPS_PROJECT='fixture'), \
                    patch.object(upgrade, 'compose_release', stack.compose), patch.object(upgrade, 'run', stack.run), \
                    patch.object(upgrade, 'postgres_sql', return_value=stack.server_version), \
                    contextlib.ExitStack() as identity, \
                    patch.object(upgrade, 'require_storage'), patch.object(upgrade, 'rollback_dump', save_dump), \
                    patch.object(release, 'compose_projects', return_value=[]), \
                    patch('chronicle_ops.reconcile.install'), \
                    patch.object(release, 'compose_release', stack.compose), patch.object(restore, 'compose'), \
                    patch.object(restore.Restore, 'execute', return_value=0) as restore_database, \
                    patch.object(restore.Rollback, 'approve') as approve, \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                stack.mock_database(identity)
                self.assertEqual(0, update.apply_candidate(previous), out.getvalue() + err.getvalue())
                self.assertEqual(candidate, release.current_owner(state))
                backup, = (state / 'backups').glob('pre-upgrade-*.sql.gz')
                approve.return_value = backup.stat()
                self.assertEqual(0, restore.rollback(previous, '/backups/' + backup.name,
                                                     hashlib.sha256(backup.read_bytes()).hexdigest(), True))
                restore_database.assert_called_once()
                self.assertEqual(previous, release.current_owner(state))
                self.assertTrue(stack.started(previous.parent.name))
        finally:
            os.chdir(origin)
