"""Installed PG19 handoff. An unsealed recovery always stays offline."""
import json
import os
import re
from pathlib import Path

from . import ingress, backup_setup as setup, database_identity as db, replacement_jobs as jobs
from . import replacement_source as source, replacement_target as target
from .common import REPLACEMENT_JOURNAL as JOURNAL, holds_operation_lock, require
from .receipts import sync_directory, write_json

CHANGED = 'Replacement settings changed. Keep both installations offline and restore the original settings.'


def _verify(receipt, hashes, live, **selection):
    setup.require_terminal()
    for index, expected in enumerate(hashes, 1):
        jobs.verify_saved_copy(receipt, setup.supplied(index, expected), live_consent=live, **selection)


def _seal(state, tx, save, hashes):
    binding = tx['binding']
    project, system = binding['project'], binding['source']
    pin = tx['source_pin']
    args = state, project, system, pin['oid'], pin['keyring']
    if tx['phase'] == 'closing':
        source.prepare_source(*args, pin=pin['container'])
        jobs.consent_sync()
        receipt = jobs.isolated_backup(state, system, binding['database'])
        _verify(receipt, hashes, True)
        save('sealing', original=receipt)
    require(tx['phase'] in ('sealing', 'sealed'), CHANGED)
    source.prepare_source(*args, pin=pin['container'], allow_sealed=True)
    jobs.seal_source(tx['original'], binding['target'])
    require(source.prepare_source(*args, pin=pin['container'], allow_sealed=True), 'Source still enabled.')
    save('sealed')
    print('Keep this source offline. Sealed manifest', tx['original']['manifest_id'])


def _restore(state, tx, save, options, hashes):
    pin = tx['target_pin']
    system, database = pin['system_id'], tx['binding']['database']
    require(options.target == system and options.source != system, CHANGED)
    planned = options.action == 'restore'
    choice = dict(manifest=options.manifest, planned=planned)
    if tx['phase'] == 'prepared':
        target.confirm_target(state, pin)
        receipt = jobs.status(state, options.source, database, key_only=not planned)
        require(receipt['manifest_id'] == options.manifest, 'Expected the reviewed source backup.')
        try:
            preview = jobs.recover_empty(receipt, system, planned=planned, preview_oid=pin['bootstrap_oid'])
        except setup.ServerCopyUnverified:
            # Restoring a file after prepare invalidates its stamp. Retry only the read-only preview.
            setup.invoke('run', '--rm', '--no-deps', '-T', 'secrets-init', '--refresh-backup-password',
                         password=hashes[0])
            preview = jobs.recover_empty(receipt, system, planned=planned, preview_oid=pin['bootstrap_oid'])
        selection = {'quarantine_pin': preview['quarantine_pin']} if 'quarantine_pin' in preview else {}
        _verify(receipt, hashes, False, **selection)
        save('preserving', original=receipt, choice=choice, **selection)
    require(tx['choice'] == choice, 'Retry the same approved recovery mode and manifest.')
    if tx['phase'] == 'preserving':
        target.preserve_bootstrap(state, pin)
        save('recovering')
    if tx['phase'] == 'recovering':
        target.verify_target(state, pin)
        selection = {'quarantine_pin': tx['quarantine_pin']} if 'quarantine_pin' in tx else {}
        proof = jobs.recover_empty(tx['original'], system, planned=planned, **selection)
        record = jobs.replacement_record(state, system, options.manifest)
        require(record['timeline'] == proof['timeline'] and
                str(record['oid']) == target.verify_target(state, pin), CHANGED)
        if selection:
            require(not planned and record.get('quarantine_pin') == tx['quarantine_pin']
                    and record['origin_pin'] == tx['quarantine_pin'], CHANGED)
            # Keep the recovering phase. Retry must recheck the authority, inventory and grants.
            print('Quarantined offline. Newer consent events are missing from this copy. '
                  'Keep services stopped. No authority transfer, new backup or phone coverage.')
            return
        require('quarantine_pin' not in record, CHANGED)
        save('backing-up', oid=record['oid'], timeline=record['timeline'])

    def check_target():
        require(target.verify_target(state, pin) == str(tx['oid']), CHANGED)

    check_target()
    if tx['phase'] == 'backing-up':
        receipt = jobs.isolated_backup(state, system, database, previous=options.manifest, replacement=True)
        save('verified', replacement=receipt)
    if not planned:
        require(tx['phase'] == 'verified', CHANGED)
        print('Recovered offline. Source loss requires independent consent reconciliation. Do not start services.')
        return
    if tx['phase'] == 'verified':
        check_target()
        jobs.activate(tx['replacement'], planned=True)
        save('activated')
    require(tx['phase'] == 'activated', CHANGED)
    check_target()
    result = jobs.grant(tx['replacement'], tx['oid'], planned=True)
    require(result['timeline'] == tx['timeline'], CHANGED)
    check_target()
    if tx['owns_fence']:
        ingress.open_ingress(state)
    (state / JOURNAL).unlink()
    sync_directory((state / JOURNAL).parent)
    print('Recovered the approved database. Services remain stopped. Verify the installation before startup.')


def _release(config):
    root = Path.cwd().resolve()
    manifest, _ = db.read_manifest(root.parent / 'release-manifest.json', False, installed=True)
    services = config['services']
    backup = services['db-backup']
    require(services['postgres']['image'] == manifest['images']['postgres']
            and backup['image'] == manifest['images']['backup']
            and backup['environment']['RELEASE_VERSION'] == manifest['release_version'], CHANGED)
    return dict(path=str(root), version=manifest['release_version'], backup=backup['image'],
                postgres=services['postgres']['image'])


def run(options):
    state = Path(os.environ['CHRONICLE_OPS_STATE'])
    require(holds_operation_lock(state) and options.project == os.environ['CHRONICLE_OPS_PROJECT']
            and setup.fresh_restic_supported(), CHANGED)
    require(re.fullmatch(db.SYSTEM_ID, options.source) and (options.action == 'prepare' or
            (re.fullmatch(db.SYSTEM_ID, options.target) and options.target != options.source)), CHANGED)
    journal = state / JOURNAL
    contents = db.read_identity(journal, limit=65536)
    registration = db.read_identity(state / '.chronicle-passwords/setup.json', limit=16384)
    require(registration, 'Missing original backup registration.')
    saved = json.loads(registration)
    require(set(saved['entries']) == {setup.REPOSITORY} and len(set(saved['hashes'])) == 2
            and len(saved['hashes']) == 2, 'Expected one enrolled repository and two distinct keys.')
    config = db.config_json()
    binding = dict(project=options.project, source=options.source, database=target._database(config),
                   registration=setup.digest(registration), release=_release(config))
    if options.action == 'seal':
        binding['target'] = options.target
    tx = json.loads(contents) if contents is not None else dict(binding=binding)
    require(tx['binding'] == binding, CHANGED)

    def save(phase, **fields):
        tx.update(phase=phase, **fields)
        write_json(journal, tx)

    if contents is None:
        db.require_no_restore(state)
        tx['owns_fence'] = not os.path.lexists(ingress.fence_path(state))
        journal.parent.mkdir(mode=0o700, exist_ok=True)
        sync_directory(state)
        if options.action == 'seal':
            setup.require_terminal()
            container, oid, keyring = source.preflight_source(state, options.project, options.source)
            setup.require_fresh_registration()
            save('closing', source_pin=dict(container=container, oid=oid, keyring=keyring))
        else:
            require(options.action == 'prepare', 'Prepare an empty replacement first.')
            target.require_empty_target(state)
            save('preparing')
    fence = ingress.fence_path(state)
    require(not fence.is_symlink() and not fence.parent.is_symlink(), CHANGED)
    if tx['owns_fence']:
        ingress.close_ingress(state)
    require(fence.is_file(), 'Keep participant access closed during replacement.')
    if options.action == 'seal':
        _seal(state, tx, save, saved['hashes'])
    elif options.action == 'prepare':
        if tx['phase'] == 'preparing':
            save('prepared', target_pin=target.prepare_target(state, resume=contents is not None))
        require(tx['phase'] == 'prepared', CHANGED)
        target.confirm_target(state, tx['target_pin'])
        print('Empty replacement system ID', tx['target_pin']['system_id'])
    else:
        require(tx['phase'] != 'preparing', 'Finish preparing this target first.')
        setup.require_fresh_registration()
        _restore(state, tx, save, options, saved['hashes'])
    return 0
