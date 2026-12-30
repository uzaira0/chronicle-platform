"""Encrypted Chronicle logical sets. Only a restored and compared set gets a manifest."""

import fcntl
import hashlib
import hmac
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import consent_check
import selfcheck
from chronicle_ops.dump import CONVERTED_CATALOG_GATE_SQL, SESSION_CUTOFF_SQL, backup_verify_timeout
from chronicle_ops.partitions import ACTIVE
from chronicle_ops.receipts import sync_directory, write_json, write_text

SCHEDULED = "chronicle-scheduled"
PRE_ROTATION = "chronicle-pre-rotation"
COMPONENT = "chronicle-component"
MANIFEST = "manifest.json"
CONVERTED = "pg19-1+v17-converted+v17-cutover-approved"
COPY_OPTIONS = (" -c TimeZone=UTC -c DateStyle=ISO,YMD -c IntervalStyle=postgres -c extra_float_digits=1"
                " -c bytea_output=hex -c max_parallel_workers_per_gather=0 -c statement_timeout=0")
UTC = timezone.utc  # noqa: UP017 - the backup image runs Python 3.9
LEAF = r"public\.android_sensor_bursts_s[0-9]+_[0-9]{4}w[0-9]{2}"


def snapshot_id(value):
    if not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError("expected a full restic ID")
    return value


def digest(command, output=None):
    checksum = hashlib.sha256()
    size = 0
    with subprocess.Popen(command, stdout=subprocess.PIPE) as producer:
        stream = producer.stdout
        assert stream
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(data)
            size += len(data)
            if output:
                output.write(data)
        if producer.wait():
            raise RuntimeError("backup stream producer failed")
    return {"sha256": checksum.hexdigest(), "bytes": size}


def _restic_output(command, *, pass_fds, stdin=None, data=None):
    # check_output sends SIGKILL on a Python alarm, stranding Restic's repository lock.
    with subprocess.Popen(command, stdin=subprocess.PIPE if data is not None else stdin,
                          stdout=subprocess.PIPE, pass_fds=pass_fds) as child:
        try:
            output, _ = child.communicate(data)
        except BaseException:
            # Drain stdout while Restic releases its lock, even on a second timeout signal.
            blocked = (signal.SIGTERM, signal.SIGALRM, signal.SIGINT, signal.SIGHUP)
            previous = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
            try:
                child.terminate()
                try:
                    child.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous)
            raise
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, command, output)
        return output


class Repository:
    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_absolute() or self.path.resolve() != self.path or self.path == Path("/"):
            raise ValueError("use an absolute mounted repository path without symlinks")
        self._identity = None
        self.primary_key_hint = None
        self._consent_fds = ()

    def command(self, *args, password=None):
        # Restic opens the encrypted repository on every command. Try the enrolled primary slot first
        # without changing password verification or the independent second-password recovery path.
        hint = () if password is not None or self.primary_key_hint is None else (
            "--key-hint", snapshot_id(self.primary_key_hint))
        return ["restic", "--no-cache", "-r", str(self.path), "--password-file",
                str(password or os.environ["RESTIC_PASSWORD_FILE"]), *hint, *args]

    def run(self, *args, data=None, password=None):
        command = self.command(*args, password=password)
        if data is not None and self._consent_fds:
            # A killed pipe writer looks like a successful EOF to Restic. Hand it the entire
            # history on an anonymous file in the sidecar's tmpfs before it can publish.
            with tempfile.TemporaryFile() as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                stream.seek(0)
                return _restic_output(command, stdin=stream, pass_fds=self._consent_fds)
        return _restic_output(command, data=data, pass_fds=self._consent_fds)

    def check_integrity(self):
        # Restic 0.19.1 reserves exit 12 for an incorrect password. I/O failures prove nothing.
        probe = subprocess.run(self.command("cat", "config", password="/dev/stdin"),
                               input=uuid.uuid4().hex.encode() + b"\n",
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if probe.returncode != 12:
            raise ValueError("could not confirm rejection of an incorrect backup password")
        # A receipt lookup can briefly hold a shared Restic lock during verification.
        self.run("check", "--retry-lock", "30s")
        # Restic ignores unrelated files, including a loose dump copied into the repository.
        from chronicle_ops.storage import loose_dump
        if loose_dump(self.path, skip_repository=False):
            raise ValueError("possible unencrypted database dump inside backup repository")

    def keys(self, password=None):
        return json.loads(self.run("key", "list", "--json", password=password))

    def initialize(self, second):
        first = Path(os.environ["RESTIC_PASSWORD_FILE"])
        for path in (first, Path(second)):
            if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or self.path in path.parents:
                raise ValueError("use private password files outside the repository")
        passwords = {path.read_bytes().rstrip(b"\r\n") for path in (first, Path(second))}
        if len(passwords) != 2 or any(not pw or b"\n" in pw or b"\r" in pw for pw in passwords):
            raise ValueError("choose two independent backup passwords")
        if not (self.path / "config").exists():
            if self.path.exists() and any(self.path.iterdir()):
                raise ValueError("refusing to initialize a nonempty directory")
            self.run("init")
        primary = self.keys()
        if len(primary) == 1:
            self.run("key", "add", "--new-password-file", str(second))
        first_id, = (row["id"] for row in primary if row["current"])
        second_id, = (row["id"] for row in self.keys(second) if row["current"])
        if first_id == second_id:
            raise ValueError("two distinct restic keys required")
        return {"repository_id": self.identity(), "key1_id": snapshot_id(first_id), "key2_id": snapshot_id(second_id)}

    def identity(self):
        if self._identity is None:
            self._identity = snapshot_id(json.loads(self.run("cat", "config"))["id"])
        return self._identity

    def snapshots(self):
        return json.loads(self.run("snapshots", "--json"))

    @staticmethod
    def check_dependencies(snapshots, locator, manifest, *tags):
        available = {row["id"]: (row.get("tags"), row.get("paths")) for row in snapshots}
        if (not manifest["components"] or not any(available.get(locator) == ([tag], ["/" + MANIFEST]) for tag in tags)
                or any(available.get(snapshot_id(part["snapshot"])) != ([COMPONENT], ["/" + part["name"]])
                       for part in manifest["components"])):
            raise ValueError("incomplete backup manifest")

    def status(self):
        keys = [snapshot_id(row["id"]) for row in self.keys()]
        snapshots = self.snapshots()
        candidates = [s for s in snapshots if s.get("tags") == [SCHEDULED]]
        latest = max(candidates, key=lambda s: s["time"], default=None)
        manifest = self.load(latest["id"]) if latest else {}
        if latest:
            self.check_dependencies(snapshots, latest["id"], manifest, SCHEDULED)
        password = Path(os.environ["RESTIC_PASSWORD_FILE"]).read_bytes().strip()
        return {"password_hash_prefix": hashlib.sha256(password).hexdigest()[:5], "empty": not snapshots,
                "repository_id": self.identity(), "registered_keys": len(keys), "key_ids": keys,
                "manifest_id": latest["id"] if latest else None,
                **{field: manifest.get(field) for field in ("scheduled_at", "system_identifier", "database", "release")}}

    def backup(self, name, tag, *args, data=None):
        result = self.run("backup", "--json", "--stdin-filename", name, "--tag", tag, *args, data=data)
        summary = json.loads(result.splitlines()[-1])
        if summary["message_type"] != "summary" or summary["total_files_processed"] != 1:
            raise RuntimeError("incomplete restic backup")
        return snapshot_id(summary["snapshot_id"])

    def stream(self, part):
        return self.command("dump", snapshot_id(part["snapshot"]), "/" + part["name"])

    def component(self, role, command):
        name = role + ".dump"
        locator = self.backup(name, COMPONENT, "--stdin-from-command", "--", *command)
        part = {"name": name, "snapshot": locator}
        part.update(digest(self.stream(part)))
        if not part["bytes"]:
            raise ValueError("empty database archive")
        return part

    def load(self, locator):
        manifest = json.loads(self.run("dump", snapshot_id(locator), "/" + MANIFEST))
        if manifest["repository_id"] != self.identity():
            raise ValueError("wrong repository for manifest")
        return manifest

    def save(self, manifest, tag=SCHEDULED):
        if manifest["repository_id"] != self.identity():
            raise ValueError("wrong repository for manifest")
        stamp = manifest["scheduled_at"]
        locator = self.backup(MANIFEST, tag, "--time", stamp, "--stdin", data=json.dumps(manifest).encode())
        if self.load(locator) != manifest:
            raise RuntimeError("restic manifest readback failed")
        self.check_dependencies(self.snapshots(), locator, manifest, tag)
        return locator

    @contextmanager
    def consent_lock(self, *, reader=False, wait_seconds=0):
        # Serialize head publication through SQL acknowledgment, including across sidecars.
        with (self.path.parent / ".consent.lock").open("rb" if reader else "a") as lock:
            if reader:
                deadline = time.monotonic() + wait_seconds
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise
                        time.sleep(min(0.05, remaining))
                yield
                return
            fcntl.flock(lock, fcntl.LOCK_EX)
            # An orphaned Restic publisher must finish before a retry can observe its snapshot.
            self._consent_fds = (lock.fileno(),)
            try:
                yield
            finally:
                self._consent_fds = ()

    def retain(self, current, source_id, elapsed=-1):
        limits = [os.environ["BACKUP_KEEP_" + unit] for unit in ("DAYS", "WEEKS", "MONTHS")]
        if "all" in limits or not any(map(int, limits)):
            return
        # A sudden clock change cannot age out earlier sets before their full retention span.
        if 0 <= elapsed < 86400 * max((int(n) + 1) * days for n, days in zip(limits, (1, 7, 31)) if int(n)):
            return
        options = [f"--keep-{unit}={value}" for unit, value in zip(("daily", "weekly", "monthly"), limits)]
        groups = json.loads(self.run("forget", "--json", "--dry-run", "--group-by", "", "--tag", SCHEDULED, *options))
        expired = {snapshot_id(s["id"]) for group in groups for s in group["remove"] or []}
        snapshots = self.snapshots()
        kept: set[str] = set()
        components = set()
        for row in snapshots:
            sid = snapshot_id(row["id"])
            if row.get("tags") == [COMPONENT]:
                components.add(sid)
            elif row["paths"] == ["/" + MANIFEST]:
                manifest = self.load(sid)
                if row.get("tags") != [SCHEDULED] or manifest["system_identifier"] != source_id or sid == current:
                    expired.discard(sid)
                if sid not in expired:
                    kept.update(snapshot_id(part["snapshot"]) for part in manifest["components"])
            elif sid in expired:
                raise ValueError("unrecognized scheduled snapshot")
        if current not in {s["id"] for s in snapshots} or not kept or not kept <= components:
            raise ValueError("retained manifest dependency missing")
        if check_identity() != source_id:
            raise ValueError("cluster identity changed during retention")
        # Forget references first. A crash can leave extra data, never a dangling manifest.
        if expired or components - kept:
            with self.consent_lock():
                for ids in (expired, components - kept):
                    if ids:
                        self.run("forget", *sorted(ids))
                self.run("prune")


# Stable relation labels and ordered COPY from the capacity-model recovery drill.
APP_RELATIONS_SQL = r"""SELECT c.*, n.nspname, format('%I.%I', n.nspname, c.relname) AS label
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname IN ('public', 'chronicle_v17')
    AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')"""
TABLES_PK_SQL = f"""WITH app AS ({APP_RELATIONS_SQL})
SELECT json_build_array(nspname, relname, label, coalesce((SELECT string_agg(quote_ident(a.attname), ', ' ORDER BY k.ord)
    FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
    WHERE i.indrelid = c.oid AND i.indisprimary AND k.ord <= i.indnkeyatts), ''))
  FROM app c WHERE c.relkind IN ('r', 'm') AND c.label <> 'public.backup_coverage' ORDER BY c.label"""
# TOAST names contain cluster-local OIDs. Identify them by the owning table and kind.
RELATION_INVENTORY_SQL = f"""WITH app AS ({APP_RELATIONS_SQL}),
  toast AS (SELECT t.oid, a.label || ' TOAST' AS label, t.relname, a.label AS owner
    FROM app a JOIN pg_class t ON t.oid = a.reltoastrelid),
  rels AS (SELECT a.oid, a.label, a.relkind, coalesce(tbl.label, owner.label) AS owner, false AS toast
    FROM app a LEFT JOIN pg_index i ON i.indexrelid = a.oid LEFT JOIN app tbl ON tbl.oid = i.indrelid
    LEFT JOIN pg_depend d ON a.relkind = 'S' AND d.classid = 'pg_class'::regclass AND d.objid = a.oid
      AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a','i')
    LEFT JOIN app owner ON owner.oid = d.refobjid
    UNION ALL SELECT oid, label, 't', owner, true FROM toast
    UNION ALL SELECT c.oid, t.label || ' index' || CASE WHEN c.relname = t.relname || '_index' THEN ''
           ELSE format(' %I', c.relname) END, 'i', t.label, true
    FROM toast t JOIN pg_index i ON i.indrelid = t.oid JOIN pg_class c ON c.oid = i.indexrelid),
  inventory AS (SELECT r.*, r.relkind IN ('r','m','i','t','S') AS stored,
    ARRAY(SELECT p.label FROM pg_inherits i JOIN rels p ON p.oid = i.inhparent
      WHERE i.inhrelid = r.oid ORDER BY i.inhseqno) AS parents FROM rels r)
SELECT json_build_array(label, relkind, owner, parents, stored, toast,
  CASE WHEN stored THEN public.pg_tde_is_encrypted(oid) IS TRUE END)
FROM inventory ORDER BY label"""
PARTITIONS = r"""
SELECT json_build_array('public.' || c.relname, c.relfilenode,
    substring(pg_get_expr(c.relpartbound, c.oid) FROM 'TO \(''([^'']+)''\)')::timestamptz)
FROM pg_partition_tree('public.android_sensor_bursts') p
JOIN pg_class c ON c.oid=p.relid WHERE p.isleaf ORDER BY c.relname
"""
PAIR = """SELECT system_identifier, timeline, current_lsn, inet_server_addr()
FROM public.chronicle_coverage();"""


def psql_command(database):
    return ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-d", database]


def check_identity():
    path = Path(os.environ["CHRONICLE_POSTGRES_ID_FILE"])
    identity = path.read_text().strip()
    if (path.is_symlink() or not re.fullmatch("[1-9][0-9]{0,19}", identity)
            or identity != os.environ.get("CHRONICLE_EXPECTED_POSTGRES_ID", identity)):
        raise ValueError("invalid or changed PostgreSQL cluster identity")
    return identity


def guard_sql(identity):
    return f"""DO $$ BEGIN
IF (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) IS DISTINCT FROM '{identity}'
THEN RAISE EXCEPTION 'PostgreSQL cluster identity mismatch'; END IF; END $$;
"""


@contextmanager
def snapshot(database, *, checking=False):
    env = dict(os.environ, PGOPTIONS=os.environ["PGOPTIONS"] + " -c idle_in_transaction_session_timeout=0")
    with subprocess.Popen(psql_command(database), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, env=env) as owner:
        assert owner.stdin and owner.stdout
        try:
            # In autocommit, before the snapshot. A mark inside the transaction can cover later commits.
            owner.stdin.write(PAIR + "\n")
            owner.stdin.flush()
            identity, timeline, boundary, address = owner.stdout.readline().strip().split("|")
            if identity != check_identity() or not re.fullmatch(r"[0-9A-F]+/[0-9A-F]+", boundary):
                raise ValueError("unexpected backup source")
            if address:
                os.environ["PGHOSTADDR"] = address
            owner.stdin.write("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\nSELECT pg_export_snapshot();\n")
            owner.stdin.flush()
            sid = owner.stdout.readline().strip()
            if not re.fullmatch(r"[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+", sid):
                raise ValueError("source snapshot unavailable")
            if not checking and os.environ.get("BACKUP_ON_START") == "TRUE" and "POSTGRES_DBS" in os.environ:
                Path(os.environ["BACKUP_SUCCESS_MARKER"] + ".first").write_text(f"{database}\n{identity}\n")
            yield sid, {"system_identifier": identity, "timeline": int(timeline), "boundary": boundary}
            owner.stdin.write("COMMIT;\n\\q\n")
            owner.stdin.close()
            if owner.wait():
                raise RuntimeError("source snapshot failed")
        finally:
            if owner.poll() is None:
                owner.terminate()


def snapshot_sql(sid):
    return f"SET TRANSACTION SNAPSHOT '{sid}';\n"


def rows(database, sql):
    return [json.loads(line) for line in selfcheck.read(database, sql).splitlines()]


def fingerprint(database, prefix, table, key):
    order = key or '(x.*)::text COLLATE "C"'
    sql = prefix + f"COPY (SELECT * FROM {table} x ORDER BY {order}) TO STDOUT"
    return digest(psql_command(database) + ["-c", selfcheck.read_sql(sql)])


def inventory(database, prefix):
    relations = rows(database, prefix + RELATION_INVENTORY_SQL)
    if not relations or any(r[4] and r[6] is not True for r in relations):
        raise ValueError("missing or unencrypted relation")
    hashes = {table: fingerprint(database, prefix, table, key)
              for _, _, table, key in rows(database, prefix + TABLES_PK_SQL)}
    if not hashes:
        raise ValueError("no application tables")
    return {"inventory": relations, "fingerprints": hashes}


KEYRING_STAGE = Path("/run/chronicle-keyring")


def keyring_generation(database, *, verify=False):
    """The running server can still report cached generations after losing the file."""
    from chronicle_ops.key_recovery import generation_sql, read_generation

    identity = check_identity()
    result = selfcheck.psql(database, guard_sql(identity) + generation_sql(verify=verify))
    generation = read_generation(result)
    if generation["database"] != database or generation["system_identifier"] != identity:
        raise ValueError("unexpected keyring source")
    return generation


def verified_keyring_proof(manifest):
    """Only generation-bound fresh PG19 sets can supply a physical keyring."""
    proof = manifest.get("keyring_proof")
    parts = manifest["components"]
    if (manifest.get("schema_rank") != "pg19-1" or not isinstance(proof, dict)
            or set(proof) != {"database", "database_oid", "system_identifier", "timeline",
                              "database_key", "server_key", "sha256"}
            or any(proof[k] != manifest[k] for k in ("database", "system_identifier", "timeline"))
            or type(manifest["timeline"]) is not int or type(proof["timeline"]) is not int or proof["timeline"] <= 0
            or type(proof["database_oid"]) is not int or not 0 < proof["database_oid"] < 2**32
            or len(parts) < 2 or parts[0]["name"] != "daily.dump" or parts[-1]["name"] != "chronicle-keyring.per"
            or any(part["name"] == "chronicle-keyring.per" for part in parts[:-1])
            or type(parts[-1]["bytes"]) is not int or parts[-1]["bytes"] <= 0
            or not isinstance(proof["sha256"], str) or proof["sha256"] != parts[-1]["sha256"]
            or not re.fullmatch("[a-f0-9]{64}", proof["sha256"])):
        raise ValueError("missing or inconsistent keyring proof")
    for scope, provider in (("database_key", "chronicle_keyring"), ("server_key", "chronicle_wal")):
        key = proof[scope]
        if (not isinstance(key, dict) or set(key) != {"provider_id", "provider_name", "key_name", "key_creation_time"}
                or key["provider_name"] != provider or type(key["provider_id"]) is not int
                or not isinstance(key["key_name"], str) or not isinstance(key["key_creation_time"], str)
                or not re.fullmatch("[a-zA-Z0-9_-]{1,100}", key["key_name"])
                or not re.fullmatch(r"[1-9][0-9]*(?:[.][0-9]{1,6})?", key["key_creation_time"])):
            raise ValueError("invalid keyring generation")
    return proof


def stage_keyring(repo, database, locator, nonce):
    from chronicle_ops.database_identity import read_identity

    if not re.fullmatch("[0-9a-f]{32}", nonce) or repo.path.parent != Path(os.environ["BACKUP_DIR"]):
        raise ValueError("expected the operator staging request and required repository")
    receipt_path = repo.path.parent / ".chronicle-restic-verified.json"
    receipt = json.loads(read_identity(receipt_path, limit=4096) or "{}")
    manifest = repo.load(snapshot_id(locator))
    proof = verified_keyring_proof(manifest)
    if (receipt.get("manifest_id") != locator or manifest["repository_id"] != repo.identity()
            or any(receipt.get(k) != manifest[k] for k in
                   ("repository_id", "system_identifier", "database", "scheduled_at", "release"))
            or repo.status()["manifest_id"] != locator):
        raise ValueError("expected the latest verified scheduled keyring")
    generation = {k: v for k, v in proof.items() if k != "sha256"}
    if keyring_generation(database) != generation:
        raise ValueError("live keyring generation differs from backup")
    part = manifest["components"][-1]
    data = repo.run("dump", snapshot_id(part["snapshot"]), "/chronicle-keyring.per")
    if (len(data) != part["bytes"] or hashlib.sha256(data).hexdigest() != proof["sha256"]
            or keyring_generation(database) != generation or repo.status()["manifest_id"] != locator
            or json.loads(read_identity(receipt_path, limit=4096) or "{}") != receipt):
        raise ValueError("keyring or backup selection changed")
    directory = os.open(KEYRING_STAGE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or os.listdir(directory):
            raise ValueError("expected an empty private keyring staging volume")
        fd = os.open("candidate", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)
    return {"manifest_id": locator, "repository_id": repo.identity(), "keyring_proof": proof, "bytes": len(data)}


def keyring(repo, database, expected=None):
    # The PostgreSQL server reads its own private keyring. The sidecar never mounts it.
    data = bytes.fromhex(selfcheck.psql(database, guard_sql(check_identity()) + """
        SELECT encode(pg_catalog.pg_read_binary_file(
            '/var/lib/postgresql/tde-keyring/chronicle-keyring.per'), 'hex');
    """))
    checksum = hashlib.sha256(data).hexdigest()
    if not data or expected is not None and expected != checksum:
        raise ValueError("keyring digest mismatch")
    name = "chronicle-keyring.per"
    tag = COMPONENT if expected is None else "chronicle-rotation-keyring"
    locator = repo.backup(name, tag, "--stdin", data=data)
    if digest(repo.command("dump", locator, "/" + name)) != {"bytes": len(data), "sha256": checksum}:
        raise ValueError("keyring readback failed")
    return {"name": name, "snapshot": locator, "bytes": len(data), "sha256": checksum}


def keyring_check(repo, database):
    expected = selfcheck.psql(database, guard_sql(check_identity()) + """
        SELECT encode(sha256(pg_catalog.pg_read_binary_file(
            '/var/lib/postgresql/tde-keyring/chronicle-keyring.per')), 'hex');
    """)
    latest = repo.status()["manifest_id"]
    if latest:
        manifest = repo.load(latest)
        key = manifest["components"][-1]
        if (manifest["system_identifier"] == check_identity() and key["name"] == "chronicle-keyring.per"
                and key["sha256"] == expected and key["bytes"] > 0
                and digest(repo.stream(key)) == {"bytes": key["bytes"], "sha256": expected}):
            return
    rotations = [s for s in repo.snapshots() if s.get("tags") == ["chronicle-rotation-keyring"]]
    if rotations:
        locator = snapshot_id(max(rotations, key=lambda s: s["time"])["id"])
        found = digest(repo.command("dump", locator, "/chronicle-keyring.per"))
        if found["bytes"] and found["sha256"] == expected:
            return
    raise ValueError("verified keyring does not match this database")


def leaves(database, prefix):
    found = {}
    for name, node, end in rows(database, prefix + PARTITIONS):
        if not re.fullmatch(LEAF, name) or not end:
            raise ValueError("unexpected sensor partition")
        found[name] = (node, datetime.fromisoformat(end))
    return found


def partition(repo, database, sid, name, node, checksum, closed):
    part = repo.component(name, ["pg_dump", "-Fc", "-d", database, "--snapshot=" + sid,
                                 "--data-only", "--strict-names", "--table=" + name])
    return dict(part, table=name, node=node, fingerprint=checksum, closed=closed)


def storage_baseline(database, prefix):
    baseline = selfcheck.read(database, prefix + ACTIVE + """
        SELECT string_agg(baseline, '+' ORDER BY baseline COLLATE "C") FROM public.chronicle_storage_history
    """)
    if baseline not in ("pg19-1", CONVERTED):
        raise ValueError("unexpected PostgreSQL storage baseline")
    return baseline


def checked_catalog(database, prefix):
    baseline = storage_baseline(database, prefix)
    gate = selfcheck.CATALOG_GATE_SQL
    if baseline == CONVERTED:
        gate = CONVERTED_CATALOG_GATE_SQL + """
            DO $$ BEGIN
                IF EXISTS (SELECT FROM pg_roles
                    WHERE rolname IN ('chronicle','chronicle_app','chronicle_admin','chronicle_maintenance')
                    AND has_schema_privilege(oid, 'chronicle_v17', 'USAGE,CREATE')) THEN
                    RAISE EXCEPTION 'Restricted archive accessible to runtime role';
                END IF;
            END $$;
        """
    selfcheck.psql(database, selfcheck.read_sql(prefix + gate), False)
    return baseline


def closed_partitions(repo, database, started, previous):
    prefix = guard_sql(check_identity())
    candidates = {table for table, (_, end) in leaves(database, prefix).items() if end <= started}
    if not candidates:
        return {}, None
    prior = {part["table"]: part for part in previous.get("components", []) if part.get("closed")}
    closed = {}
    with snapshot(database) as (sid, pair):
        sql = snapshot_sql(sid)
        version = storage_baseline(database, sql)
        keys = {table: key for _, _, table, key in rows(database, sql + TABLES_PK_SQL)}
        for table, (node, end) in leaves(database, sql).items():
            if table not in candidates or end > started:
                continue
            checksum = fingerprint(database, sql, table, keys[table])
            old = prior.get(table)
            if (old and old["fingerprint"] == checksum and old["node"] == node
                    and old["schema_rank"] == previous["schema_rank"] == version and previous["database"] == database
                    and previous["system_identifier"] == pair["system_identifier"] and previous["timeline"] == pair["timeline"]):
                closed[table] = old
            else:
                selfcheck.psql(database, prefix + f"VACUUM (FREEZE, ANALYZE) {table};", False)
                closed[table] = dict(partition(repo, database, sid, table, node, checksum, True), schema_rank=version)
    return closed, pair


def close_sensor_weeks(database):
    # Commit the database's UTC cutoff before opening either backup snapshot.
    cutoff = selfcheck.psql(database, guard_sql(check_identity()) +
                            "SELECT extract(epoch FROM public.chronicle_close_sensor_weeks());")
    return datetime.fromtimestamp(float(cutoff), UTC)


def capture(repo, database, stamp, previous, *, advance_week=False):
    # Replacement and key-rotation proofs must preserve the approved inventory byte for byte.
    closed, pair = {}, None
    if advance_week:
        closed, pair = closed_partitions(repo, database, close_sensor_weeks(database), previous)
    with snapshot(database) as (sid, manifest):
        if pair is not None and (pair["system_identifier"] != manifest["system_identifier"]
                                 or pair["timeline"] != manifest["timeline"]):
            raise ValueError("database identity changed between closed and daily snapshots")
        sql = snapshot_sql(sid)
        baseline = checked_catalog(database, sql)
        manifest.update(inventory(database, sql))
        manifest["consent"] = consent_check.capture(database, sql, manifest["fingerprints"])
        manifest.update(repository_id=repo.identity(), scheduled_at=stamp, database=database,
                        database_bytes=int(selfcheck.read(database, sql + "SELECT pg_database_size(current_database())")),
                        schema_rank=baseline,
                        release=os.environ["RELEASE_VERSION"])
        partitions = leaves(database, sql)
        options = ["--exclude-table-data=" + name for name in partitions]
        parts = [repo.component("daily", ["pg_dump", "-Fc", "-d", database, "--snapshot=" + sid,
                                         *selfcheck.DUMP_EXCLUDE_OPTIONS, *options])]
        for table, (node, _) in partitions.items():
            checksum = manifest["fingerprints"][table]
            prior = closed.get(table)
            # An erasure or REPACK between closure and the daily snapshot invalidates reuse.
            if (prior and prior["node"] == node and prior["fingerprint"] == checksum
                    and prior["schema_rank"] == manifest["schema_rank"]):
                parts.append(prior)
            else:
                parts.append(partition(repo, database, sid, table, node, checksum, False))
        manifest["components"] = parts + [keyring(repo, database)]
    return manifest


def restore_part(repo, part, guard, data_only):
    args = ["pg_restore", "--exit-on-error", "--file=-"]
    if data_only:
        args.append("--data-only")
    # Only this session may attach partitioned parents with no access method.
    sql = guard + "SET pg_tde.enforce_encryption=off;"
    with subprocess.Popen(psql_command(selfcheck.SCRATCH) + ["-c", sql, "-f", "-"], stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as target:
        assert target.stdin
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=target.stdin) as restore:
            target.stdin.close()
            assert restore.stdin
            with restore.stdin:
                actual = digest(repo.stream(part), restore.stdin)
            if restore.wait() or target.wait():
                raise RuntimeError("scratch archive import failed")
    return actual


def archive_bytes(manifest):
    return sum(part["bytes"] for part in manifest["components"])


@contextmanager
def verified_scratch(repo, database, manifest, *, ownership_record=None):
    parts = manifest["components"]
    names = [part["name"] for part in parts]
    partitions = {table for table in manifest["fingerprints"] if re.fullmatch(LEAF, table)}
    if (manifest["repository_id"] != repo.identity() or manifest["database"] != database
            or not names or names[0] != "daily.dump" or names[-1] != "chronicle-keyring.per"
            or sorted(names[1:-1]) != sorted(table + ".dump" for table in partitions)):
        raise ValueError("incomplete or foreign backup set")
    for part in parts[1:-1]:
        table = part["name"].removesuffix(".dump")
        if (part["table"] != table or part["fingerprint"] != manifest["fingerprints"][table]
                or type(part["closed"]) is not bool
                or (part["closed"] and part["schema_rank"] != manifest["schema_rank"])):
            raise ValueError("partition metadata differs from backup set")
    source = dict(manifest, system_identifier=check_identity())
    maintenance = "postgres" if ownership_record is not None else database
    with selfcheck.scratch_database(maintenance, source, archive_bytes(manifest),
                                    ownership_record=ownership_record) as guard:
        # Restore application grants only after ordinary logins have lost access to the scratch database.
        selfcheck.psql("postgres", guard + f"REVOKE CONNECT ON DATABASE {selfcheck.SCRATCH} FROM PUBLIC;", False)
        if selfcheck.prepare_scratch(guard) != "tde_heap":
            raise ValueError("restic verification requires encrypted scratch storage")
        for i, part in enumerate(parts):
            actual = digest(repo.stream(part)) if i == len(parts) - 1 else restore_part(repo, part, guard, i > 0)
            if not actual["bytes"] or actual["sha256"] != part["sha256"] or actual["bytes"] != part["bytes"]:
                raise ValueError("backup component failed digest check")
        if checked_catalog(selfcheck.SCRATCH, guard) != manifest["schema_rank"]:
            raise ValueError("restored storage baseline differs from source")
        if selfcheck.psql(selfcheck.SCRATCH, guard + "SELECT count(*) FROM public.backup_coverage") != "0":
            raise ValueError("restored set carries obsolete backup coverage")
        restored = inventory(selfcheck.SCRATCH, guard)
        if any(restored[key] != manifest[key] for key in restored):
            raise ValueError("restored database inventory or table contents differ")
        yield guard, restored["fingerprints"]
        # Exercise the actual session cutoff only after comparing the unmodified restore.
        if ownership_record is None:
            selfcheck.psql(selfcheck.SCRATCH, guard + SESSION_CUTOFF_SQL, False)


def recovery_target(name, guard):
    # Interpolate only a checked database identifier, never manifest SQL or a connection string.
    if (not re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]{0,62}", name)
            or name in {"postgres", "template0", "template1"}):
        raise ValueError("invalid recovery database name")
    row = selfcheck.psql("postgres", guard + f"""
        SELECT json_build_array(d.oid::bigint, d.datdba = (SELECT oid FROM pg_roles WHERE rolname = current_user)
            AND NOT EXISTS (SELECT FROM pg_roles r WHERE NOT r.rolsuper
                            AND has_database_privilege(r.oid, d.oid, 'CONNECT')))
        FROM pg_database d WHERE d.datname = '{name}'
    """)
    return json.loads(row) if row else None


def recovery_state(name, guard, expected_oid, *, published_boundary=None):
    if recovery_target(name, guard) != [expected_oid, True]:
        raise ValueError("replacement identity changed or application connections allowed")
    if (checked_catalog(name, guard) != "pg19-1"
            or selfcheck.psql(name, guard + """
                SELECT current_setting('pg_tde.wal_encrypt') = 'on'
                    AND current_setting('pg_tde.cipher') = 'aes_256'
                    AND current_setting('default_table_access_method') = 'tde_heap'
                    AND NOT EXISTS (SELECT FROM public.consent_recovery_outbox WHERE durable_at IS NULL)
            """) != "t"):
        raise ValueError("replacement encryption, backup coverage or consent state changed")
    coverage = selfcheck.psql(name, guard + "SELECT backed_up_through FROM public.backup_coverage")
    if coverage and coverage != published_boundary:
        raise ValueError("unexpected coverage on recovery target")
    identity, timeline, _, _ = selfcheck.psql(name, guard + PAIR).split("|")
    if identity != check_identity() or not timeline.isdigit() or int(timeline) <= 0:
        raise ValueError("replacement lineage changed")
    return int(timeline)


def check_transfer_target(name, guard, previous, *, published_boundary=None):
    oid = previous["oid"]
    if (type(oid) is not int or recovery_state(name, guard, oid, published_boundary=published_boundary) != previous["timeline"]
            or consent_check.digest(inventory(name, guard)) != previous["inventory"]):
        raise ValueError("replacement data changed before authority transfer")


def record_release_restore(name, prefix, manifest):
    """Apply the verified source boundary before fingerprinting the replacement."""
    system, timeline, boundary = (manifest[k] for k in ("system_identifier", "timeline", "boundary"))
    if (not isinstance(system, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", system)
            or int(system) >= 2**64 or type(timeline) is not int or not 0 < timeline < 2**31
            or not isinstance(boundary, str) or re.fullmatch(r"0+/0+", boundary)
            or not re.fullmatch(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}", boundary)):
        raise ValueError("invalid release restore boundary")
    signed = int(system) if int(system) < 2**63 else int(system) - 2**64
    selfcheck.psql(name, prefix + f"SELECT public.chronicle_record_release_restore('{uuid.uuid4()}'::uuid, "
                   f"{signed}::bigint, {timeline}, {signed}::bigint, {timeline}, '{boundary}'::pg_lsn);", False)


def recover_empty(repo, database, locator, expected, *, mode=None, preview_oid=None, quarantine_pin=None):
    """Only an exact checkpoint can transfer authority. An authenticated prefix stays offline."""
    from chronicle_ops.database_identity import read_identity

    if (check_identity() != expected or os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY")
            or repo.path.parent != Path(os.environ["BACKUP_DIR"])
            or database.startswith("chronicle_restore_selfcheck_")):
        raise ValueError("expected the selected replacement cluster and one required repository")
    guard = guard_sql(expected)
    path = consent_check.pin_path()
    journal = path.with_name(f"replacement-{expected}.json")
    # entry() owns the exclusive backup/move lock, including across the rename.
    with repo.consent_lock():
        if os.path.lexists(path.with_name("handoff.json")):
            raise ValueError("source handoff pending")
        if os.path.lexists(path.with_name("initializing.json")):
            raise ValueError("finish interrupted consent initialization before recovery")
        manifest = repo.load(snapshot_id(locator))
        if (manifest["system_identifier"] == expected or manifest["database"] != database
                or manifest["release"] != os.environ["RELEASE_VERSION"]
                or manifest["schema_rank"] != "pg19-1" or repo.status()["manifest_id"] != locator):
            raise ValueError("expected the latest same-release fresh PG19 set from a different cluster")
        source = consent_check.authority(repo, manifest)
        saved = read_identity(journal, limit=16384)
        previous = json.loads(saved) if saved is not None else None
        if saved is not None and not previous:
            raise ValueError("invalid replacement journal")
        request = {"manifest_id": locator, "source": source, "target": expected}
        if previous and previous["request"] != request:
            raise ValueError("different recovery already recorded for this cluster")
        if preview_oid is not None:
            # The installer checked this bootstrap for emptiness before preview. Replay still requires absence.
            bootstrap = recovery_target(database, guard)
            if not re.fullmatch("[1-9][0-9]{0,9}", preview_oid) or not bootstrap or str(bootstrap[0]) != preview_oid:
                raise ValueError("replacement bootstrap changed")
        pending = read_identity(path.with_name("publishing.json"), limit=16384)
        if quarantine_pin is not None:
            if mode != "offline" or preview_oid is not None:
                raise ValueError("expected a stable offline quarantine request")
            snapshot_id(quarantine_pin)
        if previous and previous.get("quarantine_pin") != quarantine_pin:
            raise ValueError("replacement quarantine choice changed")
        rotation = None
        if pending is not None:
            if preview_oid is not None and previous:
                raise ValueError("replacement already in progress")
            if previous:
                check_transfer_target(database, guard, previous)
                destination = dict(source, system_identifier=expected, timeline=previous["timeline"])
                consent_check.resume_publication(repo, destination, transfer=previous)
            else:
                # Key rotation changes no SQL facts. Only its required repository decides.
                if json.loads(pending).get("rotation") is not True:
                    raise ValueError("unresolved consent publication on source")
                if preview_oid is None and recovery_target(database, guard) is not None:
                    raise ValueError("replacement database already exists")
                rotation = consent_check.resume_publication(repo, source, preview=True)
        pin = rotation or json.loads(read_identity(path, limit=16384) or "null")
        if not pin:
            raise ValueError("independent consent head missing")
        moved = pin["authority"] != source
        if moved and not previous:
            raise ValueError("consent authority does not match the source")
        binding = dict(source, system_identifier=expected, timeline=previous["timeline"]) if moved else source
        history = consent_check.load_head(repo, binding, pin)
        if mode is not None and mode != ("planned" if "handoff" in history else "offline"):
            raise ValueError("recovery mode does not match the authenticated source seal")
        if "handoff" in history and history["handoff"]["request"] != request:
            raise ValueError("sealed source belongs to another recovery request")
        cursor = manifest["consent"]["cursor"]
        consent_check.validate_history(repo, cursor, history)
        quarantine = cursor[1:] != history["head"]
        if quarantine:
            if (mode != "offline" or moved or (pending is not None and not rotation) or "handoff" in history
                    or type(cursor[1]) is not int or not 0 <= cursor[1] < len(history["records"])
                    or (cursor[1] == 0 and cursor[2] != consent_check.GENESIS)
                    or (preview_oid is None and quarantine_pin != pin["digest"])):
                raise ValueError("replacement requires exactly the current consent head")
        elif quarantine_pin is not None:
            raise ValueError("expected a later independent consent history")
        if preview_oid is not None:
            if previous or moved:
                raise ValueError("replacement already in progress")
            preview = {"manifest_id": locator, "target": expected, "mode": mode}
            if quarantine:
                preview["quarantine_pin"] = pin["digest"]
            return preview
        if rotation:
            consent_check.resume_publication(repo, source)
            if json.loads(read_identity(path, limit=16384)) != rotation:
                raise ValueError("signing generation changed after approval")
        target = recovery_target(database, guard)
        if not previous:
            if target is not None:
                raise ValueError("replacement database already exists")
            # pg_dump restores ownership but omits cluster roles. No migration has run here.
            selfcheck.psql("postgres", guard + """
                DO $$ BEGIN
                  IF to_regrole('chronicle_maintenance') IS NULL THEN
                    CREATE ROLE chronicle_maintenance NOLOGIN;
                  END IF;
                  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'chronicle_maintenance'
                             AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole
                                  OR rolcreatedb OR rolreplication))
                     OR EXISTS (SELECT FROM pg_auth_members
                                WHERE 'chronicle_maintenance'::regrole IN (roleid, member))
                  THEN RAISE EXCEPTION 'Unexpected partition owner privileges'; END IF;
                END $$;
            """, False)
            with verified_scratch(repo, database, manifest, ownership_record=journal) as (prefix, hashes):
                if quarantine:
                    require_prefix(repo, manifest, prefix, hashes, quarantine_pin)
                elif not consent_check.verify(selfcheck.SCRATCH, prefix, manifest["consent"], hashes, repo, manifest):
                    raise ValueError("replacement consent history does not match")
                selfcheck.psql(selfcheck.SCRATCH, prefix + SESSION_CUTOFF_SQL, False)
                name = selfcheck.SCRATCH
                oid, _ = recovery_target(name, prefix)
                timeline = recovery_state(name, prefix, oid)
                record_release_restore(name, prefix, manifest)
                record = {"request": request, "origin_pin": pin["digest"], "scratch": name,
                          "oid": oid, "timeline": timeline,
                          "inventory": consent_check.digest(inventory(name, prefix))}
                if quarantine:
                    record["quarantine_pin"] = quarantine_pin
                write_json(journal, record)
            previous = json.loads(read_identity(journal, limit=16384))
        if (previous["request"] != request or (not moved and pin["digest"] != previous["origin_pin"])
                or (moved and history.get("replacement") != previous)):
            raise ValueError("replacement approval or consent head changed")
        name = previous["scratch"] if target is None else database
        if target is None and (moved or not re.fullmatch("chronicle_restore_selfcheck_[0-9a-f]{24}", name)):
            raise ValueError("missing or invalid recovery target")
        oid = previous["oid"]
        check_transfer_target(name, guard, previous)
        if target is None:
            # Same cluster, same database OID. Never replace a database or expose an intermediate dump.
            selfcheck.psql("postgres", guard + f"""
                DO $$ BEGIN
                  IF (SELECT oid FROM pg_database WHERE datname = '{name}') IS DISTINCT FROM {oid}::oid
                  THEN RAISE EXCEPTION 'recovery database changed'; END IF;
                END $$;
                ALTER DATABASE "{name}" RENAME TO "{database}";
            """, False)
        if recovery_state(database, guard, oid) != previous["timeline"]:
            raise ValueError("renamed database lineage changed")
        if quarantine:
            # No authority transfer, publishing, coverage, login grant or automatic reconciliation.
            return {"manifest_id": locator, "system_identifier": expected, "timeline": previous["timeline"],
                    "restored": True, "activated": False, "phone_coverage_published": False,
                    "quarantine_pin": quarantine_pin, "continuity": False, "live_consent": False}
        if not moved:
            binding = dict(source, system_identifier=expected, timeline=previous["timeline"])
            consent_check.commit_head(repo, binding, dict(history, replacement=previous), transfer=previous)
        return {"manifest_id": locator, "system_identifier": expected, "timeline": previous["timeline"],
                "restored": True, "activated": False, "phone_coverage_published": False}


def replacement_request(repo, database, locator, expected):
    """Read the completed transfer under consent_lock. Never publish a head or change access."""
    from chronicle_ops.database_identity import read_identity

    path = consent_check.pin_path()
    if (expected != check_identity() or os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY")
            or repo.path.parent != Path(os.environ["BACKUP_DIR"])):
        raise ValueError("expected the selected replacement cluster and one required repository")
    record = json.loads(read_identity(path.with_name(f"replacement-{expected}.json"), limit=16384) or "{}")
    if (record.pop("completed", None) != snapshot_id(locator) or repo.status()["manifest_id"] != locator
            or os.path.lexists(path.with_name("handoff.json"))):
        raise ValueError("expected the verified first replacement backup")
    request = record["request"]
    manifest = repo.load(locator)
    if (manifest.get("replaces") != request["manifest_id"] or manifest["system_identifier"] != expected
            or manifest["release"] != os.environ["RELEASE_VERSION"] or manifest["schema_rank"] != "pg19-1"
            or manifest["database"] != database or manifest["timeline"] != record["timeline"]
            or request["target"] != expected):
        raise ValueError("unexpected replacement manifest")
    binding = consent_check.authority(repo, manifest)
    decision = {"manifest_id": locator, "source_manifest_id": request["manifest_id"],
                "system_identifier": expected, "transfer_sha256": consent_check.digest(record)}
    return record, manifest, binding, decision


def activate_replacement(repo, database, locator, expected):
    """Authorize consent on a sealed handoff. Application access remains a separate operator step."""
    from chronicle_ops.database_identity import read_identity

    path = consent_check.pin_path()
    with repo.consent_lock():
        record, manifest, binding, decision = replacement_request(repo, database, locator, expected)
        request = record["request"]
        result = {"manifest_id": locator, "system_identifier": expected, "activated": True}
        # A remote snapshot can precede its local pin. Recheck the target before either can activate.
        if selfcheck.psql(database, guard_sql(expected) + """
            SELECT NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database()
                AND backend_type = 'client backend' AND pid <> pg_backend_pid())
                AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database = current_database())
        """) != "t":
            raise ValueError("replacement still has active sessions or prepared transactions")
        check_transfer_target(database, guard_sql(expected), record, published_boundary=manifest["boundary"])
        if not matches_live_consent(database, manifest):
            raise ValueError("handoff consent changed")
        coverage = selfcheck.psql(database, guard_sql(expected) + """
            SELECT b.backed_up_through FROM public.backup_coverage b
            JOIN public.chronicle_coverage() c USING (system_identifier, timeline)
        """)
        if coverage != manifest["boundary"]:
            raise ValueError("missing replacement coverage")
        consent_check.resume_publication(repo, binding, transfer=decision)
        history = consent_check.load_head(repo, binding, json.loads(read_identity(path, limit=16384)))
        if history.get("activation") == decision and "replacement" not in history:
            consent_check.require_active_source(history)
            return result
        seal = history.get("handoff")
        if not seal or seal["request"] != request or history.get("replacement") != record:
            raise ValueError("no matching sealed source")
        original = repo.load(request["manifest_id"])
        if (seal["consent_sha256"] != consent_check.digest(original["consent"])
                or binding != dict(request["source"], system_identifier=expected, timeline=record["timeline"])):
            raise ValueError("handoff consent changed")
        consent_check.validate_history(repo, manifest["consent"]["cursor"], history)
        if manifest["consent"]["cursor"][1:] != history["head"]:
            raise ValueError("handoff cursor changed")
        del history["handoff"], history["replacement"]
        history["activation"] = decision
        consent_check.commit_head(repo, binding, history, transfer=decision)
        return result


def require_first_replacement_backup(repo, database, record, identity, saved):
    """Permit a lineage change only for the approved, still isolated replacement."""
    from chronicle_ops.database_identity import read_identity

    path = consent_check.pin_path()
    locator = record["request"]["manifest_id"]
    if os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY"):
        raise ValueError("repository belongs to another database or cluster")
    previous = repo.load(snapshot_id(locator))
    if (previous["database"] != database or previous["release"] != os.environ["RELEASE_VERSION"]
            or previous["system_identifier"] == identity):
        raise ValueError("unexpected replacement source")
    source = consent_check.authority(repo, previous)
    if record["request"] != {"manifest_id": locator, "source": source, "target": identity}:
        raise ValueError("unapproved backup lineage transition")
    binding = dict(source, system_identifier=identity, timeline=record["timeline"])
    history = consent_check.load_head(repo, binding, json.loads(read_identity(path, limit=16384)))
    consent_check.validate_history(repo, previous["consent"]["cursor"], history)
    guard = guard_sql(identity)
    if (history.get("replacement") != record or previous["consent"]["cursor"][1:] != history["head"]
            or recovery_state(database, guard, record["oid"], published_boundary=saved.get("boundary")) != record["timeline"]
            or consent_check.digest(inventory(database, guard)) != record["inventory"]):
        raise ValueError("replacement no longer matches the approved recovery")
    return record["inventory"]


def require_prefix(repo, manifest, guard, hashes, expected):
    """Called under consent_lock. A failed continuity check is never proof of a valid prefix."""
    from chronicle_ops.database_identity import read_identity
    rotation = consent_check.resume_publication(repo, consent_check.authority(repo, manifest), preview=True)
    pin = rotation or json.loads(read_identity(consent_check.pin_path(), limit=16384) or "{}")
    if (pin.get("digest") != snapshot_id(expected) or manifest["schema_rank"] != "pg19-1"
            or not consent_check.authenticated_suffix(selfcheck.SCRATCH, guard, manifest["consent"],
                                                       hashes, repo, manifest, recovery_pin=rotation)):
        raise ValueError("expected an authenticated prefix of the approved consent history")


def verify(repo, database, manifest):
    with verified_scratch(repo, database, manifest) as (guard, fingerprints):
        continuity = consent_check.verify(selfcheck.SCRATCH, guard, manifest["consent"], fingerprints, repo, manifest)
        return continuity and manifest["schema_rank"] != CONVERTED


def matches_live_consent(database, manifest):
    # The independent head may still predate a committed local withdrawal.
    identity = check_identity()
    if manifest["system_identifier"] != identity or manifest["database"] != database:
        return False
    # Settings revisions and participant decisions can change without advancing the withdrawal cursor.
    # Recompute only the consent checkpoint from one live snapshot, without scanning research tables.
    with snapshot(database, checking=True) as (sid, source):
        if source["system_identifier"] != identity or source["timeline"] != manifest["timeline"]:
            return False
        prefix = snapshot_sql(sid) + guard_sql(identity)
        if selfcheck.read(database, prefix + "SELECT EXISTS (SELECT FROM public.consent_recovery_outbox "
                          "WHERE durable_at IS NULL)") != "f":
            return False
        tables = consent_check.AUTHORITIES | {"public.chronicle_storage_history", "public.participant_token_keys",
                                              "public.consent_cursor"}
        hashes = {table: fingerprint(database, prefix, table, key)
                  for _, _, table, key in rows(database, prefix + TABLES_PK_SQL) if table in tables}
        live = consent_check.capture(database, prefix, hashes)
        return not live["missing"] and live["cursor"] is not None and live == manifest["consent"]


def publish_coverage(database, manifest):
    identity = check_identity()
    timeline, boundary = manifest["timeline"], manifest["boundary"]
    if (manifest["database"] != database or manifest["system_identifier"] != identity
            or type(timeline) is not int or timeline <= 0 or re.fullmatch(r"0+/0+", boundary)
            or not re.fullmatch(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}", boundary)):
        raise ValueError("invalid coverage identity or boundary")
    chain, sequence, checksum = manifest["consent"]["cursor"]
    if (not re.fullmatch("[0-9a-f-]{36}", chain) or type(sequence) is not int or sequence < 0
            or not re.fullmatch("[a-f0-9]{64}", checksum)):
        raise ValueError("invalid coverage cursor")
    outcome = selfcheck.psql(database, f"""
        BEGIN;
        LOCK TABLE public.consent_cursor, public.consent_recovery_outbox IN SHARE MODE;
        SELECT CASE
            WHEN seq > {sequence} THEN 'advanced'
            WHEN digest <> '{checksum}' THEN 'rejected'
            WHEN EXISTS (SELECT FROM public.consent_recovery_outbox WHERE durable_at IS NULL) THEN 'pending'
            WHEN public.chronicle_publish_coverage({identity}, {timeline}, '{boundary}') THEN 'published'
            ELSE 'rejected' END
        FROM public.consent_cursor CROSS JOIN public.chronicle_coverage()
        WHERE chain = '{chain}' AND seq >= {sequence} AND system_identifier = {identity} AND timeline = {timeline}
          AND '{boundary}' BETWEEN coalesce(backed_up_through, '0/0'::pg_lsn) AND current_lsn;
        COMMIT;
    """)
    if outcome not in ("pending", "advanced", "published"):
        raise ValueError("database rejected backup coverage")
    return outcome == "published"


def stage_health(locator):
    write_text(os.environ["BACKUP_SUCCESS_MARKER"] + ".new", selfcheck.restic_marker(locator) + "\n")


@contextmanager
def backup_maintenance_lock(database):
    """Exclude TDE changes and partition maintenance across all snapshots without holding a transaction."""
    sql = guard_sql(check_identity()) + """
        SET idle_session_timeout = 0;
        SET lock_timeout = '30s';
        DO $$ BEGIN PERFORM pg_advisory_lock_shared(83411, 0); END $$;
        SELECT 'locked';
    """
    # EOF on the private pipe releases the session lock even if this worker dies.
    with subprocess.Popen(psql_command(database), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, env=dict(os.environ, PGCONNECT_TIMEOUT="10")) as owner:
        assert owner.stdin and owner.stdout
        try:
            owner.stdin.write(sql)
            owner.stdin.flush()
            if owner.stdout.readline().strip() != "locked":
                raise RuntimeError("could not lock PostgreSQL maintenance for backup")
            def confirm():
                owner.stdin.write("""
                    SELECT EXISTS (SELECT FROM pg_locks WHERE pid = pg_backend_pid()
                        AND locktype = 'advisory' AND classid = 83411 AND objid = 0 AND objsubid = 2
                        AND mode = 'ShareLock' AND granted);
                """)
                owner.stdin.flush()
                if owner.stdout.readline().strip() != "t":
                    raise RuntimeError("lost PostgreSQL maintenance lock during backup")

            yield confirm
            owner.stdin.close()
            if owner.wait():
                raise RuntimeError("lost PostgreSQL maintenance lock during backup")
        finally:
            if owner.poll() is None:
                owner.terminate()


def backup_set(repo, database, tag, *, confirm_lock, required=True):
    status = repo.status()
    if status["registered_keys"] < 2:
        raise ValueError("missing second recovery key")
    identity = check_identity()
    previous = repo.load(status["manifest_id"]) if status["manifest_id"] else {}
    if previous and previous["database"] != database:
        raise ValueError("repository belongs to another database or cluster")
    pending = repo.path.parent / ".chronicle-scheduled.json"
    attempt = json.loads(pending.read_text()) if pending.exists() else {}
    # A pending timestamp is disposable. Only the independent journal can finish a transfer.
    replacement = None
    saved = {}
    if os.environ.get("CHRONICLE_CONSENT_AUTHORITY_DIR"):
        from chronicle_ops.database_identity import read_identity

        journal = consent_check.pin_path().with_name(f"replacement-{identity}.json")
        raw = read_identity(journal, limit=16384)
        if raw is not None:
            record = json.loads(raw)
            if not record.get("completed"):
                replacement = record["request"]["manifest_id"]
    if previous and previous["system_identifier"] != identity:
        if status["manifest_id"] != replacement:
            raise ValueError("repository belongs to another database or cluster")
    elif replacement:
        if (not previous or previous.get("replaces") != replacement
                or previous["release"] != os.environ["RELEASE_VERSION"]):
            raise ValueError("unexpected replacement manifest")
        saved = previous
    if replacement:
        if tag != SCHEDULED or not required:
            raise ValueError("repository belongs to another database or cluster")
        approved = require_first_replacement_backup(repo, database, record, identity, saved)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    if tag == SCHEDULED:
        if saved:
            stamp = saved["scheduled_at"]
        elif attempt.get("system_identifier") == identity and attempt.get("replacement") == replacement:
            stamp = attempt["scheduled_at"]
            datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        if replacement and not saved and stamp <= previous["scheduled_at"]:
            raise ValueError("replacement backup must be newer than the source")
        write_json(pending, {"scheduled_at": stamp, "system_identifier": identity, "replacement": replacement})
    manifest = saved or capture(repo, database, stamp, previous, advance_week=tag == SCHEDULED and not replacement)
    if replacement and not saved:
        manifest["replaces"] = replacement
    if replacement and consent_check.digest({k: manifest[k] for k in ("inventory", "fingerprints")}) != approved:
        raise ValueError("backup contents differ from the approved replacement")
    # The encrypted manifest binds the read-back component to both live keys across scratch restore.
    prove_keys = tag == SCHEDULED and not saved and manifest.get("schema_rank") == "pg19-1"
    if prove_keys:
        manifest["keyring_proof"] = keyring_generation(database, verify=True)
        verified_keyring_proof(manifest)
    continuity = verify(repo, database, manifest)
    if prove_keys and keyring_generation(database, verify=True) != manifest["keyring_proof"]:
        raise ValueError("keyring changed during backup verification")
    actual = selfcheck.psql(database, PAIR).split("|")
    if check_identity() != identity or actual[:2] != [identity, str(manifest["timeline"])]:
        raise ValueError("database identity changed during backup")
    if replacement and not continuity:
        raise ValueError("first replacement backup lacks consent continuity")
    # A source file may have disappeared while the dump was being restored and compared.
    check_password_use(repo)
    confirm_lock()
    locator = status["manifest_id"] if saved else repo.save(manifest, tag)
    if tag == SCHEDULED:
        # Saving and reading back the manifest can outlive the last verified server copy.
        check_password_use(repo)
        # Only the mandatory, read-back set with independently verified consent can authorize cleanup.
        published = required and continuity is True
        confirm_lock()
        if published:
            published = publish_coverage(database, manifest)
        if replacement and not published:
            raise ValueError("replacement backup coverage was not published")
        receipt = repo.path.parent / ".chronicle-restic-verified.json"
        write_json(receipt, {"repository_id": repo.identity(), "manifest_id": locator,
                             "system_identifier": identity, "database": database, "release": manifest["release"],
                             "scheduled_at": stamp, "phone_coverage_published": published})
        pending.unlink()
        if replacement:
            # A completed journal skips backup on retry. Grant requires durable absence of pending.
            sync_directory(pending.parent)
            write_json(journal, dict(record, completed=locator))
        if required:
            stage_health(locator)
        sample = selfcheck.retention_time(repo.path.parent)
        if sample:
            check_password_use(repo)
            confirm_lock()
            repo.retain(locator, identity, sample[1])
    return locator


def refresh_postgres_password():
    os.environ["PGPASSWORD"] = Path(os.environ["POSTGRES_PASSWORD_FILE"]).read_text().rstrip("\r\n")


def postgres():
    # Direct compose run commands bypass the scheduler's env.sh.
    os.environ["PGHOST"] = os.environ["POSTGRES_HOST"]
    os.environ["PGPORT"] = os.environ.get("POSTGRES_PORT", "5432")
    os.environ["PGUSER"] = os.environ["POSTGRES_USER"]
    refresh_postgres_password()
    os.environ["PGOPTIONS"] = os.environ.get("PGOPTIONS", "") + COPY_OPTIONS
    database = os.environ["POSTGRES_DB"]
    if not re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", database) or database == selfcheck.SCRATCH:
        raise ValueError("expected one Chronicle database")
    os.environ["CHRONICLE_EXPECTED_POSTGRES_ID"] = check_identity()
    return database


def repositories():
    required = Repository(os.environ["RESTIC_REPOSITORY"])
    yield required
    optional = os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY")
    if optional:
        other = Repository(optional)
        if other.path.parent.samefile(required.path.parent):
            raise ValueError("two different backup locations required")
        yield other


def consent_source(database):
    identity, timeline, _, _ = selfcheck.psql(database, PAIR).split("|")
    if identity != check_identity() or not timeline.isdigit() or int(timeline) <= 0:
        raise ValueError("unexpected consent source")
    return {"system_identifier": identity, "timeline": int(timeline), "database": database}


def sync_consent(repo, database, initialize=False, mirror=None, *, startup=False):
    consent_check.sync(repo, database, consent_source(database), initialize, mirror, startup=startup)


PASSWORD_MIRROR = Path("/run/chronicle-password-mirror")
RESTORE_COMMANDS = {"verify", "verify-prefix", "rehearse-restrictions", "recover-empty", "activate-replacement", "seal-source"}


def matches_checked_copy(path, stamp):
    # Changed contents, links or permissions change ctime, even if someone restores mtime.
    try:
        info = path.lstat()
    except OSError:
        return False
    seconds, nanos = divmod(info.st_ctime_ns, 10**9)
    return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == 29
            and stamp == f"{info.st_dev}:{info.st_ino}:{seconds}.{nanos:09}")


def check_server_copies(setup, password, mode, *, require_all):
    from chronicle_ops.database_identity import read_identity
    paths = [setup.parent / "backup-password-1"]
    if mode == "state-mirror":
        paths.append(PASSWORD_MIRROR / "backup-password-1")
    stamps = (read_identity(password.with_name("backup-password-1.sources")) or "").splitlines()
    if len(stamps) != len(paths):
        raise ValueError("missing server copy check")
    valid = {stamp for path, stamp in zip(paths, stamps) if matches_checked_copy(path, stamp)}
    if not valid or (require_all and len(valid) != len(paths)):
        raise ValueError("no verified server copy of backup password 1 at a required location")
    if len(valid) < len(paths):
        print("Only one server copy of backup password 1 remains verified. Check both disks.", file=sys.stderr)


def check_password_use(repo, *, supplied=False):
    """Authorize this location before touching snapshots, the consent journal or restore targets."""
    from chronicle_ops.database_identity import read_identity
    mode = os.environ.get("CHRONICLE_PASSWORD_SOURCES")
    # Standalone fixtures have no deployed secrets-init service or enrolled server credentials.
    if (mode is None and os.environ.get("CHRONICLE_CONSENT_SETUP_FILE") != "/run/chronicle-enrollment/setup.json"
            and os.environ.get("RESTIC_PASSWORD_FILE") != "/run/chronicle-passwords/backup-password-1"):
        return
    if mode not in ("state", "state-mirror"):
        raise ValueError("missing server password policy")
    setup = Path(os.environ["CHRONICLE_CONSENT_SETUP_FILE"])
    saved = json.loads(read_identity(setup, limit=16384) or "{}")
    hashes = saved["hashes"]
    if len(hashes) != 2 or snapshot_id(hashes[0]) == snapshot_id(hashes[1]):
        raise ValueError("invalid backup password enrollment")
    password = Path(os.environ["RESTIC_PASSWORD_FILE"])
    if supplied:
        # entry staged this saved password privately on tmpfs. Do not require a surviving server.
        raw = password.read_bytes().rstrip(b"\r\n")
    else:
        check_server_copies(setup, password, mode, require_all=False)
        raw = (read_identity(password) or "").encode("ascii")
        if len(raw) != 29 or password.lstat().st_size != len(raw):
            raise ValueError("invalid server backup password file")
    fingerprint = hashlib.sha256(raw).hexdigest()
    slot = next((i for i, expected in enumerate(hashes, 1) if hmac.compare_digest(fingerprint, expected)), None)
    if slot is None or (not supplied and slot != 1):
        raise ValueError("backup password differs from enrollment")
    entry = saved["entries"][str(repo.path)]
    key = snapshot_id(entry[f"key{slot}_id"])
    keys = consent_check.check_member(repo, saved["entries"])
    if [row["id"] for row in keys if row.get("current") is True] != [key]:
        raise ValueError("backup password opened a different repository key")


def main(args, *, supplied=False):
    if args[:1] == ["init"] and len(args) == 2:
        print(json.dumps({str(repo.path): repo.initialize(args[1]) for repo in repositories()}))
        return
    required = Repository(os.environ["RESTIC_REPOSITORY"])
    if args == ["integrity"]:
        required.check_integrity()
        print(json.dumps(dict(required.status(), integrity=True)))
        return
    if args == ["status"]:
        from chronicle_ops.database_identity import read_identity
        try:
            receipt = json.loads(read_identity(required.path.parent / ".chronicle-restic-verified.json", limit=4096) or "null")
        except (OSError, ValueError):
            receipt = None
        print(json.dumps(dict(required.status(), receipt=receipt)))
        return
    if args[:1] and args[0] in RESTORE_COMMANDS | {"scheduled", "scheduled-optional", "pre-rotation", "keyring-stage"}:
        if args[0] == "scheduled-optional":
            _, optional = repositories()
            check_password_use(optional)
        else:
            check_password_use(required, supplied=supplied and args[0] in RESTORE_COMMANDS)
    database = postgres()
    if len(args) == 3 and args[0] == "seal-source":
        from handoff import seal_source
        print(json.dumps(seal_source(required, database, args[1], args[2])))
    elif len(args) == 3 and args[0] == "grant-replacement" and not supplied:
        from handoff import grant_replacement
        print(json.dumps(grant_replacement(required, database, args[1], args[2])))
    elif len(args) == 3 and args[0] == "activate-replacement":
        print(json.dumps(activate_replacement(required, database, args[1], args[2])))
    elif (len(args) == 4 or (len(args) == 6 and args[4] == "preview")) and args[0] == "recover-empty" and args[3] in ("planned", "offline"):
        print(json.dumps(recover_empty(required, database, args[1], args[2], mode=args[3], preview_oid=args[5] if len(args) == 6 else None)))
    elif len(args) == 5 and args[0] == "recover-empty" and args[3] == "offline":
        print(json.dumps(recover_empty(required, database, args[1], args[2], mode="offline", quarantine_pin=args[4])))
    elif len(args) == 3 and args[0] == "verify-prefix" and supplied:
        with required.consent_lock():
            manifest = required.load(snapshot_id(args[1]))
            required.check_dependencies(required.snapshots(), args[1], manifest, SCHEDULED)
            with verified_scratch(required, database, manifest) as (guard, hashes):
                require_prefix(required, manifest, guard, hashes, args[2])
            print(json.dumps({"repository_id": required.identity(), "manifest_id": args[1], "restored": True,
                              "quarantine_pin": args[2], "continuity": False, "live_consent": False}))
    elif len(args) == 3 and args[0] == "recover-empty":
        print(json.dumps(recover_empty(required, database, args[1], args[2])))
    elif args == ["consent-pending"]:
        if (os.path.lexists(consent_check.pin_path().with_name("publishing.json"))
                or selfcheck.psql(database, guard_sql(check_identity()) +
                                  "SELECT EXISTS (SELECT FROM public.consent_recovery_outbox WHERE durable_at IS NULL)") == "t"):
            sync_consent(required, database)
    elif args == ["consent-ready"]:
        pin = consent_check.pin_path()
        initializing = pin.with_name("initializing.json")
        # A missing pin is admissible only at genesis with no previous head, or on a verified retry.
        sync_consent(required, database, startup=True, initialize=not os.path.lexists(pin) or os.path.lexists(initializing))
    elif args in (["consent-init"], ["consent-sync"]):
        sync_consent(required, database, initialize=args == ["consent-init"])
    elif len(args) == 2 and args[0] in ("verify", "rehearse-restrictions"):
        manifest = required.load(args[1])
        required.check_dependencies(required.snapshots(), args[1], manifest, SCHEDULED, PRE_ROTATION)
        if args[0] == "rehearse-restrictions":
            with verified_scratch(required, database, manifest) as (guard, fingerprints):
                counts = consent_check.rehearse_restrictions(guard, manifest["consent"], fingerprints, required, manifest)
                # Compare rows before session invalidation. Sequences can advance despite
                # rollback and must never be promoted from this disposable rehearsal.
                affected = {"public." + name for name in ("consent_cursor", "consent_recovery_outbox",
                            "study_participants", "api_keys", "mobile_withdrawal_requests")}
                after = {table: fingerprint(selfcheck.SCRATCH, guard, table, key)
                         for _, _, table, key in rows(selfcheck.SCRATCH, guard + TABLES_PK_SQL) if table in affected}
                if (set(after) != affected or any(fingerprints[key] != value for key, value in after.items())
                        or selfcheck.psql(selfcheck.SCRATCH, guard + "SELECT count(*) FROM public.backup_coverage") != "0"):
                    raise ValueError("restriction rehearsal did not roll back cleanly")
            print(json.dumps({"manifest_id": args[1], "rehearsed": counts, "activated": False}))
            return
        if (supplied and os.environ.get("CHRONICLE_CONSENT_AUTHORITY_DIR")
                and os.path.lexists(consent_check.pin_path().with_name("publishing.json"))
                and manifest["system_identifier"] != check_identity()):
            # Password prompts can be cancelled. Only recovery itself may retire the rotation journal.
            with required.consent_lock():
                rotation = consent_check.resume_publication(required, consent_check.authority(required, manifest),
                                                           preview=True)
                with verified_scratch(required, database, manifest) as (guard, hashes):
                    continuity = manifest["schema_rank"] == "pg19-1" and consent_check.authenticated_suffix(
                        selfcheck.SCRATCH, guard, manifest["consent"], hashes, required, manifest,
                        recovery_pin=rotation) == []
        else:
            continuity = verify(required, database, manifest)
        print(json.dumps({"repository_id": required.identity(), "manifest_id": args[1], "restored": True,
                          "scratch_bytes": selfcheck.backup_scratch_bytes(manifest["database_bytes"], archive_bytes(manifest)),
                          "continuity": continuity,
                          "live_consent": continuity and matches_live_consent(database, manifest)}))
    elif len(args) == 3 and args[0] == "keyring-stage" and not supplied:
        print(json.dumps(stage_keyring(required, database, args[1], args[2])))
    elif args == ["keyring-check"]:
        keyring_check(required, database)
    elif args == ["keyring-copy-optional"]:
        _, other = repositories()
        keyring(other, database, snapshot_id(sys.stdin.readline().strip()))
    elif args == ["keyring-copy"]:
        expected = snapshot_id(sys.stdin.readline().strip())
        keyring(required, database, expected)
        if os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY"):
            # Keep the publisher lock in this process while bounding work on an unavailable mount.
            result = subprocess.run(["timeout", "--kill-after=5", "90", sys.executable, __file__, "keyring-copy-optional"],
                                    check=False, input=expected, text=True, pass_fds=(8,))
            if result.returncode:
                print("Optional repository keyring copy failed.", file=sys.stderr)
    elif args == ["pre-rotation"]:
        selfcheck.prepare_backup()
        with backup_maintenance_lock(database) as confirm:
            print(backup_set(required, database, PRE_ROTATION, confirm_lock=confirm))
    elif args in (["scheduled"], ["scheduled-optional"]):
        if args == ["scheduled-optional"]:
            primary, required = repositories()
            if os.environ.get("CHRONICLE_CONSENT_AUTHORITY_DIR"):
                sync_consent(primary, database, mirror=required)
            os.environ["BACKUP_DIR"] = str(required.path.parent)
        if args == ["scheduled"] and os.environ.get("CHRONICLE_CONSENT_AUTHORITY_DIR"):
            sync_consent(required, database)
        selfcheck.prepare_backup()
        with backup_maintenance_lock(database) as confirm:
            locator = backup_set(required, database, SCHEDULED, confirm_lock=confirm, required=args == ["scheduled"])
        if args == ["scheduled"]:
            staged = Path(os.environ["BACKUP_SUCCESS_MARKER"] + ".new")
            if staged.read_text().splitlines() != [selfcheck.restic_marker(locator)]:
                raise ValueError("restic verification changed during retention")
        print(f"Verified encrypted backup {locator} at {required.path}", file=sys.stderr)
    else:
        raise ValueError("expected init, status, integrity, consent-init, consent-ready, consent-sync, verify, seal-source, recover-empty, activate-replacement, grant-replacement, rehearse-restrictions, keyring-stage, keyring-check, keyring-copy, pre-rotation or scheduled")


def entry(args):
    os.umask(0o077)
    os.environ["TZ"] = "UTC"
    os.environ["LD_LIBRARY_PATH"] = "/usr/pgsql-19/lib"
    os.environ["PATH"] = "/usr/pgsql-19/bin:" + os.environ["PATH"]
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, selfcheck.interrupted)
    root = Path(os.environ["BACKUP_DIR"])
    with (root / ".backup.lock").open("a") as lock:
        if args in (["scheduled"], ["scheduled-optional"], ["keyring-copy-optional"]):
            # backup.sh acquired this open file description before any hooks or staging changes.
            if not os.path.samestat(os.fstat(8), os.fstat(lock.fileno())):
                raise ValueError("backup serialization lock missing")
            if args == ["keyring-copy-optional"]:
                fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                if not os.path.samestat(os.fstat(9), (root / ".selfcheck.lock").stat()):
                    raise ValueError("scheduled publisher lock missing")
                fcntl.flock(8, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            # Scanning the second disk must not deny the primary publisher its shared move lock.
            secondary = (args == ["integrity"] and os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY")
                         and os.environ["RESTIC_REPOSITORY"] == os.environ["CHRONICLE_OPTIONAL_REPOSITORY"])
            mode = fcntl.LOCK_SH if secondary or args == ["consent-pending"] else fcntl.LOCK_EX
            # Wait for brief consent writes before checking the repository. Never retry the check itself.
            checking = args in (["status"], ["keyring-check"], ["integrity"]) or (len(args) == 2 and args[0] == "verify")
            retries = 600 if checking and not secondary else 0
            # Startup and TDE rotation can overlap a scheduled backup. Wait only for the lock.
            if args in (["consent-ready"], ["pre-rotation"], ["keyring-copy"]):
                retries = 10 * backup_verify_timeout(os.environ.get("BACKUP_VERIFY_TIMEOUT_SECONDS"))
            for attempt in range(retries + 1):
                try:
                    fcntl.flock(lock, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if args == ["consent-pending"]:
                        return
                    if attempt == retries:
                        raise
                    time.sleep(0.1)
        if args == ["verify-password-copies"]:
            import key_job
            key_job.check_installed_copies(Path(os.environ["CHRONICLE_CONSENT_SETUP_FILE"]),
                                           snapshot_id(sys.stdin.readline(66).rstrip("\n")))
            print("verified")
            return
        if args[:1] == ["replace-password-1"]:
            import key_job
            key_job.execute(args[1:], lock.fileno())
            return
        if args == ["keyring-copy"] and os.environ.get("CHRONICLE_OPTIONAL_REPOSITORY"):
            os.dup2(lock.fileno(), 8)
        initialize = args == ["init", "-"]
        if initialize or os.environ.get("RESTIC_PASSWORD_FILE") == "/dev/stdin":
            with tempfile.NamedTemporaryFile(dir="/tmp") as password:  # db-backup tmpfs
                password.write(sys.stdin.buffer.read())
                password.flush()
                if initialize:
                    args = ["init", password.name]
                else:
                    os.environ["RESTIC_PASSWORD_FILE"] = password.name
                main(args, supplied=not initialize)
        else:
            main(args)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["integrity"]:
            # An exec client timing out does not stop its process inside the running sidecar.
            signal.signal(signal.SIGALRM, selfcheck.interrupted)
            signal.alarm(3540)
        entry(sys.argv[1:])
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"Encrypted backup check failed: {error}")
