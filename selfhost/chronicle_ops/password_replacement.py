"""All-location password 1 replacement. Caller owns the service fence and operation lock."""
import json
import os
import re
import secrets
import stat
from datetime import date
from pathlib import Path

from . import backup_setup as setup
from . import password_delivery as delivery
from .common import require
from .database_identity import PASSWORD_REPAIR, PASSWORD_REPLACEMENT, read_identity
from .envfile import read_env
from .receipts import json_text, sync_directory, write_json

JOURNAL = PASSWORD_REPLACEMENT
PRIVATE = '.chronicle-password-replacement'
RESUME = 'Keep the original password files and resume the same replacement on the original server and disks.'


def _proposal(tx):
    old, proposed, approval = tx['original_setup'], tx['proposed_setup'], tx['approval']
    entries = proposed['entries']
    require(isinstance(approval, dict) and set(approval) == {'intent_sha256', 'snapshot', 'digest'}
            and all(isinstance(v, str) and setup.ID.fullmatch(v) for v in approval.values())
            and proposed == {**old, 'hashes': [tx['candidate_sha256'], old['hashes'][1]], 'entries': entries}
            and set(entries) == set(old['entries']), RESUME)
    for path, original in old['entries'].items():
        key = entries[path]['key1_id']
        require(isinstance(key, str) and setup.ID.fullmatch(key) and key not in original.values()
                and entries[path] == {**original, 'key1_id': key}, RESUME)


def _validate(tx):
    phase = tx['phase']
    fields = {'phase', 'binding', 'original_setup', 'nonce', 'created', 'confirmed_saved'}
    require(phase in ('creating', 'staging', 'preparing', 'prepared', 'retiring', 'complete')
            and tx['confirmed_saved'] is (phase not in ('creating', 'staging'))
            and re.fullmatch('[0-9a-f]{32}', tx['nonce'])
            and tx['binding']['registration'] == setup.digest(json_text(tx['original_setup']).strip()), RESUME)
    if phase != 'creating':
        fields.add('candidate_sha256')
        require(setup.ID.fullmatch(tx['candidate_sha256'])
                and tx['candidate_sha256'][:5] not in {h[:5] for h in tx['original_setup']['hashes']}, RESUME)
    if phase in ('prepared', 'retiring', 'complete'):
        fields.update(('proposed_setup', 'approval'))
        _proposal(tx)
    require(set(tx) == fields, RESUME)


def _check(state, settings, tx):
    """Bind every retry to the same directories, project, system, registration and consent successor."""
    _validate(tx)
    require(not os.path.lexists(state / PASSWORD_REPAIR) and read_env('.env') == settings
            and read_identity(state / JOURNAL, limit=65536) == json_text(tx).strip(), RESUME)
    binding, _, _, empty = setup.recovery_plan(state, settings, replacing=True)
    raw = read_identity(state / '.chronicle-passwords/setup.json', limit=16384)
    require(not empty and raw and binding['registration'] == setup.digest(raw)
            and {**tx['binding'], 'registration': binding['registration']} == binding, RESUME)
    if tx['phase'] not in ('creating', 'complete'):
        _candidate(state / PRIVATE / tx['nonce'], tx)
    current = json.loads(raw)
    if 'proposed_setup' not in tx:
        require(current == tx['original_setup'], RESUME)
    else:
        require(current == tx['proposed_setup'] or (tx['phase'] == 'prepared' and current == tx['original_setup']), RESUME)
        pin = json.loads(read_identity(state / '.chronicle-consent/head.json', limit=16384) or '{}')
        authority = pin.get('authority', {})
        require(authority.get('system_identifier') == binding['system'] and authority.get('required') == setup.REPOSITORY
                and authority.get('membership') == tx['proposed_setup']['entries']
                and all(pin.get(k) == tx['approval'][k] for k in ('digest', 'snapshot')), RESUME)
    return current


def _create_candidate(path, hashes):
    # Only the creating phase can reach here. No candidate has been staged or displayed.
    # Keep even an interrupted write under the journal's name, never a random temporary name.
    if os.path.lexists(path):
        value = read_identity(path, limit=29)
        info = path.lstat()
        sample = '0000-0000-0000-0000-0000-0000'
        require(stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == len(value)
                and delivery.PASSWORD.fullmatch(value + sample[len(value):]), RESUME)
        if len(value) == 29:
            # A prior process may have stopped between write and fsync.
            fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                require(os.path.samestat(info, os.fstat(fd)), RESUME)
                os.fsync(fd)
            finally:
                os.close(fd)
            sync_directory(path.parent)
            return value
        # A short write contains only a prefix of an unissued candidate.
        path.unlink()
    value = delivery.generate_candidate(hashes)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        require(os.write(fd, value.encode('ascii')) == 29, RESUME)
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_directory(path.parent)
    return value


def _candidate(path, tx):
    require(stat.S_IMODE(path.lstat().st_mode) == 0o600, RESUME)
    candidate = read_identity(path, limit=29)
    require(candidate and delivery.PASSWORD.fullmatch(candidate)
            and secrets.compare_digest(setup.digest(candidate), tx['candidate_sha256']), RESUME)
    return candidate


def _copies(tx):
    # The Docker operator may not have host sudo. Recheck the root helper's exact source stamps.
    result = setup.invoke('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python3', 'db-backup',
                          '/restic_set.py', 'verify-password-copies', password=tx['candidate_sha256'])
    require(result.strip() == 'verified', RESUME)


def replace_password(state, settings, job):
    """Return False on Q. Leave every interrupted transition fenced and resumable."""
    setup.require_terminal()
    require(not os.path.lexists(state / PASSWORD_REPAIR) and read_env('.env') == settings, RESUME)
    journal = state / JOURNAL
    registration = journal.with_name('setup.json')
    pending = read_identity(journal, limit=65536)
    if pending is None:
        binding, _, _, empty = setup.recovery_plan(state, settings)
        raw = read_identity(registration, limit=16384)
        require(not empty and raw and binding['registration'] == setup.digest(raw), RESUME)
        tx = {'phase': 'creating', 'binding': binding, 'original_setup': json.loads(raw),
              'nonce': secrets.token_hex(16), 'created': date.today().isoformat(), 'confirmed_saved': False}
        _validate(tx)
    else:
        tx = json.loads(pending)
        _check(state, settings, tx)

    old = tx['original_setup']
    hashes = old['hashes']
    password2 = setup.supplied(2, hashes[1])
    directory = state / PRIVATE
    if pending is None:
        directory.mkdir(mode=0o700, exist_ok=True)
        sync_directory(state)
    info = directory.lstat()
    require(directory.resolve(strict=True) == directory and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700, RESUME)
    private = directory / tx['nonce']
    if pending is None:
        require(not os.path.lexists(private) and not os.path.lexists(journal), RESUME)
        write_json(journal, tx)
    _check(state, settings, tx)

    if tx['phase'] == 'creating':
        candidate = _create_candidate(private, hashes)
        tx.update(phase='staging', candidate_sha256=setup.digest(candidate))
        _validate(tx)
        write_json(journal, tx)
    if tx['phase'] != 'complete':
        candidate = _candidate(private, tx)
        handoff = (tx['binding'], tx['nonce'], hashes[0], candidate)
        expected = tx['candidate_sha256']
    if tx['phase'] == 'staging':
        _check(state, settings, tx)
        delivery.deliver(*handoff, expected_digest=expected)
        location = ', '.join(str(Path(root) / 'restic') for root in old['locations'].values())
        if delivery.acknowledge(location, candidate, hashes, expected_digest=expected,
                                created=date.fromisoformat(tx['created'])) is not True:
            return False
        _check(state, settings, tx)
        tx.update(phase='preparing', confirmed_saved=True)
        write_json(journal, tx)
    if tx['phase'] == 'preparing':
        _check(state, settings, tx)
        proposed, approval = job('prepare', tx['nonce'], old, password2, candidate)
        _check(state, settings, tx)
        tx.update(phase='prepared', proposed_setup=proposed, approval=approval)
        _validate(tx)
        write_json(journal, tx)
    if tx['phase'] == 'prepared':
        if _check(state, settings, tx) == old:
            write_json(registration, tx['proposed_setup'])
        require(_check(state, settings, tx) == tx['proposed_setup'], RESUME)
        delivery.deliver(*handoff, expected_digest=expected, commit=True)
        _copies(tx)
        _check(state, settings, tx)
        tx.update(phase='retiring')
        write_json(journal, tx)
    elif tx['phase'] == 'retiring':
        # A restarted engine may have discarded its credential cache.
        _check(state, settings, tx)
        delivery.deliver(*handoff, expected_digest=expected, commit=True)
    if tx['phase'] == 'retiring':
        _check(state, settings, tx)
        _copies(tx)
        proposed, approval = job('retire', tx['nonce'], old, password2, candidate)
        require((proposed, approval) == (tx['proposed_setup'], tx['approval']), RESUME)
        _check(state, settings, tx)
    if tx['phase'] == 'complete':
        # A restart after removing the staged file may have lost the service cache.
        setup.invoke('run', '--rm', '--no-deps', '-T', 'secrets-init', '--refresh-backup-password',
                     password=tx['candidate_sha256'])
    for repo, entry in tx['proposed_setup']['entries'].items():
        setup.recovery_location(repo, entry)
    _copies(tx)
    _check(state, settings, tx)
    if tx['phase'] == 'retiring':
        tx.update(phase='complete')
        write_json(journal, tx)
    _check(state, settings, tx)
    if os.path.lexists(private):
        _candidate(private, tx)
        private.unlink()
    sync_directory(directory)
    journal.unlink()
    sync_directory(journal.parent)
    return True
