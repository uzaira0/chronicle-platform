"""Harnesses that write a self-host .env without setup supply every setting setup would write.

Compose refuses to start when a `${NAME:?...}` variable is unset, and .env.example leaves some of them
for setup to choose (retention, the operator UID/GID, the core network prefix). 5feb26e9 made
CHRONICLE_CORE_PREFIX one of them and updated the smoke, bundle, matrix and verify-secrets harnesses,
but not tests/deployment/selfhost-topology.sh; the 2026.11.12 release smoke then failed in its topology
layer with "required variable CHRONICLE_CORE_PREFIX is missing a value". The list is computed from the
Compose files and the template, so a new setup-chosen setting is caught the same way."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SELFHOST = ROOT / 'selfhost'
# Each writes .env from .env.example itself instead of running ./chronicle setup.
HARNESSES = ('tests/deployment/selfhost-topology.sh', 'tests/security/selfhost-release-bundle.sh',
             'tests/security/selfhost-combination-matrix.sh')


# These overlays introduce required values only when a fixture selects them.
OPTIONAL = {'restic-consent.yml', 'restic-copy.yml', 'storage.yml', 'storage-move.yml'}


def setup_chosen_settings(source=''):
    required = set()
    for compose in [SELFHOST / 'docker-compose.yml', *sorted((SELFHOST / 'overlays').glob('*.yml'))]:
        if compose.name in OPTIONAL and 'overlays/' + compose.name not in source:
            continue
        required |= set(re.findall(r'\$\{([A-Z_][A-Z0-9_]*):\?', compose.read_text()))
    template = dict(re.findall(r'(?m)^([A-Z_][A-Z0-9_]*)=(.*)$', (SELFHOST / '.env.example').read_text()))
    return sorted(name for name in required if not template.get(name))


class HarnessRequiredSettingTests(unittest.TestCase):
    def test_the_template_leaves_the_core_prefix_to_setup(self):
        self.assertIn('CHRONICLE_CORE_PREFIX', setup_chosen_settings())

    def test_only_selected_storage_overlays_require_their_paths(self):
        for overlay, setting in (('storage.yml', 'CHRONICLE_DATA_DIR'),
                                 ('storage-move.yml', 'CHRONICLE_KEYRING_DIR'),
                                 ('restic-copy.yml', 'CHRONICLE_OPTIONAL_BACKUP_DIR'),
                                 ('restic-consent.yml', 'CHRONICLE_CONSENT_AUTHORITY_DIR')):
            self.assertNotIn(setting, setup_chosen_settings())
            self.assertIn(setting, setup_chosen_settings('overlays/' + overlay))

    def test_every_harness_that_writes_env_supplies_each_setup_chosen_setting(self):
        for name in HARNESSES:
            with self.subTest(harness=name):
                source = (ROOT / name).read_text()
                if 'register_fixture_backups(' in source or '--register-fixture-backups' in source:
                    source += (SELFHOST / 'chronicle_ops/backup_setup.py').read_text()
                self.assertEqual([], [key for key in setup_chosen_settings(source) if key not in source])


if __name__ == '__main__':
    unittest.main()
