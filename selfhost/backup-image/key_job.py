"""Offline, all-location password 1 job. Only the installed launcher supplies the private request."""
import hmac
import json
import os
import sys
import tempfile
from pathlib import Path

import consent_check
import key_head
import key_recovery
import key_transition
import restic_set as backup
from chronicle_ops.common import require
from chronicle_ops.database_identity import read_identity
from chronicle_ops.receipts import sync_directory


def check_installed_copies(setup, expected):
    """The root helper hashed each file at install. Require all its stamps and the exact cached bytes."""
    mode = os.environ["CHRONICLE_PASSWORD_SOURCES"]
    cache = Path(os.environ["RESTIC_PASSWORD_FILE"])
    require(mode in ("state", "state-mirror") and cache.lstat().st_size == 29
            and hmac.compare_digest(key_transition.digest(read_identity(cache) or ""), expected)
            and key_head._read(setup)["hashes"][0] == expected,
            "Finish installing the replacement server password.")
    backup.check_server_copies(setup, cache, mode, require_all=True)


def checked_attempt(phase, nonce, project, source, setup, candidate):
    attempt = key_head._read(setup.with_name("replace-1.json"))
    expected = {"prepare": "preparing", "retire": "retiring"}
    require(phase in expected and key_transition.NONCE.fullmatch(nonce) and project and attempt
            and attempt["nonce"] == nonce and attempt["phase"] == expected[phase]
            and attempt["binding"]["project"] == project
            and attempt["binding"]["system"] == source["system_identifier"]
            and attempt["confirmed_saved"] is True
            and hmac.compare_digest(attempt["candidate_sha256"], key_transition.digest(candidate)),
            "Resume the confirmed password replacement on the enrolled server.")
    if phase == "retire":
        check_installed_copies(setup, attempt["candidate_sha256"])
    return attempt


def run(phase, nonce, project, password2, candidate, proofs, backup_fd):
    require(all(key_transition.PASSWORD.fullmatch(value) for value in (password2, candidate)),
            "Expected two saved backup passwords.")
    repo = next(backup.repositories())
    setup = Path(os.environ["CHRONICLE_CONSENT_SETUP_FILE"])
    database = backup.postgres()
    source = backup.consent_source(database)
    attempt = checked_attempt(phase, nonce, project, source, setup, candidate)
    original = attempt["original_setup"]
    directory = consent_check.pin_path().parent / nonce
    if phase == "prepare":
        directory.mkdir(mode=0o700, exist_ok=True)
        sync_directory(directory.parent)
    original_file = os.environ["RESTIC_PASSWORD_FILE"]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        staged = Path(tmp) / "password"
        try:
            args = (repo, source, original, directory)
            credentials = dict(password2=password2, candidate=candidate, backup_fd=backup_fd)
            if phase == "prepare":
                staged.write_bytes(password2.encode("ascii"))
                staged.chmod(0o600)
                os.environ["RESTIC_PASSWORD_FILE"] = str(staged)
                # Drain the final SQL outbox while the original two-key authority still opens.
                # Never advance the parent during a retry after adding a repository key.
                if key_recovery.initial_directory(directory):
                    require(key_head._read(setup) == original, "Expected the original enrollment.")
                    consent_check.sync(repo, database, source, startup=True)
                proposed, approval = key_recovery.prove_successor(*args, **credentials)
            else:
                proposed, approval = attempt["proposed_setup"], attempt["approval"]
            staged = Path(tmp) / "replacement"
            staged.write_bytes(candidate.encode("ascii"))
            staged.chmod(0o600)
            os.environ["RESTIC_PASSWORD_FILE"] = str(staged)
            prove = proofs.prove_backups if phase == "prepare" else proofs.verify_backups
            evidence = dict(proposed_enrollment=proposed, approval=approval, **credentials)
            locations = prove(*args, **evidence)
            require(locations == set(original["entries"]), "Verify a replacement backup at every location.")
            os.environ["RESTIC_PASSWORD_FILE"] = original_file
            require(backup.consent_source(database) == source and
                    checked_attempt(phase, nonce, project, source, setup, candidate) == attempt,
                    "The database or password replacement changed during verification.")
            if phase == "retire":
                key_recovery.retire_successor(*args, **evidence, confirmed_saved=True, copies_verified=True,
                                              verified_locations=locations)
                for member in backup.repositories():
                    backup.check_password_use(member)
            return proposed, approval
        finally:
            os.environ["RESTIC_PASSWORD_FILE"] = original_file


def execute(args, backup_fd):
    """Use the inherited exclusive backup lock through the last membership check."""
    import key_backup
    phase, nonce, project = args
    try:
        payload = sys.stdin.buffer.read(61)
        require(len(payload) == 60 and payload[29:30] == payload[-1:] == b"\n", "Expected two password lines.")
        second, first = payload.decode("ascii").splitlines()
        result = run(phase, nonce, project, second, first, key_backup, backup_fd)
    except Exception:
        # A command error must never print either password or a repository diagnostic to the launcher.
        raise ValueError("Password replacement incomplete. Preserve both files and resume the same operation.") from None
    print(json.dumps(result))
