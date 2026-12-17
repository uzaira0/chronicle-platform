"""Private proof of encrypted password-1 backups. Never publish scheduled coverage or retire keys."""

import hashlib
import hmac
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import consent_check as consent
import key_head as head
import key_retire
import key_transition as keys
import restic_set as backup
import selfcheck
from chronicle_ops.database_identity import read_identity


@contextmanager
def _location(member):
    # This is a dedicated backup job. Never let a trial snapshot create a startup health marker.
    old = {key: os.environ.get(key) for key in ("BACKUP_DIR", "BACKUP_ON_START")}
    try:
        os.environ.update(BACKUP_DIR=str(member.path.parent), BACKUP_ON_START="FALSE")
        selfcheck.prepare_backup()
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _credential(change):
    path = Path(os.environ["RESTIC_PASSWORD_FILE"])
    if (not path.is_absolute() or path.resolve(strict=True) != path or path.is_relative_to(change.directory)
            or any(path.is_relative_to(member.path.parent) for member in change.members.values())
            or path.stat().st_size != 29 or not hmac.compare_digest(read_identity(path, limit=29) or "", change.candidate)):
        raise ValueError("expected the staged candidate in a private job credential file")
    info = path.stat()
    return path, info.st_dev, info.st_ino, info.st_ctime_ns


def _opened(member, entry):
    # Every component writer, stream reader and pg_restore uses this same password-file route.
    member.primary_key_hint = backup.snapshot_id(entry["key1_id"])
    config = json.loads(member.run("cat", "config"))
    if (config["id"] != entry["repository_id"] or member.identity() != entry["repository_id"]
            or [row["id"] for row in member.keys() if row["current"] is True] != [entry["key1_id"]]):
        raise ValueError("candidate did not open the approved repository key")


def _approved(change, proposed, approval, *, retiring):
    """Read-only proof. No consent publication and no ordinary three-key membership exception."""
    base = change._base(mounted=proposed if retiring else change.old)
    request = {"type": "chronicle-key1-request-v1", "transaction": base, "setup": change.old}
    pin = head._read(change.pin)
    if (not pin or os.path.lexists(change.pin.with_name("publishing.json"))
            or head._sha(head._read(change.directory / "recovery-request.json")) != head._sha(request)
            or head._sha(head._read(change.committed)) != head._sha(approval)):
        raise ValueError("expected the original operation and completed consent successor")
    for path, member in change.members.items():
        _opened(member, proposed["entries"][path])
    if retiring:
        for path, member in change.members.items():
            if path not in change.changing:
                consent.check_member(member, proposed["entries"])
                continue
            binding = keys._binding(member, change.proof_enrollment, change.directory, change.password2, change.candidate)
            entry = key_retire._approved(change.directory, binding, change.proof_enrollment, proposed, approval)
            location = change.directory / (entry["repository_id"] + ".json")
            with keys._locked(member) as lock:
                journal = key_retire._journal(location, binding, entry)
                key_retire._still_present(member, lock, journal, change.password2, change.candidate)
        previous = head._read(change.parent)["pin"]
    else:
        previous, expected, intent = change._proposal()
        if (head._sha(proposed) != head._sha(expected) or head._sha(head._read(change.intent)) != head._sha(intent)
                or approval != {"intent_sha256": consent.digest(intent), "snapshot": pin["snapshot"], "digest": pin["digest"]}):
            raise ValueError("wrong proposed enrollment or successor")
        if change.mode == "recover-required":
            optional, = change.old["entries"].keys() - change.members.keys()
            pending = dict(approval, type="chronicle-key1-optional-v1", nonce=change.directory.name,
                           original=change.old, proposed_sha256=head._sha(proposed), path=optional, source=change.source)
            if head._sha(head._read(change.pending)) != head._sha(pending):
                raise ValueError("pending optional record changed")
    history = consent.load_head(change.repo, pin["authority"], pin)
    change._history(pin, history, membership=proposed["entries"])
    original = json.loads(change.repo.run("dump", backup.snapshot_id(previous["snapshot"]), "/current-consent"))
    if (head._parents(change.repo).get(pin["snapshot"]) != previous["snapshot"]
            or consent.digest(original) != previous["digest"] or original["authority"] != previous["authority"]
            or consent.digest(dict(original, authority=head._binding(original, proposed))) != pin["digest"]):
        raise ValueError("consent is not the exact approved successor")
    return history


def _restore(change, member, manifest, history):
    source = change.source
    database = source["database"]
    checkpoint = manifest["consent"]
    if (any(manifest[k] != v for k, v in source.items()) or manifest["schema_rank"] != "pg19-1"
            or manifest["release"] != os.environ["RELEASE_VERSION"] or checkpoint["missing"]
            or checkpoint["cursor"] != [history["chain"], *history["head"]]):
        raise ValueError("expected this fresh source and exact current consent cursor")
    consent.validate_history(change.repo, checkpoint["cursor"], history)
    with backup.verified_scratch(member, database, manifest) as (guard, fingerprints):
        # The ordinary verifier must still reject the extra key. Compare the restored
        # checkpoint and the full durable event set against the independently pinned head.
        if ("public.consent_recovery_outbox" not in fingerprints
                or consent.capture(selfcheck.SCRATCH, guard, fingerprints) != checkpoint):
            raise ValueError("restored consent state changed")
        events = selfcheck.psql(selfcheck.SCRATCH, guard + f"""
            SELECT CASE WHEN durable_at IS NULL THEN 'pending'
                        ELSE encode(sha256(convert_to({consent.EVENT}, 'UTF8')), 'hex') END
            FROM public.consent_recovery_outbox
        """)
        if sorted(events.splitlines()) != sorted(hashlib.sha256(row[2].encode()).hexdigest() for row in history["records"]):
            raise ValueError("restored outbox differs from approved history")
    key = selfcheck.psql(database, backup.guard_sql(source["system_identifier"]) + """
        SELECT encode(sha256(pg_catalog.pg_read_binary_file(
            '/var/lib/postgresql/tde-keyring/chronicle-keyring.per')), 'hex')
    """)
    if key != manifest["components"][-1]["sha256"] or not backup.matches_live_consent(database, manifest):
        raise ValueError("live keyring or consent changed during trial backup")


def _proof(change, member, entry, history, approval, confirm, stamp, *, retiring):
    directory = change.directory
    proof = {"type": "chronicle-key1-backup-v1", "nonce": directory.name, "approval": approval,
             "location": str(member.path), "repository_id": entry["repository_id"], "key1_id": entry["key1_id"]}
    marker = head._sha(proof)
    path = directory / ("backup-" + entry["repository_id"] + ".json")
    saved = head._read(path)
    if saved is None and retiring:
        raise ValueError("missing original backup proof before retirement")
    previous = member.status()
    if previous["manifest_id"] and (previous["database"] != change.source["database"]
                                    or previous["system_identifier"] != change.source["system_identifier"]):
        raise ValueError("repository belongs to a different study or cluster")
    # PRE_ROTATION is already readable by verify, retained with its components, and never
    # selected as a scheduled set. A lost reply after save must not mint another manifest.
    snapshots = member.snapshots()
    locator = backup.snapshot_id(saved["manifest_id"]) if saved else None
    if locator is None:
        for row in snapshots:
            if row.get("tags") == [backup.PRE_ROTATION] and row.get("paths") == ["/" + backup.MANIFEST]:
                other = backup.snapshot_id(row["id"])
                if member.load(other).get("password1_proof_sha256") == marker:
                    if locator:
                        raise ValueError("ambiguous trial backup manifests")
                    locator = other
    if locator:
        manifest = member.load(locator)
        if manifest.get("password1_proof_sha256") != marker:
            raise ValueError("different password backup transaction")
        member.check_dependencies(snapshots, locator, manifest, backup.PRE_ROTATION)
    else:
        # Do not reuse any previous dump, even a closed partition from a verified daily set.
        scheduled_at = datetime.now(backup.UTC).strftime("%Y-%m-%d %H:%M:%S")
        manifest = backup.capture(member, change.source["database"], scheduled_at, {})
        manifest["password1_proof_sha256"] = marker
    _restore(change, member, manifest, history)
    confirm()
    if stamp != _credential(change):
        raise ValueError("candidate credential changed during backup")
    _opened(member, entry)
    if locator is None:
        locator = member.save(manifest, backup.PRE_ROTATION)
    # Save already reads back every new manifest. Also bind the readback when resuming.
    if consent.digest(member.load(locator)) != consent.digest(manifest):
        raise ValueError("trial manifest changed")
    receipt = dict(proof, manifest_id=locator, manifest_sha256=consent.digest(manifest))
    if saved is not None and head._sha(saved) != head._sha(receipt):
        raise ValueError("trial backup proof changed")
    confirm()
    if saved is None:
        head._save(path, receipt)


def _run(repo, source, old_setup, journal_dir, *, password2, candidate, proposed_enrollment,
         approval, mode, backup_fd, retiring):
    if mode not in ("all", "recover-required", "optional-only"):
        raise ValueError("unknown password transition mode")
    database = source["database"]
    with head.locked(repo, source, old_setup, journal_dir, password2=password2, candidate=candidate,
                     recover_without_optional=mode == "recover-required", finish_optional=mode == "optional-only",
                     backup_fd=backup_fd) as change:
        stamp = _credential(change)
        history = _approved(change, proposed_enrollment, approval, retiring=retiring)
        if backup.consent_source(database) != source:
            raise ValueError("wrong trial backup source")
        with backup.backup_maintenance_lock(database) as confirm:
            if backup.checked_catalog(database, backup.guard_sql(source["system_identifier"])) != "pg19-1":
                raise ValueError("expected a fresh PG19 study")
            for path in sorted(change.changing):
                member = change.members[path]
                with _location(member):
                    confirm()
                    _proof(change, member, proposed_enrollment["entries"][path], history, approval, confirm, stamp,
                           retiring=retiring)
            _approved(change, proposed_enrollment, approval, retiring=retiring)
            if stamp != _credential(change) or backup.consent_source(database) != source:
                raise ValueError("trial credentials or lineage changed")
            confirm()
        return set(change.changing)


def prove_backups(repo, source, old_setup, journal_dir, *, password2, candidate,
                  proposed_enrollment, approval, mode="all", backup_fd=None):
    """Before setup switches, capture or resume the exact backup at each changed location."""
    return _run(repo, source, old_setup, journal_dir, password2=password2, candidate=candidate,
                proposed_enrollment=proposed_enrollment, approval=approval, mode=mode, backup_fd=backup_fd,
                retiring=False)


def verify_backups(repo, source, old_setup, journal_dir, *, password2, candidate,
                   proposed_enrollment, approval, mode="all", backup_fd=None):
    """After setup switches, re-read and restore every original proof on each retirement attempt."""
    return _run(repo, source, old_setup, journal_dir, password2=password2, candidate=candidate,
                proposed_enrollment=proposed_enrollment, approval=approval, mode=mode, backup_fd=backup_fd,
                retiring=True)
