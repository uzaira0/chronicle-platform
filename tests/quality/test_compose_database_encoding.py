"""Every compose file's Chronicle `postgres` service initialises its cluster as UTF8.

The first migration (V1__fresh_schema.sql) refuses any other encoding. On 2026-12-02 the dev stack
(docker/docker-compose.dev.yml) came up on a fresh volume as SQL_ASCII, the Percona image's default, and its
migrate service exited: "Chronicle requires UTF8 database encoding; found SQL_ASCII". selfhost passed
--encoding=UTF8 already; the four docker/ files did not."""
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's merge tags (!override, !reset) as the plain values they carry."""


def _plain(loader, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)


for _tag in ('!override', '!reset'):
    _ComposeLoader.add_constructor(_tag, _plain)


def compose_files():
    return sorted((ROOT / 'docker').glob('docker-compose*.yml')) + [ROOT / 'selfhost/docker-compose.yml']


def environment(service):
    env = service.get('environment') or {}
    if isinstance(env, list):
        env = dict(item.split('=', 1) if '=' in item else (item, '') for item in env)
    return env


class ComposeDatabaseEncodingTests(unittest.TestCase):
    def test_every_postgres_service_that_initialises_a_cluster_asks_for_utf8(self):
        checked = []
        for path in compose_files():
            services = (yaml.load(path.read_text(), Loader=_ComposeLoader) or {}).get('services') or {}
            service = services.get('postgres')
            if service is None or 'POSTGRES_DB' not in environment(service):
                continue
            checked.append(path.relative_to(ROOT).as_posix())
            with self.subTest(file=checked[-1]):
                args = str(environment(service).get('POSTGRES_INITDB_ARGS', '')).split()
                self.assertIn('--encoding=UTF8', args)
        # The files above are the ones a fresh volume is initialised from; a rename must not make this pass on nothing.
        self.assertIn('docker/docker-compose.dev.yml', checked)
        self.assertIn('selfhost/docker-compose.yml', checked)


if __name__ == '__main__':
    unittest.main()
