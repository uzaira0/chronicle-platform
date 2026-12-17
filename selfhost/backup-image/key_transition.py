"""Internal Restic proof for a staged password-1 replacement. Never activates a key.

The coordinator holds the installation and backup locks, authenticates the original
enrollment and stages the same new password privately for all locations and retries.
This module leaves setup, old keys, server copies and consent history untouched.
"""
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path

from chronicle_ops.backup_setup import ALPHABET, ID, digest
from chronicle_ops.common import require
from chronicle_ops.database_identity import read_identity
from chronicle_ops.receipts import json_text, write_json

PASSWORD = re.compile(f'[{ALPHABET}]{{4}}(?:-[{ALPHABET}]{{4}}){{5}}')
NONCE = re.compile('[0-9a-f]{32}')
ENTRY = {'repository_id', 'key1_id', 'key2_id'}


def _binding(repo, enrollment, directory, password2, candidate):
    require(directory.is_absolute() and directory.resolve(strict=True) == directory
            and NONCE.fullmatch(directory.name) and directory.is_dir()
            and directory.stat().st_uid == os.geteuid() and stat.S_IMODE(directory.stat().st_mode) == 0o700
            and repo.path.resolve(strict=True) == repo.path
            and not directory.is_relative_to(repo.path) and not repo.path.is_relative_to(directory),
            'Use an independent private transaction directory and the registered repository.')
    entries, hashes = enrollment['entries'], enrollment['hashes']
    require(isinstance(entries, dict) and 1 <= len(entries) <= 2 and str(repo.path) in entries
            and all(set(entry) == ENTRY and all(ID.fullmatch(entry[k]) for k in ENTRY)
                    and entry['key1_id'] != entry['key2_id'] for entry in entries.values())
            and len({entry['repository_id'] for entry in entries.values()}) == len(entries)
            and isinstance(hashes, list) and len(hashes) == 2 and all(ID.fullmatch(h) for h in hashes)
            and hashes[0][:5] != hashes[1][:5], 'Invalid original enrollment.')
    require(PASSWORD.fullmatch(password2) and hmac.compare_digest(digest(password2), hashes[1]),
            'Use the original saved backup password 2.')
    require(PASSWORD.fullmatch(candidate) and digest(candidate)[:5] not in {h[:5] for h in hashes},
            'Use an independent replacement with a new check code.')
    return {'version': 1, 'nonce': directory.name, 'location': str(repo.path), 'original': dict(entries[str(repo.path)]),
                'enrollment_sha256': hashlib.sha256(json_text(enrollment).encode()).hexdigest(),
                'candidate_sha256': digest(candidate)}


@contextmanager
def _locked(repo):
    # Keep the lock through an orphaned key-add process. A retry must see the final key list.
    descriptor = os.open(repo.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield descriptor
    finally:
        os.close(descriptor)


def _run(repo, lock, password, hint, *args, extra_fds=()):
    require(os.path.samestat(os.fstat(lock), repo.path.lstat()), 'The repository directory changed.')
    command = repo.command('--key-hint', hint, *args, password='/dev/stdin')
    # Leave inherited Restic credentials, cache and debugging options out of this process.
    env = {key: os.environ[key] for key in ('PATH', 'TMPDIR', 'TZ', 'LANG') if key in os.environ}
    result = subprocess.run(command, input=(password + '\n').encode('ascii'), env=env, capture_output=True,
                            pass_fds=(*repo._consent_fds, lock, *extra_fds), timeout=120, check=False)
    require(not result.returncode, 'Restic could not complete the registered key check. Keep the original journal.')
    return result.stdout


def _keys(repo, lock, original, password, key):
    # The hint sets search order only. Require both a fresh config read and the actual opening key.
    config = json.loads(_run(repo, lock, password, key, 'cat', 'config'))
    require(config['id'] == original['repository_id'], 'The registered repository changed.')
    rows = json.loads(_run(repo, lock, password, key, 'key', 'list', '--json'))
    require(isinstance(rows, list) and len(rows) in (2, 3)
            and all(ID.fullmatch(row['id']) and type(row['current']) is bool for row in rows)
            and len({row['id'] for row in rows}) == len(rows)
            and [row['id'] for row in rows if row['current']] == [key],
            'Restic opened an unexpected key or the enrolled key list changed.')
    return {row['id']: row for row in rows}


def _successor(keys, original, journal):
    pair = {original['key1_id'], original['key2_id']}
    require(pair <= keys.keys(), 'An original enrolled key is missing.')
    extra = keys.keys() - pair
    if not extra:
        require(not journal or journal['phase'] == 'prepared', 'The journaled replacement is missing.')
        return None
    new_id, = extra
    # Only a previously durable intent can claim a key after an interrupted add.
    require(journal and keys[new_id]['userName'] == 'chronicle-' + journal['label']
            and keys[new_id]['hostName'] == 'chronicle', 'An unregistered key is present.')
    proposed = dict(original, key1_id=new_id)
    require(journal['phase'] == 'prepared' or journal['proposed'] == proposed,
            'The journaled replacement changed.')
    return proposed


def _add(repo, lock, password2, candidate, journal):
    # The two password streams are distinct. Neither secret enters a file, argv or the environment.
    reader, writer = os.pipe()
    try:
        with os.fdopen(writer, 'wb') as stream:
            stream.write((candidate + '\n').encode('ascii'))
        _run(repo, lock, password2, journal['original']['key2_id'], 'key', 'add',
             '--host', 'chronicle', '--user', 'chronicle-' + journal['label'],
             '--new-password-file', f'/dev/fd/{reader}', extra_fds=(reader,))
    finally:
        os.close(reader)


def _read_journal(path, binding):
    raw = read_identity(path, limit=16384)
    if raw is None:
        return None
    saved = json.loads(raw)
    require(isinstance(saved, dict) and NONCE.fullmatch(saved.get('label', ''))
            and saved.get('phase') in ('prepared', 'installed'), 'Invalid key transition journal.')
    expected = dict(binding, label=saved['label'], phase=saved['phase'])
    if saved['phase'] == 'installed':
        proposed = saved.get('proposed')
        require(isinstance(proposed, dict) and ID.fullmatch(proposed.get('key1_id', ''))
                and proposed == dict(binding['original'], key1_id=proposed['key1_id'])
                and proposed['key1_id'] not in binding['original'].values(), 'Invalid installed key receipt.')
        expected['proposed'] = proposed
    require(raw == json_text(expected).strip(), 'Resume with the same transaction, enrollment and candidate.')
    return expected


def _location(action, repo, enrollment, journal_dir, password2, candidate):
    directory = Path(journal_dir)
    binding = _binding(repo, enrollment, directory, password2, candidate)
    original = binding['original']
    path = directory / (original['repository_id'] + '.json')
    with _locked(repo) as lock:
        journal = _read_journal(path, binding)
        require(journal or action == 'prepare', 'Prepare this location before adding a key.')
        require(action != 'verify' or journal['phase'] == 'installed', 'No installed key receipt.')
        keys = _keys(repo, lock, original, password2, original['key2_id'])
        proposed = _successor(keys, original, journal)
        if journal is None:
            journal = dict(binding, label=secrets.token_hex(16), phase='prepared')
            write_json(path, journal)
        elif action == 'prove' and proposed is None:
            _add(repo, lock, password2, candidate, journal)
            keys = _keys(repo, lock, original, password2, original['key2_id'])
            proposed = _successor(keys, original, journal)
        if proposed:
            candidate_keys = _keys(repo, lock, original, candidate, proposed['key1_id'])
            require(_successor(candidate_keys, original, journal) == proposed,
                    'The new password did not open the exact replacement key.')
        if action != 'prepare':
            require(proposed, 'The replacement was not installed.')
            if journal['phase'] == 'prepared':
                journal = dict(journal, phase='installed', proposed=proposed)
                write_json(path, journal)
        require(_read_journal(path, binding) == journal, 'The key transition journal changed.')
        return journal if action == 'prepare' else proposed


def prepare_location(repo, enrollment, journal_dir, *, password2, candidate):
    """Confirm slot 2 and persist the intent before any addition. Idempotent on retry."""
    return _location('prepare', repo, enrollment, journal_dir, password2, candidate)


def prove_location(repo, enrollment, journal_dir, *, password2, candidate):
    """Add once, prove the retained slot 2 and exact new slot 1, then return proposed membership."""
    return _location('prove', repo, enrollment, journal_dir, password2, candidate)


def verify_location(repo, enrollment, journal_dir, *, password2, candidate):
    """Read-only reproof of the installed three-key state. Never add a missing key."""
    return _location('verify', repo, enrollment, journal_dir, password2, candidate)
