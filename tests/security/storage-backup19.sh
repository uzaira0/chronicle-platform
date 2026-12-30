#!/usr/bin/env bash
# Paired private PG19 rehearsal. No host ports, credentials, database or backup volumes.
set -euo pipefail
if [[ ${1:-} != --inside ]]; then
    cd "$(dirname "$0")/../.."
    release=selfhost/Dockerfile.backup
    private=selfhost/Dockerfile.backup19
    grep -Fxq "$(grep '^FROM ' selfhost/Dockerfile.postgres19)" "$private"
    grep -Fxq "$(grep '^COPY --from=restic/' "$release")" "$private"
    grep -Fxq "$(grep '^COPY backup-image/selfcheck.sh ' "$release")" "$private"
    diff -u <(sed -n '/^FROM golang:/,/^        -o \/out\/run-parts/p' "$release") \
            <(sed -n '/^FROM golang:/,/^        -o \/out\/run-parts/p' "$private")
    docker build -t chronicle-private-backup19:rehearsal -f "$private" selfhost
    backup=$(docker image inspect chronicle-private-backup19:rehearsal --format '{{.Id}}')
    python3 -B scripts/build-storage-postgres.py
    image=$(docker image inspect chronicle-private-postgres19:rehearsal --format '{{.Id}}')
    echo "Testing database $image and backup $backup"
    export POSTGRES_PASSWORD
    POSTGRES_PASSWORD=$(openssl rand -hex 24)
    cid=$(docker run --pull=never -d --network none --memory=2g --memory-swap=2g --cpus=2 \
        --tmpfs /var/lib/postgresql/tde-keyring:uid=26,gid=26,mode=0700 \
        -e POSTGRES_USER=offline_owner -e POSTGRES_DB=chronicle -e POSTGRES_PASSWORD \
        -e 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8' "$image")
    trap 'docker rm -fv "$cid" >/dev/null' EXIT
    for attempt in {1..75}; do
        if docker exec "$cid" pg_isready -qh 127.0.0.1 -U offline_owner -d chronicle; then break; fi
        if [[ $attempt == 75 ]]; then echo "PostgreSQL startup timed out" >&2; exit 1; fi
        sleep 1
    done
    sql() { docker exec -i "$cid" psql -XqAt -v ON_ERROR_STOP=1 -U offline_owner -d chronicle "$@"; }
    sql -f /opt/chronicle/init-db-roles.sql
    sql -c 'CREATE ROLE chronicle NOLOGIN'
    docker exec "$cid" bash /opt/chronicle/init-tde.sh --database-sql chronicle | sql
    docker exec "$cid" bash /opt/chronicle/db/storage-bootstrap/install.sh -q -U offline_owner -d chronicle
    docker run --rm --pull=never --network "container:$cid" --read-only --memory=1g --memory-swap=1g --cpus=2 \
        --tmpfs /tmp:mode=1777,size=64m --tmpfs /backups:uid=26,gid=26,mode=0700,size=512m \
        -v "$PWD/tests/security/storage-backup19.sh:/check.sh:ro" -e POSTGRES_PASSWORD \
        -e POSTGRES_USER=offline_owner -e POSTGRES_DB=chronicle -e POSTGRES_HOST=127.0.0.1 \
        "$backup" bash /check.sh --inside
    # Run against the disposable standalone cluster only, never the transfer fixture.
    python3 -IB - "$cid" <<'PY_KEY_CHANGE'
"""Run only against the private, disposable owner database from storage-backup19.sh."""
import subprocess
import sys

container = sys.argv[1]
sql = ["docker", "exec", "-i", container, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "offline_owner", "-d", "chronicle"]


def query(statement):
    return subprocess.check_output(sql, input=statement, text=True, timeout=15).strip()

identity = query("SELECT system_identifier FROM pg_control_system();")


def rotate(action, name):
    return subprocess.run(["bash", "-c", """
        source selfhost/rotate-secret.sh
        ROTATION_SYSTEM_ID=$1 ROTATION_POSTGRES_CONTAINER=$2 POSTGRES_USER=offline_owner
        "$3" "$4"
    """, "rotation", identity, container, action, name], stderr=subprocess.PIPE, text=True, timeout=40)


def active():
    return query("SELECT key_name FROM pg_tde_key_info();")


original = active()
assert original == "chronicle_key"
with subprocess.Popen(sql, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as lock:
    lock.stdin.write("DO $$ BEGIN PERFORM pg_advisory_lock_shared(83411,0); END $$; SELECT 'held';\n")
    lock.stdin.flush()
    assert lock.stdout.readline().strip() == "held"
    result = rotate("create_and_activate_tde_key", "chronicle_contended")
    assert result.returncode and "lock timeout" in result.stderr, result.stderr
    assert active() == original
    lock.stdin.close()
    assert lock.wait(timeout=15) == 0
result = rotate("create_and_activate_tde_key", "chronicle_contended")
assert result.returncode == 0, result.stderr
assert active() == "chronicle_contended"
result = rotate("tde_set_active_key", original)
assert result.returncode == 0, result.stderr
assert active() == original
print("PASS backup lock blocks a real principal key change, release permits rotation and rollback")
PY_KEY_CHANGE
    tested=$(docker image inspect "$image" --format '{{index .Config.Labels "org.chronicle.storage.context"}}')
    test "$tested" = "$(python3 -B scripts/build-storage-postgres.py --digest)"
    exit 0
fi

umask 077
if [[ ${2:-} == --stage-grant ]]; then
    # Only in the disposable vault. Supply the root-owned source and the checked server
    # copy that secrets-init normally stages. Never waive the installed password policy.
    python3 - <<'PY_STAGE'
import hashlib, json, os
from pathlib import Path

directory = Path("/tmp/enrollment")
owner = directory.stat()
assert os.geteuid() == 0 and owner.st_uid == 26
original = Path("/tmp/password1").read_bytes()
assert len(original) == 29 and hashlib.sha256(original).hexdigest() == json.loads(
    (directory / "setup.json").read_bytes())["hashes"][0]
source = directory / "backup-password-1"
with source.open("xb") as out:
    out.write(original)
assert source.read_bytes() == original
info = source.stat()
seconds, nanos = divmod(info.st_ctime_ns, 10**9)
stamp = f"{info.st_dev}:{info.st_ino}:{seconds}.{nanos:09}"
stage = Path("/tmp/grant-password")
stage.mkdir(mode=0o700)
for name, content in ((source.name, original), (source.name + ".sources", stamp.encode())):
    output = stage / name
    output.write_bytes(content)
    output.chmod(0o400)
    os.chown(output, owner.st_uid, owner.st_gid)
os.chown(stage, owner.st_uid, owner.st_gid)
PY_STAGE
    exit 0
fi
export CHRONICLE_POSTGRES_ID_FILE=/tmp/system-id POSTGRES_PASSWORD_FILE=/tmp/db-password
export RESTIC_PASSWORD_FILE=/tmp/password1 BACKUP_ON_START=TRUE MIN_FREE_DISK_GIB=0
export RELEASE_VERSION=development GOMAXPROCS=2 PGHOST="$POSTGRES_HOST" PGUSER="$POSTGRES_USER" PGDATABASE="$POSTGRES_DB"
export PGPORT="${POSTGRES_PORT:-5432}"
printf '%s' "$POSTGRES_PASSWORD" >"$POSTGRES_PASSWORD_FILE"
export PGPASSWORD="$POSTGRES_PASSWORD"
psql -XqAt -v ON_ERROR_STOP=1 -d postgres -c 'SELECT system_identifier FROM pg_control_system()' >"$CHRONICLE_POSTGRES_ID_FILE"
check_authority() {
    export CHRONICLE_RECEIPT_SOCKET=/tmp/authority-test.sock
    python3 - "${1:-2}" <<'PY_SOCKET'
import fcntl
from contextlib import ExitStack
import hashlib, os, socket, struct, subprocess, sys, time, uuid
from pathlib import Path
import restic_set as backup

db = backup.postgres()
source = backup.consent_source(db)
address = os.environ["CHRONICLE_RECEIPT_SOCKET"]
identity = f'{source["system_identifier"]} {source["timeline"]} {db}'.encode("ascii")
with subprocess.Popen([sys.executable, "/receipt_authority.py"]) as service:
    try:
        for attempt in range(100):
            if Path(address).is_socket():
                break
            time.sleep(.1)
        with ExitStack() as stack:
            # Hold the same exclusive lock as password verification. Send both requests before reading either.
            lock = stack.enter_context((Path(os.environ["BACKUP_DIR"]) / ".backup.lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            clients = []
            start = time.monotonic()
            for request in (identity + b"x", identity, identity):
                client = stack.enter_context(socket.socket(socket.AF_UNIX))
                client.settimeout(25)
                client.connect(address)
                client.sendall(request)
                client.shutdown(socket.SHUT_WR)
                clients.append(client)
            replies = []
            for client in clients:
                client.settimeout(25 - (time.monotonic() - start))
                with client.makefile("rb") as stream:
                    replies.append(stream.read())
            if sys.argv[1] == "isolated":
                if any(replies) or service.poll() is not None:
                    raise RuntimeError("expected live signing service to withhold replacement credentials")
                print("Offline replacement refused signing after verified backup.")
                sys.exit(0)
            expected = int(sys.argv[1])
            refused, reply, parallel = replies
            if refused or not reply or reply != parallel:
                raise RuntimeError("wrong identity accepted or concurrent receipt responses missing or different")
            generation, key, digest = struct.unpack(">Q16s32s", reply[:56])
            if generation != expected or hashlib.sha256(reply[56:]).digest() != digest:
                raise RuntimeError("receipt authority response differs")
            print("Verified receipt authority generation", generation, uuid.UUID(bytes=key),
                  "two queued requests under backup lock in %.3fs" % (time.monotonic() - start))
    finally:
        service.terminate()
        service.wait(timeout=5)
        Path(address).unlink(missing_ok=True)
PY_SOCKET
}

check_quarantine() {
    test "$(psql -XqAt -v ON_ERROR_STOP=1 -d postgres -c "
        SELECT NOT EXISTS (SELECT FROM pg_roles WHERE NOT rolsuper
                           AND has_database_privilege(oid, 'chronicle', 'CONNECT'))
           AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname = 'chronicle'
                           AND backend_type = 'client backend')")" = t
}

activate_and_check_pin() {
    python3 /restic_set.py activate-replacement "$first" "$target" | python3 -c '
import json, sys
r = json.load(sys.stdin)
assert r["activated"] is True and r["manifest_id"] == sys.argv[1] and r["system_identifier"] == sys.argv[2]' "$first" "$target"
    check_quarantine
    test ! -e "$CHRONICLE_CONSENT_AUTHORITY_DIR/publishing.json"
    python3 - "$first" "$target" "$manifest" "$1" <<'PY'
import json, os, sys
import restic_set as backup

repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
source = backup.consent_source(backup.postgres())
with repo.consent_lock():
    pin = json.loads(backup.consent_check.pin_path().read_bytes())
    binding = backup.consent_check.authority(repo, source)
    history = backup.consent_check.load_head(repo, binding, pin)
    decision = history["activation"]
    assert decision["manifest_id"] == sys.argv[1]
    assert decision["system_identifier"] == source["system_identifier"] == sys.argv[2]
    assert decision["source_manifest_id"] == sys.argv[3]
    assert pin["snapshot"] == sys.argv[4]
PY
}

grant_replacement() {
    CHRONICLE_PASSWORD_SOURCES=state RESTIC_PASSWORD_FILE=/tmp/grant-password/backup-password-1 \
        python3 /restic_set.py grant-replacement "$first" "$target"
}

app_sql() {
    PGPASSWORD="${POSTGRES_APP_PASSWORD:?missing target app password}" \
        psql -wXqAt -v ON_ERROR_STOP=1 -U chronicle_app -d chronicle -c "$1"
}

app_closed() {
    if app_sql 'SELECT 1' >/tmp/app-proof 2>/tmp/app-refusal; then
        echo "Application login unexpectedly accepted" >&2
        exit 1
    fi
    grep -Fq 'permission denied for database "chronicle"' /tmp/app-refusal
}

refuse_grant() {
    if grant_replacement >/tmp/proof 2>/tmp/refusal; then
        echo "Unexpected replacement grant" >&2
        exit 1
    fi
    grep -Fq "$1" /tmp/refusal
    app_closed
}

grant_transaction() {
    psql -XqAt -v ON_ERROR_STOP=1 -d postgres -c "
        SELECT d.xmin::text FROM pg_database d
        JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
        WHERE d.datname = 'chronicle' AND d.datallowconn AND d.xmin = s.xmin
          AND EXISTS (SELECT FROM unnest(s.setconfig) x
                      WHERE x ~ '^chronicle[.]replacement_grant_sha256=[0-9a-f]{64}$')
          AND EXISTS (SELECT FROM aclexplode(d.datacl) a WHERE a.privilege_type = 'CONNECT'
                      AND a.grantee = 'chronicle_app'::regrole AND a.grantor = d.datdba AND NOT a.is_grantable)
          AND NOT EXISTS (SELECT FROM pg_roles r WHERE r.oid NOT IN (d.datdba, 'chronicle_app'::regrole)
                          AND has_database_privilege(r.oid, d.oid, 'CONNECT'))"
}

check_runtime_grant() {
    local pin oid covered tx
    pin=$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")
    oid=$(psql -XqAt -v ON_ERROR_STOP=1 -c "SELECT oid FROM pg_database WHERE datname = current_database()")
    covered=$(psql -XqAt -v ON_ERROR_STOP=1 -c \
        "SELECT system_identifier, timeline, backed_up_through FROM public.chronicle_coverage()")
    app_closed
    # Even after activation, the operator must not admit another role, directly or by membership.
    psql -XqAt -v ON_ERROR_STOP=1 -c 'GRANT CONNECT ON DATABASE chronicle TO chronicle_admin'
    refuse_grant 'unsafe replacement access'
    psql -XqAt -v ON_ERROR_STOP=1 -c 'REVOKE CONNECT ON DATABASE chronicle FROM chronicle_admin'
    psql -XqAt -v ON_ERROR_STOP=1 -c 'GRANT chronicle_app TO chronicle_admin'
    refuse_grant 'unsafe replacement access'
    psql -XqAt -v ON_ERROR_STOP=1 -c 'REVOKE chronicle_app FROM chronicle_admin'
    psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=19 WHERE partition_index=0'
    refuse_grant 'replacement data or consent changed after activation'
    psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=17 WHERE partition_index=0'
    check_quarantine
    grant_replacement >/tmp/grant-proof
    tx=$(grant_transaction)
    [[ "$tx" =~ ^[1-9][0-9]*$ ]]
    # Treat the first response as lost. Recovery must observe the same committed grant.
    grant_replacement >/tmp/grant-replay
    test "$tx" = "$(grant_transaction)"
    test "$pin" = "$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")"
    python3 - "$first" "$target" "$oid" "$covered" <<'PY_GRANT'
import json, sys
from pathlib import Path

manifest, target, oid, coverage = sys.argv[1:]
system, timeline, boundary = coverage.split("|")
assert system == target and boundary not in ("", "0/0")
expected = {"manifest_id": manifest, "system_identifier": target, "oid": int(oid), "timeline": int(timeline),
            "database": "chronicle", "role": "chronicle_app", "connect": True}
for name in ("grant-proof", "grant-replay"):
    result = json.loads(Path("/tmp", name).read_bytes())
    assert result == expected and result["connect"] is True
PY_GRANT
    # Use an independently authenticated request-role session, never SET ROLE on the owner.
    test "$(app_sql "SELECT system_identifier, timeline, backed_up_through FROM public.chronicle_coverage()
        WHERE session_user = 'chronicle_app' AND current_user = session_user AND current_database() = 'chronicle'
          AND NOT has_database_privilege(current_database(), 'CONNECT WITH GRANT OPTION')
          AND NOT has_schema_privilege('public', 'CREATE')
          AND NOT has_table_privilege('public.backup_coverage', 'UPDATE')
          AND NOT has_function_privilege('public.chronicle_publish_coverage(bigint,integer,pg_lsn)', 'EXECUTE')")" = "$covered"
    echo "Planned grant admitted only the restricted application role. Retry preserved the exact grant and coverage."
}

if [[ ${2:-} == --source-lost ]]; then
    manifest=$(cat /tmp/selected-manifest)
    # Exercise the recovery input without either enrolled password before testing each saved copy.
    if RESTIC_PASSWORD_FILE=/dev/stdin python3 /restic_set.py verify "$manifest" \
        <<<"unrelated-recovery-password" >/tmp/unexpected-proof 2>/tmp/refusal; then
        echo "Recovery accepted an unrelated password" >&2
        exit 1
    fi
    grep -Eiq 'wrong password|no key found|incorrect password' /tmp/refusal
    test ! -s /tmp/unexpected-proof
    echo "Unrelated recovery password refused by the encrypted repository."
    for password in /tmp/password1 /tmp/password2; do
        proof=$(RESTIC_PASSWORD_FILE=/dev/stdin python3 /restic_set.py verify "$manifest" <"$password")
        python3 -c 'import json,sys; r=json.load(sys.stdin); assert r["restored"] and not r["continuity"] and r["manifest_id"] == sys.argv[1]' "$manifest" <<<"$proof"
    done
    test "$(psql -XqAt -c "SELECT count(*) FROM pg_database WHERE datname LIKE 'chronicle_restore_selfcheck_%'")" = 0
    echo "Without the independent authority neither password proved consent continuity."
    export CHRONICLE_CONSENT_AUTHORITY_DIR=/tmp/authority CHRONICLE_CONSENT_SETUP_FILE=/tmp/enrollment/setup.json
    export CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=/tmp/working-signing
    previous=$(cat /tmp/pre-withdrawal-manifest)
    test "$previous" != "$manifest"
    for password in /tmp/password1 /tmp/password2; do
        for selected in "$previous" "$manifest"; do
            proof=$(RESTIC_PASSWORD_FILE="$password" python3 /restic_set.py verify "$selected")
            python3 -c '
import json, sys
result = json.load(sys.stdin)
assert result["restored"] and result["manifest_id"] == sys.argv[1]
assert result["live_consent"] is False
assert result["continuity"] is (sys.argv[1] == sys.argv[2])' "$selected" "$manifest" <<<"$proof"
        done
        RESTIC_PASSWORD_FILE="$password" python3 /restic_set.py rehearse-restrictions "$previous" |
            python3 -c '
import json, sys
r = json.load(sys.stdin)
assert r["manifest_id"] == sys.argv[1] and r["activated"] is False
assert r["rehearsed"] == {"WITHDRAWAL": 2, "REVOKE": 2, "additional_keys": 0}' "$previous"
    done
    test "$(psql -XqAt -c "SELECT count(*) FROM pg_database WHERE datname LIKE 'chronicle_restore_selfcheck_%'")" = 0
    test "$(psql -XqAt -c 'SELECT count(*) FROM public.backup_coverage')" = 0
    test "$(psql -XqAt -c 'SELECT count(*) FROM public.study_participants')" = 0
    echo "Source removed. Both passwords rehearsed the restrictions on the stale set and verified the post-withdrawal set. No coverage on the replacement."
    exit 0
fi
if [[ ${2:-} == --seal-source || ${2:-} == --empty ]]; then
    export CHRONICLE_CONSENT_AUTHORITY_DIR=/tmp/authority CHRONICLE_CONSENT_SETUP_FILE=/tmp/enrollment/setup.json
    export CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE=/tmp/working-signing
    manifest=$(cat /tmp/selected-manifest)
fi
if [[ ${2:-} == --seal-source ]]; then
    source_id=$(cat "$CHRONICLE_POSTGRES_ID_FILE")
    target=${3:?missing target system identifier}
    test "$target" != "$source_id"
    python3 /restic_set.py status | python3 -c '
import json, sys
status = json.load(sys.stdin)
assert status["manifest_id"] == status["receipt"]["manifest_id"] == sys.argv[1]
assert status["system_identifier"] == status["receipt"]["system_identifier"] == sys.argv[2]
assert status["receipt"]["phone_coverage_published"] is True' "$manifest" "$source_id"
    psql -XqAt -v ON_ERROR_STOP=1 -d postgres <<'SQL'
REVOKE CONNECT ON DATABASE chronicle FROM PUBLIC;
SELECT format('REVOKE CONNECT ON DATABASE chronicle FROM %I', rolname)
FROM pg_roles WHERE NOT rolsuper AND has_database_privilege(oid, 'chronicle', 'CONNECT') \gexec
SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
WHERE datname = 'chronicle' AND backend_type = 'client backend';
SQL
    check_quarantine
    python3 /restic_set.py seal-source "$manifest" "$target" | python3 -c '
import json, sys
r = json.load(sys.stdin)
assert r["sealed"] is True and r["activated"] is False
assert r["manifest_id"] == sys.argv[1] and r["system_identifier"] == sys.argv[2] and r["target"] == sys.argv[3]' \
        "$manifest" "$source_id" "$target"
    sealed=$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")
    python3 /restic_set.py seal-source "$manifest" "$target" >/tmp/proof
    test "$sealed" = "$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")"
    test "$(psql -XqAt -v ON_ERROR_STOP=1 -d postgres -c "SELECT datallowconn FROM pg_database WHERE datname = 'chronicle'")" = f
    check_quarantine
    echo "Sealed the verified source for the selected empty replacement."
    exit 0
fi
if [[ ${2:-} == --empty ]]; then
    if [[ ${3:-} != --planned-handoff ]]; then
        mv /tmp/authority /tmp/source-restarted
        mv /tmp/interrupted-rotation /tmp/authority
        test -f /tmp/authority/publishing.json
    fi
    previous=$(cat /tmp/pre-withdrawal-manifest)
    # Never repurpose a pre-existing database. Keep the fixture's bootstrap intact
    # under a separate name, so only an absent destination can receive the restore.
    target=$(cat "$CHRONICLE_POSTGRES_ID_FILE")
    if python3 /restic_set.py recover-empty "$manifest" "$target" > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'already exists' /tmp/refusal
    psql -XqAt -v ON_ERROR_STOP=1 -d postgres -c 'ALTER DATABASE chronicle RENAME TO bootstrap_control'
    if CHRONICLE_OPTIONAL_REPOSITORY=/other/restic python3 /restic_set.py recover-empty "$manifest" "$target" > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'one required repository' /tmp/refusal
    if python3 /restic_set.py recover-empty "$previous" "$target" > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'latest same-release' /tmp/refusal
    if [[ ${3:-} != --planned-handoff ]]; then test -f /tmp/authority/publishing.json; fi
    cd /
    # Inject interruption before the rename and again before external head publication.
    python3 - "$manifest" "$target" <<'PY'
from unittest.mock import patch
import sys
import restic_set as backup

write = backup.write_json
def interrupt_publication(path, data):
    write(path, data)
    raise InterruptedError("after journal publication")

psql = backup.selfcheck.psql
def interrupt_rename(database, sql, *args, **kwargs):
    if "RENAME TO" in sql and "ALTER DATABASE" in sql:
        raise InterruptedError("before rename")
    return psql(database, sql, *args, **kwargs)

for failure, stage in (
    (patch.object(backup, "write_json", side_effect=interrupt_publication), "after journal publication"),
    (patch.object(backup.selfcheck, "psql", side_effect=interrupt_rename), "before rename"),
    (patch.object(backup.consent_check, "commit_head", side_effect=InterruptedError("before transfer")), "before transfer"),
    (patch.object(backup.consent_check, "publish_pin", side_effect=InterruptedError("before local pin")), "before local pin"),
):
    with failure:
        try:
            backup.entry(["recover-empty", *sys.argv[1:]])
        except InterruptedError as error:
            assert str(error) == stage
        else:
            raise AssertionError("recovery missed interruption")
    print("Interrupted " + stage)
PY
    # A remote successor cannot switch the local authority over a changed target.
    cp -p "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json" /tmp/source-head.json
    psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=19 WHERE partition_index=0'
    if python3 /restic_set.py recover-empty "$manifest" "$target" > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'replacement data changed' /tmp/refusal
    test -s "$CHRONICLE_CONSENT_AUTHORITY_DIR/publishing.json"
    test "$(sha256sum < /tmp/source-head.json)" = "$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")"
    psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=17 WHERE partition_index=0'
    for password in /tmp/password2 /tmp/password1; do
        RESTIC_PASSWORD_FILE="$password" python3 /restic_set.py recover-empty "$manifest" "$target" |
            python3 -c '
import json, sys
r = json.load(sys.stdin)
assert r["manifest_id"] == sys.argv[1] and r["system_identifier"] == sys.argv[2]
assert r["restored"] and not r["activated"] and not r["phone_coverage_published"]' "$manifest" "$target"
    done
    test "$(psql -XqAt -c 'SELECT count(*) FROM public.backup_coverage')" = 0
    test "$(psql -XqAt -c "SELECT count(*) FROM public.study_participants WHERE participation_status='NOT_ENROLLED'")" = 1
    test "$(psql -XqAt -c 'SELECT count(*) FROM public.api_keys WHERE is_revoked')" = 2
    test "$(psql -XqAt -c 'SELECT count(*) FROM public.mobile_withdrawal_requests')" = 2
    test "$(psql -XqAt -c 'SELECT seq FROM public.consent_cursor')" = 6
    test "$(psql -XqAt -c "SELECT has_database_privilege('chronicle_app',current_database(),'CONNECT')")" = f
    # A manual change must block both resumption and first backup publication.
    psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=18 WHERE partition_index=0'
    if python3 /restic_set.py recover-empty "$manifest" "$target" > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'replacement data changed' /tmp/refusal
    if BACKUP_KEEP_DAYS=all /backup.sh > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'no longer matches the approved recovery' /tmp/refusal
    psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=17 WHERE partition_index=0'
    # Stop after the replacement manifest is readable, before any coverage exists.
    BACKUP_KEEP_DAYS=all python3 - 8<>/backups/.backup.lock 9<>/backups/.selfcheck.lock <<'PY'
import json
from pathlib import Path
from unittest.mock import patch
import restic_set as backup

save = backup.Repository.save
def interrupt_save(repo, manifest, tag):
    locator = save(repo, manifest, tag)
    assert repo.status()["manifest_id"] == locator
    raise InterruptedError("after save")

with patch.object(backup.Repository, "save", interrupt_save):
    try:
        backup.entry(["scheduled"])
    except InterruptedError as error:
        assert str(error) == "after save"
    else:
        raise AssertionError("missed first replacement save")
assert json.loads(Path("/backups/.chronicle-scheduled.json").read_text())["replacement"]
PY
    # Losing the job timestamp cannot retire the independent recovery journal.
    rm /backups/.chronicle-scheduled.json
    psql -XqAt -v ON_ERROR_STOP=1 -c 'GRANT CONNECT ON DATABASE chronicle TO chronicle_app'
    if BACKUP_KEEP_DAYS=all /backup.sh > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'application connections allowed' /tmp/refusal
    test "$(psql -XqAt -c 'SELECT count(*) FROM public.backup_coverage')" = 0
    psql -XqAt -v ON_ERROR_STOP=1 -c 'REVOKE CONNECT ON DATABASE chronicle FROM chronicle_app'
    BACKUP_KEEP_DAYS=all /backup.sh
    first=$(python3 /restic_set.py status | python3 -c '
import json, sys
s = json.load(sys.stdin)
assert s["system_identifier"] == sys.argv[1] and s["receipt"]["phone_coverage_published"]
assert s["receipt"]["manifest_id"] == s["manifest_id"] != sys.argv[2]
print(s["manifest_id"])' "$target" "$manifest")
    test "$(psql -XqAt -c 'SELECT count(*) FROM public.backup_coverage b JOIN public.chronicle_coverage() c USING(system_identifier,timeline)')" = 1
    python3 - "$target" <<'PY'
import json, sys
from pathlib import Path
receipt = json.loads(Path("/backups/.chronicle-restic-verified.json").read_text())
journal = json.loads(Path("/tmp/authority/replacement-" + sys.argv[1] + ".json").read_text())
assert journal["completed"] == receipt["manifest_id"]
import os
import restic_set as backup

repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
with repo.consent_lock():
    head = json.loads(Path("/tmp/authority/head.json").read_bytes())
    history = backup.consent_check.load_head(repo, head["authority"], head)
    decision, material = backup.consent_check.receipt_material(repo, history)
    if (head["authority"]["system_identifier"] != sys.argv[1] or decision["generation"] != 2
            or decision["predecessor"] != head["authority"]["signing_sha256"]
            or json.loads(material)["retired"][0]["signingKeyId"] != head["authority"]["signing_key_id"]):
        raise RuntimeError("replacement lost receipt rotation")
    print("Recovered the decided receipt generation and retired verification key on the replacement.")
PY
    check_quarantine
    before=$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")
    if python3 /restic_set.py consent-ready > /tmp/proof 2>/tmp/refusal; then exit 1; fi
    grep -Fq 'offline replacement requires independent consent reconciliation' /tmp/refusal
    refuse_grant 'offline replacement requires independent consent reconciliation'
    check_quarantine
    if [[ ${3:-} != --planned-handoff ]]; then
        if python3 /restic_set.py activate-replacement "$first" "$target" > /tmp/proof 2>/tmp/refusal; then exit 1; fi
        grep -Fq 'no matching sealed source' /tmp/refusal
        refuse_grant 'offline replacement requires independent consent reconciliation'
        check_quarantine
    fi
    check_authority isolated
    test "$before" = "$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")"
    echo "Empty target recovered offline. Authority transferred once. Only the new backup published coverage."
    if [[ ${3:-} == --planned-handoff ]]; then
        # The repository recorded activation. The independent pin still reads as offline.
        activation_snapshot=$(python3 - "$first" "$target" <<'PY'
import sys
from unittest.mock import patch
import restic_set as backup

def interrupt(repo, binding, history, locator, *, read=None):
    assert history["activation"]["manifest_id"] == sys.argv[1]
    assert backup.consent_check.required_tip(repo) == locator
    print(locator)
    raise InterruptedError("before activation pin")

with patch.object(backup.consent_check, "publish_pin", side_effect=interrupt):
    try:
        backup.entry(["activate-replacement", *sys.argv[1:]])
    except InterruptedError as error:
        assert str(error) == "before activation pin"
    else:
        raise AssertionError("missed activation interruption")
PY
)
        test -s "$CHRONICLE_CONSENT_AUTHORITY_DIR/publishing.json"
        test "$before" = "$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")"
        refuse_grant 'unfinished backup or consent operation'
        check_quarantine
        # Revoking CONNECT cannot evict a session that is already open.
        python3 - "$first" "$target" <<'PY_BUSY'
import subprocess, sys
import restic_set as backup

database = backup.postgres()
with subprocess.Popen(backup.psql_command(database), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as client:
    try:
        client.stdin.write("SET ROLE chronicle_app; SELECT 1;\n")
        client.stdin.flush()
        assert client.stdout.readline().strip() == "1"
        try:
            backup.entry(["activate-replacement", *sys.argv[1:]])
        except ValueError as error:
            assert "active sessions" in str(error), error
        else:
            raise AssertionError("activated with an existing client")
    finally:
        client.stdin.close()
PY_BUSY
        psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=19 WHERE partition_index=0'
        if python3 /restic_set.py activate-replacement "$first" "$target" > /tmp/proof 2>/tmp/refusal; then exit 1; fi
        grep -Fq 'replacement data changed' /tmp/refusal
        test -s "$CHRONICLE_CONSENT_AUTHORITY_DIR/publishing.json"
        test "$before" = "$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")"
        psql -XqAt -v ON_ERROR_STOP=1 -c 'UPDATE public.id_gen SET lsb=17 WHERE partition_index=0'
        activate_and_check_pin "$activation_snapshot"
        test "$before" != "$(sha256sum < "$CHRONICLE_CONSENT_AUTHORITY_DIR/head.json")"
        activate_and_check_pin "$activation_snapshot"
        python3 /restic_set.py consent-ready
        check_authority 2
        check_quarantine
        echo "Planned handoff enabled consent and signing once. Application connections remain closed."
        check_runtime_grant
    fi
    exit 0
fi
if [[ ${2:-} == --withdrawal ]]; then
    cd /
    python3 -c 'from chronicle_ops.backup_setup import generate; print(generate(), end="")' >"$RESTIC_PASSWORD_FILE"
    python3 -c 'from chronicle_ops.backup_setup import generate; print(generate(), end="")' >/tmp/password2
else
    python3 -c 'import secrets; print(secrets.token_hex(32))' >"$RESTIC_PASSWORD_FILE"
    python3 -c 'import secrets; print(secrets.token_hex(32))' >/tmp/password2
fi
mkdir -m 700 /tmp/enrollment /tmp/authority
python3 /restic_set.py init - </tmp/password2 | python3 -c '
import hashlib, sys, json
from pathlib import Path
hashes = [hashlib.sha256(Path("/tmp/password" + slot).read_bytes().strip()).hexdigest() for slot in ("1", "2")]
json.dump({"entries": json.load(sys.stdin), "hashes": hashes}, open("/tmp/enrollment/setup.json", "w"))'
if [[ ${2:-} == --initialize-only ]]; then
    cd /
    # shellcheck source=tests/security/fixtures/restic-withdrawal.sh
    source /restic-withdrawal.sh --initialize-only
    exit 0
fi
/backup.sh
python3 /selfcheck.py health
python3 /restic_set.py keyring-check
manifest=$(python3 /restic_set.py status | python3 -c '
import sys, json
status = json.load(sys.stdin)
assert status["receipt"]["manifest_id"] == status["manifest_id"]
assert status["receipt"]["phone_coverage_published"] is False
print(status["manifest_id"])')
RESTIC_PASSWORD_FILE=/dev/stdin python3 /restic_set.py verify "$manifest" </tmp/password2
test "$(psql -XqAt -c "SELECT count(*) FROM pg_database WHERE datname LIKE 'chronicle_restore_selfcheck_%'")" = 0
echo "PG19 encrypted backup verified with both passwords"
(cd / && python3 -I - <<'PY_MAINTENANCE'
import sys
sys.path.insert(0, "/")
from restic_set import backup_maintenance_lock, postgres, selfcheck

database = postgres()
def maintenance_available():
    return selfcheck.psql(database, "SELECT pg_try_advisory_xact_lock(83411, 0);", timeout=10) == "t"

assert maintenance_available()
with backup_maintenance_lock(database) as confirm:
    confirm()
    assert not maintenance_available()
assert maintenance_available()
try:
    with backup_maintenance_lock(database):
        assert not maintenance_available()
        raise InterruptedError()
except InterruptedError:
    pass
assert maintenance_available()
print("PASS PG19 maintenance lock excludes key changes and partition maintenance, releases on success and interruption")
PY_MAINTENANCE
)

if [[ ${2:-} == --withdrawal ]]; then
    cd /
    psql -XqAt -v ON_ERROR_STOP=1 -c "INSERT INTO public.studies(study_id,title) VALUES (gen_random_uuid(),'Recovery')"
    # shellcheck disable=SC2034 # Read by the sourced withdrawal fixture.
    coverage_before=$(psql -XqAt -c 'TABLE public.backup_coverage')
    # shellcheck source=tests/security/fixtures/restic-withdrawal.sh
    source /restic-withdrawal.sh --check-authority
    printf '%s\n' "${confirmed:?withdrawal fixture did not verify a manifest}" >/tmp/pre-withdrawal-manifest
    # Both fixtures run on the same day. Keep the earlier set for the stale-consent check.
    BACKUP_KEEP_DAYS=all /backup.sh
    python3 /restic_set.py status | python3 -c '
import sys, json
result = json.load(sys.stdin)
assert result["receipt"]["phone_coverage_published"] is True
assert result["manifest_id"] == result["receipt"]["manifest_id"]
print(result["manifest_id"])' >/tmp/selected-manifest
    # Rotate after withdrawal. Lose the publisher after the remote decision, before the local switch.
    interrupted=0
    python3 - <<'PY_ROTATE' || interrupted=$?
import os
from unittest.mock import patch
import restic_set as backup

db = backup.postgres()
repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
identity, timeline, _, _ = backup.selfcheck.psql(db, backup.PAIR).split("|")
source = {"system_identifier": identity, "timeline": int(timeline), "database": db}
with patch.object(backup.consent_check, "publish_pin", side_effect=lambda *_, read=None: os._exit(74)):
    backup.consent_check.rotate_receipts(repo, db, source, 1)
PY_ROTATE
    test "$interrupted" = 74
    test -f /tmp/authority/publishing.json
    # Preserve the crash state for the empty replacement. A separate copy exercises source restart.
    cp -Rp /tmp/authority /tmp/interrupted-rotation
    python3 /restic_set.py consent-ready
    test ! -e /tmp/authority/publishing.json
    check_authority
    printf 'unchanged\n' >/tmp/smoke-marker.first
fi
