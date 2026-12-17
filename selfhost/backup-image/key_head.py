"""Private PG19 password-1 transition. No setup switch, key retirement, signing or startup."""

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

import consent_check as consent
import key_transition
import restic_set as backup
import selfcheck
from chronicle_ops.backup_setup import digest as password_digest
from chronicle_ops.database_identity import SYSTEM_ID, read_identity
from chronicle_ops.receipts import json_text, write_json


def _sha(value):
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def _read(path):
    raw = read_identity(path, limit=65536)
    if raw is None:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict) or raw != json_text(value).strip():
        raise ValueError("invalid private password transition record")
    return value


def _save(path, value):
    if _read(path) is None:
        write_json(path, value)
    saved = _read(path)
    if saved is None or _sha(saved) != _sha(value):
        raise ValueError("resume the original password transition")
    return saved


def _parents(repo):
    # Only after required_tip has validated the entire linear chain.
    return {row["id"]: tag[6:] for row in repo.snapshots() if "required-head" in (row.get("tags") or [])
            for tag in row["tags"] if tag.startswith("after-")}


def _intent(nonce, mode, pin, old, proposed, optional_sha256=None):
    value = {"type": "chronicle-key1-change-v1", "nonce": nonce, "mode": mode,
             "parent": pin["snapshot"], "parent_digest": pin["digest"], "original_sha256": _sha(old),
             "proposed_sha256": _sha(proposed), "optional_sha256": optional_sha256,
             "repositories": {path: dict(entry, old_key1_id=old["entries"][path]["key1_id"])
                              for path, entry in proposed["entries"].items()}}
    # transfer digests use insertion order. Canonicalize before publication and every resume.
    return json.loads(json_text(value))


def _binding(history, proposed):
    # Preserve the authenticated parent's serialization order across a journal round trip.
    old = history["authority"]
    updated = {path: dict(entry, key1_id=proposed["entries"][path]["key1_id"])
               for path, entry in old["membership"].items()}
    return dict(old, membership=updated)


def _granted(repo, path, source, pin, history):
    """Never insert a successor between a planned activation and its exact application grant."""
    if "activation" not in history:
        return
    decision = history["activation"]
    target = source["system_identifier"]
    record = _read(path.with_name(f"replacement-{target}.json"))
    if (not record or record.pop("completed", None) != decision["manifest_id"]
            or decision["system_identifier"] != target or consent.digest(record) != decision["transfer_sha256"]
            or type(record["oid"]) is not int or record["oid"] <= 0 or record["timeline"] != source["timeline"]):
        raise ValueError("missing completed replacement approval")
    marker = selfcheck.psql(source["database"], backup.guard_sql(target) + f"""
        SELECT split_part(setting, '=', 2) FROM pg_database d
        JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
        CROSS JOIN LATERAL unnest(s.setconfig) setting
        WHERE d.datname = current_database() AND d.oid = {record["oid"]} AND d.xmin = s.xmin
          AND starts_with(setting, 'chronicle.replacement_grant_sha256=')
          AND has_database_privilege('chronicle_app', d.oid, 'CONNECT')
    """)
    if not re.fullmatch("[a-f0-9]{64}", marker):
        raise ValueError("finish the activated replacement grant before changing passwords")
    # A completed grant can predate later backups, decisions or receipt rotations. Authenticate
    # its original snapshot on the already verified linear history, not the newest receipt.
    manifest = repo.load(backup.snapshot_id(decision["manifest_id"]))
    # Match handoff._activated_target's order-sensitive grant marker.
    receipt = {"repository_id": repo.identity(), "manifest_id": decision["manifest_id"],
               "system_identifier": target, "database": source["database"], "release": manifest["release"],
               "scheduled_at": manifest["scheduled_at"], "phone_coverage_published": True}
    key = manifest["components"][-1]
    parents = _parents(repo)
    locator = pin["snapshot"]
    while history.get("activation") == decision:
        approval = consent.digest([decision, locator, consent.digest(history), key["sha256"], receipt])
        if approval == marker:
            return
        if locator not in parents:
            break
        locator = backup.snapshot_id(parents.pop(locator))
        history = json.loads(repo.run("dump", locator, "/current-consent"))
    raise ValueError("replacement grant does not match the approved activation")


@contextmanager
def locked(repo, source, enrollment, journal_dir, *, password2, candidate,
           recover_without_optional=False, finish_optional=False, backup_fd=None):
    """The launcher holds the operation lock and keeps the old setup mounted until verification."""
    lock = repo.path.parent / ".backup.lock"
    with ExitStack() as stack:
        if backup_fd is None:
            backup_fd = stack.enter_context(lock.open("a")).fileno()
        if not os.path.samestat(os.fstat(backup_fd), lock.lstat()):
            raise ValueError("wrong backup serialization lock")
        fcntl.flock(backup_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with repo.consent_lock():
            # Keep both locks in a Restic publisher that outlives the Python process.
            repo._consent_fds = (*repo._consent_fds, backup_fd)
            change = _Change(repo, source, enrollment, Path(journal_dir), password2, candidate,
                             recover_without_optional, finish_optional)
            try:
                yield change
            finally:
                change.live = False
                change.password2 = change.candidate = None
                for member in change.members.values():
                    if member is not repo:
                        member._consent_fds = ()


class _Change:
    def __init__(self, repo, source, enrollment, directory, password2, candidate, offline, finish):
        self.repo, self.source, self.old = repo, source, enrollment
        self.directory, self.password2, self.candidate = directory, password2, candidate
        self.pin = consent.pin_path()
        self.pending = self.pin.with_name("slot1-optional.json")
        self.parent = directory / "consent-parent.json"
        self.intent = directory / "consent-change.json"
        self.committed = directory / "consent-committed.json"
        self.mode = "optional-only" if finish else "recover-required" if offline else "all"
        self.live = True
        required = os.environ["RESTIC_REPOSITORY"]
        optional = os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY")
        entries = enrollment["entries"]
        if (not directory.is_absolute() or directory.resolve(strict=True) != directory
                or not re.fullmatch("[a-f0-9]{32}", directory.name) or not directory.is_dir()
                or directory.stat().st_uid != os.geteuid() or stat.S_IMODE(directory.stat().st_mode) != 0o700
                or str(repo.path) != required or repo.path.parent != Path(os.environ["BACKUP_DIR"])
                or not re.fullmatch(SYSTEM_ID, source["system_identifier"])
                or type(source["timeline"]) is not int or source["timeline"] <= 0
                or not re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]{0,62}", source["database"])
                or source["database"].startswith("chronicle_restore_selfcheck_")
                or set(entries) != set(enrollment["locations"]) or required not in entries
                or not isinstance(enrollment["hashes"], list) or len(enrollment["hashes"]) != 2
                or not all(re.fullmatch("[a-f0-9]{64}", value) for value in enrollment["hashes"])
                or any(set(entry) != {"repository_id", "key1_id", "key2_id"} for entry in entries.values())
                or (offline and (finish or optional or len(entries) != 2))
                or (finish and not optional)
                or (not offline and set(entries) != ({required, optional} if optional else {required}))
                or not key_transition.PASSWORD.fullmatch(password2) or not key_transition.PASSWORD.fullmatch(candidate)
                or password_digest(password2) != enrollment["hashes"][1]):
            raise ValueError("expected the exact source, transaction and all enrolled repositories")
        self.members = {required: repo}
        if optional:
            self.members[optional] = type(repo)(optional)
            self.members[optional]._consent_fds = repo._consent_fds
        self.changing = {optional} if finish else set(self.members)
        self.proof_enrollment = enrollment
        saved = _read(self.pending)
        if finish:
            if (not saved or saved["type"] != "chronicle-key1-optional-v1" or saved["path"] != optional
                    or not re.fullmatch("[a-f0-9]{32}", saved["nonce"])
                    or saved["proposed_sha256"] != _sha(enrollment) or saved["nonce"] == directory.name
                    or saved["source"] != source or password_digest(candidate) != enrollment["hashes"][0]):
                raise ValueError("expected the pending optional location and current password 1")
            original = saved["original"]
            proposed = dict(original, hashes=[password_digest(candidate), original["hashes"][1]],
                            entries={**original["entries"], required: entries[required]})
            if (_sha(proposed) != _sha(enrollment) or original["entries"][required] !=
                    dict(entries[required], key1_id=original["entries"][required]["key1_id"])
                    or entries[required]["key1_id"] == original["entries"][required]["key1_id"]):
                raise ValueError("pending optional enrollment changed")
            self.proof_enrollment = original
        elif saved is not None and (not offline or saved.get("nonce") != directory.name or not _read(self.committed)):
            raise ValueError("finish the pending optional location first")
        if password_digest(candidate)[:5] in {h[:5] for h in self.proof_enrollment["hashes"]}:
            raise ValueError("use a distinct password 1 check code")

    def _base(self, *, mounted=None):
        if (not self.live or _sha(_read(Path(os.environ["CHRONICLE_CONSENT_SETUP_FILE"]))) != _sha(self.old if mounted is None else mounted)
                or any(os.path.lexists(self.pin.with_name(name)) for name in ("handoff.json", "initializing.json"))):
            raise ValueError("setup changed or consent handoff pending")
        return {"type": "chronicle-key1-parent-v1", "nonce": self.directory.name, "mode": self.mode,
                "source": self.source, "original_sha256": _sha(self.old),
                "candidate_sha256": password_digest(self.candidate),
                "optional_sha256": _sha(_read(self.pending)) if self.mode == "optional-only" else None}

    def _history(self, pin, history, *, membership=None):
        authority = history["authority"]
        entries = self.old["entries"] if membership is None else membership
        expected = dict(self.source, membership=entries, required=str(self.repo.path), generation=1,
                        signing_key_id=self.old["signing_key_id"], signing_sha256=self.old["signing_sha256"])
        if (consent.digest(history) != pin["digest"] or _sha(authority) != _sha(expected)
                or _sha(pin["authority"]) != _sha(expected) or pin["signing"] != history["bundles"][str(self.repo.path)]
                or set(history["bundles"]) != set(self.old["entries"])):
            raise ValueError("saved parent is not the original consent authority")
        consent.require_active_source(history)
        consent.validate_history(self.repo, [history["chain"], *history["head"]], history)
        _granted(self.repo, self.pin, self.source, pin, history)
        enrolled = consent.signing_bundle()
        if hashlib.sha256(enrolled).hexdigest() != authority["signing_sha256"]:
            raise ValueError("enrolled signing key changed")
        for path, member in self.members.items():
            locator = backup.snapshot_id(history["bundles"][path])
            if member.run("dump", locator, "/consent-signing") != enrolled:
                raise ValueError("original signing material changed")
            if "receipt" in history:
                consent.receipt_material(member, history)

    def prepare_parent(self):
        """First call, before adding a key anywhere. Never reinitialize or resume another operation."""
        base = self._base()
        if os.path.lexists(self.pin.with_name("publishing.json")):
            raise ValueError("pending consent publication")
        binding = consent.authority(self.repo, self.source, allow_offline_copy=self.mode == "recover-required")
        for member in self.members.values():
            consent.check_member(member, self.old["entries"])
        pin = _read(self.pin)
        if not pin:
            raise ValueError("independent consent head missing")
        history = consent.load_head(self.repo, binding, pin)
        self._history(pin, history)
        if self.mode == "optional-only":
            saved = _read(self.pending)
            snapshot = backup.snapshot_id(saved["snapshot"])
            previous = _parents(self.repo).get(snapshot)
            if not previous:
                raise ValueError("pending optional receipt is outside required history")
            origin = json.loads(self.repo.run("dump", previous, "/current-consent"))
            prior = json.loads(self.repo.run("dump", snapshot, "/current-consent"))
            original = self.proof_enrollment
            anchor = {"snapshot": previous, "digest": consent.digest(origin)}
            intent = _intent(saved["nonce"], "recover-required", anchor, original, self.old)
            if (saved["intent_sha256"] != consent.digest(intent)
                    or origin["authority"] != dict(binding, membership=original["entries"])
                    or consent.digest(dict(origin, authority=_binding(origin, self.old))) != saved["digest"]
                    or consent.digest(prior) != saved["digest"] or prior["authority"] != binding
                    or prior["chain"] != history["chain"] or history["records"][:len(prior["records"])] != prior["records"]):
                raise ValueError("optional location belongs to another recovery")
        return _save(self.parent, dict(base, pin=pin))

    def _proposal(self):
        parent = _read(self.parent)
        if not parent or _sha(parent) != _sha(dict(self._base(), pin=parent["pin"])):
            raise ValueError("missing or changed verified consent parent")
        entries = dict(self.old["entries"])
        for path, member in self.members.items():
            if path not in self.changing:
                consent.check_member(member, self.old["entries"])
                continue
            changed = key_transition.verify_location(member, self.proof_enrollment, self.directory,
                                                     password2=self.password2, candidate=self.candidate)
            old = entries[path]
            key = backup.snapshot_id(changed["key1_id"])
            if key in (old["key1_id"], old["key2_id"]) or changed != dict(old, key1_id=key):
                raise ValueError("only the first enrolled key may change")
            entries[path] = changed
        proposed = dict(self.old, entries=entries, hashes=[password_digest(self.candidate), self.old["hashes"][1]])
        pin = parent["pin"]
        intent = _intent(self.directory.name, self.mode, pin, self.old, proposed, parent["optional_sha256"])
        return pin, proposed, intent

    def prepare_change(self):
        """After all affected locations contain the independently verified third key."""
        pin, proposed, intent = self._proposal()
        if _read(self.pin) != pin or os.path.lexists(self.pin.with_name("publishing.json")):
            raise ValueError("consent changed before password approval")
        self._history(pin, consent.load_head(self.repo, pin["authority"], pin))
        return proposed, _save(self.intent, intent)

    def publish_change(self):
        """Publish one authority-only successor. A failed call must reuse the same private transaction."""
        pin, proposed, intent = self._proposal()
        if _sha(_read(self.intent)) != _sha(intent):
            raise ValueError("missing or changed password transition intent")
        repo = self.repo
        parent = backup.snapshot_id(pin["snapshot"])
        tip = consent.required_tip(repo)
        current = _read(self.pin)
        if not current or not tip:
            raise ValueError("missing consent history")
        history = json.loads(repo.run("dump", parent, "/current-consent"))
        self._history(pin, history)
        # Preserve every parent field, including record text and order. Never mint a signing bundle.
        binding = _binding(history, proposed)
        successor = dict(history, authority=binding)
        expected = dict(pin, authority=binding, digest=consent.digest(successor), snapshot=tip)
        pending = _read(self.pin.with_name("publishing.json"))
        committed = _read(self.committed)
        if committed is not None and _sha(committed) != _sha(
                {"intent_sha256": consent.digest(intent), "snapshot": tip, "digest": expected["digest"]}):
            raise ValueError("saved password transition result changed")
        if pending is not None and _sha(pending) != _sha({"parent": parent, "digest": expected["digest"],
                                                         "rotation": False, "transfer": consent.digest(intent)}):
            raise ValueError("unexpected consent publication")
        if tip == parent:
            if _sha(current) != _sha(pin) or committed is not None:
                raise ValueError("parent changed before password publication")
            consent.load_head(repo, pin["authority"], pin)
        else:
            tags, = (row["tags"] for row in repo.snapshots() if row["id"] == tip)
            if (sorted(tags) != sorted(["required-head", "after-" + parent])
                    or (_sha(current) != _sha(expected) and not (pending and _sha(current) == _sha(pin)))):
                raise ValueError("expected the exact direct password successor")
            consent.load_head(repo, binding, expected)
        if pending:
            consent.resume_publication(repo, binding, transfer=intent)
        if tip == parent:
            consent.commit_head(repo, binding, history, transfer=intent)
            expected["snapshot"] = consent.required_tip(repo)
        result = _read(self.pin)
        if _sha(result) != _sha(expected) or os.path.lexists(self.pin.with_name("publishing.json")):
            raise ValueError("password transition did not finish")
        consent.load_head(repo, binding, expected)
        receipt = {"intent_sha256": consent.digest(intent), "snapshot": expected["snapshot"], "digest": expected["digest"]}
        _save(self.committed, receipt)
        if self.mode == "recover-required":
            optional, = self.old["entries"].keys() - self.members.keys()
            _save(self.pending, dict(receipt, type="chronicle-key1-optional-v1", nonce=self.directory.name,
                                     original=self.old, proposed_sha256=_sha(proposed), path=optional, source=self.source))
        return proposed, receipt
