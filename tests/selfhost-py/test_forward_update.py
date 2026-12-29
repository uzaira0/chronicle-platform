"""The reset is a floor; later releases keep a supported in-place path."""
from contextlib import ExitStack
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import compose_shim
from chronicle_ops import release, dump
from chronicle_ops.__main__ import argument_parser
from test_restore import DUMP
from slh_fixture import slh_sign


def next_version(version):
    major, minor, patch_number = version.partition('-')[0].split('.')
    return f'{major}.{minor}.{int(patch_number) + 1}'


class ForwardPolicyTests(unittest.TestCase):
    def test_upgrade_accepts_extended_startup_waits_before_any_mutation(self):
        from chronicle_ops.upgrade import Upgrade
        for timeout in ('3600', '7200', '18446744073709551616'):
            with self.subTest(timeout=timeout), patch.dict(os.environ, UPGRADE_WAIT_TIMEOUT_SECONDS=timeout):
                operation = Upgrade(Path('/old'), Path('/new'), Path('/state'), {})
                self.assertEqual(timeout, operation.timeout)
        for timeout in ('0', '01', '-1', 'nan', 'inf', '1.5', ' ', '3600\n'):
            with self.subTest(timeout=timeout), patch.dict(os.environ, UPGRADE_WAIT_TIMEOUT_SECONDS=timeout), \
                 self.assertRaisesRegex(ValueError, 'UPGRADE_WAIT_TIMEOUT_SECONDS needs a whole number of seconds above zero'):
                Upgrade(Path('/old'), Path('/new'), Path('/state'), {'UPGRADE_WAIT_TIMEOUT_SECONDS': '5400'})

    def test_upgrade_wait_resolves_environment_then_settings_then_generic_wait(self):
        """`./chronicle update` does not source .env, so the settings file is read directly."""
        from chronicle_ops.upgrade import Upgrade
        cases = (
            ('default', {}, {}, '3600'),
            ('generic wait', {}, {'START_WAIT_TIMEOUT_SECONDS': '7200'}, '7200'),
            ('file only', {}, {'UPGRADE_WAIT_TIMEOUT_SECONDS': '5400', 'START_WAIT_TIMEOUT_SECONDS': '7200'}, '5400'),
            ('environment over file', {'UPGRADE_WAIT_TIMEOUT_SECONDS': '9000'},
             {'UPGRADE_WAIT_TIMEOUT_SECONDS': '5400', 'START_WAIT_TIMEOUT_SECONDS': '7200'}, '9000'),
            ('empty file value is unset', {},
             {'UPGRADE_WAIT_TIMEOUT_SECONDS': '', 'START_WAIT_TIMEOUT_SECONDS': '7200'}, '7200'),
            ('empty environment value is unset', {'UPGRADE_WAIT_TIMEOUT_SECONDS': ''},
             {'UPGRADE_WAIT_TIMEOUT_SECONDS': '5400'}, '5400'),
            ('empty environment falls back to generic wait', {'UPGRADE_WAIT_TIMEOUT_SECONDS': ''},
             {'START_WAIT_TIMEOUT_SECONDS': '7200'}, '7200'),
            ('both overrides empty use the default', {'UPGRADE_WAIT_TIMEOUT_SECONDS': ''},
             {'UPGRADE_WAIT_TIMEOUT_SECONDS': ''}, '3600'),
            ('quoted file value', {}, {'UPGRADE_WAIT_TIMEOUT_SECONDS': "'5400' # update wait"}, '5400'),
            ('quoted empty file value is unset', {},
             {'UPGRADE_WAIT_TIMEOUT_SECONDS': '"" # generic wait', 'START_WAIT_TIMEOUT_SECONDS': '7200'}, '7200'),
            ('environment bypasses invalid file value', {'UPGRADE_WAIT_TIMEOUT_SECONDS': '9000'},
             {'UPGRADE_WAIT_TIMEOUT_SECONDS': 'invalid'}, '9000'),
            ('upgrade bypasses invalid generic wait', {},
             {'UPGRADE_WAIT_TIMEOUT_SECONDS': '5400', 'START_WAIT_TIMEOUT_SECONDS': 'invalid'}, '5400'),
        )
        for name, environment, settings, expected in cases:
            with self.subTest(name), patch.dict(os.environ, environment, clear=True):
                self.assertEqual(expected, Upgrade(Path('/old'), Path('/new'), Path('/state'), settings).timeout)
        for name, settings in (('UPGRADE', {'UPGRADE_WAIT_TIMEOUT_SECONDS': '0', 'START_WAIT_TIMEOUT_SECONDS': '7200'}),
                               ('UPGRADE', {'UPGRADE_WAIT_TIMEOUT_SECONDS': "' '"}),
                               ('UPGRADE', {'UPGRADE_WAIT_TIMEOUT_SECONDS': '"01"'}),
                               ('START', {'UPGRADE_WAIT_TIMEOUT_SECONDS': '', 'START_WAIT_TIMEOUT_SECONDS': '1.5'}),
                               ('START', {'START_WAIT_TIMEOUT_SECONDS': ''})):
            with self.subTest(invalid=name), patch.dict(os.environ, {}, clear=True), \
                 self.assertRaisesRegex(ValueError, f'{name}_WAIT_TIMEOUT_SECONDS needs a whole number of seconds above zero'):
                Upgrade(Path('/old'), Path('/new'), Path('/state'), settings)

    def test_extracted_candidate_measures_storage_with_active_release_image(self):
        from chronicle_ops import common, upgrade
        from chronicle_ops.envfile import read_env, set_env_values
        from chronicle_ops.update import extract_release
        from test_update import ExtractReleaseTests
        fixture = ExtractReleaseTests()
        fixture.VERSION = release.UPGRADE_FROM_MINIMUM
        fixture.NAME = 'chronicle-selfhost-' + fixture.VERSION
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        archive = fixture.archive()
        candidate = extract_release(archive, fixture.NAME, fixture.VERSION) / 'selfhost'
        self.assertFalse((candidate / '.env').exists())
        previous = fixture.bundle / 'selfhost'
        state = fixture.root / 'state'
        state.mkdir()
        active_image = 'fixture/active-postgres@sha256:' + 'b' * 64
        (previous / '.env').write_text(set_env_values('', {
            'POSTGRES_IMAGE': active_image,
            'COMPOSE_FILE': 'docker-compose.yml:overlays/mode-local-https.yml',
            'COMPOSE_PROJECT_NAME': 'fixture', 'DASHBOARD_PASSWORD_HASH': '$2synthetic',
            'POSTGRES_PASSWORD': 'fixture-owner', 'POSTGRES_APP_PASSWORD': 'fixture-app',
        }, require_existing=False))
        (previous / '.env').chmod(0o600)
        settings = read_env(previous / '.env')
        disk = SimpleNamespace(f_bavail=30, f_frsize=common.GIB, f_files=100_000, f_favail=100_000)
        measured = []
        def measure(command, **_kwargs):
            if command[:2] == ['docker', 'info']:
                return SimpleNamespace(stdout='/fixture/docker-data')
            self.assertFalse((candidate / '.env').exists())
            self.assertEqual(active_image, command[command.index('--entrypoint') + 2])
            measured.append(command)
            return SimpleNamespace(stdout='header\ndisk 40000000 0 30000000 0% /storage\n'
                                   'header\ndisk 100000 0 100000 0% /storage\n')
        def stat(path):
            if Path(path) == state:
                return disk
            raise FileNotFoundError(path)
        class ConfigStageReached(Exception):
            pass
        operation = upgrade.Upgrade(previous, candidate, state, settings)
        origin = Path.cwd()
        try:
            os.chdir(candidate)
            with patch.dict(os.environ, {'CHRONICLE_RECONCILE_ENABLED': 'false'}, clear=True), \
                 patch.object(common, 'database_volume_path', return_value=None), \
                 patch.object(common.os, 'statvfs', side_effect=stat), \
                 patch.object(common, 'run', side_effect=measure), \
                 patch.object(upgrade, 'run', side_effect=FakeStack().run), \
                 patch('chronicle_ops.update.show_changelog'), \
                 patch.object(upgrade, 'check_running_database', return_value=('postgres-1', 18)), \
                 patch.object(operation, 'dc', side_effect=[SimpleNamespace(stdout='{}'), ConfigStageReached]), \
                 self.assertRaises(ConfigStageReached):
                operation.prepare()
        finally:
            os.chdir(origin)
        self.assertEqual(1, len(measured))
        self.assertTrue((candidate / '.env').is_file())
        self.assertEqual(0o600, (candidate / '.env').stat().st_mode & 0o777)

    def test_floor_accepts_same_version_repair_and_forward_update(self):
        floor = release.UPGRADE_FROM_MINIMUM
        target = {'release_version': next_version(floor), release.UPGRADE_FLOOR_KEY: floor}
        release.require_upgrade(floor, target)
        release.require_upgrade(target['release_version'], target)

    def test_floor_and_downgrade_are_refused(self):
        floor = release.UPGRADE_FROM_MINIMUM
        target = {'release_version': floor, release.UPGRADE_FLOOR_KEY: floor}
        with self.assertRaisesRegex(ValueError, 'fresh install required.*UPGRADE-ROLLBACK.md'):
            release.require_upgrade('2026.12.12', target)
        with self.assertRaisesRegex(ValueError, 'downgrade'):
            release.require_upgrade(next_version(floor), target)

    def test_update_parser_accepts_apply_check_and_explicit_version(self):
        parser = argument_parser()
        for args in (['update'], ['update', '--check'], ['update', release.UPGRADE_FROM_MINIMUM]):
            self.assertEqual('update', parser.parse_args(args).command)

    def test_restore_accepts_older_post_reset_and_refuses_newer_before_mutation(self):
        floor = release.UPGRADE_FROM_MINIMUM
        newer = next_version(floor)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'backup.sql.gz'
            path.write_bytes(gzip.compress(DUMP))
            dump.stamp_backup(path, floor)
            dump.require_restore_version(path, newer)
            path.write_bytes(gzip.compress(DUMP))
            dump.stamp_backup(path, newer)
            with self.assertRaisesRegex(ValueError, 'newer release'):
                dump.require_restore_version(path, floor)
            path.write_bytes(gzip.compress(DUMP))
            dump.stamp_backup(path, '2026.12.12')
            with self.assertRaisesRegex(ValueError, 'fresh install required'):
                dump.require_restore_version(path, newer)
            path.write_bytes(gzip.compress(DUMP))
            with self.assertRaisesRegex(ValueError, 'fresh install required'):
                dump.require_restore_version(path, newer)  # Every post-reset producer stamps its release.

    def test_documented_shell_update_parser_uses_python_contract(self):
        from test_documented_commands import DocumentedCommandTests
        check = DocumentedCommandTests()
        for args in (['update'], ['update', '--check'], ['update', release.UPGRADE_FROM_MINIMUM]):
            result = check.validate(args)
            self.assertEqual(0, result.returncode, result.stderr)


class PublishedMigrationTests(unittest.TestCase):
    def test_release_builder_preserves_every_published_migration(self):
        from chronicle_ops.migrations import migration_hashes, require_published_migrations
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            migrations = source / 'chronicle-server/src/main/resources/db/migration'
            migrations.mkdir(parents=True)
            baseline = migrations / 'V1__fresh_schema.sql'
            baseline.write_text('CREATE TABLE kept(id integer);\n')
            published = migration_hashes(source)
            require_published_migrations(published, published)
            (migrations / 'V2__new.sql').write_text('ALTER TABLE kept ADD COLUMN label text;\n')
            require_published_migrations(published, migration_hashes(source))
            baseline.write_text('CREATE TABLE changed(id integer);\n')
            with self.assertRaisesRegex(ValueError, 'published migration changed'):
                require_published_migrations(published, migration_hashes(source))
            baseline.unlink()
            with self.assertRaisesRegex(ValueError, 'published migration changed'):
                require_published_migrations(published, migration_hashes(source))


class PostCommitMajorRollbackTests(unittest.TestCase):
    """A manual rollback may not discard facts recorded on the new PostgreSQL major."""

    def test_manual_major_rollback_refuses_before_shutdown_even_with_retained_identity(self):
        from chronicle_ops.database_identity import recorded, store_identity
        from chronicle_ops.receipts import write_text
        from chronicle_ops.restore import rollback

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            old, current, state = root / 'old/selfhost', root / 'new/selfhost', root / 'state'
            for folder in (old / 'chronicle_ops', current, state / 'backups'):
                folder.mkdir(parents=True)
            (old / 'chronicle_ops/__main__.py').touch()
            (old.parent / 'release-manifest.json').write_text(json.dumps({'release_version': '2026.12.12'}))
            store_identity(state, '456')
            retained = state / '.chronicle-database/previous-2026.12.12'
            write_text(retained, '123\n')
            release.set_current_owner(current, state)
            for folder in (old, current):
                (folder / 'overlays').mkdir()
                (folder / 'overlays/mode-local-https.yml').touch()
                (folder / 'docker-compose.yml').touch()
                (folder / '.env').write_text(f"COMPOSE_PROJECT_NAME=fixture\nCHRONICLE_STATE_DIR='{state}'\n"
                                             'COMPOSE_FILE=docker-compose.yml:overlays/mode-local-https.yml\n'
                                             f'RELEASE_DIR={folder}\n')
                (folder / '.env').chmod(0o600)
            settings = {folder: (folder / '.env').read_bytes() for folder in (old, current)}
            backup = state / 'backups/pre-upgrade-1.sql.gz'
            backup.write_bytes(gzip.compress(DUMP))
            dump.stamp_backup(backup, '2026.12.12')
            name, digest = '/backups/' + backup.name, dump.file_sha256(backup)
            journal = state / '.chronicle-upgrade.lock/recovery.json'
            stack = FakeStack()
            stack.previous_release, stack.volume_suffix = 'old', '_18'
            self.addCleanup(os.chdir, Path.cwd())
            os.chdir(current)
            with patch('chronicle_ops.release.compose_projects', return_value=[]), \
                 patch('chronicle_ops.release.compose_release', side_effect=stack.compose), \
                 patch('chronicle_ops.restore.compose', side_effect=AssertionError('attempted shutdown')), \
                 patch('chronicle_ops.restore.Restore.execute', side_effect=AssertionError('attempted restore')):
                for interrupted in ({}, {'restore_into': 'previous'}, {'previous_major_restored': True}):
                    with self.subTest(interrupted=interrupted):
                        if interrupted:
                            journal.parent.mkdir(exist_ok=True)
                            journal.write_text(json.dumps(dict(previous=str(old), owner=str(current),
                                phase='rollback-settings', operation='rollback', dump=name, sha256=digest, **interrupted)))
                            saved = journal.read_bytes()
                        with self.assertRaisesRegex(ValueError, 'manual rollback across PostgreSQL majors is unsafe') as refusal:
                            rollback(str(old), name, digest, True)
                        self.assertIn('withdrawals and erasures', str(refusal.exception))
                        if interrupted:
                            self.assertEqual(saved, journal.read_bytes())
                        else:
                            self.assertFalse(journal.parent.exists())
                            self.assertEqual({'old', 'new'}, {release_name for release_name, _ in stack.calls})
                        self.assertTrue(all(args == ('config', '--format', 'json') for _, args in stack.calls))
                        self.assertFalse((state / '.chronicle-restore.lock').exists())
                        self.assertEqual(current, release.current_owner(state))
                        self.assertEqual('456', recorded(state))
                        self.assertEqual('123\n', retained.read_text())
                        self.assertEqual(digest, dump.file_sha256(backup))
                        for folder, content in settings.items():
                            self.assertEqual(content, (folder / '.env').read_bytes())


class InterruptedUpdateTests(unittest.TestCase):
    def test_interrupted_before_migration_restarts_previous_and_releases_fence(self):
        from chronicle_ops.upgrade import PREPARED, UPGRADE_LOCK, recover_update
        from chronicle_ops.reconcile import RECOVERY_FILE
        from chronicle_ops.receipts import write_json
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous, candidate, state = root / 'old', root / 'new', root / 'state'
            for folder in (previous, candidate, state):
                folder.mkdir()
            (previous / '.env').write_text(f"CHRONICLE_STATE_DIR='{state}'\n"
                                           "COMPOSE_FILE=docker-compose.yml:overlays/mode-local-https.yml\n")
            (candidate / '.env').write_text('candidate settings')
            marker = state / UPGRADE_LOCK
            marker.mkdir()
            write_json(marker / RECOVERY_FILE, dict(previous=str(previous), owner=str(candidate), phase=PREPARED))
            origin = Path.cwd()
            try:
                os.chdir(previous)
                with patch('chronicle_ops.database_identity.verify_recovery'), patch('chronicle_ops.database_identity.before_start'), \
                     patch('chronicle_ops.database_identity.start_pinned'), \
                     patch('chronicle_ops.upgrade.compose_release', return_value=SimpleNamespace(returncode=0, stdout='postgres\nbackend\nweb\nmigrate\nca-export')) as dc, \
                     patch('chronicle_ops.upgrade.run', return_value=SimpleNamespace(returncode=0, stdout='')):
                    self.assertTrue(recover_update(state))
                startup = next(call.args for call in dc.call_args_list if '--wait' in call.args and 'backend' in call.args)
                self.assertNotIn('ca-export', startup)
                self.assertTrue(any('ca-export' in call.args for call in dc.call_args_list))
                self.assertFalse(marker.exists())
                self.assertFalse((candidate / '.env').exists())
            finally:
                os.chdir(origin)


class InterruptedUpdateRerunTests(unittest.TestCase):
    """The operator only ever runs ./chronicle update: one rerun after a killed update must finish it."""

    def rerun(self, phase, recovered, keeps=None, **journal):
        from chronicle_ops.update import apply_candidate
        from chronicle_ops.upgrade import UPGRADE_LOCK
        from chronicle_ops.reconcile import RECOVERY_FILE
        from chronicle_ops.release import UPDATE_DIRECTORY_PREFIX
        from chronicle_ops.receipts import write_json
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        previous, state = root / 'previous', root / 'state'
        candidate = root / (UPDATE_DIRECTORY_PREFIX + 'fixture') / 'bundle/selfhost'
        for path in (previous, state, candidate):
            path.mkdir(parents=True)
        (previous / '.env').write_text('CHRONICLE_STATE_DIR=' + str(state) + '\n')
        (previous / '.env').chmod(0o600)
        marker = state / UPGRADE_LOCK
        marker.mkdir()
        write_json(marker / RECOVERY_FILE, dict(previous=str(previous), owner=str(candidate), phase=phase, **journal))
        def recover(state_dir):  # the real recovery clears the journal and serves `recovered`
            (Path(state_dir) / UPGRADE_LOCK / RECOVERY_FILE).unlink()
            Path(state_dir, UPGRADE_LOCK).rmdir()
            if keeps:  # its rollback kept facts the previous release cannot hold
                from chronicle_ops.restore import KEPT_FACTS_DIR, OPERATOR_RECEIPTS_DIR
                folder = Path(state_dir) / OPERATOR_RECEIPTS_DIR / KEPT_FACTS_DIR
                folder.mkdir(parents=True)
                (folder / 'pre-upgrade-7.kept-facts.json').write_text(json.dumps(dict(facts=keeps)))
            return {'previous': previous, 'candidate': candidate}[recovered]
        calls = []
        def upgrade(old, new):
            calls.append((Path(old).resolve(), Path(new).resolve(), Path.cwd().resolve()))
            return 0
        origin = Path.cwd()
        self.addCleanup(os.chdir, origin)
        os.chdir(candidate)
        with patch('chronicle_ops.upgrade.recover_update', side_effect=recover), \
             patch('chronicle_ops.upgrade.upgrade', side_effect=upgrade), \
             patch('chronicle_ops.release.current_owner', return_value=candidate), \
             patch('chronicle_ops.release.cleanup_releases'):
            status = apply_candidate(previous)
        return status, calls, previous, candidate

    def test_rerun_after_a_kill_before_the_commit_recovers_then_updates(self):
        from chronicle_ops.upgrade import PREPARED
        from chronicle_ops.reconcile import RECOVERY_PHASE
        for phase in (PREPARED, RECOVERY_PHASE):
            with self.subTest(phase=phase):
                status, calls, previous, candidate = self.rerun(phase, 'previous')
                self.assertEqual(0, status)
                self.assertEqual([(previous, candidate, candidate)], calls)

    def test_a_rerun_whose_recovery_kept_facts_updates_but_exits_non_zero_naming_them(self):
        from chronicle_ops.upgrade import PREPARED
        with patch('chronicle_ops.update.warn') as warned:
            status, calls, previous, candidate = self.rerun(PREPARED, 'previous', keeps=[dict(kind='ios_battery')])
        self.assertEqual(1, status)
        self.assertEqual([(previous, candidate, candidate)], calls)
        warned.assert_called_once()
        self.assertEqual(('update.kept-facts',), warned.call_args.args)
        self.assertEqual('1 fact (1 ios_battery)', warned.call_args.kwargs['detail'])
        self.assertEqual('pre-upgrade-7.kept-facts.json', Path(warned.call_args.kwargs['path']).name)

    def test_rerun_after_a_kill_after_the_commit_only_finishes_it(self):
        from chronicle_ops.upgrade import COMMITTED
        status, calls, _, _ = self.rerun(COMMITTED, 'candidate')
        self.assertEqual((0, []), (status, calls))

    def test_a_rollback_of_a_failed_update_is_not_retried(self):
        # The update already failed (its verification, say) and was rolling back when it died: the
        # recovery finishes the rollback and reports the failure instead of retrying the same release.
        from chronicle_ops.upgrade import PREPARED
        from chronicle_ops.restore import ROLLBACK_PHASES
        for phase in (PREPARED, ROLLBACK_PHASES[0], ROLLBACK_PHASES[-1]):
            with self.subTest(phase=phase):
                status, calls, _, _ = self.rerun(phase, 'previous', failed=True)
                self.assertEqual((1, []), (status, calls))

    def test_a_killed_recovery_of_an_interrupted_update_still_carries_on(self):
        # The first rerun was itself killed mid-rollback: the next one finishes it and updates.
        from chronicle_ops.restore import ROLLBACK_PHASES
        status, calls, previous, candidate = self.rerun(ROLLBACK_PHASES[1], 'previous')
        self.assertEqual(0, status)
        self.assertEqual([(previous, candidate, candidate)], calls)

    def test_upgrade_marks_its_journal_failed_only_for_a_real_failure(self):
        from chronicle_ops import upgrade as module
        from chronicle_ops.upgrade import Interrupted, PREPARED, UPGRADE_LOCK, upgrade
        from chronicle_ops.reconcile import RECOVERY_FILE
        from chronicle_ops.receipts import write_json
        unwritable = OSError('No space left on device')
        cases = ((ValueError('candidate verify failed'), True, None), (Interrupted(15), False, None),
                 (ValueError('candidate verify failed'), False, unwritable))  # the rollback still runs
        for error, failed, mark_error in cases:
            with self.subTest(error=type(error).__name__, mark_error=mark_error), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                previous, candidate, state = root / 'previous', root / 'candidate', root / 'state'
                for path in (previous, candidate, state):
                    path.mkdir()
                (previous / '.env').write_text('CHRONICLE_STATE_DIR=' + str(state) + '\n')
                (previous / '.env').chmod(0o600)
                seen = []
                class Failing:
                    failed_services = []
                    def __init__(self, *_):
                        (state / UPGRADE_LOCK).mkdir()
                        write_json(state / UPGRADE_LOCK / RECOVERY_FILE,
                                   dict(previous=str(previous), owner=str(candidate), phase=PREPARED))
                    def prepare(self):
                        raise error
                def recover(state_dir):
                    seen.append(json.loads((Path(state_dir) / UPGRADE_LOCK / RECOVERY_FILE).read_text()))
                    return previous
                origin = Path.cwd()
                self.addCleanup(os.chdir, origin)
                with patch.object(module, 'Upgrade', Failing), \
                     patch.object(module, 'require_current_owner'), \
                     patch.object(module, 'recover_update', side_effect=recover), \
                     patch.object(module, 'finish_operation'), \
                     patch.object(module, 'mark_failed', side_effect=mark_error) if mark_error else patch.dict({}), \
                     patch.dict(os.environ):
                    status = upgrade(previous, candidate)
                self.assertNotEqual(0, status)
                self.assertEqual(1, len(seen))
                self.assertEqual(failed, seen[0].get('failed', False))


class LedgerMigrationTests(unittest.TestCase):
    def test_committed_ledger_freezes_published_files_without_tags(self):
        from chronicle_ops.migrations import (MIGRATION_LEDGER, migration_hashes,
                                              record_publication, require_immutable_migrations)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            migrations = root / 'chronicle-server/src/main/resources/db/migration'
            migrations.mkdir(parents=True)
            baseline = migrations / 'V1__fresh_schema.sql'
            baseline.write_text('SELECT 1;\n')
            baseline.write_text('SELECT 2;\n')
            require_immutable_migrations(root)  # No publication: V1 remains editable.
            manifest = {"release_version": release.UPGRADE_FROM_MINIMUM + '-rc.1',
                        release.MIGRATIONS_KEY: migration_hashes(root)}
            record_publication(root, manifest)
            self.assertTrue((root / MIGRATION_LEDGER).is_file())
            require_immutable_migrations(root)
            baseline.write_text('SELECT 3;\n')
            for source in (None, root):  # engineering checkout and release-builder source snapshot
                with self.subTest(source=source), self.assertRaisesRegex(ValueError, 'published migration changed'):
                    require_immutable_migrations(root, source)
            with self.assertRaisesRegex(ValueError, 'published migration changed'):
                record_publication(root, dict(manifest, migrations=migration_hashes(root)))

    def test_publication_ledger_is_append_only_and_well_formed(self):
        from chronicle_ops.migrations import MIGRATION_LEDGER, migration_hashes, published_migrations
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            migrations = root / 'chronicle-server/src/main/resources/db/migration'
            migrations.mkdir(parents=True)
            (migrations / 'V1__fresh_schema.sql').write_text('SELECT 1;\n')
            manifest = root / 'manifest.json'
            version = release.UPGRADE_FROM_MINIMUM
            manifest.write_text(json.dumps({'release_version': version, release.MIGRATIONS_KEY: migration_hashes(root)}))
            # publish-images.sh --promote goes through the module's command line: with --check while the
            # release is still a draft (the same refusals, nothing written), then without it once the
            # release is public.
            command = [sys.executable, '-s', '-m', 'chronicle_ops.migrations', str(root), str(manifest)]
            check = [*command[:4], '--check', *command[4:]]
            environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(Path(__file__).resolve().parents[2] / 'selfhost'))
            self.assertEqual(0, subprocess.run(check, env=environment, capture_output=True, timeout=30).returncode)
            self.assertFalse((root / MIGRATION_LEDGER).exists())
            self.assertEqual(0, subprocess.run(command, env=environment, capture_output=True, timeout=30).returncode)
            self.assertEqual({version: migration_hashes(root)}, published_migrations(root))
            (migrations / 'V2__add_index.sql').write_text('SELECT 2;\n')
            manifest.write_text(json.dumps({'release_version': version, release.MIGRATIONS_KEY: migration_hashes(root)}))
            for refused in (check, command):
                replaced = subprocess.run(refused, env=environment, capture_output=True, text=True, timeout=30)
                self.assertEqual(1, replaced.returncode)
                # One line an operator can read, not a traceback.
                self.assertEqual('error: ValueError: publication ledger cannot replace a release inventory\n', replaced.stderr)
                self.assertEqual({'V1__fresh_schema.sql'}, set(published_migrations(root)[version]))
            (root / MIGRATION_LEDGER).write_text('[]')
            with self.assertRaisesRegex(ValueError, 'publication ledger must map release versions to migration hashes'):
                published_migrations(root)


class CandidateDiscoveryTests(unittest.TestCase):
    def test_installed_reader_accepts_future_image_and_file_contract(self):
        from test_release import complete_manifest_fixture
        from chronicle_ops.images import IMAGE_INPUTS_KEY
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / 'selfhost').mkdir()
            manifest = bundle / 'release-manifest.json'
            manifest.write_text(json.dumps(dict(release_version=release.UPGRADE_FROM_MINIMUM)))
            complete_manifest_fixture(bundle)
            data = json.loads(manifest.read_text())
            data['images']['future-worker'] = 'fixture/worker@sha256:' + 'd' * 64
            data[IMAGE_INPUTS_KEY]['future-worker'] = 'a' * 40
            for name in ('rotate-secret.sh', '.env.example'):
                (bundle / 'selfhost' / name).unlink()
                del data['files']['selfhost/' + name]
            manifest.write_text(json.dumps(data))
            read, _ = release.read_manifest(manifest, True, discovery=True)
            self.assertEqual(data['images'], read['images'])


class FailedPreparationTests(unittest.TestCase):
    def test_failed_exec_removes_its_handoff_and_download(self):
        import shutil
        from chronicle_ops.update import HANDOFF_FILE, apply_update, release_assets
        from chronicle_ops.envfile import read_env
        from update_fixture import prepare_update
        version = next_version(release.UPGRADE_FROM_MINIMUM)
        with tempfile.TemporaryDirectory() as directory:
            fixture = prepare_update(Path(directory), version)
            catalog = json.loads((fixture.root / 'http/latest.json').read_text())[0]
            assets = release_assets(catalog, f'chronicle-selfhost-{version}.tar.gz')
            def download(assets, destination):
                for asset in assets.all():
                    shutil.copy2(fixture.root / 'http' / asset.name, destination / asset.name)
            with patch('chronicle_ops.update.download_assets', side_effect=download), \
                 patch.dict(os.environ, fixture.environment), \
                 patch('chronicle_ops.update.show_changelog', side_effect=AssertionError('candidate owns its notes')), \
                 patch('chronicle_ops.update.exec_candidate', side_effect=OSError('exec refused')), \
                 self.assertRaisesRegex(OSError, 'exec refused'):
                apply_update(fixture.host, read_env(fixture.host / '.env'), assets, version,
                             release.UPGRADE_FROM_MINIMUM)
            self.assertFalse((fixture.root / 'deployment-state' / HANDOFF_FILE).exists())
            self.assertEqual([], staged_releases(fixture.root / 'releases'))

    def test_prepare_failure_removes_private_settings_and_staged_wrapper(self):
        from chronicle_ops.update import HANDOFF_FILE, apply_candidate
        from chronicle_ops.release import UPDATE_DIRECTORY_PREFIX
        from chronicle_ops.receipts import write_json
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous, state = root / 'previous', root / 'state'
            candidate = root / (UPDATE_DIRECTORY_PREFIX + 'fixture') / 'bundle/selfhost'
            for path in (previous, state, candidate):
                path.mkdir(parents=True)
            (previous / '.env').write_text('CHRONICLE_STATE_DIR=' + str(state) + '\n')
            (previous / '.env').chmod(0o600)
            write_json(state / HANDOFF_FILE, dict(previous=str(previous), owner=str(candidate)))
            def fail_prepare(operation):
                (operation.candidate / '.env').write_text('private fixture settings')
                raise ValueError('pull failed')
            def inspect_staging(*_args, **_kwargs):
                self.assertTrue(candidate.parent.exists(), 'image cleanup needs the candidate inventory')
                self.assertFalse((candidate / '.env').exists())
            origin = Path.cwd()
            try:
                os.chdir(candidate)
                with patch.dict(os.environ, CHRONICLE_RECONCILE_ENABLED='false'), \
                     patch('chronicle_ops.release.compose_projects', return_value=[]), \
                     patch('chronicle_ops.upgrade.Upgrade.prepare', autospec=True, side_effect=fail_prepare) as prepare, \
                     patch('chronicle_ops.upgrade.finish_operation'), \
                     patch('chronicle_ops.release.cleanup_releases', side_effect=inspect_staging):
                    self.assertEqual(1, apply_candidate(previous))
                    prepare.assert_called_once()
                self.assertFalse((candidate / '.env').exists())
                self.assertFalse(candidate.parent.parent.exists())
                self.assertFalse((state / HANDOFF_FILE).exists())
            finally:
                os.chdir(origin)




class ExplicitVersionTests(unittest.TestCase):
    def test_build_metadata_selects_the_exact_requested_publication(self):
        from chronicle_ops.update import select_release
        versions = [release.UPGRADE_FROM_MINIMUM + suffix for suffix in ('+first', '+second')]
        catalog = [dict(tag_name='v' + version, draft=False, prerelease=False) for version in versions]
        self.assertEqual(catalog[1], select_release(catalog, versions[1]))
        with self.assertRaisesRegex(ValueError, f'Version {release.UPGRADE_FROM_MINIMUM} is not among the published versions'):
            select_release(catalog, release.UPGRADE_FROM_MINIMUM)


class SignedUpdateTests(unittest.TestCase):
    def test_foreign_signature_is_refused_before_handoff_or_backup(self):
        from update_fixture import prepare_update
        with tempfile.TemporaryDirectory() as directory:
            fixture = prepare_update(Path(directory), next_version(release.UPGRADE_FROM_MINIMUM), 'foreign-signature')
            manifest = fixture.release / 'release-manifest.json'
            manifest.write_text(json.dumps(dict(release_version=release.UPGRADE_FROM_MINIMUM)))
            result = fixture.invoke()
            self.assertNotEqual(0, result.returncode)
            self.assertIn('invalid release signature', result.stderr)
            self.assertFalse((Path(directory) / 'deployment-state' / '.chronicle-upgrade.lock').exists())
            self.assertFalse((Path(directory) / 'handoff').exists())


class MigrationGateTests(unittest.TestCase):
    def test_builder_rejects_a_published_edit(self):
        import runpy
        import tarfile
        from types import SimpleNamespace
        from chronicle_ops.migrations import migration_hashes, record_publication
        repository = Path(__file__).resolve().parents[2]
        builder = runpy.run_path(str(repository / 'scripts/build-selfhost-release.py'))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            migrations = root / 'chronicle-server/src/main/resources/db/migration'
            migrations.mkdir(parents=True)
            baseline = migrations / 'V1__fresh_schema.sql'
            baseline.write_text('SELECT 1;\n')
            (root / 'CHANGELOG.md').write_text('## [' + release.UPGRADE_FROM_MINIMUM + ']\n\nFixture\n')
            record_publication(root, dict(release_version=release.UPGRADE_FROM_MINIMUM,
                                          migrations=migration_hashes(root)))
            private = migrations / 'V18__separated_types.sql'
            private.write_bytes((repository / private.relative_to(root)).read_bytes())
            def archive(_root, _revision, _context, output, *, submodules):
                self.assertIn('chronicle-server', submodules)
                self.assertNotIn('chronicle', submodules)
                self.assertNotIn('chronicle-ios', submodules)
                with tarfile.open(fileobj=output, mode='w') as source:
                    source.add(root / 'chronicle-server', arcname='chronicle-server')
                    source.add(root / 'CHANGELOG.md', arcname='CHANGELOG.md')
            class GuardPassed(Exception):
                pass
            def after_guard(*_args, **_kwargs):
                raise GuardPassed()
            args = SimpleNamespace(version=release.UPGRADE_FROM_MINIMUM, source_revision='a' * 40,
                                   output_dir=root / 'out')
            build_env = dict(ROOT=root, parse_args=lambda: args, require_committed_release_source=lambda *_: None,
                             tracked_source_paths=lambda *_: set(), validate_inputs=lambda *_: {}, archive_source=archive,
                             require_database_volume_continuity=lambda *_: None)
            with patch.dict(builder['main'].__globals__, build_env):
                # Stop at the next build stage after the real migration guard accepts the control.
                with patch.dict(builder['main'].__globals__, dict(copy_bundle_inputs=after_guard)):
                    with self.assertRaises(GuardPassed):
                        builder['main']()
                private.unlink()
                with self.assertRaisesRegex(ValueError, 'V18__separated_types'):
                    builder['main']()
                private.write_bytes((repository / private.relative_to(root)).read_bytes())
                baseline.write_text('SELECT 2;\n')
                for gate in (builder['main'],):
                    with self.subTest(gate=gate.__module__), self.assertRaisesRegex(ValueError, 'published migration changed'):
                        gate()


class SignedDownloadTests(unittest.TestCase):
    """The installed key, the signature and the checksum are verified before anything is extracted or run."""

    def setUp(self):
        from update_fixture import prepare_update
        from chronicle_ops.update import release_assets
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.version = next_version(release.UPGRADE_FROM_MINIMUM)
        self.fixture = prepare_update(self.root, self.version)
        self.catalog = json.loads((self.root / 'http/latest.json').read_text())[0]
        self.assets = release_assets(self.catalog, f'chronicle-selfhost-{self.version}.tar.gz')
        self.archive = self.root / 'http' / self.assets.archive.name

    def apply(self, host=None, executed=None):
        import shutil
        from chronicle_ops.envfile import read_env
        from chronicle_ops.update import apply_update
        host = host or self.fixture.host
        def download(assets, destination):
            for asset in assets.all():
                shutil.copy2(self.root / 'http' / asset.name, destination / asset.name)
        with patch('chronicle_ops.update.download_assets', side_effect=download), \
             patch('chronicle_ops.update.require_storage'), \
             patch('chronicle_ops.update.exec_candidate', side_effect=executed or AssertionError('candidate executed')):
            apply_update(host, read_env(host / '.env'), self.assets, self.version, release.UPGRADE_FROM_MINIMUM)

    def sign(self, key='fixture-signing-key'):
        import subprocess
        from chronicle_ops.release import RELEASE_SIGNER
        self.fixture.signature.unlink()
        subprocess.run(['ssh-keygen', '-Y', 'sign', '-n', RELEASE_SIGNER, '-f', str(self.root / key),
                        str(self.fixture.checksum)], check=True, capture_output=True, timeout=60)
        slh_sign(self.root / 'fixture-slh-key', self.fixture.checksum)

    def assert_nothing_staged(self):
        from chronicle_ops.update import HANDOFF_FILE
        self.assertFalse((self.root / 'deployment-state' / HANDOFF_FILE).exists())
        self.assertEqual([], staged_releases(self.root))

    def test_tampered_or_foreign_downloads_are_refused_before_extraction(self):
        import hashlib
        checksum = self.fixture.checksum.read_text()
        key = (self.fixture.host / 'release-signing.pub').read_text()
        def foreign():
            self.sign('other-signing-key')
        def two_entries():
            self.fixture.checksum.write_text(checksum + hashlib.sha256(b'other').hexdigest() + '  other.tar.gz\n')
            self.sign()
        def tampered_archive():
            with self.archive.open('ab') as archive:
                archive.write(b'appended after signing')
        def missing_key():
            (self.fixture.host / 'release-signing.pub').unlink()
        def rsa_key():
            (self.fixture.host / 'release-signing.pub').write_text('ssh-rsa AAAAB3NzaC1yc2E fixture\n')
        def two_keys():
            (self.fixture.host / 'release-signing.pub').write_text(key.strip() + '\n' + key)
        for change, message in ((foreign, 'invalid release signature; nothing extracted or executed'),
                                (two_entries, 'bad checksum file: expected one SHA-256 entry for the release archive'),
                                (tampered_archive, 'bad checksum: release archive verification failed; nothing extracted'),
                                (missing_key, r'missing installed .+/release-signing\.pub'),
                                (rsa_key, r'invalid installed .+/release-signing\.pub'),
                                (two_keys, r'invalid installed .+/release-signing\.pub')):
            original = {path: path.read_bytes() for path in (self.archive, self.fixture.checksum, self.fixture.signature,
                                                             self.fixture.host / 'release-signing.pub',
                                                             Path(str(self.fixture.checksum) + '.slh-dsa'))}
            change()
            with self.subTest(change.__name__):
                with self.assertRaisesRegex(ValueError, message):
                    self.apply()
                self.assert_nothing_staged()
            for path, content in original.items():
                path.write_bytes(content)

    def test_repair_from_an_updated_release_stages_beside_it_with_a_durable_handoff(self):
        from chronicle_ops.update import HANDOFF_FILE
        wrapper = self.root / 'releases' / 'chronicle-update-previous'
        wrapper.mkdir()
        self.fixture.release.rename(wrapper / self.fixture.release.name)
        host = wrapper / self.fixture.release.name / 'selfhost'
        state = self.root / 'deployment-state'
        staged = {}
        def exec_candidate(candidate, previous):
            staged.update(candidate=candidate, previous=previous,
                          handoff=json.loads((state / HANDOFF_FILE).read_text()),
                          launcher=(candidate / 'chronicle').is_file())
            raise OSError('exec fixture')
        with self.assertRaisesRegex(OSError, 'exec fixture'):
            self.apply(host, exec_candidate)
        self.assertEqual(self.root / 'releases' / release.RELEASES_DIRECTORY, staged['candidate'].parents[2])
        self.assertEqual(f'chronicle-selfhost-{self.version}', staged['candidate'].parent.name)
        self.assertEqual((host, True), (staged['previous'], staged['launcher']))
        self.assertEqual(dict(previous=str(host), owner=str(staged['candidate'])), staged['handoff'])
        self.assertFalse((state / HANDOFF_FILE).exists())
        self.assertEqual(['chronicle-update-previous'], [path.name for path in (self.root / 'releases').iterdir()
                                                         if path.name != release.RELEASES_DIRECTORY])
        self.assertEqual([], list((self.root / 'releases' / release.RELEASES_DIRECTORY).iterdir()))

    def test_update_command_verifies_the_signed_bundle_and_hands_off_to_its_launcher(self):
        import io
        import subprocess
        from chronicle_ops.__main__ import run_cli
        from chronicle_ops.update import HANDOFF_FILE
        (self.fixture.release / 'release-manifest.json').write_text(json.dumps(dict(release_version=release.UPGRADE_FROM_MINIMUM)))
        state = self.root / 'deployment-state'
        def curl(url, output=subprocess.PIPE, max_bytes=None):
            if output is subprocess.PIPE:
                return json.dumps([self.catalog]).encode()
            output.write((self.root / 'http' / url.rsplit('/', 1)[1]).read_bytes())
        handed = []
        def execv(program, argv):
            handed.append((program, argv, json.loads((state / HANDOFF_FILE).read_text()), os.access(program, os.X_OK)))
            raise OSError('exec fixture')
        origin = Path.cwd()
        try:
            os.chdir(self.fixture.host)
            with patch('chronicle_ops.update.curl', side_effect=curl), patch('chronicle_ops.update.require_storage'), \
                 patch('chronicle_ops.release.compose_projects', return_value=[]), \
                 patch('chronicle_ops.upgrade.check_running_database', return_value=('postgres-1', 18)), \
                 patch('chronicle_ops.update.os.execv', side_effect=execv), patch('chronicle_ops.__main__.signal.signal'), \
                 patch('sys.stdout', new_callable=io.StringIO) as output, patch('sys.stderr', new_callable=io.StringIO) as errors:
                status = run_cli(['update'])
        finally:
            os.chdir(origin)
        self.assertEqual(1, status)
        self.assertEqual(f'Installed version: {release.UPGRADE_FROM_MINIMUM}. Version to install: {self.version}.\n',
                         output.getvalue())
        self.assertIn('The update stopped before the new version was installed', errors.getvalue())
        self.assertIn('Details: exec fixture', errors.getvalue())
        [(launcher, argv, handoff, executable)] = handed
        self.assertEqual([launcher, 'update', '--apply-from', str(self.fixture.host)], argv)
        self.assertEqual(dict(previous=str(self.fixture.host), owner=str(Path(launcher).parent)), handoff)
        self.assertTrue(launcher.endswith(f'/chronicle-selfhost-{self.version}/selfhost/chronicle') and executable)
        self.assertFalse((state / HANDOFF_FILE).exists())
        self.assertEqual([], staged_releases(self.root))

    def test_unavailable_or_unlisted_signature_stops_the_download(self):
        import subprocess
        from chronicle_ops.update import download_assets, release_assets
        signature = self.assets.signature
        for failed, expected in ((signature.url, ValueError), (self.assets.checksum.url, subprocess.CalledProcessError)):
            def curl(url, *_args, **_kwargs):
                if url == failed:
                    raise subprocess.CalledProcessError(22, 'curl')
            with self.subTest(failed=failed), tempfile.TemporaryDirectory(dir=self.root) as folder, \
                 patch('chronicle_ops.update.curl', side_effect=curl):
                with self.assertRaises(expected) as caught:
                    download_assets(self.assets, Path(folder))
                if expected is ValueError:
                    self.assertIn('missing or unavailable release signature; nothing extracted or executed', str(caught.exception))
        for assets, message in (([a for a in self.catalog['assets'] if a['name'] != signature.name],
                                 f'missing or ambiguous release signature asset: {signature.name}'),
                                (self.catalog['assets'] + [dict(name=self.assets.archive.name, browser_download_url='https://mirror.example/x')],
                                 f'missing or ambiguous release asset: {self.assets.archive.name}')):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                release_assets(dict(self.catalog, assets=assets), self.assets.archive.name)


class CandidateCleanupTests(unittest.TestCase):
    def test_verified_update_survives_an_incomplete_release_cleanup(self):
        import io
        from chronicle_ops.__main__ import run_cli
        from chronicle_ops.update import HANDOFF_FILE
        from chronicle_ops.release import UPDATE_DIRECTORY_PREFIX
        from chronicle_ops.receipts import write_json
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ):
            root = Path(directory) / 'operator releases'
            previous, state = root / 'previous', root / 'state'
            candidate = root / (UPDATE_DIRECTORY_PREFIX + 'fixture') / 'bundle/selfhost'
            for path in (previous, state, candidate):
                path.mkdir(parents=True)
            (previous / '.env').write_text(f"CHRONICLE_STATE_DIR='{state}'\n")
            (previous / '.env').chmod(0o600)
            write_json(state / HANDOFF_FILE, dict(previous=str(previous), owner=str(candidate)))
            origin = Path.cwd()
            try:
                os.chdir(candidate)
                with patch('chronicle_ops.upgrade.recover_update', return_value=False), \
                     patch('chronicle_ops.upgrade.upgrade', return_value=0), \
                     patch('chronicle_ops.release.cleanup_releases', side_effect=OSError('Device or resource busy')), \
                     patch('chronicle_ops.__main__.signal.signal'), \
                     patch('sys.stderr', new_callable=io.StringIO) as errors:
                    self.assertEqual(0, run_cli(['update', '--apply-from', str(previous)]))
                self.assertIn('Chronicle could not remove every old version after the update', errors.getvalue())
                self.assertIn('Details: Device or resource busy', errors.getvalue())
                # The printed retry is a command the operator can paste: it names the releases directory.
                import shlex
                [retry] = [shlex.split(line) for line in errors.getvalue().splitlines()
                           if line.startswith('       ') and ' cleanup --releases-dir ' in line]
                self.assertEqual(str(candidate.resolve() / 'chronicle'), retry[0])
                options = argument_parser().parse_args(retry[1:])
                self.assertEqual(('cleanup', root, True), (options.command, Path(options.releases_dir), options.apply))
                self.assertTrue(candidate.is_dir())
                self.assertFalse((state / HANDOFF_FILE).exists())
            finally:
                os.chdir(origin)


def staged_releases(root):
    """Release directories an update left staged: 2026.11.2's chronicle-update-* and chronicle-releases/<version>."""
    root = Path(root)
    return sorted([*root.rglob(release.UPDATE_DIRECTORY_PREFIX + '*'), *root.rglob(release.RELEASES_DIRECTORY + '/*')])


class FakeStack:
    """Docker as the upgrade sees it: Compose for each release directory and the docker CLI."""

    command19 = ['postgres', '-c', 'shared_preload_libraries=pg_tde,pg_stat_statements']
    image = 'fixture/postgres@sha256:' + 'a' * 64

    def __init__(self):
        self.calls, self.postgres, self.health = [], 'postgres-1', 'healthy'
        self.server_version, self.image_version = '180001', 'postgres (PostgreSQL) 18.1'
        self.running, self.exited, self.logs = ['postgres'], '', ''
        self.failures = {}
        self.host = dict(engine='29.8.2', containerd='2.2.10', runc='1.3.6', kernel='6.12.95')
        self.owner = 'chronicle'
        self.volume_suffix, self.previous_release, self.database_bytes = '', None, '1048576'
        # ./chronicle verify: FAIL lines the previous release prints, and checks the candidate fails.
        self.previous_failures, self.candidate_failures, self.verifies = [], [], []
        self.previous_verify_error = None  # raised by the previous release's verify, e.g. a timeout
        self.previous_dir = None  # an absolute <previous>/chronicle verify is the previous release's
        self.core_prefix = '10.252.4'  # what network-subnet.py select-core answers on this host
        # Operator Compose files: the services each adds, and the database volume suffix it sets.
        self.overlay_services, self.overlay_volumes = {}, {}
        self.selections = []  # (release, Compose file names, arguments) of every Compose call
        self.refuse = lambda args: None  # an exception for Compose arguments that should fail

    def compose(self, directory, _project, names, *args, **_kwargs):
        self.calls.append((Path(directory).parent.name, args))
        self.selections.append((Path(directory).parent.name, tuple(names), args))
        added = [service for name in names for service in self.overlay_services.get(name, [])]
        failure = self.failures.get(args[:2]) or self.failures.get(args[:1]) or self.refuse(args)
        if failure:
            raise failure
        if args in (('ps', '-q', 'postgres'), ('ps', '--all', '-q', 'postgres')):
            output = self.postgres
        elif args == ('config', '--hash', 'postgres'):
            output = 'postgres ' + compose_shim.POSTGRES_CONFIG_HASH
        elif args == ('config', '--format', 'json'):
            # Database volumes as Compose renders them; a release for a new PostgreSQL major names its own.
            suffix = self.volume_suffix if Path(directory).parent.name != self.previous_release else ''
            suffix = next((self.overlay_volumes[name] for name in names if name in self.overlay_volumes), suffix)
            keyring = dict(type='volume', source='postgres_tde_keyring', target='/var/lib/postgresql/tde-keyring')
            postgres = dict(image=self.image, environment={'POSTGRES_USER': self.owner}, volumes=[
                dict(type='volume', source='postgres_data', target='/data/db'),
                keyring,
                dict(type='volume', source='postgres_tls', target='/etc/postgres-tls')])
            if self.server_version.startswith('19') or suffix == '_19':
                postgres['command'] = self.command19
            # Compose 2.17 need not include a top-level project name.
            output = json.dumps({'services': {'secrets-init': {}, 'config-guard': {}, 'cert-init': {},
                                             'db-init': dict(volumes=[keyring]), 'postgres': postgres},
                'volumes': {name: dict(name='fixture_' + name + ('' if name == 'postgres_tls' else suffix))
                            for name in ('postgres_data', 'postgres_tde_keyring', 'postgres_tls')}})
        elif args == ('config', '--services'):
            output = 'postgres\nbackend\nweb\nmigrate\nca-export\n' + ''.join(service + '\n' for service in added)
            if self.volume_suffix:
                output += 'secrets-init\nconfig-guard\ncert-init\ndb-init\n'
        elif args[:3] == ('ps', '--status', 'running'):
            output = '\n'.join(self.running)
        elif args[:2] == ('ps', '-a'):
            output = self.exited
        elif args[:1] == ('logs',):
            output = self.logs
        else:
            output = ''
        return SimpleNamespace(returncode=0, stdout=output)

    def run(self, args, **kwargs):
        import subprocess
        self.calls.append(('docker', tuple(args)))
        failure = self.failures.get((args[0],))
        if isinstance(failure, subprocess.CalledProcessError) and not kwargs.get('check'):
            return subprocess.CompletedProcess(args, failure.returncode, '')  # as common.run without check
        if failure:
            raise failure
        if len(args) == 2 and Path(args[0]).name == 'chronicle' and args[1] == 'verify':
            return self.verify(args, kwargs)
        server = json.dumps({'Version': self.host['engine'], 'Components': [
            {'Name': 'containerd', 'Version': self.host['containerd']}, {'Name': 'runc', 'Version': self.host['runc']}]})
        if args == ['docker', 'volume', 'ls', '-q']:
            return subprocess.CompletedProcess(args, 0, 'fixture_postgres_data\nfixture_postgres_tde_keyring\n')
        if args[:2] == ['docker', 'run'] and args[-1] == 'cat /data/db/PG_VERSION && postgres --version':
            return subprocess.CompletedProcess(args, 0, f'{int(self.server_version) // 10000}\n{self.image_version}')
        if args[0] == 'python3' and 'select-core' in args:
            return subprocess.CompletedProcess(args, 0, self.core_prefix + '\n')
        output = {'inspect': self.health, 'run': self.image_version, 'version': server,
                  'info': self.host.get('architecture', 'x86_64') if '{{.Architecture}}' in args else self.host['kernel'],
                  }.get(args[1], '') if args[0] == 'docker' else ''
        return subprocess.CompletedProcess(args, 0, output)

    def verify(self, args, kwargs):
        """./chronicle verify of either release. The previous release (2026.11.2 and older) prints
        FAIL for every failed check; the candidate's verify reads the baseline (verify.reporter)."""
        import io
        import subprocess
        from chronicle_ops.verify import BASELINE_ENV, reporter
        baseline = json.loads(os.environ.get(BASELINE_ENV) or '[]')
        previous = kwargs.get('cwd') or (self.previous_dir and Path(args[0]).parent == self.previous_dir)
        self.verifies.append((kwargs.get('cwd') or Path(args[0]).parent, baseline))
        if previous and self.previous_verify_error:
            raise self.previous_verify_error
        failures = self.previous_failures if previous else self.candidate_failures
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            report, failed, _ = reporter([] if previous else baseline)
            for message in failures:
                report(False, message)
        status = int(failed())
        if status and kwargs.get('check'):
            raise subprocess.CalledProcessError(status, args, output.getvalue())
        return subprocess.CompletedProcess(args, status, output.getvalue())

    def started(self, release):
        return any(name == release and args[:2] == ('up', '-d') and 'backend' in args
                   for name, args in self.calls)

    def mock_database(self, scope):
        """Same-major transactions keep using the original synthetic database."""
        scope.enter_context(patch('chronicle_ops.database_identity.run', self.run))
        for name, value in (('verify_mount', None), ('verify_container', 'created'), ('start_pinned', None),
                            ('postgres_sql', '123456789'), ('volume_identity', '123456789')):
            scope.enter_context(patch('chronicle_ops.database_identity.' + name, return_value=value))


class MajorDatabase:
    """Docker responses for a new PostgreSQL major with separate data and keyring volumes."""

    def __init__(self, stack, candidate):
        self.stack, self.candidate = stack, candidate
        self.container = compose_shim.POSTGRES_CONTAINER
        self.status = 'absent'
        self.health = 'starting'
        self.final_health = 'healthy'
        self.health_checks = []

    def compose(self, *args, **kwargs):
        result = self.stack.compose(self.candidate, 'fixture', (), *args, **kwargs)
        if args == ('create', '--no-recreate', 'postgres'):
            self.status, self.stack.postgres = 'created', self.container
        elif args == ('ps', '-q', 'postgres'):
            result.stdout = self.container if self.status == 'running' else ''
        elif args == ('ps', '--all', '-q', 'postgres'):
            result.stdout = self.container if self.status != 'absent' else ''
        elif args == ('--profile', 'restore', 'config', '--services'):
            result.stdout = 'postgres\nbackend\nweb\nmigrate\ndb-init\nrestore\n'
        elif args[:4] == ('--profile', 'restore', 'ps', '--status'):
            result.stdout = 'postgres' if self.status == 'running' else ''
        return result

    @staticmethod
    def mounts(suffix):
        return [dict(Type='volume', Name='fixture_postgres_data' + suffix, Destination='/data/db'),
                dict(Type='volume', Name='fixture_postgres_tde_keyring' + suffix,
                     Destination='/var/lib/postgresql/tde-keyring')]

    def run(self, args, **kwargs):
        self.stack.calls.append(('docker', tuple(args)))
        suffix = self.stack.volume_suffix
        if args == ['docker', 'volume', 'ls', '-q']:
            volumes = self.mounts('') + (self.mounts(suffix) if self.status != 'absent' else [])
            output = '\n'.join(m['Name'] for m in volumes)
        elif args[:3] == ['docker', 'image', 'inspect'] and args[-1] == self.stack.image:
            output = json.dumps(dict(id=compose_shim.POSTGRES_IMAGE_ID, entrypoint=['/entrypoint']))
        elif args[:3] == ['docker', 'inspect', '--format']:
            if 'Mounts' in args[-2]:
                output = json.dumps(self.mounts(suffix if args[-1] == self.container else ''))
            elif '.Config.Hostname' in args[-2]:
                inspection = compose_shim.postgres_inspection(self.candidate, self.status, self.stack.image)
                if suffix == '_19':
                    inspection['command'] = self.stack.command19
                output = json.dumps(inspection)
            elif '.State.Status' in args[-2]:
                output = self.status
                if self.status == 'running':
                    if self.health_checks:
                        self.health = self.final_health
                    self.health_checks.append(self.health)
                    output += ' ' + self.health
            else:
                output = self.health if args[-1] == self.container else 'healthy'
        elif args == ['docker', 'start', self.container] and self.status == 'created':
            self.status, output = 'running', self.container
        elif args[:3] == ['docker', 'exec', '-i'] and 'pg_control_system()' in kwargs['input']:
            if args[3] == self.container and self.health != 'healthy':
                raise AssertionError('SQL was attempted before PostgreSQL became healthy')
            output = '987654321' if args[3] == self.container else '123456789'
        elif args[:2] == ['docker', 'run'] and '--mount' in args:
            mount = args[args.index('--mount') + 1]
            if 'src=fixture_postgres_tde_keyring' + suffix + ',' in mount:
                output = 'empty' if self.status == 'created' else ''
            elif 'src=fixture_postgres_data,' in mount:
                output = 'Database system identifier: 123456789'
            elif self.status == 'created':
                output = 'empty'
            else:
                output = self.container[:12] + ' 987654321\nDatabase system identifier: 987654321'
        else:
            raise AssertionError(f'Unexpected database command: {args[:3]}')
        return subprocess.CompletedProcess(args, 0, output)


class UpgradeTransactionTests(unittest.TestCase):
    """`./chronicle update` after the handoff: prepare, quiesced dump, start, commit or automatic recovery."""

    def setUp(self):
        import shutil
        from test_release import complete_manifest_fixture
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.old_version, self.new_version = release.UPGRADE_FROM_MINIMUM, next_version(release.UPGRADE_FROM_MINIMUM)
        old_bundle = root / 'releases' / f'chronicle-selfhost-{self.old_version}'
        new_bundle = root / 'releases' / 'chronicle-update-fixture' / f'chronicle-selfhost-{self.new_version}'
        for bundle, version in ((old_bundle, self.old_version), (new_bundle, self.new_version)):
            (bundle / 'selfhost').mkdir(parents=True)
            (bundle / 'release-manifest.json').write_text(json.dumps(dict(release_version=version)))
            (bundle / 'CHANGELOG.md').write_text(f'## [{self.new_version}]\n- candidate note\n\n## [{self.old_version}]\n- installed note\n')
            shutil.copytree(Path(__file__).resolve().parents[2] / 'selfhost/overlays', bundle / 'selfhost/overlays')
            complete_manifest_fixture(bundle)
        self.previous, self.candidate = old_bundle / 'selfhost', new_bundle / 'selfhost'
        self.state = root / 'state'
        (self.state / 'backups').mkdir(parents=True)
        from chronicle_ops.database_identity import store_identity
        store_identity(self.state, '123456789')
        (self.previous / '.env').write_text(
            f"COMPOSE_PROJECT_NAME=fixture\nCHRONICLE_STATE_DIR='{self.state}'\nRELEASE_VERSION={self.old_version}\n"
            "COMPOSE_FILE=docker-compose.yml:overlays/mode-local-https.yml:overlays/backups.yml\n"
            "DASHBOARD_PASSWORD_HASH='$2b$12$fixturefixturefixturefixtu'\n"
            "POSTGRES_PASSWORD=fixture-owner\nPOSTGRES_APP_PASSWORD=fixture-app\n")
        (self.previous / '.env').chmod(0o600)
        origin = Path.cwd()
        self.addCleanup(os.chdir, origin)
        os.chdir(self.candidate)
        self.stack = FakeStack()
        self.stack.previous_dir = self.previous
        self.dumps = []
        self.rollbacks = []
        self.installed = []
        self.identity = ExitStack()
        self.addCleanup(self.identity.close)
        self.stack.mock_database(self.identity)
        self.layout = self.identity.enter_context(patch('chronicle_ops.release.postgres_sql', return_value='123456789|f'))
        for active in (patch.dict(os.environ, CHRONICLE_RECONCILE_ENABLED='false', CHRONICLE_OPS_PROJECT='fixture',
                                  **compose_shim.install(root / 'bin')),
                       patch('chronicle_ops.upgrade.compose_release', side_effect=self.stack.compose),
                       patch('chronicle_ops.upgrade.run', side_effect=self.stack.run),
                       patch('chronicle_ops.upgrade.postgres_sql', side_effect=lambda *_: self.stack.server_version),
                       patch('chronicle_ops.upgrade.require_storage'),
                       patch('chronicle_ops.upgrade.rollback_dump', side_effect=self.dump),
                       # A failing fixture verification is final here; test_verify_settle covers the reruns.
                       patch('chronicle_ops.upgrade.VERIFY_SETTLE_SECONDS', 0),
                       patch('chronicle_ops.release.compose_projects', return_value=[]),
                       patch('chronicle_ops.reconcile.install', side_effect=lambda *args: self.installed.append(args)),
                       patch('chronicle_ops.restore.rollback', side_effect=self.rollback)):
            active.start()
            self.addCleanup(active.stop)
        self.dump_result = 'ok'
        self.rollback_status = 0

    def dump(self, command, partial, **_kwargs):
        stopped = [args for _, args in self.stack.calls if args[:1] == ('stop',)]
        self.dumps.append((command, stopped))
        partial.write_bytes(b'partial dump')
        partial.chmod(0o600)
        if self.dump_result != 'ok':
            raise ValueError('database dump failed')
        return 'c' * 64

    def rollback(self, previous, dump, digest, assume_yes, *, locked_state):
        self.assertEqual(self.state, locked_state)
        self.rollbacks.append((previous, dump, digest, assume_yes))
        return self.rollback_status

    def upgrade(self):
        import io
        from chronicle_ops.upgrade import upgrade
        with patch('sys.stdout', new_callable=io.StringIO) as output, patch('sys.stderr', new_callable=io.StringIO) as errors:
            status = upgrade(self.previous, self.candidate)
        return status, output.getvalue(), errors.getvalue()

    def receipt(self):
        from chronicle_ops.receipts import OPERATOR_RECEIPTS_DIR
        [path] = (self.state / OPERATOR_RECEIPTS_DIR / 'operations').glob('*-upgrade-*.json')
        data = json.loads(path.read_text())
        return data['outcome'], data['failureCategory']

    def assert_previous_running_again(self):
        from chronicle_ops.ingress import fence_path
        from chronicle_ops.reconcile import UPGRADE_LOCK
        self.assertFalse((self.state / UPGRADE_LOCK).exists())
        self.assertFalse(fence_path(self.state).exists())

    def test_private_install_migration_drift_refuses_before_pull_or_stop(self):
        installed = self.previous.parent / 'release-manifest.json'
        manifest = json.loads(installed.read_text())
        manifest[release.MIGRATIONS_KEY]['V999__private.sql'] = 'a' * 64
        installed.write_text(json.dumps(manifest))
        status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('V999__private.sql', output + errors)
        self.assertFalse([args for _, args in self.stack.calls if args[0] in ('pull', 'stop', 'down')])
        self.assertFalse(self.dumps)
        self.assert_previous_running_again()

    @patch('chronicle_ops.key_readiness.check_keys')
    def test_first_pg19_update_keeps_the_effective_owner(self, _keys):
        self.stack.server_version = '190001'
        for configured, default in ((None, 'chronicle'), ('', 'chronicle_owner'), (None, 'custom_owner'),
                                    ('chronicle_owner', 'chronicle'), ('custom_owner', 'chronicle')):
            with self.subTest(configured=configured, default=default):
                self.stack.owner = default
                settings = self.previous / '.env'
                base = settings.read_text()
                if configured is not None:
                    settings.write_text(base + f'POSTGRES_USER={configured}\n')
                with patch('chronicle_ops.upgrade.Upgrade.pull_images', side_effect=ValueError('stop after render')):
                    status, output, errors = self.upgrade()
                self.assertEqual(1, status)
                self.assertIn('stop after render', output + errors)
                self.assertEqual(configured or default, release.envfile.read_env(self.candidate / '.env')['POSTGRES_USER'])
                settings.write_text(base)

    @patch('chronicle_ops.key_readiness.check_keys')
    def test_missing_pg19_owner_refuses_before_pull_or_stop(self, _keys):
        self.stack.server_version, self.stack.owner = '190001', None
        status, output, errors = self.upgrade()
        self.assertEqual(1, status)
        self.assertIn('installed PostgreSQL owner', output + errors)
        self.assertFalse([args for _, args in self.stack.calls if args[0] in ('pull', 'stop', 'down')])

    def test_pg19_missing_keys_refuse_before_pull_or_stop(self):
        from chronicle_ops.ui import OperatorError
        self.stack.server_version = '190001'
        with patch('chronicle_ops.key_readiness.check_keys',
                   side_effect=OperatorError('doctor.keys.unsafe', detail='missing key file')):
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('missing key file', output)
        self.assertFalse([args for _, args in self.stack.calls if args[0] in ('pull', 'stop', 'down')])
        self.assert_previous_running_again()

    def test_pg19_converted_archive_refuses_before_closing_ingress_or_stopping_writers(self):
        self.stack.server_version, self.stack.image_version = '190001', 'postgres (PostgreSQL) 19.1'
        self.layout.return_value = '123456789|t'
        with patch('chronicle_ops.key_readiness.check_keys'), patch('chronicle_ops.upgrade.close_ingress') as close:
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('erased records', output + errors)
        close.assert_not_called()
        self.assertFalse([args for _, args in self.stack.calls if args[0] in ('stop', 'down')])
        self.assertFalse(self.dumps)
        self.assert_previous_running_again()

    def test_pg19_older_pg_tde_is_recorded_and_refused_before_shutdown(self):
        self.stack.server_version, self.stack.image_version = '190001', 'postgres (PostgreSQL) 19.1'
        versions = ['0:2.3.0-5.3.el9', '0:2.2.1-2.el9']
        with patch('chronicle_ops.key_readiness.check_keys'), \
             patch('chronicle_ops.key_readiness.package_version', side_effect=versions):
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('Cannot downgrade', output)
        self.assertFalse([args for _, args in self.stack.calls if args[0] in ('stop', 'down')])
        [receipt] = (self.state / '.chronicle-database').glob('pg-tde-update-*.json')
        evidence = json.loads(receipt.read_text())
        self.assertEqual(versions, [evidence['previous_pg_tde'], evidence['candidate_pg_tde']])
        self.assert_previous_running_again()

    def test_pg19_returning_optional_disk_waits_for_next_start(self):
        from test_release import complete_manifest_fixture
        self.stack.server_version, self.stack.image_version = '190001', 'postgres (PostgreSQL) 19.1'
        self.stack.overlay_services['overlays/backups.yml'] = ['db-backup']
        copy = 'overlays/restic-copy.yml'
        saved = self.previous / '.env'
        saved.write_text(saved.read_text().replace('overlays/backups.yml', f'overlays/backups.yml:overlays/restic.yml:{copy}')
                         + 'CHRONICLE_BACKUP_ENGINE=restic\nCHRONICLE_OPTIONAL_BACKUP_DIR=/fixture/optional\n')
        with (self.candidate / '.env.example').open('a') as template:
            template.write('COMPOSE_FILE=\n')
        complete_manifest_fixture(self.candidate.parent)
        with patch('chronicle_ops.key_readiness.package_version', return_value='0:2.3.0-5.3.el9'), \
             patch('chronicle_ops.key_readiness.check_keys'), \
             patch('chronicle_ops.storage.check_optional', side_effect=[ValueError('offline'), set()]), \
             patch('chronicle_ops.backup_setup.check_update_repositories') as checked:
            status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertNotIn(copy, checked.call_args.args[2])
        [started] = [names for _, names, args in self.stack.selections if args[0] == 'up' and 'db-backup' in args]
        self.assertNotIn(copy, started)
        self.assertIn(copy, release.envfile.read_env(self.candidate / '.env')['COMPOSE_FILE'])

    def test_pg19_refuses_bad_repository_before_stopping_writers(self):
        self.stack.server_version, self.stack.image_version = '190001', 'postgres (PostgreSQL) 19.1'
        with patch('chronicle_ops.key_readiness.package_version', return_value='0:2.3.0-5.3.el9'), \
             patch('chronicle_ops.key_readiness.check_keys'), \
             patch('chronicle_ops.backup_setup.check_update_repositories', side_effect=ValueError('bad repository')), \
             patch('chronicle_ops.upgrade.close_ingress') as close:
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('bad repository', output + errors)
        close.assert_not_called()
        self.assertFalse([args for _, args in self.stack.calls if args[0] in ('stop', 'down')])
        self.assertFalse(self.dumps)
        self.assert_previous_running_again()

    @patch('chronicle_ops.backup_setup.check_update_repositories')
    def test_pg19_key_loss_during_dump_also_blocks_recovery_restart(self, repositories):
        from chronicle_ops.ui import OperatorError
        self.stack.server_version, self.stack.image_version = '190001', 'postgres (PostgreSQL) 19.1'
        missing = OperatorError('doctor.keys.unsafe', detail='key missing after dump')
        with patch('chronicle_ops.key_readiness.package_version', return_value='0:2.3.0-5.3.el9'), \
             patch('chronicle_ops.key_readiness.check_keys', side_effect=[None, None, missing, missing]) as check:
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        repositories.assert_called_once()
        self.assertEqual(4, check.call_count, output + errors)
        self.assertIn('key missing after dump', output)
        self.assertFalse([args for _, args in self.stack.calls if args[0] in ('down', 'up') or args == ('stop',)])
        self.assertFalse(self.rollbacks)

    def test_an_image_digest_different_from_the_manifest_stops_before_pull(self):
        path = self.candidate.parent / 'release-manifest.json'
        manifest = json.loads(path.read_text())
        manifest['images']['backend'] = 'fixture/backend@sha256:' + 'b' * 64
        path.write_text(json.dumps(manifest))
        status, output, errors = self.upgrade()
        self.assertNotEqual(0, status)
        self.assertIn('manifest image inventory', errors + output)
        self.assertFalse(any(args[:1] in (('pull',), ('stop',), ('down',)) for _, args in self.stack.calls))
        self.assertFalse(self.dumps)

    def test_wrong_disk_before_migration_cannot_trigger_automatic_restore(self):
        from chronicle_ops import database_identity as db
        db.volume_identity.side_effect = ['123456789', '987654321', '987654321']
        status, output, _ = self.upgrade()
        self.assertNotEqual(0, status)
        self.assertIn('Wrong PostgreSQL cluster', output)
        self.assertFalse(self.rollbacks)
        self.assertFalse(any(args[:1] == ('up',) for _, args in self.stack.calls))

    def test_replacing_compose_cannot_make_identity_aware_release_legacy(self):
        from chronicle_ops.database_identity import MARKER
        marker = self.state / MARKER
        marker.unlink()
        (self.previous / 'docker-compose.yml').write_text('services: {}\n')
        status, output, _ = self.upgrade()
        self.assertNotEqual(0, status)
        self.assertIn('PostgreSQL cluster identity changed', output)
        self.assertFalse(marker.exists())
        self.assertFalse(self.dumps)

    def test_lost_volume_after_prepare_never_starts_postgres_or_replays_dump(self):
        from chronicle_ops import database_identity as db
        db.volume_identity.side_effect = ['123456789', '123456789', '987654321', '987654321']
        status, output, _ = self.upgrade()
        self.assertNotEqual(0, status)
        self.assertIn('Wrong PostgreSQL cluster', output)
        self.assertFalse(self.rollbacks)
        starts = [args for _, args in self.stack.calls if args[:1] == ('up',)]
        self.assertEqual(1, len(starts))
        self.assertIn('--no-start', starts[0])

    def test_verified_update_dumps_after_writers_stop_then_commits_the_candidate(self):
        from chronicle_ops.envfile import read_env, value
        from chronicle_ops.release import CERTIFICATE_MARKER
        from chronicle_ops.ingress import fence_path
        from chronicle_ops.reconcile import UPGRADE_LOCK
        status, output, _ = self.upgrade()
        self.assertEqual(0, status, output)
        self.assertIn(f'Version {self.new_version}\n- candidate note', output)
        self.assertIn(f'Version {self.new_version} is installed and checked', output)
        self.assertIn(f'Chronicle now runs from {self.candidate}.', output)
        [(command, stopped)] = self.dumps
        self.assertFalse(any(arg.startswith('POSTGRES_MIGRATION_MODE=') for _, args in self.stack.calls for arg in args))
        self.assertEqual(['docker', 'exec', 'postgres-1'], command[:3])
        self.assertEqual('123456789', command[-1])
        self.assertEqual([('stop', 'backend', 'web', 'migrate', 'ca-export')], stopped)
        [backup] = (self.state / 'backups').glob('pre-upgrade-*.sql.gz')
        self.assertEqual(b'partial dump', backup.read_bytes())
        from chronicle_ops.storage import optional
        with patch.dict(os.environ, CHRONICLE_OPS_STATE=str(self.state)):
            self.assertEqual('safety', optional('loose-dump', str(backup.parent)))
            other = backup.with_name('pre-upgrade-123-' + 'a' * 32 + '.sql.gz')
            other.write_bytes(backup.read_bytes())
            other.chmod(0o600)
            self.assertIs(True, optional('loose-dump', str(backup.parent)))
            other.unlink()
            backup.chmod(0o644)
            self.assertIs(True, optional('loose-dump', str(backup.parent)))
            backup.chmod(0o600)
            self.assertEqual('safety', optional('loose-dump', str(backup.parent)))
            backup.write_bytes(b'changed dump')
            os.utime(backup, (1, 1))
            self.assertIs(True, optional('loose-dump', str(backup.parent)))
        self.assertEqual([], list((self.state / 'backups').glob('*.partial')))
        self.assertEqual(self.new_version, value(read_env(self.candidate / '.env'), 'RELEASE_VERSION'))
        self.assertEqual(self.new_version, os.environ['CHRONICLE_OPS_VERSION'])
        self.assertTrue(self.stack.started(f'chronicle-selfhost-{self.new_version}'))
        self.assertTrue((self.state / CERTIFICATE_MARKER).is_file())
        self.assertEqual([(self.candidate / 'chronicle', self.state, 'fixture')], self.installed)
        self.assertFalse((self.state / UPGRADE_LOCK).exists())
        self.assertFalse(fence_path(self.state).exists())
        self.assertEqual(('success', 'none'), self.receipt())

    def test_long_acceptance_keeps_rollback_input_until_recovery_retires(self):
        import time

        from chronicle_ops.database_identity import MARKER
        from chronicle_ops.reconcile import RECOVERY_FILE, UPGRADE_LOCK
        from chronicle_ops.upgrade import clear_recovery

        with patch('chronicle_ops.upgrade.verify_release', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.upgrade()
        marker = self.state / UPGRADE_LOCK
        backup = Path(json.loads((marker / RECOVERY_FILE).read_text())['backup'])
        hook = Path(__file__).resolve().parents[2] / 'selfhost/backup-prune-hook.sh'
        env = dict(os.environ, CHRONICLE_POSTGRES_ID_FILE=str(self.state / MARKER),
                   BACKUP_DIR=str(backup.parent), PRE_OP_BACKUP_KEEP_DAYS='1',
                   CHRONICLE_PRUNE_TIME=str(time.time() + 259200), CHRONICLE_BACKUPS_RECOVERABLE='true')
        subprocess.run(['bash', str(hook), 'post-backup'], env=env, capture_output=True, check=True, timeout=10)
        self.assertEqual(b'partial dump', backup.read_bytes())
        clear_recovery(marker)
        subprocess.run(['bash', str(hook), 'post-backup'], env=env, capture_output=True, check=True, timeout=10)
        self.assertFalse(backup.exists())

    def test_replaced_postgres_before_or_during_dump_never_publishes_a_snapshot(self):
        for stage in ('before', 'during'):
            with self.subTest(stage=stage):
                self.setUp()
                def swap(args):
                    if stage == 'before' and args[:3] == ('ps', '--status', 'running'):
                        self.stack.postgres = 'replacement'
                self.stack.refuse = swap
                def dump(*args, **kwargs):
                    self.stack.postgres = 'replacement'
                    return self.dump(*args, **kwargs)
                with patch('chronicle_ops.upgrade.rollback_dump', side_effect=dump):
                    status, output, _ = self.upgrade()
                self.assertNotEqual(0, status)
                self.assertIn('container changed during the upgrade backup', output)
                self.assertEqual(len(self.dumps), int(stage == 'during'))
                self.assertFalse(list((self.state / 'backups').glob('pre-upgrade-*')))
                self.assertFalse(self.rollbacks)

    def test_disappearing_prepared_container_never_starts_writers_or_replays(self):
        with patch('chronicle_ops.database_identity.start_pinned', side_effect=ValueError('container vanished')) as start:
            status, output, _ = self.upgrade()
        self.assertEqual(status, 1)
        self.assertIn('container vanished', output)
        self.assertEqual('postgres-1', start.call_args_list[0].args[0])
        self.assertFalse(self.stack.started(self.candidate.parent.name))
        self.assertFalse(self.rollbacks)

    def test_repeated_clock_value_preserves_the_previous_upgrade_safety_dump(self):
        previous = self.state / 'backups/pre-upgrade-123456789.sql.gz'
        previous.write_bytes(b'previous recovery point')
        with patch('chronicle_ops.upgrade.time.time_ns', return_value=123456789):
            status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertEqual(b'previous recovery point', previous.read_bytes())
        self.assertEqual(2, len(list(previous.parent.glob('pre-upgrade-*.sql.gz'))))

    def test_update_from_a_release_without_internal_networks_converges_with_no_operator_step(self):
        """2026.11.2 had one bridge for everything. The update picks the core subnet itself, removes
        the previous release's networks with its containers, and only then lets the candidate's
        Compose create the internal ones; a rollback does the same in reverse (restore.Rollback)."""
        from chronicle_ops.envfile import read_env, value
        from chronicle_ops.restore import Rollback
        self.assertNotIn('CHRONICLE_CORE_PREFIX', (self.previous / '.env').read_text())
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertEqual('10.252.4', value(read_env(self.candidate / '.env'), 'CHRONICLE_CORE_PREFIX'))
        self.assertIn('CHRONICLE_CORE_PREFIX was not set', errors)
        selections = [args for release, args in self.stack.calls if release == 'docker' and 'select-core' in args]
        self.assertEqual([('python3', str(self.candidate / 'network-subnet.py'), 'select-core', '172.28.0.0/16', 'fixture')],
                         selections)
        order = [(release, args[:2]) for release, args in self.stack.calls if args[:1] in (('down',), ('up',))]
        previous, candidate = f'chronicle-selfhost-{self.old_version}', f'chronicle-selfhost-{self.new_version}'
        self.assertEqual((previous, ('down', '--remove-orphans')), order[0])
        self.assertEqual(candidate, order[1][0])
        self.assertEqual('up', order[1][1][0])
        # Rollback: the candidate's down removes its internal networks before the previous release
        # starts; interrupted while starting, the rerun resumes there without repeating anything.
        record = json.loads(json.dumps(dict(previous=str(self.previous), owner=str(self.candidate), phase='rollback-restore',
                                            dump='/backups/pre-upgrade-1.sql.gz', sha256='c' * 64)))
        (self.previous / '.env.example').write_text('COMPOSE_PROJECT_NAME=\nCOMPOSE_FILE=\nCHRONICLE_STATE_DIR=\n')
        # The fixture's candidate template lacks these lines; a real bundle's has them.
        from chronicle_ops.envfile import set_env_values
        candidate_env = self.candidate / '.env'
        candidate_env.write_text(set_env_values(candidate_env.read_text(), {
            'CHRONICLE_STATE_DIR': str(self.state), 'COMPOSE_PROJECT_NAME': 'fixture'}, require_existing=False))
        from test_monitoring_startup import hold_rollback_dump
        marker = self.state / '.chronicle-upgrade.lock'
        marker.mkdir(exist_ok=True)
        hold_rollback_dump(marker, 'pre-upgrade-1.sql.gz', 'c' * 64)
        events, starts = [], iter([OSError('Docker daemon restarted'), None])
        def start(directory, *_args, budget):
            events.append(('up', Path(directory)))
            failure = next(starts)
            if failure:
                raise failure
        class Restored:
            def __init__(restore, *_args, **_kwargs):
                restore.lock = self.state / 'no-restore-lock'
            def release(restore):
                return True
            def execute(restore):
                events.append(('restore', Path.cwd()))
                return 0
        with patch('chronicle_ops.restore.compose', side_effect=lambda *args, **_: events.append(args)), \
             patch('chronicle_ops.restore.Restore', Restored), \
             patch('chronicle_ops.upgrade.start_release', side_effect=start), \
             patch('chronicle_ops.upgrade.verify_release', side_effect=lambda launcher, _baseline: events.append(('verify', launcher))), \
             patch('chronicle_ops.reconcile.install', side_effect=lambda launcher, *_args, **_: events.append(('owner', launcher))), \
             patch('sys.stderr', new_callable=__import__('io').StringIO):
            with self.assertRaisesRegex(OSError, 'Docker daemon restarted'):
                Rollback(self.previous, self.candidate, self.state, dict(record), True).execute()
            resumed = json.loads((self.state / '.chronicle-upgrade.lock/recovery.json').read_text())
            self.assertEqual('rollback-owner', resumed['phase'])
            first = list(events)
            self.assertEqual([('restore', self.candidate), ('down', '--remove-orphans'),
                              ('owner', self.previous / 'chronicle'), ('up', self.previous)], first)
            events.clear()
            self.assertEqual(0, Rollback(self.previous, self.candidate, self.state, resumed, True).execute())
        self.assertEqual([('up', self.previous), ('verify', self.previous / 'chronicle')], events)
        self.assertFalse((self.state / '.chronicle-upgrade.lock').exists())

    def test_an_unreadable_network_table_never_stops_the_update(self):
        self.stack.core_prefix = 'not-a-prefix'
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        from chronicle_ops.envfile import read_env, value
        self.assertEqual('10.252.0', value(read_env(self.candidate / '.env'), 'CHRONICLE_CORE_PREFIX'))
        self.assertIn('Chronicle could not read the network ranges of this server', errors)

    def test_outdated_engine_containerd_runc_and_kernel_only_warn_during_update(self):
        self.stack.host = dict(engine='27.5.1', containerd='1.7.28', runc='1.1.12', kernel='5.4.0-200-generic')
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertIn(f'Chronicle now runs from {self.candidate}.', output)
        for named in ('Docker Engine 27.5.1', 'containerd 1.7.28', 'runc 1.1.12'):
            self.assertIn(f'▲ {named} needs an update', errors)
        self.assertIn('▲ The system kernel 5.4.0-200-generic may need an update', errors)
        self.assertIn('CVE-2026-53362', errors)

    def test_a_non_amd64_docker_daemon_only_warns_during_update(self):
        """The release images are linux/amd64 only. A fresh setup refuses another architecture; an
        update never does: the deployment already runs, and update must never be broken."""
        self.stack.host = dict(self.stack.host, architecture='aarch64')
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertIn(f'Chronicle now runs from {self.candidate}.', output)
        self.assertIn("▲ This computer runs Chronicle's programs through emulation, which is slower", errors)
        self.assertRegex(errors, r'Details: .*aarch64.*linux/amd64')

    def test_edited_bundled_files_are_kept_with_a_diff_and_the_update_continues(self):
        files = json.loads((self.previous.parent / 'release-manifest.json').read_text())['files']
        edited = self.previous / 'docker-compose.yml'
        self.assertIn('selfhost/docker-compose.yml', files)
        edited.write_text(edited.read_text() + '# operator: pin the lab proxy\n')
        (self.previous / 'restore.sh').unlink()
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        kept = self.state / 'local-edits' / self.old_version
        self.assertEqual(edited.read_text(), (kept / 'selfhost/docker-compose.yml').read_text())
        diff = (kept / 'selfhost/docker-compose.yml.diff').read_text()
        self.assertIn('+# operator: pin the lab proxy', diff)
        self.assertEqual(0o600, (kept / 'selfhost/docker-compose.yml').stat().st_mode & 0o777)
        self.assertIn('selfhost/docker-compose.yml was changed', errors)
        self.assertIn('selfhost/restore.sh is missing', errors)

    def test_update_keeps_replaced_android_apk_as_private_binary(self):
        relative = 'caddy/download-app/chronicle.apk'
        for host, content in ((self.previous, b'PK\x03\x04\xffold'), (self.candidate, b'PK\x03\x04\xfenew')):
            apk = host / relative
            apk.parent.mkdir(parents=True, exist_ok=True)
            apk.write_bytes(content)
            manifest = host.parent / 'release-manifest.json'
            data = json.loads(manifest.read_text())
            data['files']['selfhost/' + relative] = dump.file_sha256(apk)
            manifest.write_text(json.dumps(data))
        supplement = b'PK\x03\x04\x00\xff\x80shared-device-fix'
        (self.previous / relative).write_bytes(supplement)
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        kept = self.state / 'local-edits' / self.old_version / 'selfhost' / relative
        self.assertEqual(supplement, kept.read_bytes())
        self.assertEqual(0o600, kept.stat().st_mode & 0o777)
        summary = kept.with_suffix('.apk.diff').read_text()
        self.assertIn(dump.file_sha256(kept), summary)
        self.assertIn(dump.file_sha256(self.candidate / relative), summary)
        self.assertNotIn('shared-device-fix', summary)

    def test_external_compose_edits_with_the_same_name_survive_a_retry(self):
        from chronicle_ops.envfile import read_env
        from chronicle_ops.upgrade import Upgrade

        settings = read_env(self.previous / '.env')
        selections = settings['COMPOSE_FILE']
        kept = self.state / 'local-edits' / self.old_version
        files = [self.state.parent / lab / 'site.yml' for lab in ('north', 'south')]
        for path in files:
            path.parent.mkdir()
            path.write_bytes(f'# {path.parent.name}\r\nservices: {{}}\r\n'.encode())
        for order in (files, files[::-1]):
            settings['COMPOSE_FILE'] = ':'.join([selections, *map(str, order)])
            with patch('chronicle_ops.upgrade.warn') as warnings:
                Upgrade(self.previous, self.candidate, self.state, settings).migrate_settings(self.old_version)
            copies = list(kept.rglob('site.yml'))
            self.assertEqual(len(copies), 2)
            for source in files:
                copy = kept / 'external-compose' / source.relative_to('/')
                self.assertEqual(copy.read_bytes(), source.read_bytes())
                self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
                self.assertEqual(copy.parent.stat().st_mode & 0o777, 0o700)
                self.assertTrue(any(str(copy) in call.kwargs['detail'] for call in warnings.call_args_list))

    def test_update_migrates_settings_it_can_derive(self):
        from chronicle_ops.envfile import read_env, value
        settings = self.previous / '.env'
        (self.previous / 'overlays/lab.yml').write_text('services: {}\n')
        text = settings.read_text().replace(
            'COMPOSE_FILE=docker-compose.yml:overlays/mode-local-https.yml:overlays/backups.yml',
            'COMPOSE_FILE=docker-compose.yml:overlays/mode-local-https.yml:overlays/backups.yml:overlays/backups.yml:overlays/lab.yml:')
        text = text.replace("DASHBOARD_PASSWORD_HASH='$2b$12$fixturefixturefixturefixtu'",
                            "DASHBOARD_PASSWORD_HASH='correct horse battery staple'")
        settings.write_text(text + 'POSTGRES_LOCK_TIMEOUT=45000\nMETRICS_PASSWORD=\n')
        hashed = []
        with patch('chronicle_ops.upgrade.caddy_hash', side_effect=lambda image, text: hashed.append(text) or '$2a$14$derived'):
            status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertEqual(['correct horse battery staple'], hashed)
        migrated = read_env(self.candidate / '.env')
        self.assertEqual('45000', value(migrated, 'POSTGRES_LOCK_TIMEOUT_MS'))
        self.assertNotIn('POSTGRES_LOCK_TIMEOUT', migrated)
        self.assertGreaterEqual(len(value(migrated, 'METRICS_PASSWORD')), 32)
        self.assertEqual('$2a$14$derived', value(migrated, 'DASHBOARD_PASSWORD_HASH'))
        # The fixture template has no COMPOSE_FILE line; the candidate starts with the normalised selection.
        self.assertEqual('docker-compose.yml:overlays/mode-local-https.yml:overlays/backups.yml', os.environ['COMPOSE_FILE'])
        self.assertEqual('services: {}\n', (self.state / 'local-edits' / self.old_version / 'selfhost/overlays/lab.yml').read_text())
        for note in ('POSTGRES_LOCK_TIMEOUT', 'METRICS_PASSWORD', 'DASHBOARD_PASSWORD_HASH', 'overlays/lab.yml'):
            self.assertIn(note, errors)
        self.assertNotIn('correct horse battery staple', output + errors)

    def operator_overlay(self, name, text='services: {}\n'):
        (self.previous / name).write_text(text)
        settings = self.previous / '.env'
        settings.write_text(settings.read_text().replace(
            'overlays/backups.yml\n', f'overlays/backups.yml:{name}\n'))

    def test_the_previous_release_is_stopped_dumped_and_restarted_with_its_operator_overlays(self):
        """The candidate leaves an operator overlay out, but the release that ran with it is stopped,
        dumped, removed and (on rollback) restarted with it: a writer it adds is quiesced too."""
        import subprocess
        self.operator_overlay('overlays/lab.yml')
        self.stack.overlay_services['overlays/lab.yml'] = ['lab-writer']
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        [(_, stopped)] = self.dumps
        self.assertIn('lab-writer', stopped[0])
        previous = f'chronicle-selfhost-{self.old_version}'
        self.assertTrue(all('overlays/lab.yml' in names for release_name, names, _ in self.stack.selections if release_name == previous))
        self.assertFalse(any('overlays/lab.yml' in names for release_name, names, _ in self.stack.selections if release_name != previous))
        # Interrupted before the dump: the previous release restarts with the overlay.
        self.setUp()
        self.operator_overlay('overlays/lab.yml')
        self.stack.failures[('stop',)] = subprocess.CalledProcessError(1, 'docker compose stop')
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        restarts = [names for release_name, names, args in self.stack.selections if release_name == previous and args[:1] == ('up',)]
        self.assertTrue(restarts)
        self.assertTrue(all('overlays/lab.yml' in names for names in restarts))

    def test_an_operator_overlay_that_moves_the_database_is_refused_before_anything_stops(self):
        self.operator_overlay('overlays/lab-volume.yml')
        self.stack.overlay_volumes['overlays/lab-volume.yml'] = '_lab'
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        self.assertIn('fixture_postgres_data_lab', output)
        self.assertIn('(set by overlays/lab-volume.yml)', output)
        self.assertFalse([args for _, args in self.stack.calls if args[:1] in (('stop',), ('down',))])
        self.assertEqual([], self.dumps)

    def test_a_monitoring_image_the_registry_cannot_serve_only_warns(self):
        import subprocess
        settings = self.previous / '.env'
        settings.write_text(settings.read_text().replace('overlays/backups.yml\n', 'overlays/backups.yml:overlays/monitoring.yml\n'))
        self.stack.overlay_services['overlays/monitoring.yml'] = ['grafana']
        self.stack.refuse = lambda args: (subprocess.CalledProcessError(18, 'docker compose pull grafana')
                                          if args[:1] == ('pull',) and ('grafana' in args or not args[3:]) else None)
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertIn('The monitoring part of the new version could not be downloaded', errors)
        pulls = [args for _, args in self.stack.calls if args[:1] == ('pull',)]
        self.assertEqual(2, len(pulls), pulls)
        self.assertNotIn('grafana', pulls[0])
        self.assertIn('backend', pulls[0])
        # A core image the registry cannot serve still stops the update before anything stops.
        self.setUp()
        self.stack.refuse = lambda args: (subprocess.CalledProcessError(18, 'docker compose pull')
                                          if args[:1] == ('pull',) and ('backend' in args or not args[3:]) else None)
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        self.assertFalse([args for _, args in self.stack.calls if args[:1] == ('stop',)])

    def test_update_refuses_only_a_setting_it_cannot_derive_before_anything_stops(self):
        settings = self.previous / '.env'
        settings.write_text(settings.read_text().replace('POSTGRES_APP_PASSWORD=fixture-app', 'POSTGRES_APP_PASSWORD='))
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        self.assertIn('POSTGRES_APP_PASSWORD is empty', output)
        self.assertFalse([args for _, args in self.stack.calls if args[:1] == ('stop',)])

    def test_a_check_already_failing_before_the_update_does_not_roll_it_back(self):
        backups = '/srv/backups is 775 — every local account can read the full database (want 0700)'
        self.stack.previous_failures = [backups, '3 table(s) still on plain heap']
        self.stack.candidate_failures = [backups.replace('775', '755'), '2 table(s) still on plain heap']
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertEqual(str(self.previous), str(self.stack.verifies[0][0]))
        self.assertIn('2 checks already failed before this update', errors)

    def test_a_check_that_got_worse_rolls_the_update_back(self):
        self.stack.previous_failures = ['1 table(s) still on plain heap']
        self.stack.candidate_failures = ['100 table(s) still on plain heap']
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        self.assertIn('verification failed: 100 table(s) still on plain heap', output)
        self.assertEqual(1, len(self.rollbacks))

    def test_a_pre_update_verification_that_could_not_run_reports_later_failures_without_rolling_back(self):
        """"Could not run" is not "nothing failed": the baseline is unknown, recorded as such in the
        journal, and a check failing after the update is reported instead of undoing the update."""
        import subprocess
        from chronicle_ops.reconcile import RECOVERY_FILE, UPGRADE_LOCK
        journals = []
        real_save = __import__('chronicle_ops.upgrade', fromlist=['Upgrade']).Upgrade.save
        def save(operation):
            journals.append(dict(operation.recovery))
            return real_save(operation)
        self.stack.previous_verify_error = subprocess.TimeoutExpired('./chronicle verify', 600)
        self.stack.candidate_failures = ['Database volume storage encryption check']
        with patch('chronicle_ops.upgrade.Upgrade.save', save):
            status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertIn('The checks could not run before the update', errors)
        self.assertIn('checks fail after the update', errors)
        self.assertIn('Details: Database volume storage encryption check', errors)
        self.assertTrue(journals)
        self.assertTrue(all(journal['baseline'] is None for journal in journals))
        self.assertFalse((self.state / UPGRADE_LOCK / RECOVERY_FILE).exists())
        self.assertEqual([], self.rollbacks)

    def test_an_interrupted_update_recovers_with_its_pre_update_baseline(self):
        """A resumed recovery verifies the previous release (which knows no baseline and prints FAIL
        for every failed check) against the baseline the update recorded."""
        import io
        from chronicle_ops.receipts import write_json
        from chronicle_ops.reconcile import RECOVERY_FILE, UPGRADE_LOCK
        from chronicle_ops.upgrade import PREPARED, recover_update
        failing = 'Database volume storage encryption check'
        marker = self.state / UPGRADE_LOCK
        marker.mkdir()
        write_json(marker / RECOVERY_FILE, dict(previous=str(self.previous), owner=str(self.candidate),
                                                phase=PREPARED, baseline=[failing]))
        self.stack.previous_failures = [failing]
        os.chdir(self.previous)
        with patch('sys.stdout', new_callable=io.StringIO) as output, patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(self.previous, recover_update(self.state))
        self.assertIn(f'Chronicle runs from {self.previous}, with the study\'s data', output.getvalue())
        self.assertFalse(marker.exists())
        self.stack.previous_failures = [failing, '0 tables are encrypted']
        marker.mkdir()
        write_json(marker / RECOVERY_FILE, dict(previous=str(self.previous), owner=str(self.candidate),
                                                phase=PREPARED, baseline=[failing]))
        with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO), \
             self.assertRaisesRegex(ValueError, 'verification failed: 0 tables are encrypted'):
            recover_update(self.state)

    def test_a_check_the_update_breaks_still_rolls_it_back(self):
        self.stack.previous_failures = ['/srv/backups is 755 — every local account can read the full database (want 0700)']
        self.stack.candidate_failures = ['0 tables are encrypted']
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        self.assertEqual(1, len(self.rollbacks), output)

    def test_pg19_update_is_held_before_registration_or_outage(self):
        self.stack.image_version = 'postgres (PostgreSQL) 19.1'
        self.stack.volume_suffix = '_19'
        self.stack.previous_release = self.previous.parent.name
        original = (self.previous / '.env').read_bytes()
        with patch('chronicle_ops.backup_setup.enroll_upgrade') as enroll, \
                patch('chronicle_ops.key_readiness.package_version', return_value='0:2.3.0-5.3.el9'):
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('independent cutover approval', output)
        enroll.assert_not_called()
        self.assertFalse(any(args[0] in ('run', 'stop', 'down', 'up') for _, args in self.stack.calls))
        self.assertEqual(original, (self.previous / '.env').read_bytes())
        self.assertFalse(self.dumps)
        self.assert_previous_running_again()

    def major_bump(self, suffix='_18', *, registered=True):
        """Simulate 17 -> 18 or rehearse the held 18 -> 19 transition in the fake stack."""
        self.stack.server_version, self.stack.volume_suffix = '170005', suffix
        self.identity.close()
        if suffix == '_19':
            self.identity.enter_context(patch('chronicle_ops.upgrade.require_supported_transition'))
            self.stack.server_version, self.stack.image_version = '180007', 'postgres (PostgreSQL) 19.1'
            self.identity.enter_context(patch('chronicle_ops.key_readiness.package_version', return_value='0:2.3.0-5.3.el9'))
            if registered:
                self.identity.enter_context(patch('chronicle_ops.backup_setup.enroll_upgrade'))
        self.stack.previous_release = self.previous.parent.name
        # Keep the actual identity and restore implementations, including preflight, the
        # operation journal, the pinned input copy and enrollment after the restore.
        database = MajorDatabase(self.stack, self.candidate)
        for module in ('database_identity', 'restore'):
            self.identity.enter_context(patch(f'chronicle_ops.{module}.compose', database.compose))
        for module in ('database_identity', 'release'):
            self.identity.enter_context(patch(f'chronicle_ops.{module}.run', database.run))

        def snapshot(command, partial, **kwargs):
            self.dump(command, partial, **kwargs)
            partial.write_bytes(gzip.compress(DUMP))
            dump.stamp_backup(partial, self.old_version)
            return dump.file_sha256(partial)

        self.identity.enter_context(patch('chronicle_ops.upgrade.rollback_dump', snapshot))
        return database

    def test_major_update_refuses_bind_devices_even_with_new_volume_names(self):
        from chronicle_ops.upgrade import Upgrade
        self.major_bump('_19')
        operation = Upgrade(self.previous, self.candidate, self.state, release.envfile.read_env(self.previous / '.env'))
        operation.recovery_version = self.old_version
        previous, candidate = [json.loads(self.stack.compose(directory, 'fixture', (), 'config', '--format', 'json').stdout)
                               for directory in (self.previous, self.candidate)]
        for config in (previous, candidate):
            for key in ('postgres_data', 'postgres_tde_keyring'):
                with self.subTest(key=key), patch.dict(config['volumes'][key], driver_opts={'device': '/same'}):
                    with self.assertRaisesRegex(ValueError, 'custom database storage'):
                        operation.prepare_new_major('postgres', 18, 19, previous, candidate)
        self.assertFalse(self.dumps)

    def test_pg19_rehearsal_checks_space_for_restore_and_conversion_before_registration(self):
        from chronicle_ops.common import UPDATE_PEAK_BYTES
        self.major_bump('_19', registered=False)
        with patch('chronicle_ops.upgrade.postgres_sql', side_effect=[self.stack.server_version, self.stack.database_bytes]), \
                patch('chronicle_ops.upgrade.require_storage', side_effect=[None, ValueError('low space')]) as reserve, \
                patch('chronicle_ops.backup_setup.enroll_upgrade') as enroll:
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('low space', output)
        self.assertEqual(UPDATE_PEAK_BYTES + 2 * int(self.stack.database_bytes), reserve.call_args.args[3])
        enroll.assert_not_called()
        self.assertFalse(self.dumps)
        self.assertFalse(any(args[0] == 'stop' for _, args in self.stack.calls))

    def test_pg19_unattended_upgrade_requires_registration_before_stopping_writers(self):
        self.major_bump('_19', registered=False)
        original = (self.previous / '.env').read_bytes()
        status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('private terminal', output)
        self.assertEqual((self.previous / '.env').read_bytes(), original)
        self.assertFalse((self.state / '.chronicle-passwords').exists())
        self.assertFalse(self.dumps)
        self.assertFalse(any(args[0] == 'stop' for _, args in self.stack.calls))

    def test_pg19_checks_restored_keys_before_recreating_the_new_server(self):
        from chronicle_ops.ui import OperatorError
        database = self.major_bump('_19')
        with patch('chronicle_ops.key_readiness.check_keys', side_effect=OperatorError(
                'doctor.keys.unsafe', detail='missing restored key')) as check:
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('missing restored key', output)
        check.assert_called_once_with(database.container)
        self.assertFalse(any(args[0] == 'run' and args[-1] == 'migrate' for _, args in self.stack.calls))
        self.assertEqual(1, len(self.rollbacks))
        self.assertFalse(self.stack.started(self.candidate.parent.name))

    def assert_conversion_rollback(self, failure):
        from chronicle_ops.reconcile import UPGRADE_LOCK, RECOVERY_FILE
        self.major_bump('_19')

        def refuse(args):
            if args[-1] == 'migrate' and (f'POSTGRES_MIGRATION_MODE={failure}' in args or
                                           (failure == 'normal' and '--exit-code-from' in args)):
                return subprocess.CalledProcessError(1, args)

        self.stack.refuse = refuse
        with patch('chronicle_ops.key_readiness.check_keys'):
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertEqual(1, len(self.rollbacks))
        record = json.loads((self.state / UPGRADE_LOCK / RECOVERY_FILE).read_text())
        self.assertTrue(record['fresh_database'])
        self.assertEqual('123456789', record['previous_database_id'])
        self.assertFalse(self.stack.started(self.candidate.parent.name))
        self.assertEqual(failure != 'install-v17',
                         any('POSTGRES_MIGRATION_MODE=convert-v17' in args for _, args in self.stack.calls))

    def test_v17_conversion_rechecks_the_pinned_server_after_install(self):
        database = self.major_bump('_19')

        def replace_server(args):
            if 'POSTGRES_MIGRATION_MODE=install-v17' in args:
                database.container = 'b' * 64

        self.stack.refuse = replace_server
        with patch('chronicle_ops.key_readiness.check_keys'):
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('PostgreSQL container changed', output)
        self.assertEqual(1, len(self.rollbacks))
        self.assertFalse(any('POSTGRES_MIGRATION_MODE=convert-v17' in args for _, args in self.stack.calls))

    def test_failed_v17_install_never_converts(self):
        self.assert_conversion_rollback('install-v17')

    def test_unresolved_v17_rows_trigger_automatic_rollback(self):
        self.assert_conversion_rollback('convert-v17')

    def test_successful_conversion_still_requires_independent_cutover_approval(self):
        self.assert_conversion_rollback('normal')

    def test_major_attempts_keep_separate_inventories_and_update_only_their_own(self):
        from chronicle_ops.upgrade import Upgrade
        for candidate in ('B', 'C'):
            attempt = Upgrade.__new__(Upgrade)
            attempt.state, attempt.project, attempt.recovery_version = self.state, 'fixture', self.old_version
            attempt.recovery = {'previous': str(self.previous), 'owner': candidate}
            attempt.inventory_major()
            attempt.recovery['candidate_database_id'] = '123' if candidate == 'B' else '456'
            attempt.inventory_major()
        files = list((self.state / '.chronicle-database').glob(f'volumes-from-{self.old_version}-*.json'))
        self.assertEqual(2, len(files))
        self.assertEqual({'B': '123', 'C': '456'},
                         {r['owner']: r['candidate_database_id'] for r in map(json.loads, (f.read_text() for f in files))})

    def test_a_postgresql_major_bump_restores_into_new_volumes_and_keeps_the_old_ones(self):
        with (self.previous / '.env').open('a') as settings:
            settings.write('POSTGRES_USER=chronicle\n')
        database = self.major_bump('_19')
        with patch('chronicle_ops.key_readiness.check_keys') as keys:
            status, output, errors = self.upgrade()
        keys.assert_called_once_with(database.container)
        self.assertEqual(0, status, output + errors)
        self.assertEqual('chronicle', release.envfile.read_env(self.previous / '.env')['POSTGRES_USER'])
        self.assertEqual('chronicle_owner', release.envfile.read_env(self.candidate / '.env')['POSTGRES_USER'])
        self.assertEqual(['starting', 'healthy'], database.health_checks[:2])
        from chronicle_ops import database_identity as db
        self.assertEqual('987654321', db.recorded(self.state))
        [inventory_path] = (self.state / '.chronicle-database').glob(f'volumes-from-{self.old_version}-*.json')
        inventory = json.loads(inventory_path.read_text())
        transition = json.loads(inventory_path.with_name(f'committed-from-{self.old_version}.json').read_text())
        self.assertEqual(str(self.candidate), transition['owner'])
        self.assertEqual('987654321', transition['candidate_database_id'])
        self.assertEqual('fixture', inventory['project'])
        self.assertEqual('123456789', inventory['previous_database_id'])
        self.assertEqual('987654321', inventory['candidate_database_id'])
        self.assertEqual(['fixture_postgres_data', 'fixture_postgres_tde_keyring'], inventory['previous_database_volumes'])
        self.assertEqual(['fixture_postgres_data_19', 'fixture_postgres_tde_keyring_19'], inventory['candidate_database_volumes'])
        self.assertEqual(1, len(self.dumps))
        [backup] = (self.state / 'backups').glob('pre-upgrade-*.sql.gz')
        calls = [args for _, args in self.stack.calls]
        [restore] = [args for args in calls if args[:3] == ('--profile', 'restore', 'run') and args[-1] == 'restore']
        self.assertIn('CHRONICLE_RESTORE_TRUSTED_SHA256=' + dump.file_sha256(backup), restore)
        self.assertIn('CHRONICLE_RESTORE_TARGET=987654321', restore)
        self.assertIn('CHRONICLE_RESTORE_MAJOR_TARGET=987654321', restore)
        self.assertNotIn('CHRONICLE_RESTORE_ROLLBACK=true', restore)
        self.assertIn('--no-deps', restore)
        before = calls[:calls.index(restore)]
        container = compose_shim.POSTGRES_CONTAINER
        create = before.index(('create', '--no-recreate', 'postgres'))
        start = before.index(('docker', 'start', container))
        probes = [args[args.index('--mount') + 1] for args in before[create:start] if '--mount' in args]
        self.assertEqual({'fixture_postgres_data_19', 'fixture_postgres_tde_keyring_19'},
                         {mount.split('src=')[1].split(',')[0] for mount in probes})
        self.assertTrue(any(args[:4] == ('docker', 'exec', '-i', container) for args in before[start:]))
        self.assertTrue(any('db-init' in args and 'CHRONICLE_RESTORE_TARGET=987654321' in args
                            for args in before[start:]))
        self.assertFalse(any(args[0] == 'up' or ('migrate' in args and 'run' in args) for args in before))
        writer = next(args for args in calls if args[:2] == ('up', '-d') and 'backend' in args)
        normal = next(args for args in calls if '--exit-code-from' in args and args[-1] == 'migrate')
        self.assertEqual([
            ('run', '--rm', '--no-deps', '-T', '-e', 'POSTGRES_MIGRATION_MODE=' + mode,
             '-e', 'CHRONICLE_RESTORE_SOURCE=123456789', '-e', 'CHRONICLE_RESTORE_TARGET=987654321', 'migrate')
            for mode in ('install-v17', 'convert-v17')],
            [args for args in calls[calls.index(restore):calls.index(normal)] if args[-1] == 'migrate' and args[0] == 'run'])
        jobs = [args[-1] for args in calls[calls.index(restore):calls.index(writer)] if '--exit-code-from' in args]
        self.assertEqual(['secrets-init', 'config-guard', 'cert-init', 'db-init', 'migrate'], jobs)
        self.assertTrue(self.stack.started(self.candidate.parent.name))
        self.assertFalse(any('-v' in args or 'volume' in args and 'rm' in args for args in calls))
        self.assertIn('fixture_postgres_data', errors)
        self.assertIn('automatic recovery', errors)
        self.assertIn('manual rollback across major versions is disabled', errors)

    def test_unhealthy_major_target_never_runs_restore_or_starts_writers(self):
        from chronicle_ops.database_identity import recorded
        database = self.major_bump()
        database.final_health = 'unhealthy'
        status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertEqual(['starting', 'unhealthy'], database.health_checks)
        self.assertEqual('123456789', recorded(self.state))
        self.assertTrue(self.rollbacks)
        self.assertFalse(self.stack.started(self.candidate.parent.name))
        self.assertFalse(any(args[:3] == ('--profile', 'restore', 'run') or ('run' in args and args[-1] == 'db-init')
                             for _, args in self.stack.calls))

    def test_a_major_bump_that_reuses_the_old_volumes_is_refused_before_anything_stops(self):
        self.major_bump(suffix='')
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        self.assertIn('PostgreSQL 17 to 18 needs new database volumes', output)
        self.assertFalse([args for _, args in self.stack.calls if args[:1] == ('stop',)])

    def test_a_failed_major_bump_rolls_back_onto_the_untouched_old_volumes(self):
        from chronicle_ops.restore import Rollback
        import subprocess
        self.major_bump()
        self.stack.failures[('up',)] = subprocess.CalledProcessError(1, 'docker compose up')
        status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        [(_previous, _dump, _digest, _yes)] = self.rollbacks
        # The journal tells rollback that the previous release's own volumes still hold the data.
        record = json.loads((self.state / '.chronicle-upgrade.lock/recovery.json').read_text())
        self.assertTrue(record['fresh_database'])
        self.assertEqual('987654321', record['candidate_database_id'])
        self.assertTrue(any(args[:3] == ('--profile', 'restore', 'run') and args[-1] == 'restore'
                            for _, args in self.stack.calls))
        rollback = Rollback.__new__(Rollback)
        rollback.current_settings = {}
        rollback.record, rollback.state, rollback.current = record, self.state, self.candidate
        with patch('chronicle_ops.restore.Restore.execute', side_effect=AssertionError('restored into the new volumes')):
            rollback.restore_database()
            # An interrupted restore into the new volumes is abandoned with them.
            from chronicle_ops.reconcile import RESTORE_LOCK
            lock = self.state / RESTORE_LOCK
            lock.mkdir()
            record.update(dump='/backups/' + Path(record['backup']).name)
            for name, value in {'phase': 'restoring', 'owner-pid': '123', 'database-id': record['candidate_database_id'],
                                'restore-file': record['dump'], 'sha256': record['sha256'],
                                'recovery-owner': str(self.candidate)}.items():
                (lock / name).write_text(value + '\n')
            with patch('chronicle_ops.restore.compose', return_value=SimpleNamespace(returncode=0, stdout='postgres')):
                rollback.restore_database()
        self.assertFalse((self.state / RESTORE_LOCK).exists())

    def test_the_candidates_volumes_are_listed_before_secrets_init_creates_its_own(self):
        """secrets-init runs in the preflight and creates the new release's credential volumes; listed
        after it, they would count as existing and a rollback would leave them behind."""
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        calls = [args for _, args in self.stack.calls]
        listing = next(index for index, args in enumerate(calls) if list(args[:3]) == ['docker', 'volume', 'ls'])
        secrets = next(index for index, args in enumerate(calls) if 'secrets-init' in args)
        guard = next(index for index, args in enumerate(calls) if 'config-guard' in args)
        self.assertLess(listing, secrets)
        self.assertLess(secrets, guard)

    def test_existing_new_major_volume_stops_upgrade_before_quiescing(self):
        import subprocess
        self.major_bump()
        def run(args, **kwargs):
            if list(args[:3]) == ['docker', 'volume', 'ls']:
                return subprocess.CompletedProcess(args, 0, 'fixture_postgres_tde_keyring_18\n')
            return self.stack.run(args, **kwargs)
        with patch('chronicle_ops.upgrade.run', side_effect=run):
            status, output, _ = self.upgrade()
        self.assertEqual(1, status)
        self.assertIn('volumes already exist', output)
        self.assertFalse(self.dumps)
        self.assertFalse(any(args[0] in ('stop', 'down') for _, args in self.stack.calls))
        self.assertFalse(self.rollbacks)

    def test_rollback_never_deletes_a_major_volume_by_name_even_with_an_old_journal(self):
        from chronicle_ops.restore import Rollback
        rollback = Rollback.__new__(Rollback)
        rollback.current_settings = {}
        rollback.record = {'fresh_database': True, 'created_volumes': ['fixture_postgres_data_18']}
        with patch('chronicle_ops.restore.compose') as compose, patch('chronicle_ops.common.run') as remove:
            rollback.stop_candidate()
        compose.assert_called_once_with('down', '--remove-orphans', check=True)
        remove.assert_not_called()

    def test_a_failing_subnet_check_never_stops_the_update(self):
        import subprocess
        self.stack.failures[('python3',)] = subprocess.CalledProcessError(1, 'network-subnet.py check')
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertTrue(any(call[1][:1] == ('python3',) and call[1][2:] == ('check',) for call in self.stack.calls))

    def test_update_without_linux_cron_warns_and_commits(self):
        os.environ['CHRONICLE_RECONCILE_ENABLED'] = 'true'  # setUp's patch.dict restores it.
        with patch('chronicle_ops.reconcile.platform.system', return_value='Darwin'):
            status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertIn('automatic reconciliation is unavailable', errors)
        self.assertIn(f'Chronicle now runs from {self.candidate}.', output)

    def test_unsafe_starting_points_are_refused_before_the_previous_release_stops(self):
        def postgres_stopped():
            self.stack.postgres = ''
        def postgres_unhealthy():
            self.stack.health = 'starting'
        def major_change():  # a major bump whose release reuses the old volumes
            self.stack.server_version = '170005'
        def unparsable_image():
            self.stack.image_version = 'pg_ctl version unknown'
        for change, message in (
                (postgres_stopped, 'previous PostgreSQL container is not running'),
                (postgres_unhealthy, 'previous PostgreSQL is starting'),
                (major_change, 'PostgreSQL 17 to 18 needs new database volumes'),
                (unparsable_image, 'could not parse the PostgreSQL version in fixture/postgres@sha256:')):
            with self.subTest(change.__name__):
                self.setUp()
                change()
                status, output, _ = self.upgrade()
                self.assertEqual(1, status)
                self.assertIn('Details: ' + message, output)
                self.assertEqual([], [args for release_name, args in self.stack.calls
                                      if release_name == f'chronicle-selfhost-{self.old_version}' and args[:1] in (('stop',), ('down',))])
                self.assertEqual([], self.dumps)
                self.assert_previous_running_again()
                self.assertEqual(('failure', 'upgrade_failed'), self.receipt())

    def test_a_rerun_after_an_interrupted_prepare_derives_the_settings_again(self):
        """Interrupted after the candidate's .env was written but before the journal existed: the
        previous release never stopped, so the rerun discards those settings and prepares again."""
        from chronicle_ops.envfile import read_env, value
        (self.candidate / '.env').write_text('COMPOSE_PROJECT_NAME=fixture\nRELEASE_VERSION=interrupted\n')
        (self.candidate / '.env').chmod(0o600)
        status, output, errors = self.upgrade()
        self.assertEqual(0, status, output + errors)
        self.assertIn('An earlier update stopped while preparing', errors)
        self.assertEqual(self.new_version, value(read_env(self.candidate / '.env'), 'RELEASE_VERSION'))
        self.assertTrue(self.stack.started(f'chronicle-selfhost-{self.new_version}'))

    def test_failed_quiesce_or_dump_restarts_the_previous_release_without_a_backup(self):
        for problem, message in (('writers', 'application writers did not stop; database dump was not started'),
                                 ('backups', 'unsafe or missing backups directory'),
                                 ('dump', 'database dump failed')):
            with self.subTest(problem):
                self.setUp()
                if problem == 'writers':
                    self.stack.running = ['postgres', 'backend']
                elif problem == 'backups':
                    (self.state / 'backups').rename(self.state / 'elsewhere')
                    (self.state / 'backups').symlink_to(self.state / 'elsewhere')
                else:
                    self.dump_result = 'fail'
                status, output, _ = self.upgrade()
                self.assertEqual(1, status)
                self.assertIn('Details: ' + message, output)
                self.assertIn(f'Chronicle runs from {self.previous}, with the study\'s data', output)
                self.assertTrue(self.stack.started(f'chronicle-selfhost-{self.old_version}'))
                self.assertEqual([], list(self.state.glob('backups/*.sql.gz*')) + list(self.state.glob('elsewhere/*')))
                self.assertEqual(len(self.dumps), int(problem == 'dump'))
                self.assert_previous_running_again()
                self.assertEqual([], self.rollbacks)

    def test_failed_migration_keeps_its_log_and_rolls_back_to_the_pre_update_dump(self):
        import subprocess
        from chronicle_ops.receipts import OPERATOR_RECEIPTS_DIR
        from chronicle_ops.reconcile import UPGRADE_LOCK
        for restored in (0, 1):
            with self.subTest(rollback_status=restored):
                self.setUp()
                self.rollback_status = restored
                self.stack.refuse = lambda args: (subprocess.CalledProcessError(1, 'docker compose up')
                    if args[-3:] == ('--exit-code-from', 'migrate', 'migrate') else None)
                self.stack.exited = 'migrate 1\ndb-init 0\n'
                self.stack.logs = '2026-10-31T12:00:00Z INFO Flyway starting\nERROR Migration V9__survey.sql failed\n'
                status, output, _ = self.upgrade()
                self.assertEqual(1, status)
                self.assertIn('The migrate service stopped with an error', output)
                self.assertIn('ERROR Migration V9__survey.sql failed', output)
                self.assertFalse(self.stack.started(self.candidate.parent.name))
                self.assertNotIn('Flyway starting', output)
                [log] = (self.state / OPERATOR_RECEIPTS_DIR / 'failed-services').glob('*-migrate.log')
                self.assertIn(f'The full log of the migrate service is in {log}.', output)
                self.assertEqual(self.stack.logs, log.read_text())
                [backup] = (self.state / 'backups').glob('pre-upgrade-*.sql.gz')
                self.assertEqual([(self.previous, '/backups/' + backup.name, 'c' * 64, True)], self.rollbacks)
                self.assertEqual(('failure', 'migration_failed'), self.receipt())
                if restored == 0:
                    self.assertIn(f'Chronicle runs from {self.previous}, with the study\'s data', output)
                else:
                    self.assertIn('The previous version could not be put back completely', output)
                    self.assertIn('automatic rollback failed; retain recovery state', output)
                    self.assertIn(str(self.previous / 'docs/UPGRADE-ROLLBACK.md'), output)
                    self.assertTrue((self.state / UPGRADE_LOCK).is_dir())

    def test_unreadable_service_status_still_rolls_back_and_reports_the_update_failure(self):
        import subprocess
        self.stack.refuse = lambda args: (subprocess.CalledProcessError(1, 'docker compose up')
            if args[-3:] == ('--exit-code-from', 'migrate', 'migrate') else None)
        self.stack.failures[('ps', '-a')] = subprocess.CalledProcessError(1, 'docker compose ps')
        status, output, errors = self.upgrade()
        self.assertEqual(1, status)
        self.assertIn('Chronicle could not save the logs of the services that stopped', errors)
        self.assertIn("Details: Command 'docker compose ps' returned non-zero exit status 1.", errors)
        self.assertEqual(('failure', 'upgrade_failed'), self.receipt())
        [backup] = (self.state / 'backups').glob('pre-upgrade-*.sql.gz')
        self.assertEqual([(self.previous, '/backups/' + backup.name, 'c' * 64, True)], self.rollbacks)
        self.assertIn(f'Chronicle runs from {self.previous}, with the study\'s data', output)

    def owner(self):
        from chronicle_ops.release import OWNER_FILE
        marker = self.state / OWNER_FILE
        return Path(marker.read_text().strip()) if marker.is_file() else None

    def test_recovery_records_the_major_transition_after_a_kill_at_commit(self):
        from chronicle_ops import update
        self.major_bump()
        path = self.state / '.chronicle-database' / f'committed-from-{self.old_version}.json'
        with patch('chronicle_ops.upgrade.record_major_transition', side_effect=SystemExit), self.assertRaises(SystemExit):
            self.upgrade()
        self.assertFalse(path.exists())
        (self.previous / '.env').write_text('COMPOSE_PROJECT_NAME=edited\n')
        def rerun(candidate, previous):
            self.assertEqual(self.candidate, candidate)
            # The launcher resets CHRONICLE_OPS_STATE to its working directory.
            os.environ['CHRONICLE_OPS_STATE'] = str(candidate)
            raise SystemExit(update.apply_candidate(previous))

        with patch.object(update, 'exec_candidate', rerun), patch('chronicle_ops.release.cleanup_releases'), \
                self.assertRaises(SystemExit) as done:
            update.update()
        self.assertEqual(0, done.exception.code)
        self.assertFalse((self.previous / '.reconcile.lock').exists())
        transition = json.loads(path.read_text())
        self.assertEqual('fixture', transition['project'])
        self.assertEqual(18, transition['candidate_postgres_major'])
        self.assertEqual('987654321', transition['candidate_database_id'])

    def test_a_kill_after_the_commit_leaves_ownership_and_the_front_door_for_the_rerun(self):
        """Both are written before the durable commit, so the process dying anywhere after it
        leaves the original directory forwarding to the new release; the rerun only finishes."""
        from chronicle_ops.reconcile import RECOVERY_FILE, UPGRADE_LOCK
        from chronicle_ops.release import FRONT_DOOR_FILE, is_front_door
        from chronicle_ops.upgrade import COMMITTED, recover_update

        class Killed(BaseException):
            pass

        with patch('chronicle_ops.upgrade.clear_recovery', side_effect=Killed), self.assertRaises(Killed):
            self.upgrade()
        self.assertEqual(COMMITTED, json.loads((self.state / UPGRADE_LOCK / RECOVERY_FILE).read_text())['phase'])
        self.assertEqual(self.candidate, self.owner())
        self.assertTrue(is_front_door(self.previous / 'chronicle'))
        self.assertEqual(str(self.previous), (self.state / FRONT_DOOR_FILE).read_text().strip())
        import io
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(self.candidate, recover_update(self.state))
        self.assertIn(f'The update to {self.candidate} was already complete', output.getvalue())
        self.assertFalse((self.state / UPGRADE_LOCK).exists())
        self.assertEqual([], self.rollbacks)

    def test_a_front_door_that_cannot_be_written_rolls_the_update_back(self):
        self.previous.chmod(0o555)
        self.addCleanup(self.previous.chmod, 0o755)
        status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('The update did not finish', output)
        self.assertEqual(1, len(self.rollbacks))
        self.assertNotIn('is installed and checked', output)

    def test_an_ownership_failure_rolls_the_update_back_instead_of_committing(self):
        from chronicle_ops import release as releases
        real = releases.set_current_owner

        def refuse_candidate(directory, state):
            if Path(directory).resolve() == self.candidate:
                raise OSError('Read-only file system')
            return real(directory, state)
        with patch('chronicle_ops.release.set_current_owner', side_effect=refuse_candidate):
            status, output, errors = self.upgrade()
        self.assertEqual(1, status, output + errors)
        self.assertIn('Details: Read-only file system', output)
        self.assertEqual(1, len(self.rollbacks))
        self.assertNotEqual(self.candidate, self.owner())

    def test_a_failure_after_the_commit_finishes_forward_and_never_deletes_the_owning_release(self):
        import io

        from chronicle_ops import ingress
        from chronicle_ops.receipts import write_json
        from chronicle_ops.update import HANDOFF_FILE, apply_candidate
        write_json(self.state / HANDOFF_FILE, {'previous': str(self.previous), 'owner': str(self.candidate)})
        opened = []

        def open_once_failing(state):
            opened.append(state)
            if len(opened) == 1:
                raise OSError('No space left on device')
            return ingress.open_ingress(state)
        with patch('chronicle_ops.upgrade.open_ingress', side_effect=open_once_failing), \
             patch('sys.stdout', new_callable=io.StringIO) as output, \
             patch('sys.stderr', new_callable=io.StringIO) as errors:
            status = apply_candidate(self.previous)
        self.assertEqual(0, status, output.getvalue() + errors.getvalue())
        self.assertIn(f'The update to {self.candidate} was already complete', output.getvalue())
        self.assertTrue((self.candidate / '.env').is_file())
        self.assertTrue((self.candidate / 'chronicle').is_file())
        self.assertEqual(self.candidate, self.owner())
        self.assertEqual([], self.rollbacks)

    def test_restart_after_a_committed_update_finishes_on_the_candidate(self):
        import io
        from chronicle_ops.receipts import write_json
        from chronicle_ops.reconcile import RECOVERY_FILE, STOP_MARKER, UPGRADE_LOCK
        from chronicle_ops.ingress import close_ingress, fence_path
        from chronicle_ops.upgrade import COMMITTED, recover_update
        marker = self.state / UPGRADE_LOCK
        marker.mkdir()
        write_json(marker / RECOVERY_FILE, dict(previous=str(self.previous), owner=str(self.candidate),
                                                phase=COMMITTED, settings_archive='settings.tar'))
        stale = marker.with_name(marker.name + '.completed')
        (stale / 'leftover').mkdir(parents=True)
        (self.state / STOP_MARKER).write_text('')
        close_ingress(self.state)
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertTrue(recover_update(self.state))
        self.assertIn(f'The update to {self.candidate} was already complete', output.getvalue())
        self.assertIn(('docker', (str(self.candidate / 'chronicle'), 'verify')), self.stack.calls)
        self.assertEqual(self.candidate, Path.cwd())
        self.assertFalse(fence_path(self.state).exists())
        self.assertFalse((self.state / STOP_MARKER).exists())
        self.assertFalse(marker.exists())
        self.assertFalse(stale.exists())
        self.assertEqual([], self.rollbacks)
