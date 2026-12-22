"""Supply JUnit only the bundle selected by the fresh fixture's durable head."""
import hashlib
import json
import os
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[2] / "selfhost"
sys.path[:0] = [str(root), str(root / "backup-image")]
import receipt_authority
import restic_set
from chronicle_ops import backup_setup, database_identity
from chronicle_ops.receipts import write_json, write_text

consent = restic_set.consent_check
state = Path(os.environ["STORAGE_RECEIPT_PROOF"])
database = "chronicle_fresh"


def sql(name, query, capture=True):
    output = subprocess.check_output(["docker", "exec", os.environ["STORAGE_FRESH_CONTAINER"], "psql",
                                    "-XqAt", "-U", "fresh_owner", "-d", name, "-v", "ON_ERROR_STOP=1",
                                    "-c", query], text=True, timeout=30).strip()
    return output if capture else ""


def restricted_retries():
    source = {"system_identifier": "42", "timeline": 1}
    study, subject, access = str(uuid.uuid4()), "test", str(uuid.uuid4())
    lookup = hashlib.sha256(f"{study}\n{subject}".encode()).digest()
    def record(kind, payload):
        return [0, "", json.dumps([1, kind, str(uuid.uuid4()), study, subject, json.dumps(payload)])]

    rows = [record("ENROLLMENT", {"access_code_id": access}), record("DECISION", {"signature_sha256": "a" * 64})]
    history = {"chain": "chain", "head": [2, "digest"], "records": rows}
    def probe(pending, restriction=None):
        data = json.dumps([["chain", 2, "digest"], "42", 1, not pending])
        records = rows if restriction is None else rows + [record(restriction, {})]
        with patch.object(consent.selfcheck, "psql", return_value=data):
            return consent.retry_digest(dict(history, records=records), lookup, database, source)

    if len(probe(False)) != 32:
        raise RuntimeError("missing independent decision set")
    for kind in (None, "CANCEL", "REVOKE", "WITHDRAWAL", "ERASURE", "ENROLLMENT"):
        try:
            probe(kind is None, kind)
        except ValueError:
            continue
        raise RuntimeError("unsafe retry authorization")


def pending_study_restrictions(history, source):
    # Inject pending study-wide erasures in the same SQL transaction as the probe. Neither is committed.
    _, _, _, study, subject, _ = next(json.loads(entry[2]) for entry in history["records"]
                                     if json.loads(entry[2])[1] == "ENROLLMENT" and json.loads(entry[2])[4] == "fixture")
    lookup = hashlib.sha256(f"{study}\n{subject}".encode()).digest()

    def probe(target):
        def pending(name, query):
            return sql(name, f"""
                BEGIN;
                INSERT INTO public.consent_recovery_outbox(kind,event_id,study_id,payload)
                VALUES ('ERASURE',gen_random_uuid(),'{target}',jsonb_build_object('mode','STUDY_ERASURE'));
                {query};
                ROLLBACK;
            """)
        with patch.object(consent.selfcheck, "psql", side_effect=pending):
            return consent.retry_digest(history, lookup, database, source)
    if len(probe(uuid.uuid4())) != 32:
        raise RuntimeError("unrelated pending study erasure prevented retry")
    try:
        probe(uuid.UUID(study))
    except ValueError as error:
        if str(error) != "pending or changed consent history":
            raise
    else:
        raise RuntimeError("same-study pending erasure allowed retry")
    print("Pending study erasure blocked only its own study", flush=True)


def contend_with_acknowledgment(repo, source, history):
    # Commit only after PostgreSQL reports rotation waiting on this acknowledgment.
    with subprocess.Popen(isolated_session(database), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as ack:
        ack.stdin.write("""
            BEGIN;
            SET LOCAL statement_timeout = '10s';
            LOCK TABLE public.participant_collection_acknowledgment IN ROW EXCLUSIVE MODE;
            SELECT 'locked';
        """)
        ack.stdin.flush()
        if not select.select([ack.stdout], [], [], 15)[0] or ack.stdout.readline().strip() != "locked":
            raise RuntimeError("acknowledgment did not acquire its PostgreSQL lock")
        pin = consent.pin_path().read_bytes()
        tip = consent.required_tip(repo)
        with tempfile.TemporaryFile() as diagnostic:
            launch = subprocess.Popen
            started = None

            def observe(command, *args, **kwargs):
                nonlocal started
                if command == isolated_session(database):
                    kwargs["stderr"] = diagnostic
                    started = time.monotonic()
                return launch(command, *args, **kwargs)

            with patch.object(subprocess, "Popen", observe):
                try:
                    consent.rotate_receipts(repo, database, source, 1)
                except RuntimeError as error:
                    diagnostic.seek(0)
                    if (str(error) != "receipt rotation lost its PostgreSQL fence" or started is None
                            or b"canceling statement due to lock timeout" not in diagnostic.read()
                            or not 3 <= time.monotonic() - started < 15):
                        raise
                else:
                    raise RuntimeError("rotation advanced past an outstanding acknowledgment")
            print("PostgreSQL timed out waiting for the acknowledgment lock", flush=True)
        if consent.pin_path().read_bytes() != pin or consent.required_tip(repo) != tip:
            raise RuntimeError("timed out rotation changed the active generation")
        ack.stdin.write("""
            DO $$ BEGIN
                WHILE NOT EXISTS (SELECT FROM pg_locks
                    WHERE relation = 'public.participant_collection_acknowledgment'::regclass
                      AND mode = 'ShareLock' AND NOT granted
                      AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) LOOP
                    PERFORM pg_sleep(0.01);
                END LOOP;
            END $$;
            COMMIT;
        """)
        ack.stdin.close()
        with repo.consent_lock(), consent.rotation_fence(repo, database, source, history) as confirm:
            confirm()
        if ack.wait(timeout=15):
            raise RuntimeError("rotation did not wait for the acknowledgment")
    print("Receipt rotation waited for the in-flight acknowledgment", flush=True)


def rehearse():
    database_identity.setup(state)
    key_id = str(uuid.uuid4())
    backup_setup.provision_receipts(state, {}, key_id)
    first = state / ".chronicle-receipts/signing.json"
    password, second = state / "primary", state / "secondary"
    for file in (password, second):
        write_text(file, secrets.token_hex(32))
    repo, copy = (restic_set.Repository(state / location / "restic") for location in ("required", "copy"))
    setup = state / "setup.json"
    os.environ.update(RESTIC_PASSWORD_FILE=str(password), RESTIC_REPOSITORY=str(repo.path),
                      CHRONICLE_OPTIONAL_REPOSITORY=str(copy.path),
                      CHRONICLE_CONSENT_AUTHORITY_DIR=str(state / ".chronicle-consent"),
                      CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=str(first), CHRONICLE_CONSENT_SETUP_FILE=str(setup))
    entries = {}
    for member in (repo, copy):
        member.path.mkdir(parents=True)
        entries[str(member.path)] = member.initialize(second)
    write_json(setup, {"entries": entries, "signing_key_id": key_id,
                       "signing_sha256": hashlib.sha256(first.read_bytes()).hexdigest()})
    _, system, timeline, _ = json.loads(sql(database, consent.OUTBOX))
    source = {"database": database, "system_identifier": system, "timeline": timeline}
    consent.sync(repo, database, source, initialize=True)

    def reopen(expected, exercise=False):
        required = restic_set.Repository(repo.path)
        with required.consent_lock():
            history = consent._sync_primary(required, database, source, False, True)
            decision, data = consent.receipt_material(required, history)
            if decision["generation"] != expected or consent.receipt_material(copy, history) != (decision, data):
                raise RuntimeError("receipt generation or mirror differs")
            if exercise:
                write_text(state / "activated.json", data.decode())
                write_text(state / "activated.sha256", decision["signing_sha256"])
                write_text(state / "activated.id", decision["signing_key_id"])
                env = {k: v for k, v in os.environ.items() if not k.startswith(("RESTIC_", "CHRONICLE_"))}
                env["STORAGE_RECEIPT_GENERATION"] = str(expected)
        if exercise:
            path = Path(os.path.relpath(state / "authority.sock"))
            env["CHRONICLE_RECEIPT_SOCKET"] = str(path)
            with receipt_authority.listener(path) as server, ThreadPoolExecutor(1) as worker:
                server.settimeout(30)

                def serve():
                    # Drop the first request to exercise an unavailable authority.
                    server.accept()[0].close()
                    # Generation 2 requests the signer, checks a missing tail (3 calls), rejects
                    # two proofs and restores three times (3 calls per presentation, regardless of history length).
                    for index in range(15 if expected == 2 else 1):
                        with server.accept()[0] as client:
                            if sql(database, "SELECT EXISTS (SELECT FROM pg_locks WHERE relation="
                                   "'public.participant_collection_acknowledgment'::regclass AND mode='RowExclusiveLock'"
                                   " AND granted AND pid<>pg_backend_pid())").strip() != "t":
                                raise RuntimeError("decision did not fence rotation")
                            if index == 6:
                                # Preserve the original checkpoint check before advancing its cursor.
                                if json.loads(sql(database, consent.OUTBOX))[0] != manifest["consent"]["cursor"]:
                                    raise RuntimeError("decision test unexpectedly advanced the outbox cursor")
                                if restic_set.matches_live_consent(database, manifest):
                                    raise RuntimeError("new decisions matched the old backup")
                                if sql(database, """
                                    SELECT string_agg(a.decision_seq::text, ',' ORDER BY a.decision_seq)
                                    FROM public.consent_recovery_outbox o
                                    JOIN public.participant_collection_acknowledgment a ON a.id=o.event_id
                                    WHERE o.kind='DECISION' AND o.durable_at IS NULL
                                """) != "2,3,5":
                                    raise RuntimeError("missing original decisions before retry")
                                consent.sync(repo, database, source)
                            if index == 14:
                                # Expire the study after the transaction began while its final authority request waits.
                                if client.recv(1, socket.MSG_PEEK) != b"!":
                                    raise RuntimeError("expected a final retry-history lookup")
                                sql(database, """
                                    INSERT INTO public.study_limits(study_id,data_retention,study_ends_at)
                                    SELECT study_id,'{}',clock_timestamp() FROM public.study_participants
                                    WHERE participant_id='fixture'
                                    ON CONFLICT (study_id) DO UPDATE SET study_ends_at=excluded.study_ends_at;
                                """)
                            if index == 11:
                                if client.recv(1) != b"!":
                                    raise RuntimeError("expected the optional retry request")
                                continue
                            with repo.consent_lock(reader=True):
                                if index == 4:
                                    with patch.object(consent, "decision_digest", return_value=bytes(32)):
                                        receipt_authority.respond([client], required, database, source)
                                else:
                                    receipt_authority.respond([client], required, database, source)

                result = worker.submit(serve)
                try:
                    subprocess.run(sys.argv[1:], check=True, env=env, timeout=180)
                finally:
                    result.result()
            if not (state / f"verified-{expected}").is_file():
                raise RuntimeError("missing generation-specific JUnit proof")
        return decision, data

    os.environ["PGOPTIONS"] = restic_set.COPY_OPTIONS
    os.environ["CHRONICLE_POSTGRES_ID_FILE"] = str(state / "receipt-test-system-id")
    write_text(os.environ["CHRONICLE_POSTGRES_ID_FILE"], system)
    prior, bundle = reopen(1, exercise=True)
    # Bind the synthetic first decision to a durable enrollment before the second JVM
    # uses the production authority loader. Activation must wait for the required copy.
    sql(database, """
        INSERT INTO public.participant_form_access_codes(access_code_id,token_hash,study_id,participant_id,
            form_kind,issuer_type,issued_by,expires_at)
        SELECT evidence_access_code_id,gen_random_bytes(32),study_id,participant_id,'ENROLLMENT',
            'RESEARCHER','fixture',now()+interval '1 hour'
        FROM public.participant_collection_acknowledgment WHERE participant_id='fixture' AND decision_seq=1;
        UPDATE public.participant_form_access_codes c SET exchanged_at=now(),enrollment_attempt_id=gen_random_uuid(),
            enrollment_source_device_hash=repeat('a',64),enrollment_random_device_id=k.random_device_id,
            enrollment_manifest_digest=a.manifest_digest,enrollment_request_hash=repeat('c',64),
            enrollment_proposed_key_hash=k.key_hash,enrollment_replay_expires_at=now()+interval '24 hours',
            enrollment_settings_version=a.settings_version,enrollment_disclosure_version=a.disclosure_version,
            enrollment_enabled_modules=a.acknowledged_modules,enrollment_required_modules='[]'
        FROM public.participant_collection_acknowledgment a JOIN public.api_keys k ON k.key_id=a.evidence_api_key_id
        WHERE c.access_code_id=a.evidence_access_code_id AND a.decision_seq=1;
    """)
    sign_during_publication(repo, source, prior, bundle)
    if sql(database, """
        UPDATE public.participant_form_access_codes SET enrollment_replay_expires_at=now()+interval '24 hours'
        WHERE participant_id='fixture' AND enrollment_replay_expires_at='infinity';
        INSERT INTO public.devices(study_id,participant_id,random_device_id,device_type,source_device)
        SELECT study_id,participant_id,enrollment_random_device_id,'Android','{}'
        FROM public.participant_form_access_codes WHERE participant_id='fixture';
        SELECT count(*) FROM public.consent_recovery_outbox WHERE participant_id='fixture'
            AND kind='ENROLLMENT' AND activated_at IS NOT NULL AND durable_at IS NOT NULL;
    """) != "1":
        raise RuntimeError("receipt recovery requires a durable enrollment")
    # A new decision has no withdrawal event. An older checkpoint must still cease matching.
    with restic_set.snapshot(database, checking=True) as (sid, manifest):
        prefix = restic_set.snapshot_sql(sid)
        manifest["database"] = database
        manifest["consent"] = consent.capture(database, prefix, restic_set.inventory(database, prefix)["fingerprints"])
    if not restic_set.matches_live_consent(database, manifest):
        raise RuntimeError("the unchanged signed decision did not match its own checkpoint")
    history = json.loads(repo.run("dump", consent.required_tip(repo), "/current-consent"))
    pending_study_restrictions(history, source)
    contend_with_acknowledgment(repo, source, history)
    with repo.consent_lock():
        with consent.rotation_fence(repo, database, source, history):
            for table in ("participant_collection_acknowledgment", "consent_recovery_outbox", "consent_cursor"):
                if sql(database, f"SELECT EXISTS (SELECT FROM pg_locks WHERE relation='public.{table}'::regclass "
                                 "AND mode='ShareLock' AND granted AND pid<>pg_backend_pid())").strip() != "t":
                    raise RuntimeError("missing receipt rotation fence")
        for mismatch in (dict(history, chain=str(uuid.uuid4())), dict(history, head=[1, consent.GENESIS])):
            try:
                with consent.rotation_fence(repo, database, source, mismatch):
                    raise RuntimeError("rotation accepted a different consent head")
            except ValueError as error:
                if str(error) != "consent changed during receipt rotation":
                    raise

    pending = consent.pin_path().with_name("publishing.json")
    original_backup = repo.backup

    def interrupt_head(name, *args, **kwargs):
        if name == "current-consent":
            raise InterruptedError
        return original_backup(name, *args, **kwargs)

    def interrupt(fault):
        with fault:
            try:
                consent.rotate_receipts(repo, database, source, 1)
            except InterruptedError:
                if not json.loads(pending.read_bytes())["rotation"]:
                    raise
                return
        raise RuntimeError("missed rotation interruption")

    interrupt(patch.object(repo, "backup", interrupt_head))
    reopen(1)
    if pending.exists():
        raise RuntimeError("rotation intent stranded before publication")

    old_pin = consent.pin_path().read_bytes()
    def lose_session(name, *args, **kwargs):
        locator = original_backup(name, *args, **kwargs)
        if name == "current-consent":
            killed = sql(database, "SELECT pg_terminate_backend(pid, 5000) FROM pg_locks WHERE "
                         "relation='public.consent_cursor'::regclass AND mode='ShareLock' AND granted")
            if killed.strip() != "t":
                raise RuntimeError("did not disconnect the isolated rotation session")
        return locator

    with patch.object(repo, "backup", lose_session):
        try:
            consent.rotate_receipts(repo, database, source, 1)
        except (RuntimeError, BrokenPipeError) as error:
            if not isinstance(error, BrokenPipeError) and "lost its PostgreSQL fence" not in str(error):
                raise
        else:
            raise RuntimeError("published a pin without its PostgreSQL fence")
    if not pending.exists() or consent.pin_path().read_bytes() != old_pin:
        raise RuntimeError("lost the interrupted rotation intent")
    head = json.loads(repo.run("dump", consent.required_tip(repo), "/current-consent"))
    active = head["receipt"]["bundles"][str(repo.path)]
    original_run = restic_set.Repository.run

    def without_active(member, *args, **kwargs):
        if args == ("dump", active, "/consent-signing"):
            raise FileNotFoundError(active)
        return original_run(member, *args, **kwargs)

    with patch.object(restic_set.Repository, "run", without_active):
        try:
            reopen(2)
        except FileNotFoundError as error:
            if str(error) != active or consent.pin_path().read_bytes() != old_pin or not pending.exists():
                raise
        else:
            raise RuntimeError("advanced without the active signing bundle")
    with patch.object(restic_set, "postgres", return_value=database), patch.object(restic_set, "check_identity", return_value=system):
        restic_set.main(["consent-pending"])
    if pending.exists() or consent.pin_path().read_bytes() == old_pin:
        raise RuntimeError("empty outbox prevented rotation recovery")
    if sql(database, """
        DELETE FROM public.participant_collection_acknowledgment
        WHERE participant_id='fixture' AND decision_seq=4 AND receipt_provenance=2
        RETURNING 1
    """) != "1":
        raise RuntimeError("expected one original decline")
    if restic_set.matches_live_consent(database, manifest):
        raise RuntimeError("missing decline did not invalidate the unchanged consent cursor")
    decision, _ = reopen(2, exercise=True)
    if sql(database, """
        SELECT count(*) FROM public.consent_recovery_outbox WHERE kind='DECISION' AND durable_at IS NULL
    """) != "0":
        raise RuntimeError("a recovered or unsigned decision published new evidence")
    print("A missing tail and an unavailable authority held retries. A matching full history admitted retry.", flush=True)
    consent.sync(repo, database, source)
    if decision["predecessor"] != prior["signing_sha256"]:
        raise RuntimeError("receipt predecessor differs")
    try:
        consent.rotate_receipts(repo, database, source, 1)
    except ValueError as error:
        if str(error) != "stale receipt rotation request":
            raise
    else:
        raise RuntimeError("obsolete rotation accepted")

session = consent.rotation_session


def isolated_session(name):
    return ["docker", "exec", "-i", os.environ["STORAGE_FRESH_CONTAINER"], *session(name), "-U", "fresh_owner"]


def sign_during_publication(repo, source, prior, bundle):
    import fcntl
    import struct
    import threading
    from contextlib import ExitStack

    identity = f'{source["system_identifier"]} {source["timeline"]} {database}'.encode("ascii")
    frame = struct.pack(">Q16s32s", prior["generation"], uuid.UUID(prior["signing_key_id"]).bytes,
                        bytes.fromhex(prior["signing_sha256"])) + bundle
    commit, flock = consent.commit_head, fcntl.flock
    blocked = threading.Event()
    done = None
    clients, replies = [], []

    def observe(fd, flags):
        try:
            return flock(fd, flags)
        except BlockingIOError:
            if flags & fcntl.LOCK_SH:
                blocked.set()
            raise

    def publish(primary, binding, history, **kwargs):
        nonlocal done
        commit(primary, binding, history, **kwargs)
        # The durable pin now includes this decision, but PostgreSQL still has the old cursor.
        _, _, key, study, subject, payload = next(event for _, _, raw in history["records"]
                                                 if (event := json.loads(raw))[1] == "DECISION" and event[4] == "fixture")
        selector = hashlib.sha256(f"{key}\n{study}\n{subject}".encode()).digest()
        digest = bytes.fromhex(json.loads(payload)["signature_sha256"])
        for request, expected in ((identity, frame), (b"?" + selector + identity, digest)):
            client, caller = socket.socketpair(socket.AF_UNIX)
            clients.append(stack.enter_context(client))
            replies.append((stack.enter_context(caller), expected))
            caller.settimeout(3)
            caller.sendall(request)
            caller.shutdown(socket.SHUT_WR)
        done = worker.submit(receipt_authority.respond, clients, restic_set.Repository(repo.path), database, source)
        if not blocked.wait(3):
            raise RuntimeError("receipt batch did not contend with the consent writer")

    with ExitStack() as stack, patch.object(consent, "commit_head", publish), patch.object(fcntl, "flock", observe):
        worker = stack.enter_context(ThreadPoolExecutor(1))
        consent.sync(repo, database, source)
        if done is None:
            raise RuntimeError("missing consent publication")
        done.result(timeout=24)
        for caller, expected in replies:
            with caller.makefile("rb") as stream:
                if stream.read(len(expected) + 1) != expected:
                    raise RuntimeError("receipt batch did not return the active signer and newly durable decision")
    print("Concurrent signer and decision requests waited for consent publication", flush=True)


with patch.object(consent.selfcheck, "psql", sql), patch.object(consent, "rotation_session", isolated_session), \
        patch.object(restic_set, "psql_command", isolated_session):
    restricted_retries()
    rehearse()
print("Fresh PG19 receipt activation and interrupted rotation passed", flush=True)
