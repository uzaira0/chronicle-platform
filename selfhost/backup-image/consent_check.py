"""Bind the encrypted consent history to a durable head outside the database and repositories."""

import hashlib
import json
import os
import re
import select
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path

import selfcheck
from chronicle_ops.backup_setup import initial_receipt_bundle, prepare_receipt_rotation
from chronicle_ops.database_identity import read_identity
from chronicle_ops.dump import APPLICATION_TABLE_POLICIES, TableRestorePolicy
from chronicle_ops.receipts import json_text, sync_directory, write_json

AUTHORITIES = {name for name, policy in APPLICATION_TABLE_POLICIES.items()
               if policy == TableRestorePolicy.LIVE_AUTHORITY}
GENESIS = "0" * 64


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def capture(database, prefix, fingerprints):
    # This live-only schema is excluded from dumps and removed only after reconciliation commits.
    if selfcheck.read(database, prefix + "SELECT pg_catalog.to_regnamespace('chronicle_restore_continuity') IS NULL") != "t":
        raise ValueError("unfinished consent reconciliation")
    # Reuse the ordered COPY fingerprints from this exact snapshot. Never export authority rows.
    authorities = AUTHORITIES
    if "public.chronicle_storage_history" in fingerprints:
        authorities = (AUTHORITIES - {"public.chronicle_participant_token_key"}) | {"public.participant_token_keys"}
    state = [(name, fingerprints[name]["sha256"]) for name in sorted(authorities & fingerprints.keys())]
    if not state or any(not re.fullmatch("[a-f0-9]{64}", checksum) for _, checksum in state):
        raise ValueError("missing consent state or invalid digest")
    cursor = None
    if "public.consent_cursor" in fingerprints:
        cursor = json.loads(selfcheck.read(database, prefix +
            "SELECT json_build_array(chain, seq, digest) FROM public.consent_cursor"))
        if (not isinstance(cursor, list) or len(cursor) != 3 or not isinstance(cursor[0], str) or not cursor[0]
                or type(cursor[1]) is not int or cursor[1] < 0 or not isinstance(cursor[2], str)
                or not re.fullmatch("[a-f0-9]{64}", cursor[2]) or (cursor[1] == 0 and cursor[2] != GENESIS)):
            raise ValueError("invalid consent cursor")
    return {"state_sha256": digest(state), "missing": sorted(authorities - fingerprints.keys()), "cursor": cursor}


def required_tip(repo):
    # Restic timestamps can move backwards. Follow authenticated predecessor tags instead.
    successors = {}
    for row in repo.snapshots():
        tags = row.get("tags") or []
        if "required-head" not in tags:
            continue
        parents = [tag for tag in tags if tag != "required-head"]
        if (not re.fullmatch("[a-f0-9]{64}", row["id"]) or len(tags) != len(parents) + 1
                or (parents and (len(parents) != 1 or not re.fullmatch("after-[a-f0-9]{64}", parents[0])))):
            raise ValueError("invalid consent head")
        parent = parents[0][6:] if parents else None
        if parent in successors:
            raise ValueError("ambiguous consent head")
        successors[parent] = row["id"]
    tip = None
    while tip in successors:
        tip = successors.pop(tip)
    if successors:
        raise ValueError("disconnected consent history")
    return tip


def check_unpinned_head(required, cursor):
    tip = required_tip(required)
    if tip is None:
        return
    history = json.loads(required.run("dump", tip, "/current-consent"))
    validate_history(required, cursor, history)


def validate_history(required, cursor, history):
    chain, sequence, expected = cursor
    if history["repository"] != required.identity() or history["chain"] != chain:
        raise ValueError("foreign consent authority")
    records = history["records"]
    if not isinstance(records, list) or sequence > len(records):
        raise ValueError("consent head behind restored cursor")
    previous = GENESIS
    for index, entry in enumerate(records, 1):
        if (not isinstance(entry, list) or len(entry) != 3 or type(entry[0]) is not int
                or entry[:2] != [index, previous]):
            raise ValueError("broken consent history")
        previous = digest(entry)
        if index == sequence and previous != expected:
            raise ValueError("consent cursor digest mismatch")
    if history["head"] != [len(records), previous] or type(history["head"][0]) is not int:
        raise ValueError("consent head digest mismatch")


def pin_path():
    root = Path(os.environ["CHRONICLE_CONSENT_AUTHORITY_DIR"])
    locations = [Path(os.environ[name]).parent for name in ("RESTIC_REPOSITORY", "CHRONICLE_OPTIONAL_REPOSITORY")
                 if os.environ.get(name)]
    if (not root.is_absolute() or root.resolve(strict=True) != root
            or any(path == root or path in root.parents for path in locations)):
        raise ValueError("consent head must be independent of backup storage")
    return root / "head.json"


def signing_bundle():
    path = Path(os.environ["CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE"])
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or not 32 <= path.stat().st_size <= 16384:
        raise ValueError("missing or unsafe consent signing bundle")
    return path.read_bytes()


def authority(repo, source, *, allow_offline_copy=False):
    setup = json.loads(read_identity(Path(os.environ["CHRONICLE_CONSENT_SETUP_FILE"]), limit=16384) or "{}")
    entries = setup["entries"]
    required = os.environ["RESTIC_REPOSITORY"]
    paths = {required}
    if os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY"):
        paths.add(os.environ["CHRONICLE_OPTIONAL_REPOSITORY"])
    elif allow_offline_copy and len(entries) == 2 and required in entries:
        # A disconnected optional disk retains its enrollment. load_head requires the exact pinned membership.
        paths = set(entries)
    if (set(entries) != paths or str(repo.path) != required
            or len({entry["repository_id"] for entry in entries.values()}) != len(paths)
            or any(not re.fullmatch("[a-f0-9]{64}", entry[key]) for entry in entries.values()
                   for key in ("repository_id", "key1_id", "key2_id"))
            or any(entry["key1_id"] == entry["key2_id"] for entry in entries.values())):
        raise ValueError("consent repository membership or recovery keys changed")
    # A key ID only controls search order. Still verify the repository and both live key IDs.
    repo.primary_key_hint = entries[required]["key1_id"]
    check_member(repo, entries)
    bundle = signing_bundle()
    fingerprint = hashlib.sha256(bundle).hexdigest()
    key_id = setup.get("signing_key_id")
    if not isinstance(key_id, str) or setup.get("signing_sha256") != fingerprint:
        raise ValueError("enrolled consent signing bundle changed")
    initial_receipt_bundle(key_id, bundle.decode("ascii"))
    return {"system_identifier": source["system_identifier"], "timeline": source["timeline"],
            "database": source["database"], "membership": entries, "required": required,
            "generation": 1, "signing_key_id": key_id, "signing_sha256": fingerprint}


def check_member(repo, entries):
    entry = entries[str(repo.path)]
    keys = repo.keys()
    if (entry["repository_id"] != repo.identity()
            or sorted(row["id"] for row in keys) != sorted([entry["key1_id"], entry["key2_id"]])):
        raise ValueError("consent repository membership or recovery keys changed")
    return keys


def load_head(repo, binding, pin, *, read=None):
    return verified_head(repo, binding, pin, read=read)[0]


def snapshot_reader(repo):
    """Read each snapshot file once per publication. A restic snapshot ID is the hash of its content."""
    seen = {}

    def read(locator, name):
        if (locator, name) not in seen:
            seen[locator, name] = repo.run("dump", locator, name)
        return seen[locator, name]
    return read


def verified_head(repo, binding, pin, *, read=None):
    read = read or (lambda locator, name: repo.run("dump", locator, name))
    if pin["authority"] != binding:
        raise ValueError("consent authority changed")
    for field in ("snapshot", "signing"):
        if not re.fullmatch("[a-f0-9]{64}", pin[field]):
            raise ValueError("invalid consent snapshot")
    if required_tip(repo) != pin["snapshot"]:
        raise ValueError("stale consent pin")
    history = json.loads(read(pin["snapshot"], "/current-consent"))
    initial = read(pin["signing"], "/consent-signing")
    if (digest(history) != pin["digest"] or history["authority"] != binding
            or set(history["bundles"]) != set(binding["membership"])
            or history["bundles"][binding["required"]] != pin["signing"]
            or hashlib.sha256(initial).hexdigest() != binding["signing_sha256"]):
        raise ValueError("consent head or signing generation mismatch")
    active = receipt_material(repo, history) if "receipt" in history else (binding, initial)
    return history, active


def store_bundles(repo, binding, bundle):
    fingerprint = hashlib.sha256(bundle).hexdigest()
    bundles = {}
    for path in binding["membership"]:
        member = repo if path == str(repo.path) else type(repo)(path)
        check_member(member, binding["membership"])
        locator = member.backup("consent-signing", "required-signing", "--stdin", data=bundle)
        if hashlib.sha256(member.run("dump", locator, "/consent-signing")).hexdigest() != fingerprint:
            raise ValueError("consent signing bundle readback failed")
        bundles[path] = locator
    return bundles


def receipt_material(repo, history):
    # The original enrollment remains the trust anchor across rotations and cluster transfers.
    binding = history["authority"]
    decision = history.get("receipt", dict(binding, bundles=history["bundles"]))
    if set(decision["bundles"]) != set(binding["membership"]):
        raise ValueError("receipt membership changed")
    locator = decision["bundles"][str(repo.path)]
    if not re.fullmatch("[a-f0-9]{64}", locator):
        raise ValueError("invalid receipt snapshot")
    data = repo.run("dump", locator, "/consent-signing")
    if hashlib.sha256(data).hexdigest() != decision["signing_sha256"]:
        raise ValueError("receipt bundle differs from activation")
    return decision, data


def rotation_session(database):
    return ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", database]


@contextmanager
def rotation_fence(repo, database, binding, history):
    # Preparing copies can take minutes. Block writes only for the final comparison and publication.
    query = """
        BEGIN;
        SET LOCAL idle_in_transaction_session_timeout = '120s';
        SET LOCAL chronicle.receipt_rotation = 'held';
        SET LOCAL lock_timeout = '3s';
        LOCK TABLE public.participant_collection_acknowledgment, public.consent_recovery_outbox,
                   public.consent_cursor IN SHARE MODE;
        SELECT json_build_array(current_database(), system_identifier::text, timeline, chain, seq, digest,
                   EXISTS (SELECT FROM public.consent_recovery_outbox WHERE durable_at IS NULL))
        FROM public.consent_cursor CROSS JOIN public.chronicle_coverage();
    """
    expected = [database, binding["system_identifier"], binding["timeline"], history["chain"], *history["head"], False]
    with subprocess.Popen(rotation_session(database), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner:
        try:
            def roundtrip(statement):
                owner.stdin.write(statement + "\n")
                owner.stdin.flush()
                if not select.select([owner.stdout], [], [], 15)[0]:
                    raise TimeoutError("receipt rotation could not confirm the consent ledger")
                result = owner.stdout.readline()
                if not result or owner.poll() is not None:
                    raise RuntimeError("receipt rotation lost its PostgreSQL fence")
                return result.strip()

            def confirm():
                if roundtrip("SELECT current_setting('chronicle.receipt_rotation', true);") != "held":
                    raise RuntimeError("receipt rotation lost its PostgreSQL fence")

            if json.loads(roundtrip(query)) != expected:
                raise ValueError("consent changed during receipt rotation")
            # A surviving Restic publisher must retain the SQL fence if Python is interrupted.
            original = repo._consent_fds
            repo._consent_fds = (*original, owner.stdin.fileno())
            try:
                yield confirm
            finally:
                repo._consent_fds = original
        finally:
            owner.stdin.close()
            try:
                owner.wait(timeout=10)
            except subprocess.TimeoutExpired:
                owner.kill()
                raise
        if owner.returncode:
            raise RuntimeError("receipt rotation lost its PostgreSQL fence")


def rotate_receipts(repo, database, source, expected_generation):
    """Compare and advance only the authenticated head. No mutable active-key file."""
    with repo.consent_lock():
        history = _sync_primary(repo, database, source, False, True, rotation=True)
        binding = history["authority"]
        previous, current = receipt_material(repo, history)
        if type(expected_generation) is not int or previous["generation"] != expected_generation:
            raise ValueError("stale receipt rotation request")
        successor = prepare_receipt_rotation(current, expected_generation, previous["signing_key_id"],
                                             previous["signing_sha256"])
        data = json_text(successor).encode()
        history["receipt"] = {
            "generation": successor["generation"], "signing_key_id": successor["signingKeyId"],
            "signing_sha256": hashlib.sha256(data).hexdigest(), "predecessor": previous["signing_sha256"],
            "bundles": store_bundles(repo, binding, data),
        }
        with rotation_fence(repo, database, binding, history) as confirm:
            commit_head(repo, binding, history, confirm_rotation=confirm)


def commit_head(repo, binding, history, *, preparing=None, transfer=None, confirm_rotation=None, parent=None, read=None):
    history = dict(history, authority=binding)
    if "bundles" not in history:
        # Generation one must be recoverable at every enrolled location before activation.
        bundle = signing_bundle()
        if hashlib.sha256(bundle).hexdigest() != binding["signing_sha256"]:
            raise ValueError("enrolled consent signing bundle changed before publication")
        history["bundles"] = store_bundles(repo, binding, bundle)
    if preparing is not None:
        write_json(preparing, history)
    # A writer still holding consent_lock may pass the tip load_head verified under that lock.
    if parent is None:
        parent = required_tip(repo)
    tags = []
    raw = read_identity(pin_path(), limit=16384)
    if (json.loads(raw)["snapshot"] if raw is not None else None) != parent:
        raise ValueError("stale consent pin")
    if parent:
        pending = pin_path().with_name("publishing.json")
        write_json(pending, {"parent": parent, "digest": digest(history), "rotation": confirm_rotation is not None,
                             "transfer": digest(transfer) if transfer else None})
        tags = ["--tag", "after-" + parent]
    if confirm_rotation:
        confirm_rotation()
    locator = repo.backup("current-consent", "required-head", *tags, "--stdin", data=json.dumps(history).encode())
    if confirm_rotation:
        confirm_rotation()
    publish_pin(repo, binding, history, locator, read=read)
    if parent:
        pending.unlink()
        sync_directory(pending.parent)


def resume_publication(repo, binding, *, transfer=None, preview=False):
    """Only the required writer under consent_lock may finish a pending pin."""
    path = pin_path()
    pending = path.with_name("publishing.json")
    intent = read_identity(pending, limit=16384)
    if intent is None:
        return
    intent = json.loads(intent)
    if preview and (transfer or intent.get("rotation") is not True):
        raise ValueError("unresolved consent publication on source")
    if intent["transfer"] != (digest(transfer) if transfer else None):
        raise ValueError("unresolved consent publication")
    pin = json.loads(read_identity(path, limit=16384))
    if not transfer and pin["authority"] != binding:
        raise ValueError("consent authority changed")
    tip = required_tip(repo)
    if not tip or pin["snapshot"] not in (intent["parent"], tip):
        raise ValueError("unexpected consent publication")
    if tip == intent["parent"]:
        # A prepared key without a remote decision has no effect. SQL outbox and transfer
        # publications still require the original writer to retry.
        if preview:
            return pin  # The caller authenticates it with load_head before use.
        if intent.get("rotation") is True:
            load_head(repo, binding, pin)
            pending.unlink()
            sync_directory(pending.parent)
        return
    history = json.loads(repo.run("dump", tip, "/current-consent"))
    if digest(history) != intent["digest"] or history["authority"] != binding:
        raise ValueError("unexpected consent publication")
    if preview:
        return publication_pin(binding, history, tip)
    publish_pin(repo, binding, history, tip)
    pending.unlink()
    sync_directory(pending.parent)


def publication_pin(binding, history, locator):
    return {"authority": binding, "snapshot": locator, "signing": history["bundles"][binding["required"]],
            "digest": digest(history)}


def publish_pin(repo, binding, history, locator, *, read=None):
    pin = publication_pin(binding, history, locator)
    load_head(repo, binding, pin, read=read)
    write_json(pin_path(), pin)
    if json.loads(read_identity(pin_path(), limit=16384)) != pin:
        raise ValueError("consent head readback failed")


def initialize_head(repo, binding, chain, saved):
    # A lost pin on an active installation must never authorize a new history.
    pending = pin_path().with_name("initializing.json")
    raw = read_identity(pending, limit=16384)
    heads = [s["id"] for s in repo.snapshots() if "required-head" in (s.get("tags") or [])]
    initial = {"repository": repo.identity(), "chain": chain, "head": [0, GENESIS], "records": []}
    if raw is None:
        if saved is not None or heads:
            raise ValueError("cannot replace an existing consent authority")
        commit_head(repo, binding, initial, preparing=pending)
    else:
        prepared = json.loads(raw)
        bundles = prepared["bundles"]
        if (prepared != dict(initial, authority=binding, bundles=bundles)
                or set(bundles) != set(binding["membership"]) or len(heads) > 1):
            raise ValueError("interrupted consent initialization does not match")
        for path, locator in bundles.items():
            member = repo if path == str(repo.path) else type(repo)(path)
            check_member(member, binding["membership"])
            if hashlib.sha256(member.run("dump", locator, "/consent-signing")).hexdigest() != binding["signing_sha256"]:
                raise ValueError("consent signing bundle readback failed")
        if saved is not None:
            pin = json.loads(saved)
            if heads != [pin["snapshot"]] or load_head(repo, binding, pin) != prepared:
                raise ValueError("cannot replace an existing consent authority")
        elif heads:
            # Keep the repository's original object ordering for the digest.
            stored = json.loads(repo.run("dump", heads[0], "/current-consent"))
            if stored != prepared:
                raise ValueError("interrupted consent snapshot does not match")
            publish_pin(repo, binding, stored, heads[0])
        else:
            commit_head(repo, binding, prepared)
    pending.unlink()
    sync_directory(pending.parent)


# Keep JSONB in PostgreSQL's text form so large decimal values never pass through Python floats.
EVENT = "json_build_array(ordinal, kind, event_id, study_id, participant_id, payload::text)::text"
# A receipt reader checks the durable cursor and lineage under the shared publication lock.
# Pending events are neither approval evidence nor input to this read-only verification.
SIGNING_CURSOR = """
    SELECT json_build_array(json_build_array(chain, seq, digest), system_identifier::text, timeline)
    FROM public.consent_cursor CROSS JOIN public.chronicle_coverage()
"""
# Cursor, pending events and lineage must describe one PostgreSQL statement snapshot.
OUTBOX = f"""
    SELECT json_build_array(json_build_array(chain, seq, digest), system_identifier::text, timeline,
        ARRAY(SELECT json_build_array({EVENT}, encode(sha256(convert_to({EVENT}, 'UTF8')), 'hex'))
              FROM public.consent_recovery_outbox WHERE durable_at IS NULL ORDER BY ordinal))
    FROM public.consent_cursor CROSS JOIN public.chronicle_coverage()
"""


def sync(repo, database, source, initialize=False, mirror=None, *, startup=False):
    # Read the pin and SQL cursor together. Writers retain the lock through SQL
    # acknowledgment. A mirror needs only the verified in-memory history.
    with repo.consent_lock():
        history = _sync_primary(repo, database, source, initialize, mirror is not None, startup=startup)
    if mirror is not None and not initialize:
        binding = history["authority"]
        check_member(mirror, binding["membership"])
        key = history["bundles"][str(mirror.path)]
        if hashlib.sha256(mirror.run("dump", key, "/consent-signing")).hexdigest() != binding["signing_sha256"]:
            raise ValueError("optional signing bundle mismatch")
        if "receipt" in history:
            receipt_material(mirror, history)
        locator = mirror.backup("current-consent", "optional-head", "--stdin", data=json.dumps(history).encode())
        if json.loads(mirror.run("dump", locator, "/current-consent")) != history:
            raise ValueError("optional consent history readback failed")


def decision_digest(history, lookup):
    """Read one original signature commitment from the verified required history."""
    matches = []
    for _, _, event in history["records"]:
        _, kind, key, owner, subject, payload = json.loads(event)
        if kind == "DECISION" and hashlib.sha256(f"{key}\n{owner}\n{subject}".encode()).digest() == lookup:
            matches.append(json.loads(payload).get("signature_sha256"))
    if len(matches) != 1 or not isinstance(matches[0], str) or not re.fullmatch("[0-9a-f]{64}", matches[0]):
        raise ValueError("missing or ambiguous decision evidence")
    return bytes.fromhex(matches[0])


def retry_digest(history, lookup, database, source):
    """Bind a retry to the unique enrollment and every independent decision for this participant."""
    enrollment = None
    study = None
    erased_studies = set()
    decisions = {}
    for _, _, event in history["records"]:
        _, kind, key, owner, subject, payload = json.loads(event)
        if kind == "ERASURE" and subject is None:
            erased_studies.add(owner)
        if hashlib.sha256(f"{owner}\n{subject}".encode()).digest() != lookup:
            continue
        if kind == "ENROLLMENT" and enrollment is None:
            study = uuid.UUID(owner)
            enrollment = json.loads(payload).get("access_code_id")
        elif kind == "DECISION" and key not in decisions:
            decisions[key] = json.loads(payload).get("signature_sha256")
        else:
            # No authority to resolve cancellation, another enrollment, revocation, withdrawal or erasure.
            raise ValueError("restricted or ambiguous enrollment")
    if str(study) in erased_studies or not isinstance(enrollment, str) or not decisions or any(
            not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value) for value in decisions.values()):
        raise ValueError("incomplete signed decision history")
    # The publication lock remains shared through this read. A restriction may have been
    # committed locally but not yet made durable. Do not stall unrelated participants.
    query = f"""
        SELECT json_build_array(json_build_array(chain, seq, digest), system_identifier::text, timeline,
            NOT EXISTS (SELECT FROM public.consent_recovery_outbox
                WHERE durable_at IS NULL AND study_id = '{study}'::uuid AND (participant_id IS NULL OR
                    sha256(convert_to(study_id::text || chr(10) || participant_id, 'UTF8')) = decode('{lookup.hex()}', 'hex'))))
        FROM public.consent_cursor CROSS JOIN public.chronicle_coverage()
    """
    cursor, identity, timeline, settled = json.loads(selfcheck.psql(database, query))
    if (not settled or identity != source["system_identifier"] or timeline != source["timeline"]
            or cursor != [history["chain"], *history["head"]]):
        raise ValueError("pending or changed consent history")
    lines = [enrollment] + [f"{key}:{decisions[key]}" for key in sorted(decisions)]
    return hashlib.sha256("\n".join(lines).encode()).digest()


def require_active_source(history):
    # A verified replacement backup proves the copied rows, never the absence of a later lost decision.
    if "replacement" in history or "handoff" in history:
        raise ValueError("offline replacement requires independent consent reconciliation")


def _sync_primary(repo, database, source, initialize, snapshot_only, *, rotation=False, signing=False, startup=False):
    path = pin_path()
    if os.path.lexists(path.with_name("handoff.json")):
        raise ValueError("source handoff pending")
    saved = read_identity(path, limit=16384)
    if signing:
        cursor, identity, timeline = json.loads(selfcheck.psql(database, SIGNING_CURSOR))
    else:
        cursor, identity, timeline, events = json.loads(selfcheck.psql(database, OUTBOX))
    if identity != source["system_identifier"] or timeline != source["timeline"]:
        raise ValueError("consent lineage changed")
    chain, sequence, _ = cursor
    binding = authority(repo, source, allow_offline_copy=not initialize)
    if initialize:
        if cursor[1:] != [0, GENESIS]:
            raise ValueError("cannot replace an existing consent authority")
        initialize_head(repo, binding, chain, saved)
        return
    if read_identity(path.with_name("initializing.json"), limit=16384) is not None:
        raise ValueError("finish interrupted consent initialization before synchronization")
    if not saved:
        raise ValueError("independent consent head missing")
    if signing:
        if read_identity(path.with_name("publishing.json"), limit=16384) is not None:
            raise ValueError("pending consent publication")
        history, active = verified_head(repo, binding, json.loads(saved))
        validate_history(repo, cursor, history)
        if cursor[1:] != history["head"]:
            raise ValueError("consent cursor differs from required history")
        require_active_source(history)
        return history, active
    resume_publication(repo, binding)
    pin = json.loads(read_identity(path, limit=16384))
    # Each Restic command derives the repository key again (about 0.8 s). Reuse what this lock already verified.
    read = snapshot_reader(repo)
    history = load_head(repo, binding, pin, read=read)
    validate_history(repo, cursor, history)
    pending = read_identity(path.with_name("publishing.json"), limit=16384)
    if pending and (snapshot_only or len(events) <= len(history["records"]) - sequence):
        raise ValueError("unresolved consent publication")
    if startup or rotation or events:
        require_active_source(history)
    if "handoff" in history:
        # Do not let a scheduled run supersede the first verified backup before activation.
        journal = path.with_name(f"replacement-{identity}.json")
        if "replacement" not in history or json.loads(read_identity(journal, limit=16384) or "{}").get("completed"):
            raise ValueError("planned handoff pending activation")
    if rotation and (events or cursor[1:] != history["head"]):
        raise ValueError("synchronize consent before receipt rotation")
    if snapshot_only:
        return history
    records = history["records"]
    # A crash after pin publication leaves this suffix durable but not yet acknowledged in SQL.
    suffix = [entry[2] for entry in records[sequence:]]
    # Ordinal assignment precedes transaction commit, so a lower ordinal can become visible on retry.
    committed = set(suffix)
    if not committed <= {event for event, _ in events}:
        raise ValueError("pending consent events differ from committed history")
    if not events:
        return
    if len(events) > len(suffix):
        previous = history["head"][1]
        for event, _ in events:
            if event in committed:
                continue
            records.append([len(records) + 1, previous, event])
            previous = digest(records[-1])
        history["head"] = [len(records), previous]
        commit_head(repo, binding, history, parent=pin.get("snapshot"), read=read)
    if (not re.fullmatch("[0-9a-f-]{36}", chain) or type(sequence) is not int
            or not re.fullmatch("[a-f0-9]{64}", cursor[2]) or not re.fullmatch("[1-9][0-9]*", source["system_identifier"])
            or type(source["timeline"]) is not int or any(not re.fullmatch("[a-f0-9]{64}", h) for _, h in events)):
        raise ValueError("invalid consent cursor or event")
    # Match the immutable events again under row locks. Never include a payload in SQL or errors.
    hashes = ",".join("'" + h + "'" for _, h in events)
    selfcheck.psql(database, f"""
        BEGIN;
        DO $$ DECLARE changed bigint; BEGIN
          UPDATE public.consent_cursor SET seq = {len(records)}, digest = '{history["head"][1]}'
            WHERE chain = '{chain}' AND seq = {sequence} AND digest = '{cursor[2]}'
              AND EXISTS (SELECT FROM public.chronicle_coverage() WHERE system_identifier = {source["system_identifier"]}
                          AND timeline = {source["timeline"]});
          IF NOT FOUND THEN RAISE EXCEPTION 'consent lineage changed'; END IF;
          UPDATE public.consent_recovery_outbox SET durable_at = clock_timestamp()
            WHERE durable_at IS NULL AND encode(sha256(convert_to({EVENT}, 'UTF8')), 'hex') IN ({hashes});
          GET DIAGNOSTICS changed = ROW_COUNT;
          IF changed <> {len(events)} THEN RAISE EXCEPTION 'consent events changed'; END IF;
        END $$;
        COMMIT;
    """, False)


def authenticated_suffix(database, guard, checkpoint, fingerprints, repo, source, *, recovery_pin=None):
    restored = capture(database, guard, fingerprints)
    if restored != checkpoint:
        raise ValueError("restored consent checkpoint differs from source")
    cursor = restored["cursor"]
    if (cursor is None or repo.path != Path(os.environ["RESTIC_REPOSITORY"])
            or repo.path == Path(os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY", ""))):
        return None
    if not os.environ.get("CHRONICLE_CONSENT_AUTHORITY_DIR"):
        check_unpinned_head(repo, cursor)
        return None
    if (read_identity(pin_path().with_name("initializing.json"), limit=16384) is not None
            or (recovery_pin is None and read_identity(pin_path().with_name("publishing.json"), limit=16384) is not None)):
        return None
    saved = read_identity(pin_path(), limit=16384)
    if not saved or not source or "public.consent_recovery_outbox" not in fingerprints:
        return None
    history = load_head(repo, authority(repo, source, allow_offline_copy=True),
                        recovery_pin if recovery_pin is not None else json.loads(saved))
    validate_history(repo, cursor, history)
    # A valid prefix still needs replay. A pending or altered event also keeps the restore fenced.
    if restored["missing"]:
        return None
    events = selfcheck.psql(database, guard + f"""
        SELECT CASE WHEN durable_at IS NULL THEN 'pending' ELSE encode(sha256(convert_to({EVENT}, 'UTF8')), 'hex') END
        FROM public.consent_recovery_outbox
    """)
    prefix = history["records"][:cursor[1]]
    if sorted(events.splitlines()) != sorted(hashlib.sha256(entry[2].encode()).hexdigest() for entry in prefix):
        return None
    return [entry[2] for entry in history["records"][cursor[1]:]]


def verify(database, guard, checkpoint, fingerprints, repo, source=None):
    return authenticated_suffix(database, guard, checkpoint, fingerprints, repo, source) == []


def rehearse_restrictions(guard, checkpoint, fingerprints, repo, source):
    database = selfcheck.SCRATCH
    suffix = authenticated_suffix(database, guard, checkpoint, fingerprints, repo, source)
    if not suffix:
        raise ValueError("expected an authenticated consent suffix after the restored checkpoint")
    return replay_restrictions(database, guard, suffix)


def replay_restrictions(database, guard, suffix):
    # Use the original ordinal for comparison only. The sequence can have gaps and
    # transactions need not have committed in the order in which they got numbers.
    if database != selfcheck.SCRATCH or not re.fullmatch("chronicle_restore_selfcheck_[0-9a-f]{24}", database):
        raise ValueError("restriction rehearsal requires the private scratch database")
    counts = {"WITHDRAWAL": 0, "REVOKE": 0}
    records = []
    for event in suffix:
        ordinal, kind, event_id, _, _, details = json.loads(event)
        if kind not in counts or type(ordinal) is not int or ordinal < 1:
            raise ValueError("cannot rehearse this consent event")
        counts[kind] += 1
        key, created, already = event_id, "-", "-"
        if kind == "WITHDRAWAL":
            payload = json.loads(details)
            key, created = payload["api_key_id"], payload.get("created_at", "")
            if (not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", created)
                    or type(payload.get("is_already_withdrawn")) is not bool):
                raise ValueError("missing original withdrawal time or outcome")
            if not payload["is_already_withdrawn"] and not re.fullmatch(
                    "[0-9a-f]{64}", payload.get("prior_capture_sha256") or ""):
                raise ValueError("missing pre-withdrawal capture evidence")
            already = str(payload["is_already_withdrawn"])
        if not all(re.fullmatch("[a-f0-9-]{36}", value) for value in (event_id, key)):
            raise ValueError("invalid restriction event reference")
        records.append("\t".join((str(ordinal), kind, event_id, key, created, already,
                                 hashlib.sha256(event.encode()).hexdigest())))
    # Never interpolate subject data into SQL. Reconstruct it from the restored
    # key, then compare each trigger-produced event to the authenticated bytes.
    sql = guard + f"""
BEGIN;
DO $$ BEGIN
    IF current_database() <> '{database}' THEN RAISE EXCEPTION 'wrong recovery target'; END IF;
END $$;
CREATE TABLE public.rehearsal_events (
    original_ordinal bigint UNIQUE, kind text, event_id uuid, key_id uuid,
    requested_at timestamptz, already boolean, expected text, PRIMARY KEY (kind, event_id)
) USING tde_heap;
COPY public.rehearsal_events FROM STDIN WITH (NULL '-');
""" + "\n".join(records) + r"""
\.
INSERT INTO public.mobile_withdrawal_requests
    (request_id, api_key_id, study_id, participant_id, random_device_id, is_already_withdrawn, created_at)
SELECT e.event_id, k.key_id, k.study_id, k.participant_id, k.random_device_id, e.already, e.requested_at
FROM public.rehearsal_events e JOIN public.api_keys k USING (key_id)
WHERE e.kind = 'WITHDRAWAL';
-- The live request and its first status transition use the same transaction
-- timestamp. A later request from another device must not move that boundary.
CREATE SCHEMA chronicle_restore_continuity;
CREATE TABLE chronicle_restore_continuity.restricted_participants USING tde_heap AS
SELECT p.study_id, p.participant_id, p.hard_stop_generation + 1 AS hard_stop_generation,
       w.created_at AS hard_stopped_at,
       CASE WHEN p.participation_status = 'ENROLLED' THEN w.created_at
            ELSE p.capture_cutoff_at END AS capture_cutoff
FROM public.study_participants p JOIN public.mobile_withdrawal_requests w USING (study_id,participant_id)
JOIN public.rehearsal_events e ON e.event_id = w.request_id
WHERE e.kind = 'WITHDRAWAL' AND NOT w.is_already_withdrawn
    AND p.participation_status IN ('ENROLLED','PAUSED','COLLECTION_COMPLETED');
ALTER TABLE chronicle_restore_continuity.restricted_participants ADD PRIMARY KEY (study_id,participant_id);
UPDATE public.study_participants p SET participation_status = 'NOT_ENROLLED'
FROM chronicle_restore_continuity.restricted_participants r
WHERE (p.study_id,p.participant_id) = (r.study_id,r.participant_id);
UPDATE public.api_keys k SET is_revoked = true FROM public.rehearsal_events e
WHERE e.kind = 'REVOKE' AND k.key_id = e.key_id;
SELECT EXISTS (SELECT FROM public.consent_recovery_outbox WHERE durable_at IS NULL
               AND kind = 'WITHDRAWAL' AND NOT payload ? 'created_at') AS missing_time \gset
\if :missing_time
ROLLBACK;
\echo unsupported-withdrawal-schema
\quit
\endif
DO $$ BEGIN
    IF EXISTS (
        SELECT FROM public.rehearsal_events e FULL JOIN
            (SELECT * FROM public.consent_recovery_outbox WHERE durable_at IS NULL) o USING (kind,event_id)
        WHERE e.event_id IS NULL OR o.event_id IS NULL OR e.expected IS DISTINCT FROM
            encode(sha256(convert_to(json_build_array(e.original_ordinal, o.kind, o.event_id,
                o.study_id, o.participant_id, o.payload::text)::text, 'UTF8')), 'hex')
    ) OR EXISTS (
        SELECT FROM public.rehearsal_events e LEFT JOIN public.api_keys k USING (key_id)
        WHERE k.is_revoked IS NOT TRUE
    ) THEN
        RAISE EXCEPTION 'missing or conflicting authenticated restriction';
    END IF;
END $$;
-- A withdrawal revokes the requesting phone. Contain remaining credentials
-- separately, without misrepresenting them as events from the original server.
WITH additional AS (
    UPDATE public.api_keys k SET is_revoked = true
    FROM public.mobile_withdrawal_requests w JOIN public.rehearsal_events e ON e.event_id = w.request_id
    WHERE e.kind = 'WITHDRAWAL' AND (k.study_id,k.participant_id) = (w.study_id,w.participant_id)
        AND NOT k.is_revoked
    RETURNING k.key_id
)
SELECT count(*) FROM additional;
DO $$ BEGIN
    IF EXISTS (
        SELECT FROM chronicle_restore_continuity.restricted_participants r
        LEFT JOIN public.study_participants p USING (study_id,participant_id)
        WHERE (p.hard_stop_generation,p.hard_stopped_at,p.capture_cutoff_at)
           IS DISTINCT FROM (r.hard_stop_generation,r.hard_stopped_at,r.capture_cutoff)
    ) OR EXISTS (
        SELECT FROM public.rehearsal_events e
        JOIN public.mobile_withdrawal_requests w ON w.request_id = e.event_id
        LEFT JOIN public.study_participants p USING (study_id,participant_id)
        WHERE e.kind = 'WITHDRAWAL' AND (p.participation_status IS DISTINCT FROM 'NOT_ENROLLED'
            OR EXISTS (SELECT FROM public.api_keys k WHERE (k.study_id,k.participant_id) =
                (w.study_id,w.participant_id) AND k.is_revoked IS NOT TRUE))
    ) OR EXISTS (SELECT FROM public.backup_coverage) THEN
        RAISE EXCEPTION 'incomplete or conflicting restriction replay';
    END IF;
END $$;
ROLLBACK;
"""
    result = subprocess.run(["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", database], input=sql,
                            text=True, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if result.stdout.strip() == "unsupported-withdrawal-schema":
        raise ValueError("the restored withdrawal trigger does not preserve the original request time")
    counts["additional_keys"] = int(result.stdout)
    return counts
