"""Interactive saved-file acknowledgment and root file handoff for password 1 replacement."""
import hmac
import os
import re
import socket
import stat
import subprocess
from datetime import date
from pathlib import Path

from . import backup_setup as setup
from . import ui
from .common import require
from .text import translated

PASSWORD = re.compile(f'[{setup.ALPHABET}]{{4}}(?:-[{setup.ALPHABET}]{{4}}){{5}}')


def _original_codes(hashes):
    require(isinstance(hashes, (tuple, list)) and len(hashes) == 2
            and all(isinstance(item, str) and setup.ID.fullmatch(item) for item in hashes)
            and hashes[0][:5] != hashes[1][:5], 'Check both registered backup passwords.')
    return {item[:5] for item in hashes}


def generate_candidate(hashes):
    """For a new transaction only. The caller must retain this candidate across retries."""
    codes = _original_codes(hashes)
    while True:
        candidate = setup.generate()
        if setup.digest(candidate)[:5] not in codes:
            return candidate


def _validate(candidate, expected_digest):
    require(isinstance(candidate, str) and PASSWORD.fullmatch(candidate)
            and isinstance(expected_digest, str) and setup.ID.fullmatch(expected_digest)
            and hmac.compare_digest(setup.digest(candidate), expected_digest),
            'Resume with the same replacement backup password.')


def acknowledge(location, candidate, hashes, *, expected_digest, created=None):
    """Only S on the private file page authorizes the caller to record acknowledgment."""
    setup.require_terminal()
    _validate(candidate, expected_digest)
    require(expected_digest[:5] not in _original_codes(hashes), 'Use a new backup password check code.')
    require(location and str(location).isprintable(), 'Check the backup location.')
    server = re.sub('[^A-Za-z0-9_.-]', '_', socket.gethostname())
    code = setup.code(expected_digest[:5])
    filename = f'{server} backup password 1 ({code}).txt'
    created = created or date.today()
    display = False
    while True:
        if not display:
            ui.show('passwords.replace-start')
            answer = input('> ').strip().lower()
            display = not answer
        else:
            alternate = os.environ.get('TERM') != 'dumb'
            if alternate:
                print('\033[?1049h\033[2J\033[H', end='', flush=True)
            try:
                ui.show('passwords.file', number=2, index=1, filename=filename, code=code,
                        password=candidate, server=server, date=created, location=location)
                answer = input('> ').strip().lower()
            finally:
                if alternate:
                    print('\033[?1049l', end='', flush=True)
            if answer == 's':
                return True
            display = answer != 'b'
        if answer == 'q':
            return False


def deliver(binding, nonce, old_digest, candidate, *, expected_digest, commit=False, dc=None):
    """Call only under the operation lock, after the caller rechecks the transaction and enrollment."""
    _validate(candidate, expected_digest)
    require(isinstance(nonce, str) and re.fullmatch('[a-f0-9]{32}', nonce)
            and isinstance(old_digest, str) and setup.ID.fullmatch(old_digest)
            and old_digest[:5] != expected_digest[:5] and type(commit) is bool,
            'Check the original backup password transaction.')
    targets = binding['targets']
    require(binding['project'] and binding['project'] == os.environ.get('CHRONICLE_OPS_PROJECT')
            and len(targets) in (1, 2), 'Use the original project and password folders.')
    mounts: list[str] = []
    identities = set()
    for (folder, device, inode), target in zip(targets, ('/install-password', '/mirror-password')):
        path = Path(folder)
        info = path.lstat()
        require(path.is_absolute() and path.name == '.chronicle-passwords' and path.resolve(strict=True) == path
                and str(path).isprintable() and ':' not in str(path) and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.geteuid() and not info.st_mode & 0o077
                and (info.st_dev, info.st_ino) == (device, inode) and (device, inode) not in identities,
                'Check the original private server password folders.')
        identities.add((device, inode))
        mounts.extend(('-v', f'{path}:{target}:z'))
    action = '--commit-backup-password' if commit else '--stage-backup-password'
    # invoke adds the final newline and captures both output streams.
    try:
        setup.invoke('run', '--rm', '--no-deps', '-T', *mounts, 'secrets-init', action,
                     password=f'{nonce}\n{old_digest}\n{expected_digest}\n{candidate}', dc=dc)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError(translated(
            'Check the original password folders. Preserve all files and resume with the same replacement.',
            'Revisa las carpetas de contraseñas originales. Conserva todos los archivos y continúa con la misma contraseña nueva.'
        )) from None
