"""Interactive enrollment and independent recovery checks for the encrypted backup location."""

import base64
import calendar
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
import uuid
import warnings
from datetime import date
from getpass import GetPassWarning, getpass
from pathlib import Path

from . import ui
from .common import acquire_operation_lock, compose, release_operation_lock, require, run, warn
from .database_identity import (
    FRESH,
    PASSWORD_REPAIR,
    postgres_container,
    read_identity,
    recorded,
    require_no_restore,
)
from .dump import backup_max_age_seconds, enrolled_backup_identity
from .envfile import backup_directory, read_env, set_env_values, value
from .receipts import json_text, sync_directory, write_json, write_text
from .release import postgres_sql
from .storage import check as check_storage
from .storage import check_optional, fresh_restic_supported
from .text import translated

ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
OVERLAY = 'overlays/restic.yml'
REPOSITORY = '/backups/restic'
COPY = '/backups-copy/restic'
ID = re.compile('[0-9a-f]{64}')


def digest(password):
    return hashlib.sha256(password.encode('ascii')).hexdigest()


def code(prefix):
    require(re.fullmatch('[0-9a-f]{5}', prefix), 'Cannot read the password check code.')
    return ''.join(ALPHABET[(int(prefix, 16) >> shift) & 31] for shift in (15, 10, 5, 0))


def generate():
    return '-'.join(''.join(secrets.choice(ALPHABET) for _ in range(4)) for _ in range(6))


def supplied(index, expected):
    with warnings.catch_warnings():
        warnings.simplefilter('error', GetPassWarning)
        raw = getpass(ui.one_line('passwords.prompt', index=index, code=code(expected[:5])))
    text = raw.strip().upper().replace('-', '')
    require(len(text) == 24 and all(c in ALPHABET for c in text), 'Check the 24 characters in the saved file.')
    password = '-'.join(text[i:i+4] for i in range(0, 24, 4))
    require(secrets.compare_digest(digest(password), expected), 'Use the password from the file with this check code.')
    return password


def save_files(location):
    passwords = [generate(), generate()]
    while digest(passwords[0])[:5] == digest(passwords[1])[:5]:
        passwords[1] = generate()
    server = re.sub('[^A-Za-z0-9_.-]', '_', socket.gethostname())
    codes = [code(digest(p)[:5]) for p in passwords]
    names = [f'{server} backup password {i + 1} ({c}).txt' for i, c in enumerate(codes)]
    page = 0
    while True:
        if page == 0:
            ui.show('passwords.start')
            answer = input('> ').strip().lower()
            if not answer:
                page = 1
        elif page in (1, 2):
            i = page - 1
            # Leave the temporary screen on Back, cancel and interrupts as well as Save.
            alternate = os.environ.get('TERM') != 'dumb'
            if alternate:
                print('\033[?1049h\033[2J\033[H', end='', flush=True)
            try:
                ui.show('passwords.file', number=page + 1, index=page, filename=names[i], code=codes[i],
                        password=passwords[i], server=server, date=date.today(), location=location)
                answer = input('> ').strip().lower()
            finally:
                if alternate:
                    print('\033[?1049l', end='', flush=True)
            if answer == 's':
                page += 1
            elif answer == 'b':
                page -= 1
        else:
            ui.show('passwords.confirm', first=names[0], second=names[1])
            answer = input('> ').strip().lower()
            if answer == 'y':
                return passwords
            if answer in ('1', '2', 'b'):
                page = 1 if answer == '1' else 2
        if answer == 'q':
            return None


def require_terminal():
    require(sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty(),
            translated('Use a private terminal window for backup passwords.',
                       'Usa una terminal privada para las contraseñas de las copias.'))


class RepositoryCheckFailed(ValueError):
    """A safe, location-specific diagnostic without raw restic output."""


class ServerCopyUnverified(ValueError):
    """The registered server password files could not be verified."""


def invoke(*args, password=None, timeout=120, dc=None):
    result = (dc or compose)(*args, capture=True, stderr=subprocess.PIPE, timeout=timeout,
                             input=password + '\n' if password else None)
    if result.returncode:
        lines = (result.stderr or '').splitlines()
        if ('Encrypted backup check failed: no verified server copy of backup password 1 at a required location' in lines
                or 'Encrypted backup check failed: missing server copy check' in lines
                or (args[-2:] == ('secrets-init', '--refresh-backup-password')
                    and '  ✖ Check every configured server copy of backup password 1' in lines)):
            raise ServerCopyUnverified(translated(
                'Could not verify backup password 1. Ask your administrator to restore the original root-owned '
                'file (mode 0600) at each configured location, then retry the same command.',
                'No se pudo verificar la contraseña 1 de las copias. Pida al administrador que restaure el archivo '
                'original de root (modo 0600) en cada ubicación configurada y repita el mismo comando.'))
    if (result.returncode and args[-1:] == ('keyring-check',) and
            'Encrypted backup check failed: verified keyring does not match this database'
            in (result.stderr or '').splitlines()):
        raise RepositoryCheckFailed('No copy of the current keyring was found.')
    if result.returncode and args[-1:] == ('integrity',):
        number = 2 if 'RESTIC_REPOSITORY=' + COPY in args else 1
        if args[0] == 'run' and 'bind source path does not exist:' in (result.stderr or ''):
            # Docker includes the operator's host path. Only show recognized mount names.
            leaf = next((name for name in receipt_paths({}).values()
                         if any(line.rstrip().endswith('/' + name) for line in result.stderr.splitlines())), '')
            suffix = f' ({leaf})' if leaf else ''
            raise RepositoryCheckFailed(translated(
                f'Docker could not start the check for backup location {number}. '
                f'Docker reported “bind source path does not exist”{suffix}. Check the configured mount paths.',
                f'Docker no pudo iniciar la verificación del destino {number}. '
                f'La ruta de origen del montaje no existe{suffix}. Revise las rutas de montaje configuradas.'))
        if 'possible unencrypted database dump inside backup repository' in (result.stderr or ''):
            raise RepositoryCheckFailed(ui.one_line('doctor.dump.found', number=number))
        raise RepositoryCheckFailed(translated(
            f'Could not verify backup location {number}. Check the disk and backup service, then retry after any running backup finishes.',
            f'No se pudo verificar el destino {number}. Revisa el disco y el servicio de copias y vuelve a intentarlo cuando termine la copia en curso.'))
    require(not result.returncode, 'Backup check did not finish. Check the backup location and service.')
    return result.stdout


def receipt_paths(settings):
    root = Path(value(settings, 'CHRONICLE_STATE_DIR') or '.')
    return {'CHRONICLE_CONSENT_AUTHORITY_DIR': str(root / '.chronicle-consent'),
            'CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE': str(root / '.chronicle-receipts/signing.json')}


def _receipt_bundle(signing_id, retired, saved=None, *, recovery=None):
    if saved is None:
        private = run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-outform', 'DER'],
                      capture=True, text=False, timeout=15, check=True).stdout
    else:
        bundle = json.loads(saved)
        require(isinstance(bundle, dict) and type(bundle.get('generation')) is int,
                'Invalid signing bundle generation.')
        require(bundle.get('signingKeyId') == signing_id, 'Signing key belongs to another setup.')
        require(all(isinstance(bundle.get(k), str) for k in ('privateKeyPkcs8', 'recoveryKey')),
                'Expected a complete receipt key bundle.')
        private = base64.b64decode(bundle['privateKeyPkcs8'], validate=True)
        recovery = base64.b64decode(bundle['recoveryKey'], validate=True)
    # A retired signing key is discarded. Older mobile proofs must remain recoverable.
    if recovery is None:
        recovery = secrets.token_bytes(32)
    require(len(recovery) == 32 and recovery != private[-32:], 'Invalid receipt recovery key.')
    require(len(private) == 48 and private.startswith(bytes.fromhex('302e020100300506032b657004220420')),
            'Expected an Ed25519 PKCS#8 receipt key.')
    public = run(['openssl', 'pkey', '-inform', 'DER', '-pubout', '-outform', 'DER'],
                 input=private, capture=True, text=False, timeout=15, check=True).stdout
    require(len(public) == 44 and public.startswith(bytes.fromhex('302a300506032b6570032100')),
            'Expected an Ed25519 receipt key.')
    expected = {'generation': len(retired) + 1, 'signingKeyId': str(uuid.UUID(signing_id)),
                'recoveryKey': base64.b64encode(recovery).decode('ascii'),
                'privateKeyPkcs8': base64.b64encode(private).decode('ascii'),
                'publicKeySpki': base64.b64encode(public).decode('ascii'), 'retired': retired}
    require(len(json_text(expected)) <= 16384, 'Signing history exceeds the supported bundle size.')
    if saved is not None:
        require(saved.strip() == json_text(expected).strip(), 'The receipt key changed during setup.')
    return expected


def initial_receipt_bundle(signing_id, saved=None):
    """Create or validate the enrolled key pair without authorizing signing."""
    return _receipt_bundle(signing_id, [], saved)


def prepare_receipt_rotation(current, generation, signing_id, expected_sha256):
    """Build the successor in memory only. The caller supplies the verified authority decision."""
    require(len(current) <= 16384 and hashlib.sha256(current).hexdigest() == expected_sha256,
            'Current signing bundle differs from the verified decision.')
    bundle = json.loads(current)
    retired = bundle.get('retired') if isinstance(bundle, dict) else None
    if not isinstance(retired, list) or type(generation) is not int or generation != len(retired) + 1:
        raise ValueError('Signing history does not match the verified generation.')
    active = _receipt_bundle(signing_id, retired, current.decode('ascii'))
    history = retired + [{field: active[field] for field in ('generation', 'signingKeyId', 'publicKeySpki')}]
    ids, keys = set(), set()
    for number, item in enumerate(history, 1):
        require(isinstance(item, dict) and set(item) == {'generation', 'signingKeyId', 'publicKeySpki'}
                and type(item['generation']) is int and item['generation'] == number,
                'Incomplete signing history.')
        identifier, spki = item['signingKeyId'], item['publicKeySpki']
        require(isinstance(identifier, str) and str(uuid.UUID(identifier)) == identifier
                and isinstance(spki, str) and identifier not in ids and spki not in keys,
                'Invalid or repeated receipt key.')
        public = base64.b64decode(spki, validate=True)
        require(len(public) == 44 and public.startswith(bytes.fromhex('302a300506032b6570032100'))
                and base64.b64encode(public).decode('ascii') == spki, 'Invalid receipt public key.')
        ids.add(identifier)
        keys.add(spki)
    successor = _receipt_bundle(str(uuid.uuid4()), history,
                                recovery=base64.b64decode(active['recoveryKey'], validate=True))
    require(successor['signingKeyId'] not in ids and successor['publicKeySpki'] not in keys,
            'Repeated receipt key.')
    return successor


def provision_receipts(state, settings, signing_id):
    """The setup operation lock covers the key, enrollment and final .env publication."""
    require(recorded(state) == FRESH, 'Receipt setup requires an empty installation.')
    paths = receipt_paths(settings)
    require(all(value(settings, key) in ('', path) for key, path in paths.items()),
            'Preserve the configured consent history and signing key.')
    authority = state / '.chronicle-consent'
    keys = state / '.chronicle-receipts'
    for folder in (authority, keys):
        folder.mkdir(mode=0o700, exist_ok=True)
        # read_identity checks ownership, permissions and links before any write.
        require(read_identity(folder / 'head.json', limit=16384) is None,
                'An existing consent history needs recovery.')
    require(not any(authority.iterdir()), 'An existing consent history needs recovery.')
    target = keys / 'signing.json'
    saved = read_identity(target, limit=16384)
    expected = initial_receipt_bundle(signing_id, saved)
    if saved is None:
        write_json(target, expected)
    require(read_identity(target, limit=16384) == json_text(expected).strip(), 'The receipt key changed during setup.')
    return paths


def setup(settings, state, directory):
    require_no_restore(state)
    require(value(settings, 'ENABLE_ENCRYPTION', 'true') == 'true',
            'Enable encrypted study storage before setting up encrypted backup tests.')
    files = value(settings, 'COMPOSE_FILE').split(':')
    require('overlays/backups.yml' in files and OVERLAY not in files
            and value(settings, 'CHRONICLE_BACKUP_ENGINE') in ('', 'gzip', 'restic'),
            'Check the backup configuration. Existing passwords stay in place.')
    identity = recorded(state)
    if identity == FRESH:
        require(fresh_restic_supported(), translated(
            'This release cannot start encrypted backup sets on a new database.',
            'Esta versión no admite copias cifradas en una base de datos nueva.'))
    else:
        container = postgres_container()
        require(container and identity and identity.isdigit() and postgres_sql(container, '''
            SELECT system_identifier FROM pg_control_system()
            WHERE to_regprocedure('public.chronicle_coverage()') IS NOT NULL
              AND to_regclass('public.android_sensor_bursts') IS NOT NULL
              AND to_regclass('public.backup_coverage') IS NOT NULL;
        ''') == identity, 'Start the upgraded Chronicle server before changing the backup format.')
    files = encrypted_files(settings, files)
    if not enroll(settings, state, directory, files):
        return
    changes = {'CHRONICLE_BACKUP_ENGINE': 'restic', 'COMPOSE_FILE': ':'.join(files)}
    if identity == FRESH:
        enrollment = json.loads(read_identity(directory / 'setup.json', limit=16384))
        changes.update(provision_receipts(state, settings, enrollment['signing_key_id']))
        fingerprint = hashlib.sha256((state / '.chronicle-receipts/signing.json').read_bytes()).hexdigest()
        require(enrollment.get('signing_sha256', fingerprint) == fingerprint, 'The receipt key changed during setup.')
        write_json(directory / 'setup.json', {**enrollment, 'signing_sha256': fingerprint})
        changes['COMPOSE_FILE'] += ':overlays/restic-consent.yml'
    if identity == FRESH and value(settings, 'BACKUP_SCHEDULE') in ('', 'TZ=UTC @daily'):
        changes['BACKUP_SCHEDULE'] = 'TZ=UTC 0 3 * * *'
    write_text('.env', set_env_values(Path('.env').read_text(), changes, require_existing=False))
    ui.show('passwords.done')


def encrypted_files(settings, names):
    files = list(names)
    require('overlays/backups.yml' in files, 'Enable scheduled backups before setting up encrypted backups.')
    if OVERLAY not in files:
        files.append(OVERLAY)
    if value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR') and 'overlays/restic-copy.yml' not in files:
        files.append('overlays/restic-copy.yml')
    return files


def enroll(settings, state, directory, files, dc=None):
    location = Path(value(settings, 'CHRONICLE_BACKUP_DIR') or state / 'backups')
    paths = {REPOSITORY: location}
    if value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR'):
        paths[COPY] = Path(value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR'))
    require(not location.is_symlink(), 'Choose a backup folder without symlinks.')
    require(all(str(part).isprintable() and ':' not in str(part) for part in (directory, *paths.values())),
            'Choose folders without control characters or colons.')
    directory.mkdir(mode=0o700, exist_ok=True)
    record = directory / 'setup.json'
    previous = read_identity(record, limit=16384)
    if COPY in paths:
        check_optional(settings, new=previous is None)
    locations = {repo: str(path) for repo, path in paths.items()}
    if previous is None:
        require(not os.path.lexists(directory / 'backup-password-1')
                and not os.path.lexists(location / 'restic'),
                'A password or repository already exists. Check the location before starting setup.')
        pair = save_files(', '.join(str(path / 'restic') for path in paths.values()))
        if pair is None:
            return False
        first, second = pair
        enrollment = {'hashes': [digest(first), digest(second)], 'date': date.today().isoformat(), 'locations': locations}
        if recorded(state) == FRESH:
            enrollment['signing_key_id'] = str(uuid.uuid4())
        write_json(record, enrollment)
    else:
        ui.show('passwords.resume')
        enrollment = json.loads(previous)
        require(enrollment['locations'] == locations, 'Resume setup with the same backup location.')
        first, second = [supplied(i, h) for i, h in enumerate(enrollment['hashes'], 1)]
    check_storage(settings)
    location.mkdir(mode=0o700, exist_ok=True)
    if COPY in paths:
        check_optional(settings)
    run = ['run', '--rm', '--no-deps', '-T']
    if dc is None:
        run = [part for file in files for part in ('-f', file)] + run
    mounts = ['-v', f'{directory}:/install-password:z']
    if value(settings, 'CHRONICLE_DATA_DIR'):
        mirror = Path(value(settings, 'CHRONICLE_DATA_DIR')).parent / '.chronicle-passwords'
        mirror.mkdir(mode=0o700, exist_ok=True)
        require(not mirror.is_symlink(), 'Check the database password folder.')
        mounts += ['-v', f'{mirror}:/mirror-password:z']
    invoke(*run, *mounts, 'secrets-init', '--install-backup-password', password=first, dc=dc)
    result = json.loads(invoke(*run, '--entrypoint', 'python3', 'db-backup', '/restic_set.py', 'init', '-',
                               password=second, timeout=600, dc=dc))
    require(set(result) == set(paths), 'Check both backup locations before resuming setup.')
    entries = {}
    for repo, data in result.items():
        ids = {key: data[key] for key in ('repository_id', 'key1_id', 'key2_id')}
        require(all(ID.fullmatch(identifier) for identifier in ids.values())
                and ids['key1_id'] != ids['key2_id'], 'Could not confirm two different password entries.')
        entries[repo] = ids
    require(len({entry['repository_id'] for entry in entries.values()}) == len(paths),
            'Choose separate backup repositories.')
    require(enrollment.get('entries', entries) == entries, 'The password entries changed during setup.')
    write_json(record, {**enrollment, 'entries': entries})
    return True


def enroll_upgrade(candidate, state, files, dc):
    """Use only the signed candidate's services. The legacy server still owns its settings and SQL dumps."""
    require_no_restore(state)
    target = candidate / '.env'
    settings = read_env(target)
    require(value(settings, 'ENABLE_ENCRYPTION', 'true') == 'true', 'PG19 requires encrypted storage.')
    directory = state / '.chronicle-passwords'
    saved = json.loads(read_identity(directory / 'setup.json', limit=16384) or '{}')
    require(isinstance(saved, dict), 'Check the saved backup setup.')
    if saved.get('entries'):
        # A retry may need to repopulate the password volume after rollback.
        invoke('run', '--rm', '--no-deps', '-T', 'secrets-init', dc=dc)
    else:
        require_terminal()
        try:
            require(enroll(settings, state, directory, files, dc), translated(
                'Backup setup canceled. Run ./chronicle update to resume.',
                'Se canceló la configuración de copias. Ejecuta ./chronicle update para continuar.'))
        except EOFError:
            raise ValueError('Backup setup interrupted. Run ./chronicle update to resume.') from None
    live = check_registration(state, settings, dc)
    require(live['empty'] is True, translated('PG19 requires an empty backup repository. Keep the existing backups.',
                                             'PG19 requiere un repositorio vacío. Conserva las copias existentes.'))
    changes = {'CHRONICLE_BACKUP_ENGINE': 'restic', 'COMPOSE_FILE': ':'.join(files)}
    write_text(target, set_env_values(target.read_text(), changes, require_existing=False))


def query(repo, *args, password=None):
    flags = ('-e', 'RESTIC_PASSWORD_FILE=/dev/stdin') if password else ()
    return invoke('exec', '-T', '-e', f'RESTIC_REPOSITORY={repo}', *flags, 'db-backup', 'python3',
                  '/restic_set.py', *args, password=password, timeout=3600 if password or args == ('integrity',) else 120)


def keyring_status(repo):
    try:
        query(repo, 'keyring-check')
    except RepositoryCheckFailed:
        return 'mismatch'
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'unchecked'
    return 'verified'


def enrolled_signing_key(state, registration):
    bundle = state / '.chronicle-receipts/signing.json'
    key = json.loads(read_identity(bundle, limit=16384) or '{}')
    return (key.get('signingKeyId') and key['signingKeyId'] == registration.get('signing_key_id')
            and key.get('generation') == 1 and key.get('retired') == []
            and hashlib.sha256(bundle.read_bytes()).hexdigest() == registration.get('signing_sha256'))


def require_fresh_registration():
    """Preflight populated the password volume. Check the enrolled keys before starting PostgreSQL."""
    if not fresh_restic_supported():
        return
    state = Path(os.environ['CHRONICLE_OPS_STATE'])
    settings = read_env('.env')
    files = value(settings, 'COMPOSE_FILE').split(':')
    message = translated('Complete ./chronicle passwords setup before starting PostgreSQL.',
                         'Completa ./chronicle passwords setup antes de iniciar PostgreSQL.')
    require(value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic' and OVERLAY in files
            and 'overlays/backups.yml' in files and value(settings, 'ENABLE_ENCRYPTION', 'true') == 'true', message)
    require('overlays/restic-consent.yml' in files and
            all(value(settings, key) == path for key, path in receipt_paths(settings).items()), message)
    registration = json.loads(read_identity(state / '.chronicle-passwords/setup.json', limit=16384) or '{}')
    require(enrolled_signing_key(state, registration), message)
    require((state / '.chronicle-consent').is_dir(), message)
    read_identity(state / '.chronicle-consent/head.json', limit=16384)
    try:
        check_registration(state, settings)
    except (KeyError, TypeError, IndexError, subprocess.SubprocessError):
        raise ValueError(message) from None


def server_password_copies(state, settings, expected):
    """A live repository may still open from the service's cached password after local file loss."""
    database = value(settings, 'CHRONICLE_DATA_DIR')
    from . import storage, storage_move
    try:
        storage.check_database(settings)
        copies = storage_move.files('password_copies', str(state), database, expected)
        require(isinstance(copies, list) and len(copies) == (2 if database else 1) and all(type(item) is bool for item in copies),
                'Invalid server password check result')
    except (OSError, ValueError, subprocess.SubprocessError):
        if database:
            return 'warn', translated('Check the database disk and administrator access. Chronicle could not verify both server copies of backup password 1.',
                                      'Revisa el disco de la base de datos y el acceso de administrador. Chronicle no pudo verificar las dos copias de la contraseña 1 del servidor.')
        # Without administrator access a missing file can still be conclusive. Presence alone proves nothing.
        copies = None
        try:
            (state / '.chronicle-passwords/backup-password-1').lstat()
        except FileNotFoundError:
            copies = [False]
        except OSError:
            pass
        if copies is None:
            return 'warn', translated('Check administrator access. Chronicle could not verify backup password 1 in the server state folder.',
                                      'Revisa el acceso de administrador. Chronicle no pudo verificar la contraseña 1 en la carpeta de estado del servidor.')
    if all(copies):
        return 'ok', ''
    if not database:
        return 'fail', translated('Ask your administrator to recover backup password 1. The server state copy is missing or does not match setup.',
                                  'Pide al administrador que recupere la contraseña 1. Falta la copia del estado del servidor o no coincide con la configuración.')
    if not any(copies):
        return 'fail', translated('Ask your administrator to recover backup password 1. Neither server copy matches setup.',
                                  'Pide al administrador que recupere la contraseña 1. Ninguna copia del servidor coincide con la configuración.')
    if copies[0]:
        return 'warn', translated('Check the copy of backup password 1 on the database disk. The server state copy matches setup.',
                                  'Revisa la copia de la contraseña 1 en el disco de la base de datos. La copia del estado del servidor coincide con la configuración.')
    return 'warn', translated('Check backup password 1 in the server state folder. The database disk copy matches setup.',
                              'Revisa la contraseña 1 en la carpeta de estado del servidor. La copia del disco de la base de datos coincide con la configuración.')


def require_registration(record, live, location):
    require(Path(record['location']) == location
            and len(set(record['hashes'])) == 2
            and sorted(live['key_ids']) == sorted([record['key1_id'], record['key2_id']]),
            translated('Check the backup folder and both registered password entries.',
                       'Revisa la carpeta de copias y las dos contraseñas registradas.'))


def check_registration(state, settings, dc=None):
    record, live = status(state, REPOSITORY, startup=True, dc=dc)
    require_registration(record, live, backup_directory(state, settings))
    level, message = server_password_copies(state, settings, record['hashes'][0])
    require(level != 'fail', message)
    if level == 'warn':
        warn(message)
    return live


def check_update_repositories(state, settings, files, dc):
    require(value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic' and OVERLAY in files
            and 'overlays/backups.yml' in files, 'Check the encrypted backup settings before updating.')
    paths = {REPOSITORY: backup_directory(state, settings)}
    if 'overlays/restic-copy.yml' in files:
        paths[COPY] = Path(value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR'))
    for repo, location in paths.items():
        record, live = status(state, repo, startup=True, integrity=True, dc=dc)
        require_registration(record, live, location)


def registration(state, repo):
    saved = json.loads(read_identity(state / '.chronicle-passwords/setup.json', limit=16384) or '{}')
    record = {**saved['entries'][repo], 'hashes': saved['hashes'], 'location': saved['locations'][repo]}
    hashes = record['hashes']
    require(isinstance(hashes, list) and len(hashes) == 2 and all(ID.fullmatch(h) for h in hashes)
            and hashes[0] != hashes[1], 'Cannot read the original password entries.')
    return record


def status(state, repo, *, startup=False, integrity=False, dc=None):
    return repository_status(registration(state, repo), repo, startup=startup, integrity=integrity, dc=dc)


def repository_status(record, repo, *, startup=False, integrity=False, dc=None):
    action = 'integrity' if integrity else 'status'
    if startup:
        flags = ('-e', f'RESTIC_REPOSITORY={repo}') if repo == COPY else ()
        result = json.loads(invoke('run', '--rm', '--no-deps', '-T', *flags, '--entrypoint', 'python3',
                                   'db-backup', '/restic_set.py', action, dc=dc, timeout=3600 if integrity else 120))
    else:
        result = json.loads(query(repo, action))
    if integrity:
        require(isinstance(result, dict) and result.get('integrity') is True, 'Could not verify backup repository integrity.')
    require(ID.fullmatch(record['repository_id']) and result['repository_id'] == record['repository_id'],
            'The backup location has changed.')
    require(record['key1_id'] != record['key2_id'] and all(ID.fullmatch(record[k]) for k in ('key1_id', 'key2_id')),
            'Cannot read the original password entries.')
    require(result['password_hash_prefix'] == record['hashes'][0][:5], 'The server password has changed.')
    return record, result


def restic_receipt_time(receipt, backups, database, schedule):
    require(isinstance(receipt, dict) and ID.fullmatch(receipt['manifest_id'] or '')
            and ID.fullmatch(receipt['repository_id']) and receipt['database'] == database
            and receipt['system_identifier'] == enrolled_backup_identity(backups),
            'The encrypted backup receipt does not match the installed database.')
    scheduled = calendar.timegm(time.strptime(receipt['scheduled_at'], '%Y-%m-%d %H:%M:%S'))
    require(0 <= time.time() - scheduled <= backup_max_age_seconds(schedule),
            'The encrypted backup is overdue or dated in the future.')
    return scheduled


def local_restic_backup_time(backups, database, schedule):
    """The monitoring probe can inspect the restore-test receipt without unlocking the repository."""
    config = (Path(backups) / 'restic/config').lstat()
    require(stat.S_ISREG(config.st_mode) and 0 < config.st_size <= 4096, 'Invalid restic config.')
    receipt = read_identity(Path(backups) / '.chronicle-restic-verified.json', limit=4096)
    return restic_receipt_time(json.loads(receipt or 'null'), backups, database, schedule)


def verified_restic_backup(backups, database, schedule, repo=REPOSITORY):
    """Compare the last successful scheduled test with the encrypted manifest and deployed cluster."""
    record, live = status(Path(os.environ['CHRONICLE_OPS_STATE']), repo)
    require(Path(record['location']) == Path(backups), 'The backup location differs from setup.')
    # The bounded container command reads the receipt too. Host stat can hang on a lost network mount.
    receipt = live['receipt']
    require(isinstance(receipt, dict), 'Cannot find the last successful encrypted backup check.')
    fields = ('repository_id', 'manifest_id', 'system_identifier', 'database', 'release', 'scheduled_at')
    require(all(receipt[key] == live[key] for key in fields),
            'The encrypted backup does not match the last restore test and the installed database.')
    restic_receipt_time(receipt, backups, database, schedule)


def password_file_present(directory):
    try:
        (directory / 'backup-password-1').lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True  # Never offer a missing-file repair for an unreadable path.
    return True


def repository_keys(record, repo):
    _, result = repository_status(record, repo, integrity=True)
    keys = set(result['key_ids'])
    require(keys and all(ID.fullmatch(key) for key in keys), 'Cannot read the password entries.')
    return keys, keys != {record['key1_id'], record['key2_id']}


def doctor(repo=REPOSITORY):
    try:
        state = Path(os.environ['CHRONICLE_OPS_STATE'])
        record = registration(state, repo)
        # A cached password can outlive both files. A stopped service cannot report their loss.
        settings = read_env('.env')
        level, message = server_password_copies(state, settings, record['hashes'][0])
        number = 1 if repo == REPOSITORY else 2
        if level == 'fail':
            data = value(settings, 'CHRONICLE_DATA_DIR')
            conflict = password_file_present(state / '.chronicle-passwords') or (
                data and password_file_present(Path(data).parent / '.chronicle-passwords'))
            # A cached password can still reveal a loose dump or a changed key set.
            try:
                _, changed = repository_keys(record, repo)
                if changed:
                    conflict = True
                    message += ' ' + ui.one_line('doctor.passwords.keys-changed', number=number)
            except (RepositoryCheckFailed, ServerCopyUnverified) as error:
                message += ' ' + str(error)
            except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, subprocess.SubprocessError):
                message += ' ' + ui.one_line('doctor.passwords.unread', number=number)
            print('fail\x1f' + message + ('\x1fconflict' if conflict else '\x1frestore'))
            return 0
        keys, changed = repository_keys(record, repo)
        first = code(record['hashes'][0][:5])
        second = code(record['hashes'][1][:5])
        registered = record['key2_id'] in keys
        summary = ui.one_line('passwords.status', number=number, first=first, second=second,
                              registration=translated('present', 'presente') if registered else translated('missing', 'ausente'),
                              change=ui.one_line('passwords.changed') if changed else '')
        severity = 'fail' if changed else level
        print(severity + '\x1f' + (message + ' ' if message else '') + summary
              + ('\x1frecovery' if severity == 'fail' else ''))
    except (RepositoryCheckFailed, ServerCopyUnverified) as error:
        print('fail\x1f' + str(error))
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, subprocess.SubprocessError):
        return 1
    return 0


def check(state, index):
    password = None
    repos = [REPOSITORY]
    if value(read_env('.env'), 'CHRONICLE_OPTIONAL_BACKUP_DIR'):
        repos.append(COPY)
    for number, repo in enumerate(repos, 1):
        ui.show('passwords.testing', number=number)
        record, result = status(state, repo)
        manifest = result['manifest_id']
        require(manifest and ID.fullmatch(manifest), 'Wait for the first scheduled backup before testing a saved copy.')
        expected = record['hashes'][int(index) - 1]
        if password is None:
            password = supplied(index, expected)
        proof = json.loads(query(repo, 'verify', manifest, password=password))
        require(proof['repository_id'] == record['repository_id'] and proof['manifest_id'] == manifest
                and proof['restored'] is True, 'Chronicle could not confirm the test restore.')
        ui.show('passwords.verified', index=index, code=code(expected[:5]), manifest=manifest)
        if repo == REPOSITORY and proof.get('continuity') is True and proof.get('live_consent') is True:
            ui.show('passwords.consent-matched')
        else:
            ui.show('passwords.consent-unconfirmed')


def recovery_location(repo, entry, password=None, *, before_consent=False):
    """Prove the exact repository and active key without relying on startup or a running scheduler."""
    source = '/dev/stdin' if password else '/run/chronicle-passwords/backup-password-1'
    command = ('run', '--rm', '--no-deps', '-T', '--entrypoint', 'restic', 'db-backup',
               '--no-cache', '--repo', repo, '--password-file', source)
    config = json.loads(invoke(*command, 'cat', 'config', password=password))
    require(config['id'] == entry['repository_id'], 'The registered backup location has changed.')
    rows = json.loads(invoke(*command, 'key', 'list', '--json', password=password))
    require(sorted(row['id'] for row in rows) == sorted((entry['key1_id'], entry['key2_id']))
            and [row['id'] for row in rows if row.get('current') is True] == [entry['key1_id']],
            'The registered backup keys or the entry for password 1 changed. Preserve both saved files.')
    if before_consent:
        require(json.loads(invoke(*command, 'snapshots', '--json', password=password)) == [],
                'Preserve the backup files and recover the independent consent head first.')


def recovery_plan(state, settings, *, replacing=False):
    require_no_restore(state, resuming_password_repair=not replacing, replacing=replacing)
    system = recorded(state)
    files = value(settings, 'COMPOSE_FILE').split(':')
    require(system and value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic'
            and {'overlays/backups.yml', OVERLAY, 'overlays/restic-consent.yml'} <= set(files)
            and all(value(settings, key) == path for key, path in receipt_paths(settings).items()),
            'Check the original encrypted backup setup before recovering password 1.')
    check_storage(settings)
    locations = {REPOSITORY: str(backup_directory(state, settings))}
    secondary = value(settings, 'CHRONICLE_OPTIONAL_BACKUP_DIR')
    require(bool(secondary) == ('overlays/restic-copy.yml' in files), 'Check the second backup location.')
    if secondary:
        check_optional(settings)
        locations[COPY] = secondary
    directory = state / '.chronicle-passwords'
    raw = read_identity(directory / 'setup.json', limit=16384)
    require(raw, 'Recover the original backup registration before restoring password 1.')
    record = json.loads(raw)
    entries, hashes = record['entries'], record['hashes']
    require(record['locations'] == locations and set(entries) == set(locations)
            and len(hashes) == len(set(hashes)) == 2 and all(ID.fullmatch(h) for h in hashes)
            and len({e['repository_id'] for e in entries.values()}) == len(entries)
            and all(e['key1_id'] != e['key2_id'] and all(ID.fullmatch(e[k]) for k in
                    ('repository_id', 'key1_id', 'key2_id')) for e in entries.values()),
            'Check both registered backup locations and password entries.')
    consent = state / '.chronicle-consent'
    pin = read_identity(consent / 'head.json', limit=16384)
    if pin is None:
        # PostgreSQL can be reserved or already identified before consent-ready runs.
        # An untouched setup also needs empty encrypted repositories at every location.
        require(fresh_restic_supported() and consent.is_dir() and not any(consent.iterdir())
                and enrolled_signing_key(state, record),
                'Preserve the backup files and recover the independent consent head first.')
    else:
        require(pin and system.isdigit(), 'Preserve the backup files and recover the independent consent head first.')
        authority = json.loads(pin)['authority']
        # A replacement can publish consent before switching setup. Its journal checks the exact successor.
        require(authority['required'] == REPOSITORY and (replacing or authority['membership'] == entries)
                and authority['system_identifier'] == system,
                'The registered keys or database differ from the independent consent head.')
    paths = [directory]
    data = value(settings, 'CHRONICLE_DATA_DIR')
    if data:
        paths.append(Path(data).parent / '.chronicle-passwords')
        require(paths[1].stat().st_dev == Path(data).stat().st_dev and not directory.samefile(paths[1]),
                'Check the password folder on the database disk.')
    targets = []
    for path in paths:
        info = path.lstat()
        require(path.is_absolute() and path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.geteuid() and not info.st_mode & 0o077
                and ':' not in str(path) and str(path).isprintable(), 'Check the private server password folders.')
        targets.append([str(path), info.st_dev, info.st_ino])
    binding = dict(system=system, project=os.environ['CHRONICLE_OPS_PROJECT'], targets=targets,
                   registration=digest(raw))
    return binding, hashes[0], {repo: entries[repo] for repo in locations}, pin is None


def restore_password(state, settings):
    """Fill missing copies of the same password. Never authorize a key change."""
    directory = state / '.chronicle-passwords'
    journal = state / PASSWORD_REPAIR
    plan = recovery_plan(state, settings)
    binding, expected, entries, before_consent = plan
    pending = read_identity(journal, limit=16384)
    if pending is None:
        attempt = dict(binding=binding, nonce=secrets.token_hex(16), phase='prepared')
    else:
        attempt = json.loads(pending)
        require(attempt['binding'] == binding and attempt['phase'] in ('prepared', 'installed')
                and re.fullmatch('[a-f0-9]{32}', attempt['nonce']),
                'Resume recovery in the original installation with the same registered locations and disks.')
    first = supplied(1, expected)
    for number, (repo, entry) in enumerate(entries.items(), 1):
        ui.show('passwords.recovery-location', number=number)
        recovery_location(repo, entry, first, before_consent=before_consent)
    require(recovery_plan(state, read_env('.env')) == plan, 'The recovery target changed.')
    mounts: list[str] = []
    for (path, _, _), target in zip(binding['targets'], ('/install-password', '/mirror-password')):
        mounts.extend(('-v', f'{path}:{target}:z'))

    def repair_copies(*options):
        try:
            invoke('run', '--rm', '--no-deps', '-T', *mounts, 'secrets-init',
                   '--restore-backup-password', attempt['nonce'], *options, password=first)
        except (ValueError, subprocess.SubprocessError):
            if options:
                raise ValueError('Check the original disks and preserve conflicting password files. '
                                 'No repair was started.') from None
            raise ValueError('Check both password folders and preserve any conflicting files. '
                             'Resume with ./chronicle passwords restore 1 on the original disks.') from None

    if pending is None:
        repair_copies('--check')
        require(recovery_plan(state, read_env('.env')) == plan, 'The recovery target changed.')
        write_json(journal, attempt)
    repair_copies()
    attempt['phase'] = 'installed'
    write_json(journal, attempt)
    for repo, entry in entries.items():
        recovery_location(repo, entry, before_consent=before_consent)
    require(recovery_plan(state, read_env('.env')) == plan, 'The recovery target changed.')
    # Opening the repositories from the cache cannot prove either root-only source survived.
    repair_copies()
    require(recovery_plan(state, read_env('.env')) == plan, 'The recovery target changed.')
    journal.unlink()
    sync_directory(directory)
    ui.show('passwords.recovered')


def replace_first(state, settings):
    from . import database_identity as identity
    from .password_replacement import replace_password

    def require_offline(*, allow_restart=False):
        identity.require_no_restore(state, replacing=True)
        system = recorded(state)
        require(system and system.isdigit(), 'Password replacement requires an enrolled database.')
        active = invoke('--profile', 'restore', 'ps', '--status', 'running', '--services').split()
        if not active and allow_restart:
            config = identity.config_json()
            retained = postgres_container(stopped=True)
            require(retained and identity.verify_container(retained, config) == 'exited'
                    and identity.volume_identity(config) == system,
                    'Preserve the original PostgreSQL container and database volume.')
            identity.start_pinned(retained, value(settings, 'START_WAIT_TIMEOUT_SECONDS') or '3600')
            require(postgres_container() == retained, 'The original PostgreSQL container changed.')
            return require_offline()
        require(active == ['postgres'], translated(
            'Stop the other Chronicle services and leave only PostgreSQL running. See docs/BACKUP-RESTORE.md.',
            'Detén los demás servicios de Chronicle y deja solo PostgreSQL en ejecución. Consulta docs/BACKUP-RESTORE.md.'))
        container = postgres_container()
        require(container and identity.live_identity(container, identity.config_json()) == system,
                'Verify the running database before replacing a password.')
        return container

    pinned = require_offline(allow_restart=True)

    def job(phase, nonce, original_setup, password2, candidate):
        require(require_offline() == pinned and read_env('.env') == settings,
                'The database or settings changed during password replacement.')
        raw = invoke('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python3', 'db-backup', '/restic_set.py',
                     'replace-password-1', phase, nonce, os.environ['CHRONICLE_OPS_PROJECT'],
                     password=password2 + '\n' + candidate, timeout=3600)
        proposed, approval = json.loads(raw)
        require(set(proposed['entries']) == set(original_setup['entries']), 'The backup locations changed.')
        return proposed, approval

    return replace_password(state, settings, job)


def main(argv):
    try:
        require_terminal()
        state = Path(os.environ['CHRONICLE_OPS_STATE'])
        lock = acquire_operation_lock(state, blocking=False)
        try:
            settings = read_env('.env')
            if list(argv) == ['setup']:
                setup(settings, state, state / '.chronicle-passwords')
            elif list(argv) == ['replace', '1']:
                if not replace_first(state, settings):
                    return 1
                print(translated('Password 1 replaced. Start Chronicle with ./chronicle up.',
                                 'Se reemplazó la contraseña 1. Inicia Chronicle con ./chronicle up.'))
            elif list(argv) == ['restore', '1']:
                restore_password(state, settings)
            elif list(argv) in (['check', '1'], ['check', '2']):
                require(value(settings, 'CHRONICLE_BACKUP_ENGINE') == 'restic', 'Run chronicle passwords setup first.')
                check(state, argv[1])
            else:
                raise ValueError('chronicle passwords setup | check 1 | check 2 | restore 1 | replace 1')
        finally:
            release_operation_lock(lock)
    except (KeyError, IndexError, TypeError, AttributeError):
        ui.report_error(ValueError('Check the saved backup setup and the backup service version.'))
        return 1
    except (OSError, ValueError, EOFError, GetPassWarning, subprocess.SubprocessError) as error:
        ui.report_error(error)
        return 1
    return 0
