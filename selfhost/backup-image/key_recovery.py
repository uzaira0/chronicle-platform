"""Internal coordinator through one verified password-1 consent successor, with all old keys intact."""

import os
import re
import stat

import consent_check as consent
import key_head
import key_transition
import key_retire


def initial_directory(directory):
    """An interrupted first atomic write may leave a private temp file, never a location intent."""
    for item in directory.iterdir():
        info = item.lstat()
        if (not re.fullmatch(r"\.recovery-request\.json-[a-z0-9_]{8}", item.name)
                or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            return False
    return True


def prove_successor(repo, source, old_setup, journal_dir, *, password2, candidate, mode="all", backup_fd=None):
    """Call again with identical inputs after interruption. No service startup, setup switch or retirement."""
    if mode not in ("all", "recover-required", "optional-only"):
        raise ValueError("unknown password transition mode")
    with key_head.locked(repo, source, old_setup, journal_dir, password2=password2, candidate=candidate,
                         recover_without_optional=mode == "recover-required", finish_optional=mode == "optional-only",
                         backup_fd=backup_fd) as change:
        directory = change.directory
        if any(directory.is_relative_to(member.path.parent) or member.path.is_relative_to(directory)
               for member in change.members.values()):
            raise ValueError("use a private transaction directory outside backup storage")
        # Freeze setup before writing any location intent. Never reconstruct it from partially changed keys.
        base = change._base()
        request = directory / "recovery-request.json"
        if key_head._read(request) is None and not initial_directory(directory):
            raise ValueError("expected an empty directory or the original recovery request")
        key_head._save(request, {"type": "chronicle-key1-request-v1", "transaction": base, "setup": old_setup})

        # Publication can already have changed the local pin. Only its exact resume logic can proceed.
        if key_head._read(change.intent) is not None:
            return change.publish_change()
        if os.path.lexists(change.committed) or os.path.lexists(change.pin.with_name("publishing.json")):
            raise ValueError("password recovery lacks its original publication intent")

        parent = key_head._read(change.parent)
        members = [change.members[path] for path in sorted(change.changing)]
        enrollment = change.proof_enrollment
        if parent is not None:
            # A prior add may have left three keys. Recheck the exact saved pin and required tip
            # rather than attempting an ordinary two-key enrollment check against that intermediate state.
            pin = key_head._read(change.pin)
            if not pin or key_head._sha(parent) != key_head._sha(dict(base, pin=pin)):
                raise ValueError("verified consent parent changed")
            history = consent.load_head(repo, pin["authority"], pin)
            change._history(pin, history)
            for path in change.members.keys() - change.changing:
                consent.check_member(change.members[path], old_setup["entries"])
            for member in members:
                entry = enrollment["entries"][str(member.path)]
                if not key_head._read(directory / (entry["repository_id"] + ".json")):
                    raise ValueError("missing original location intent")
        for member in members:
            key_transition.prepare_location(member, enrollment, directory, password2=password2, candidate=candidate)
        if parent is None:
            change.prepare_parent()
        for member in members:
            key_transition.prove_location(member, enrollment, directory, password2=password2, candidate=candidate)
        change.prepare_change()
        return change.publish_change()


def retire_successor(repo, source, old_setup, journal_dir, *, password2, candidate, proposed_enrollment,
                     approval, confirmed_saved, copies_verified, verified_locations, mode="all", backup_fd=None):
    """Finish only a switched setup. The caller verifies delivery, copies and new backups before every retry."""
    if mode not in ("all", "recover-required", "optional-only"):
        raise ValueError("unknown password transition mode")
    with key_head.locked(repo, source, old_setup, journal_dir, password2=password2, candidate=candidate,
                         recover_without_optional=mode == "recover-required", finish_optional=mode == "optional-only",
                         backup_fd=backup_fd) as change:
        base = change._base(mounted=proposed_enrollment)
        expected = {"type": "chronicle-key1-request-v1", "transaction": base, "setup": old_setup}
        request = key_head._read(change.directory / "recovery-request.json")
        if (key_head._sha(request) != key_head._sha(expected) or key_head._read(change.committed) != approval
                or verified_locations != change.changing or confirmed_saved is not True or copies_verified is not True):
            raise ValueError("verify the original request, saved file, server copies and all replacement backups")
        entries = proposed_enrollment["entries"]
        pin = key_head._read(change.pin)
        history = consent.load_head(repo, pin["authority"], pin)
        change._history(pin, history, membership=entries)
        for path in change.members.keys() - change.changing:
            consent.check_member(change.members[path], entries)
        for path in sorted(change.changing):
            key_retire.retire_location(change.members[path], change.proof_enrollment, change.directory,
                                       password2=password2, candidate=candidate, proposed_enrollment=proposed_enrollment,
                                       approval=approval, confirmed_saved=confirmed_saved, copies_verified=copies_verified,
                                       backup_verified=path in verified_locations)
        for member in change.members.values():
            consent.check_member(member, entries)
        return proposed_enrollment
