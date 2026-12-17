"""Seal one still-readable PG19 study for a planned, isolated replacement."""

import json
import os
import re
import select
import subprocess
from contextlib import contextmanager
from pathlib import Path

import consent_check as consent
import restic_set as backup
import selfcheck
from chronicle_ops.backup_setup import _receipt_bundle
from chronicle_ops.database_identity import SYSTEM_ID, read_identity
from chronicle_ops.receipts import json_text, sync_directory, write_json


def _state(database, guard, oid, timeline):
    # recovery_target checks the identifier, ownership and every ordinary role's CONNECT privilege.
    if backup.recovery_target(database, guard) != [oid, True]:
        raise ValueError("source database or connection privileges changed")
    # The marker and connection ban must still be the same catalog transaction. In particular,
    # reopening the database to make a change and disabling it again invalidates this proof.
    allowed, marker, idle, current = json.loads(selfcheck.psql("postgres", guard + f"""
        SELECT json_build_array(d.datallowconn,
            (SELECT CASE WHEN d.xmin = s.xmin THEN split_part(setting, '=', 2) ELSE 'changed' END
               FROM unnest(s.setconfig) setting WHERE starts_with(setting, 'chronicle.handoff_sha256=')),
            NOT EXISTS (SELECT FROM pg_stat_activity WHERE datid = d.oid)
                AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database = d.datname),
            ('x' || left(pg_walfile_name(pg_current_wal_lsn()), 8))::bit(32)::integer)
        FROM pg_database d LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
        WHERE d.datname = '{database}' AND d.oid = {oid} AND NOT pg_is_in_recovery()
    """))
    if type(allowed) is not bool or idle is not True or current != timeline or (allowed and marker is not None):
        raise ValueError("source is busy, reopened or on another timeline")
    return allowed, marker


@contextmanager
def _writer_fence(database, guard, oid, *, granting=False):
    # Use live quoted names only. Hold all parent and leaf locks until the handoff step commits.
    maintenance = "PERFORM pg_advisory_xact_lock_shared(83411, 0);" if granting else ""
    with subprocess.Popen(backup.psql_command(database), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as owner:
        if owner.stdin is None or owner.stdout is None:
            raise RuntimeError("missing handoff transaction pipes")
        try:
            owner.stdin.write(guard + f"""
                BEGIN;
                SET LOCAL lock_timeout = '3s';
                SET LOCAL idle_in_transaction_session_timeout = 0;
                DO $writers$ DECLARE tables text; BEGIN
                    {maintenance}
                    WITH app AS ({backup.APP_RELATIONS_SQL})
                    SELECT string_agg('ONLY ' || label, ', ' ORDER BY label)
                        FILTER (WHERE relkind IN ('r','p')) INTO tables
                    FROM app HAVING NOT bool_or(relkind IN ('m','f'));
                    IF tables IS NULL THEN RAISE EXCEPTION 'cannot lock all application tables'; END IF;
                    EXECUTE 'LOCK TABLE ' || tables || ' IN SHARE MODE';
                END $writers$;
                SELECT json_build_array(pg_backend_pid(), pg_current_xact_id()::xid::text)
                FROM pg_database WHERE datname = current_database() AND oid = {oid};
            """ + "\n")
            owner.stdin.flush()
            if not select.select([owner.stdout], [], [], 15)[0]:
                raise TimeoutError("could not lock the handoff tables")
            pid, xid = json.loads(owner.stdout.readline())
            if type(pid) is not int or pid <= 0 or not re.fullmatch("[0-9]+", xid) or owner.poll() is not None:
                raise ValueError("lost handoff transaction")
            yield owner, pid, xid
        finally:
            owner.stdin.close()
            try:
                owner.wait(timeout=10)
            except subprocess.TimeoutExpired:
                owner.kill()
                raise
        if owner.returncode:
            raise RuntimeError("handoff transaction interrupted")


def _close(database, guard, manifest, record, pending):
    oid = record["oid"]
    with _writer_fence(database, guard, oid) as (_, pid, xid):
        if not backup.matches_live_consent(database, manifest):
            raise ValueError("the running study no longer matches the scheduled consent checkpoint")
        if backup.inventory(database, guard) != {key: manifest[key] for key in ("inventory", "fingerprints")}:
            raise ValueError("source data changed since the scheduled backup")
        write_json(pending, record)
        # Only a connection to a different database can close the study. Tie the marker to
        # the exact transaction that still holds the table locks before committing both.
        selfcheck.psql("postgres", guard + f"""
            BEGIN;
            SET LOCAL synchronous_commit = on;
            SET LOCAL lock_timeout = '3s';
            ALTER DATABASE "{database}" SET chronicle.handoff_sha256 = '{consent.digest(record)}';
            ALTER DATABASE "{database}" ALLOW_CONNECTIONS false;
            DO $$ BEGIN
              IF current_setting('fsync') <> 'on'
                OR NOT EXISTS (SELECT FROM pg_database WHERE oid = {oid} AND datname = '{database}')
                OR EXISTS (SELECT FROM pg_prepared_xacts WHERE database = '{database}')
                OR EXISTS (SELECT FROM pg_stat_activity WHERE datid = {oid} AND pid <> {pid})
                OR NOT EXISTS (SELECT FROM pg_stat_activity WHERE datid = {oid}
                               AND pid = {pid} AND backend_xid::text = '{xid}')
              THEN RAISE EXCEPTION 'lost source handoff transaction or source is busy'; END IF;
            END $$;
            COMMIT;
        """, False, timeout=15)


def seal_source(repo, database, locator, expected_target_id):
    """Called under entry's exclusive backup lock. Never enable connections or activate a target."""
    source_id = backup.check_identity()
    if (not re.fullmatch(SYSTEM_ID, expected_target_id) or expected_target_id == source_id
            or os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY") or repo.path.parent != Path(os.environ["BACKUP_DIR"])
            or database.startswith("chronicle_restore_selfcheck_")):
        raise ValueError("expected a distinct replacement cluster and one required repository")
    guard = backup.guard_sql(source_id)
    path = consent.pin_path()
    pending = path.with_name("handoff.json")
    with repo.consent_lock():
        manifest = repo.load(backup.snapshot_id(locator))
        timeline = manifest["timeline"]
        if (manifest["system_identifier"] != source_id or manifest["database"] != database
                or manifest["release"] != os.environ["RELEASE_VERSION"] or manifest["schema_rank"] != "pg19-1"
                or type(timeline) is not int or timeline <= 0 or repo.status()["manifest_id"] != locator):
            raise ValueError("expected the latest same-release scheduled set from this fresh PG19 source")
        binding = consent.authority(repo, manifest)
        request = {"manifest_id": locator, "source": binding, "target": expected_target_id}
        target = backup.recovery_target(database, guard)
        if not target or type(target[0]) is not int or target[0] <= 0 or target[1] is not True:
            raise ValueError("revoke application access to the source before handoff")
        oid = target[0]
        allowed, marker = _state(database, guard, oid, timeline)
        saved = read_identity(pending, limit=16384)
        previous = json.loads(saved) if saved is not None else None
        expected = {"request": request, "oid": oid, "consent_sha256": consent.digest(manifest["consent"])}
        if saved is not None and (not isinstance(previous, dict)
                                  or not re.fullmatch("[a-f0-9]{64}", previous.get("origin_pin", ""))
                                  or previous != dict(expected, origin_pin=previous["origin_pin"])):
            raise ValueError("source handoff request changed")
        publishing = read_identity(path.with_name("publishing.json"), limit=16384)
        if read_identity(path.with_name("initializing.json"), limit=16384) is not None:
            raise ValueError("unfinished consent initialization")
        if publishing is not None:
            if allowed or not previous or marker != consent.digest(previous):
                raise ValueError("unresolved consent publication")
            consent.resume_publication(repo, binding, transfer=previous)
        pin = json.loads(read_identity(path, limit=16384) or "null")
        if not pin:
            raise ValueError("independent consent head missing")
        history = consent.load_head(repo, binding, pin)
        cursor = manifest["consent"]["cursor"]
        consent.validate_history(repo, cursor, history)
        if cursor[1:] != history["head"] or "replacement" in history:
            raise ValueError("source requires the current active consent head")
        sealed = "handoff" in history
        origin = history["handoff"]["origin_pin"] if sealed else pin["digest"]
        # The pending file sorts JSON keys. Use precisely the same bytes for retry comparisons.
        record = json.loads(json_text(dict(expected, origin_pin=origin)))
        if ((saved is not None and previous != record) or (sealed and history["handoff"] != record)
                or (not allowed and not sealed and saved is None)):
            raise ValueError("source handoff approval changed or missing")
        if allowed:
            consent.require_active_source(history)
            if sealed or backup.checked_catalog(database, guard) != "pg19-1" or not backup.verify(repo, database, manifest):
                raise ValueError("fresh source and verified scheduled consent history required")
            _close(database, guard, manifest, record, pending)
            allowed, marker = _state(database, guard, oid, timeline)
        if allowed or marker != consent.digest(record):
            raise ValueError("source handoff connection ban or proof changed")
        if not sealed:
            consent.commit_head(repo, binding, dict(history, handoff=record), transfer=record)
        pending.unlink(missing_ok=True)
        sync_directory(pending.parent)
        return {"manifest_id": locator, "system_identifier": source_id, "target": expected_target_id,
                "sealed": True, "activated": False}


def _activated_target(repo, record, manifest, binding, decision):
    """Read back the published activation, sealed source and first scheduled target receipt."""
    path = consent.pin_path()
    pending = [path.with_name(name) for name in ("initializing.json", "publishing.json", "handoff.json")]
    pending.append(repo.path.parent / ".chronicle-scheduled.json")
    if any(map(os.path.lexists, pending)):
        raise ValueError("unfinished backup or consent operation")
    pin = json.loads(read_identity(path, limit=16384) or "{}")
    history, (signing, data) = consent.verified_head(repo, binding, pin)
    consent.require_active_source(history)
    if history.get("activation") != decision:
        raise ValueError("expected the published activation of this transfer")
    enrolled = json.loads(consent.signing_bundle())
    active = json.loads(data)
    if (type(signing["generation"]) is not int or signing["generation"] <= 0
            or active["generation"] != signing["generation"] or active["signingKeyId"] != signing["signing_key_id"]
            or active["recoveryKey"] != enrolled["recoveryKey"]):
        raise ValueError("active receipt key differs from the approved transfer")
    if signing["generation"] > 1:
        # Check the active pair without generating a successor, and bind its oldest verifier
        # and continuing recovery secret to enrollment. The published pin authenticates the rest.
        _receipt_bundle(signing["signing_key_id"], active["retired"], data.decode("ascii"))
        if active["retired"][0] != {k: enrolled[k] for k in ("generation", "signingKeyId", "publicKeySpki")}:
            raise ValueError("receipt history does not start with the enrolled key")

    # verified_head checked the authenticated, linear predecessor tags. A later publication
    # carrying an old activation field cannot stand in for the actual handoff.
    parents = {row["id"]: tag[6:] for row in repo.snapshots() if "required-head" in (row.get("tags") or [])
               for tag in row["tags"] if tag.startswith("after-")}
    transfer = backup.snapshot_id(parents[pin["snapshot"]])
    moved = json.loads(repo.run("dump", transfer, "/current-consent"))
    sealed = json.loads(repo.run("dump", backup.snapshot_id(parents[transfer]), "/current-consent"))
    request = record["request"]
    source = repo.load(backup.snapshot_id(request["manifest_id"]))
    seal = sealed.get("handoff")
    if (not seal or seal["request"] != request or seal["consent_sha256"] != consent.digest(source["consent"])
            or source["schema_rank"] != "pg19-1" or source["release"] != manifest["release"]
            or source["system_identifier"] == binding["system_identifier"] or sealed["authority"] != request["source"]
            or request["source"] != consent.authority(repo, source)
            or binding != dict(request["source"], system_identifier=request["target"], timeline=record["timeline"])
            or "replacement" in sealed or consent.digest(sealed) != record["origin_pin"]
            or moved != dict(sealed, authority=binding, replacement=record)):
        raise ValueError("no matching sealed source and isolated transfer")
    del moved["handoff"], moved["replacement"]
    if dict(moved, activation=decision) != history:
        raise ValueError("consent or signing authority changed after activation")
    for checkpoint in (source["consent"], manifest["consent"]):
        consent.validate_history(repo, checkpoint["cursor"], history)
        if checkpoint["missing"] or checkpoint["cursor"] != [history["chain"], *history["head"]]:
            raise ValueError("handoff consent cursor changed")

    receipt = {"repository_id": repo.identity(), "manifest_id": decision["manifest_id"],
               "system_identifier": binding["system_identifier"], "database": binding["database"],
               "release": manifest["release"], "scheduled_at": manifest["scheduled_at"],
               "phone_coverage_published": True}
    receipt_path = repo.path.parent / ".chronicle-restic-verified.json"
    saved = json.loads(read_identity(receipt_path, limit=4096) or "{}")
    if saved != receipt or saved["phone_coverage_published"] is not True:
        raise ValueError("missing verified target backup receipt")
    key = manifest["components"][-1]
    if (key["name"] != "chronicle-keyring.per" or type(key["bytes"]) is not int or key["bytes"] <= 0
            or backup.digest(repo.stream(key)) != {"bytes": key["bytes"], "sha256": backup.snapshot_id(key["sha256"])}):
        raise ValueError("target keyring backup changed")
    approval = consent.digest([decision, pin["snapshot"], pin["digest"], key["sha256"], receipt])

    def confirm():
        # The encrypted snapshots are immutable under the repository locks. Also recheck the
        # mounted files around COMMIT, since a complete inventory scan may have taken hours.
        backup.check_password_use(repo)
        journal = path.with_name(f'replacement-{decision["system_identifier"]}.json')
        completed = dict(record, completed=decision["manifest_id"])
        if (any(map(os.path.lexists, pending)) or backup.check_identity() != decision["system_identifier"]
                or read_identity(path, limit=16384) != json_text(pin).strip()
                or read_identity(journal, limit=16384) != json_text(completed).strip()
                or read_identity(receipt_path, limit=4096) != json_text(receipt).strip()
                or consent.authority(repo, manifest) != binding):
            raise ValueError("replacement approval changed")

    return key["sha256"], approval, confirm


def _grant_probe(record, manifest, keyring, approval):
    """An unsafe, stale or ambiguous state never returns an admissible value."""
    oid, timeline, boundary = record["oid"], record["timeline"], manifest["boundary"]
    if (type(oid) is not int or oid <= 0 or type(timeline) is not int or timeline <= 0
            or not re.fullmatch(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}", boundary) or re.fullmatch("0+/0+", boundary)):
        raise ValueError("invalid target identity or coverage boundary")
    return f"""
        SELECT CASE
            WHEN NOT has_database_privilege(app.oid, d.oid, 'CONNECT')
             AND NOT EXISTS (SELECT FROM unnest(s.setconfig) entry
                             WHERE starts_with(entry, 'chronicle.replacement_grant_sha256='))
            THEN 'closed'
            WHEN has_database_privilege(app.oid, d.oid, 'CONNECT')
             AND NOT has_database_privilege(app.oid, d.oid, 'CONNECT WITH GRANT OPTION')
             AND EXISTS (SELECT FROM aclexplode(d.datacl) a WHERE a.grantee = app.oid
                         AND a.grantor = d.datdba AND a.privilege_type = 'CONNECT' AND NOT a.is_grantable)
             AND d.xmin = s.xmin AND 'chronicle.replacement_grant_sha256={approval}' = ANY(s.setconfig)
            THEN 'granted' END
        FROM pg_database d JOIN pg_roles owner ON owner.oid = d.datdba
        JOIN pg_roles app ON app.rolname = 'chronicle_app'
        JOIN pg_roles m ON m.rolname = 'chronicle_maintenance'
        LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
        CROSS JOIN public.chronicle_coverage() c
        WHERE d.datname = current_database() AND d.oid = {oid} AND d.datallowconn AND NOT d.datistemplate
          AND owner.rolname = current_user AND owner.rolsuper AND current_user = session_user
          AND app.rolcanlogin AND NOT (app.rolsuper OR app.rolbypassrls OR app.rolcreaterole
                                       OR app.rolcreatedb OR app.rolreplication OR app.rolinherit)
          AND NOT (m.rolcanlogin OR m.rolsuper OR m.rolbypassrls OR m.rolcreaterole OR m.rolcreatedb OR m.rolreplication)
          AND NOT has_schema_privilege(app.oid, 'public', 'CREATE')
          AND NOT has_database_privilege(app.oid, d.oid, 'CREATE')
          AND NOT EXISTS (SELECT FROM pg_auth_members WHERE roleid IN (app.oid, m.oid, d.datdba)
                          OR member IN (app.oid, m.oid))
          AND NOT EXISTS (SELECT FROM pg_roles r WHERE r.oid NOT IN (d.datdba, app.oid)
                          AND has_database_privilege(r.oid, d.oid, 'CONNECT'))
          AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datid = d.oid
                          AND backend_type = 'client backend' AND pid <> pg_backend_pid())
          AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database = current_database())
          AND current_setting('server_version_num')::int / 10000 = 19 AND current_setting('fsync') = 'on'
          AND current_setting('pg_tde.wal_encrypt') = 'on' AND current_setting('pg_tde.cipher') = 'aes_256'
          AND current_setting('default_table_access_method') = 'tde_heap'
          AND EXISTS (SELECT FROM public.pg_tde_key_info() k JOIN public.pg_tde_list_all_database_key_providers() p
                      ON p.name = k.provider_name WHERE k.key_name = 'chronicle_key' AND p.type = 'file'
                      AND p.name = 'chronicle_keyring'
                      AND p.options->>'path' = '/var/lib/postgresql/tde-keyring/chronicle-keyring.per')
          AND encode(sha256(pg_read_binary_file('/var/lib/postgresql/tde-keyring/chronicle-keyring.per')), 'hex')
              = '{keyring}'
          AND c.system_identifier = (SELECT system_identifier FROM pg_control_system())
          AND c.timeline = {timeline} AND c.backed_up_through = '{boundary}'::pg_lsn
          AND (SELECT count(*) FROM public.backup_coverage) = 1
          AND NOT EXISTS (SELECT FROM public.consent_recovery_outbox WHERE durable_at IS NULL)
    """


def grant_replacement(repo, database, locator, expected):
    """Separately admit only the approved runtime role, with the launcher still holding ingress closed."""
    if (os.environ.get("CHRONICLE_PASSWORD_SOURCES") not in ("state", "state-mirror")
            or database.startswith("chronicle_restore_selfcheck_")):
        raise ValueError("expected an installed replacement and verified server password")
    with repo.consent_lock():
        backup.check_password_use(repo)
        record, manifest, binding, decision = backup.replacement_request(repo, database, locator, expected)
        keyring, approval, confirm = _activated_target(repo, record, manifest, binding, decision)
        probe = _grant_probe(record, manifest, keyring, approval)
        guard = backup.guard_sql(expected)
        oid = record["oid"]
        # recovery_target validates the name before interpolation and checks pre-grant isolation.
        target = backup.recovery_target(database, guard)
        before = selfcheck.psql(database, guard + probe)
        if before not in ("closed", "granted") or target != [oid, before == "closed"]:
            raise ValueError("unsafe replacement access, database, keyring or coverage")
        with _writer_fence(database, guard, oid, granting=True) as (owner, pid, xid):
            approved = {field: manifest[field] for field in ("inventory", "fingerprints")}
            if (consent.digest(approved) != record["inventory"] or backup.checked_catalog(database, guard) != "pg19-1"
                    or backup.inventory(database, guard) != approved or not backup.matches_live_consent(database, manifest)):
                raise ValueError("replacement data or consent changed after activation")
            confirm()

            def require_state(state):
                return f"""
                    DO $check$ BEGIN
                        PERFORM pg_stat_clear_snapshot();
                        IF pg_backend_pid() <> {pid} OR pg_current_xact_id()::xid::text <> '{xid}'
                            OR ({probe}) IS DISTINCT FROM '{state}'
                        THEN RAISE EXCEPTION 'replacement access or approval changed'; END IF;
                    END $check$;
                """

            # No GRANT on retry. A pre-existing CONNECT only counts if the exact grant and marker
            # still share one catalog transaction. A lost acknowledgement can safely be retried.
            change = "" if before == "granted" else f"""
                GRANT CONNECT ON DATABASE "{database}" TO chronicle_app;
                ALTER DATABASE "{database}" SET chronicle.replacement_grant_sha256 = '{approval}';
            """
            owner.stdin.write(f"""
                SET LOCAL synchronous_commit = on;
                LOCK TABLE pg_catalog.pg_database, pg_catalog.pg_db_role_setting,
                           pg_catalog.pg_authid, pg_catalog.pg_auth_members IN SHARE ROW EXCLUSIVE MODE;
                {require_state(before)}
                {change}
                {require_state("granted")}
                COMMIT;
            """)
            owner.stdin.flush()
        if selfcheck.psql(database, guard + probe) != "granted":
            raise ValueError("replacement grant could not be verified")
        confirm()
        return {"manifest_id": locator, "system_identifier": expected, "database": database,
                "oid": oid, "timeline": record["timeline"], "role": "chronicle_app", "connect": True}
