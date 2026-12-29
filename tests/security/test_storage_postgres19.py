"""Offline package checks for a checkout with the published tags and server submodule."""
import hashlib
import io
from pathlib import Path
import runpy
import tarfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
build = runpy.run_path(ROOT / 'scripts/build-storage-postgres.py')


class StoragePackageTest(unittest.TestCase):
    def test_context_repeats_and_isolates_the_new_history(self):
        data = build['context']()
        self.assertEqual(data, build['context']())
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            names = archive.getnames()
            self.assertFalse(any('/migration/' in name for name in names))
            for name in ('storage-bootstrap/install.sh', 'storage-transition/controls.sql',
                         'storage-preflight/retirement.sql', 'storage-bootstrap/identity.sql'):
                self.assertIn('chronicle/db/' + name, names)
            sums = archive.extractfile('chronicle/SHA256SUMS').read().decode().splitlines()
            expected = sorted(name for name in names if name.startswith('chronicle/') and name != 'chronicle/SHA256SUMS')
            self.assertEqual(sums, [f'{hashlib.sha256(archive.extractfile(name).read()).hexdigest()}  /opt/{name}'
                                    for name in expected])

    def test_changed_published_migration_is_refused(self):
        from chronicle_ops.migrations import require_release_migrations
        self.assertIn('V18__separated_types.sql', require_release_migrations(ROOT, ROOT))
        original = Path.read_bytes

        def read(path):
            data = original(path)
            return data + b'-- changed' if path.name == 'V18__separated_types.sql' else data

        with patch.object(Path, 'read_bytes', read), self.assertRaisesRegex(ValueError, 'V18__separated_types'):
            require_release_migrations(ROOT, ROOT)
        with patch.object(Path, 'read_bytes', read), self.assertRaisesRegex(ValueError, 'V18__separated_types'):
            build['context']()

    def test_unexpected_rehearsal_migration_is_refused(self):
        from chronicle_ops.migrations import migration_hashes
        extra = {**migration_hashes(ROOT), 'V19__unexpected.sql': 'f' * 64}
        with patch('chronicle_ops.migrations.migration_hashes', return_value=extra), self.assertRaisesRegex(
                ValueError, 'through V18'):
            build['context']()

    def test_release_and_rehearsal_must_use_the_same_pinned_runtime(self):
        original = Path.read_bytes
        for image in ('postgres', 'backup', 'postgres19', 'backup19'):
            def read(path, image=image):
                data = original(path)
                if path.name == 'Dockerfile.' + image:
                    return data.replace(b'postgresql:19.', b'postgresql:19.99.')
                return data

            with self.subTest(image=image), patch.object(Path, 'read_bytes', read), \
                 self.assertRaisesRegex(ValueError, 'same pinned PG19 base'):
                build['context']()

    def test_rejects_older_client_copy_over_the_selected_runtime(self):
        original = Path.read_bytes

        def read(path):
            data = original(path)
            if path.name == 'Dockerfile.backup':
                data += b'\nCOPY --from=percona/percona-distribution-postgresql:18.7 /bin/pg_dump /bin/pg_dump\n'
            return data

        with patch.object(Path, 'read_bytes', read), self.assertRaisesRegex(ValueError, 'same pinned PG19 base'):
            build['context']()

    def test_refuses_missing_or_repeated_install_steps(self):
        order = (build['DB'] / 'storage-bootstrap/storage.list').read_text().splitlines()
        original = Path.read_text
        for bad in (order[1:], order[:1] + order, order[:-1]):
            def read(path):
                return '\n'.join(bad) if path.name == 'storage.list' else original(path)
            with patch.object(Path, 'read_text', read), self.assertRaisesRegex(ValueError, 'storage.list'):
                build['context']()
