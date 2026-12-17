"""Internal, one-location retirement after independently approved key replacement.

The coordinator holds the operation, backup and consent locks. It supplies the
verified commit receipt and the three completed prerequisites for this transaction.
This helper never publishes consent, changes enrollment, or removes local files.
"""
import os
from pathlib import Path

import consent_check as consent
import key_head as head
import key_transition as keys
from chronicle_ops.common import require
from chronicle_ops.receipts import write_json


def _approved(directory, binding, old, proposed, approval):
    """Rebind the supplied approval to the current pin, switched setup and precise intent."""
    required = os.environ['RESTIC_REPOSITORY']
    optional = os.environ.get('CHRONICLE_OPTIONAL_REPOSITORY')
    here = binding['location']
    pin_path = consent.pin_path()
    parent = head._read(directory / 'consent-parent.json')
    current = head._read(pin_path)
    require(parent and current and not any(os.path.lexists(pin_path.with_name(name))
                                           for name in ('publishing.json', 'initializing.json', 'handoff.json')),
            'A verified consent successor is required before retirement.')
    previous, mode = parent['pin'], parent['mode']
    original, entries = old['entries'], proposed['entries']
    require(required in original and set(entries) == set(original) == set(old['locations'])
            and proposed == dict(old, hashes=[binding['candidate_sha256'], old['hashes'][1]], entries=entries)
            and head._sha(head._read(Path(os.environ['CHRONICLE_CONSENT_SETUP_FILE']))) == head._sha(proposed),
            'Finish the approved enrollment switch before retiring an old key.')
    others = set(original) - {required}
    pending = head._read(pin_path.with_name('slot1-optional.json'))
    prior, pending_hash = old, None
    if mode == 'all':
        require(pending is None and others == ({optional} if optional else set()), 'Expected all approved locations.')
        changed = set(original)
    elif mode == 'recover-required':
        require(not optional and len(others) == 1 and pending == dict(
            approval, type='chronicle-key1-optional-v1', nonce=directory.name, original=old,
            proposed_sha256=head._sha(proposed), path=next(iter(others)), source=parent['source']),
            'Preserve the original pending backup location.')
        changed = {required}
    elif mode == 'optional-only':
        prior = dict(proposed, entries={**original, required: entries[required]})
        require(others == {optional} and entries[required] != original[required]
                and pending and pending['type'] == 'chronicle-key1-optional-v1'
                and pending['path'] == optional and pending['original'] == old and pending['source'] == parent['source']
                and pending['nonce'] != directory.name and pending['proposed_sha256'] == head._sha(prior),
                'The pending backup location changed.')
        pending_hash = head._sha(pending)
        changed = {optional}
    else:
        raise ValueError('Unknown password replacement mode.')
    require(here in changed and all(entry == dict(original[path], key1_id=entry['key1_id'])
            and keys.ID.fullmatch(entry['key1_id']) and entry['key1_id'] != entry['key2_id']
            and (entry['key1_id'] != prior['entries'][path]['key1_id']) == (path in changed)
            for path, entry in entries.items()), 'Only the approved password 1 entry may change.')
    intent = head._intent(directory.name, mode, previous, prior, proposed, pending_hash)
    require(parent['type'] == 'chronicle-key1-parent-v1' and parent['nonce'] == directory.name
            and parent['original_sha256'] == head._sha(prior) and parent['optional_sha256'] == pending_hash
            and parent['candidate_sha256'] == binding['candidate_sha256']
            and previous['authority']['required'] == required and previous['authority']['membership'] == prior['entries']
            and intent == head._read(directory / 'consent-change.json')
            and current['snapshot'] != previous['snapshot']
            and current == dict(previous, authority=dict(previous['authority'], membership=entries),
                                snapshot=current['snapshot'], digest=current['digest'])
            and approval == head._read(directory / 'consent-committed.json')
            and approval == {'intent_sha256': consent.digest(intent), 'snapshot': current['snapshot'],
                             'digest': current['digest']}
            and all(keys.ID.fullmatch(value) for value in approval.values()),
            'The consent approval does not match the committed password change.')
    return entries[here]


def _journal(path, binding, entry):
    saved = head._read(path)
    require(saved and saved.get('phase') in ('installed', 'retiring', 'retired')
            and keys.NONCE.fullmatch(saved.get('label', ''))
            and saved == dict(binding, proposed=entry, label=saved['label'], phase=saved['phase']),
            'Resume the exact installed password transition.')
    return saved


def _still_present(repo, lock, journal, password2, candidate):
    """Require exactly the authorized three keys, or the two survivors of an attempted retirement."""
    old, new = journal['original'], journal['proposed']
    pair = {new['key1_id'], old['key2_id']}
    seen = None
    for password, key in ((password2, old['key2_id']), (candidate, new['key1_id'])):
        rows = keys._keys(repo, lock, old, password, key)
        ids = set(rows)
        require(seen is None or ids == seen, 'The key list changed between password checks.')
        if ids == pair:
            require(journal['phase'] in ('retiring', 'retired')
                    and rows[new['key1_id']]['userName'] == 'chronicle-' + journal['label']
                    and rows[new['key1_id']]['hostName'] == 'chronicle',
                    'The old key disappeared before retirement was authorized.')
        else:
            require(journal['phase'] != 'retired' and keys._successor(rows, old, journal) == new,
                    'The expected replacement key is missing or the retired key reappeared.')
        seen = ids
    return old['key1_id'] in seen


def retire_location(repo, original_enrollment, journal_dir, *, password2, candidate, proposed_enrollment,
                    approval, confirmed_saved, copies_verified, backup_verified):
    """Remove only the original key 1 using the new key. Re-prove both survivors on every retry."""
    require(confirmed_saved is True and copies_verified is True and backup_verified is True,
            'Confirm file delivery, every server copy and the required backup proofs first.')
    directory = Path(journal_dir)
    binding = keys._binding(repo, original_enrollment, directory, password2, candidate)
    old = binding['original']
    path = directory / (old['repository_id'] + '.json')

    def recheck():
        entry = _approved(directory, binding, original_enrollment, proposed_enrollment, approval)
        return _journal(path, binding, entry)

    with keys._locked(repo) as lock:
        journal = recheck()
        present = _still_present(repo, lock, journal, password2, candidate)
        require(recheck() == journal, 'The approved transition changed during verification.')
        if present:
            if journal['phase'] == 'installed':
                journal = dict(journal, phase='retiring')
                write_json(path, journal)
            require(recheck() == journal, 'The retirement intent changed.')
            keys._run(repo, lock, candidate, journal['proposed']['key1_id'], 'key', 'remove', old['key1_id'])
            require(not _still_present(repo, lock, journal, password2, candidate),
                    'The previous password 1 key is still present.')
        if journal['phase'] != 'retired':
            require(recheck() == journal, 'The approval changed during retirement.')
            journal = dict(journal, phase='retired')
            write_json(path, journal)
        require(recheck() == journal, 'The retirement receipt changed.')
        return journal['proposed']
