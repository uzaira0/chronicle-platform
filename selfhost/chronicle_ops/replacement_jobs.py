"""One-shot jobs for the locked, isolated project selected by the replacement handler."""
import json
import os
import re
from datetime import datetime

from . import backup_setup
from .common import require
from .database_identity import SYSTEM_ID, read_identity

_RUN = ('run', '--rm', '--no-deps', '-T')
_PYTHON = ('--entrypoint', 'python3', 'db-backup', '/restic_set.py')


def _identity(value):
    return isinstance(value, str) and re.fullmatch(SYSTEM_ID, value)


def _snapshot(value):
    return isinstance(value, str) and backup_setup.ID.fullmatch(value)


def _check_receipt(receipt, *, key_only=False):
    require(isinstance(receipt, dict) and _snapshot(receipt.get('manifest_id'))
            and _snapshot(receipt.get('repository_id')) and _identity(receipt.get('system_identifier'))
            and type(receipt.get('phone_coverage_published')) is bool,
            'Expected a verified scheduled backup.')
    require(key_only or receipt['phone_coverage_published'],
            'Expected a verified scheduled backup with published coverage.')


def status(state, system_id, database, *, key_only=False):
    """On source loss, pass None on the target before restore. Only the enrolled repository is read."""
    record, live = backup_setup.status(state, backup_setup.REPOSITORY, startup=True)
    receipt = live.get('receipt')
    _check_receipt(receipt, key_only=key_only)
    fields = ('repository_id', 'manifest_id', 'system_identifier', 'database', 'release', 'scheduled_at')
    require(set(receipt) == {*fields, 'phone_coverage_published'}
            and sorted(live.get('key_ids', [])) == sorted([record['key1_id'], record['key2_id']])
            and all(isinstance(receipt[k], str) and receipt[k] and receipt[k] == live.get(k) for k in fields)
            and receipt['database'] == database and (system_id is None or receipt['system_identifier'] == system_id)
            and receipt['release'] == os.environ.get('CHRONICLE_OPS_VERSION', receipt['release']),
            'The latest scheduled backup differs from the registered recovery set.')
    datetime.strptime(receipt['scheduled_at'], '%Y-%m-%d %H:%M:%S')
    return receipt


def _proof(raw, **expected):
    proof = json.loads(raw)
    require(isinstance(proof, dict) and all(type(proof.get(k)) is type(v) and proof[k] == v
                                            for k, v in expected.items()),
            'The backup service did not confirm the requested replacement operation.')
    return proof


def _job(command, *args):
    return backup_setup.invoke(*_RUN, *_PYTHON, command, *args, timeout=3600)


def consent_sync():
    _job('consent-sync')


def verify_saved_copy(receipt, password, *, live_consent, quarantine_pin=None):
    _check_receipt(receipt, key_only=quarantine_pin is not None)
    require(type(live_consent) is bool and isinstance(password, str)
            and re.fullmatch(rf'[{backup_setup.ALPHABET}]{{4}}(-[{backup_setup.ALPHABET}]{{4}}){{5}}', password),
            'Expected a saved backup password and the selected verification context.')
    if quarantine_pin is not None:
        require(not live_consent and _snapshot(quarantine_pin), 'Invalid offline consent pin.')
        raw = backup_setup.invoke(*_RUN, '-e', 'RESTIC_PASSWORD_FILE=/dev/stdin', *_PYTHON,
                                  'verify-prefix', receipt['manifest_id'], quarantine_pin, password=password, timeout=3600)
        return _proof(raw, repository_id=receipt['repository_id'], manifest_id=receipt['manifest_id'],
                      restored=True, continuity=False, live_consent=False, quarantine_pin=quarantine_pin)
    raw = backup_setup.invoke(*_RUN, '-e', 'RESTIC_PASSWORD_FILE=/dev/stdin', *_PYTHON,
                              'verify', receipt['manifest_id'], password=password, timeout=3600)
    return _proof(raw, repository_id=receipt['repository_id'], manifest_id=receipt['manifest_id'],
                  restored=True, continuity=True, live_consent=live_consent)


def _transfer(command, receipt, target_id, *args, key_only=False):
    _check_receipt(receipt, key_only=key_only)
    require(_identity(target_id) and target_id != receipt['system_identifier'],
            'Select a different replacement cluster.')
    return _job(command, receipt['manifest_id'], target_id, *args)


def seal_source(receipt, target_id):
    return _proof(_transfer('seal-source', receipt, target_id), manifest_id=receipt['manifest_id'],
                  system_identifier=receipt['system_identifier'], target=target_id, sealed=True, activated=False)


def recover_empty(receipt, target_id, *, planned, preview_oid=None, quarantine_pin=None):
    mode = 'planned' if planned else 'offline'
    if preview_oid is not None:
        require(re.fullmatch('[1-9][0-9]{0,9}', preview_oid), 'Invalid bootstrap OID.')
        result = _proof(_transfer('recover-empty', receipt, target_id, mode, 'preview', preview_oid,
                                  key_only=not planned),
                        manifest_id=receipt['manifest_id'], target=target_id, mode=mode)
        if 'quarantine_pin' in result:
            require(not planned and _snapshot(result['quarantine_pin']), 'Invalid offline consent pin.')
        else:
            _check_receipt(receipt)
        return result
    extra: tuple[str, ...] = ()
    if quarantine_pin is not None:
        require(not planned and _snapshot(quarantine_pin), 'Invalid offline consent pin.')
        extra = (quarantine_pin,)
    result = _proof(_transfer('recover-empty', receipt, target_id, mode, *extra, key_only=bool(extra)),
                    manifest_id=receipt['manifest_id'],
                    system_identifier=target_id, restored=True, activated=False, phone_coverage_published=False)
    require(result.get('quarantine_pin') == quarantine_pin and (not extra or
            (result.get('continuity') is False and result.get('live_consent') is False)), 'Unexpected consent status.')
    require(type(result.get('timeline')) is int and result['timeline'] > 0, 'Invalid recovery timeline.')
    return result


def replacement_record(state, target_id, source_manifest_id):
    require(_identity(target_id) and _snapshot(source_manifest_id), 'Invalid replacement request.')
    path = state / '.chronicle-consent' / f'replacement-{target_id}.json'
    record = json.loads(read_identity(path, limit=16384) or '{}')
    request = record.get('request') if isinstance(record, dict) else None
    require(isinstance(request, dict) and request.get('target') == target_id
            and request.get('manifest_id') == source_manifest_id
            and all(type(record.get(k)) is int and record[k] > 0 for k in ('oid', 'timeline'))
            and ('completed' not in record or _snapshot(record['completed'])),
            'Missing or changed replacement approval.')
    return record


def isolated_backup(state, system_id, database, *, previous=None, replacement=False):
    require(_identity(system_id) and (previous is None or _snapshot(previous)), 'Invalid backup selection.')
    # After a lost acknowledgement another scheduled save would supersede the only activatable set.
    record = replacement_record(state, system_id, previous) if replacement else {}
    if 'completed' not in record:
        backup_setup.invoke(*_RUN, '--entrypoint', '/bin/bash', 'db-backup', '/backup.sh', timeout=3600)
    receipt = status(state, system_id, database)
    require(receipt['manifest_id'] != previous, 'No new verified scheduled backup.')
    if replacement:
        completed = replacement_record(state, system_id, previous)
        require(completed == dict(record, completed=receipt['manifest_id']),
                'The latest backup differs from the approved first replacement set.')
    return receipt


def _planned_job(command, receipt, planned, **expected):
    require(planned is True, 'Source loss requires independent consent reconciliation. Keep the target isolated.')
    _check_receipt(receipt)
    manifest, target = receipt['manifest_id'], receipt['system_identifier']
    return _proof(_job(command, manifest, target), manifest_id=manifest, system_identifier=target, **expected)


def activate(receipt, *, planned):
    result = _planned_job('activate-replacement', receipt, planned, activated=True)
    _job('consent-ready')
    return result


def grant(receipt, oid, *, planned):
    require(type(oid) is int and oid > 0, 'Invalid replacement database OID.')
    result = _planned_job('grant-replacement', receipt, planned, database=receipt['database'], oid=oid,
                          role='chronicle_app', connect=True)
    require(type(result.get('timeline')) is int and result['timeline'] > 0, 'Invalid grant timeline.')
    return result
