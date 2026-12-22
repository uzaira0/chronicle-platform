#!/usr/bin/env python3
"""Build the private PG19 rehearsal image without changing release inputs."""
import hashlib
import io
from pathlib import Path
import re
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 'chronicle-server'
DB = SERVER / 'src/main/resources/db'
sys.path.insert(0, str(ROOT / 'selfhost'))
from chronicle_ops.migrations import (PRIVATE_MIGRATIONS, database_layout, published_migrations, require_database_volume_continuity,
                                      require_immutable_migrations)


def context():
    # The separated-types rehearsal shipped V18 privately, outside the public ledger.
    expected = dict(published_migrations(ROOT)['2026.12.12'])
    expected.update(PRIVATE_MIGRATIONS)
    if require_immutable_migrations(ROOT) != expected:
        raise ValueError('PG19 rehearsal migration inventory through V18 must remain unchanged')
    require_database_volume_continuity(ROOT, ROOT)
    active, _ = database_layout((ROOT / 'selfhost/Dockerfile.postgres').read_text(),
                                (ROOT / 'selfhost/docker-compose.yml').read_text())
    if active != 19:
        raise ValueError('The default release must select PostgreSQL 19')
    fixture = SERVER / 'src/test/docker/storage/Dockerfile'
    package = ROOT / 'selfhost/Dockerfile.postgres19'
    dockerfile = package.read_bytes()
    # The two backup images now install clients in their Percona runtime stage.
    # Normalize the optional Docker Hub prefix only. Keep the full tag and digest.
    base, = re.findall(rb'^FROM\s+(\S+)', fixture.read_bytes(), re.MULTILINE)
    base = base.removeprefix(b'docker.io/')
    if not re.fullmatch(rb'percona/percona-distribution-postgresql:19\.\S+@sha256:[0-9a-f]{64}', base):
        raise ValueError('The PG19 fixture requires a pinned Percona base')
    for name in ('postgres', 'backup', 'postgres19', 'backup19'):
        path = ROOT / f'selfhost/Dockerfile.{name}'
        data = dockerfile if path == package else path.read_bytes()
        stages = re.findall(rb'^FROM\s+(\S+)', data, re.MULTILINE)
        clients = re.findall(rb'^COPY --from=(\S*postgresql:\S+)', data, re.MULTILINE)
        if not stages or any(image.removeprefix(b'docker.io/') != base for image in stages[-1:] + clients):
            raise ValueError(f'{path.name} must use the same pinned PG19 base as the fixture')
    files = {'init-tde.sh': ROOT / 'selfhost/init-tde.sh', 'init-db-roles.sql': ROOT / 'docker/init-db-roles.sql'}
    for directory in ('storage', 'storage-bootstrap', 'storage-transition', 'storage-preflight'):
        for path in (DB / directory).glob('*.sql'):
            files['db/' + path.relative_to(DB).as_posix()] = path
    for name in ('install.sh', 'storage.list'):
        files['db/storage-bootstrap/' + name] = DB / 'storage-bootstrap' / name

    order = files['db/storage-bootstrap/storage.list'].read_text().splitlines()
    baseline = [name[3:] for name in files if name.startswith('db/storage/')]
    if order[-1:] != ['storage-bootstrap/identity.sql'] or sorted(order[:-1]) != sorted(baseline):
        raise ValueError('storage.list must install each packaged baseline SQL file once before identity.sql')

    # Normalize metadata and ordering so checkout time and host uid cannot change the image.
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        def add(name, data):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))

        add('Dockerfile', dockerfile)
        add('storage-wal-init.sql', (ROOT / 'selfhost/storage-wal-init.sql').read_bytes())
        hashes = []
        for name, path in sorted(files.items()):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'expected a regular package input: {path}')
            data = path.read_bytes()
            add('chronicle/' + name, data)
            hashes.append(f'{hashlib.sha256(data).hexdigest()}  /opt/chronicle/{name}\n')
        add('chronicle/SHA256SUMS', ''.join(hashes).encode())
    return stream.getvalue()


if __name__ == '__main__':
    source = context()
    digest = hashlib.sha256(source).hexdigest()
    if sys.argv[1:] == ['--digest']:
        print(digest)
        sys.exit(0)
    if sys.argv[1:]:
        sys.exit('usage: build-storage-postgres.py [--digest]')
    print(f'PG19 build context sha256:{digest}', flush=True)
    subprocess.run(['docker', 'build', '--network=none', '--build-arg', 'SOURCE_DATE_EPOCH=0',
                    '--label', f'org.chronicle.storage.context={digest}',
                    '-t', 'chronicle-private-postgres19:rehearsal', '-'], input=source, check=True)
    if context() != source:
        sys.exit('PG19 inputs changed during the build. Rebuild before rehearsal.')
