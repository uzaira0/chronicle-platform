"""Run driver for the capacity model: builds a study from a model config, loads it through the proposed write path
on its own PostgreSQL 19 + pg_tde container, and measures what the model predicts.

    python -I capdrive.py run CONFIG.toml OUTDIR [--phases load,sizes,latency,maint,backup,move,mem]

The config is the model's own TOML file; `capacity-model resolve` fills in the defaults, so the driver and the model
read the same numbers. Container: capmodel-pg19 (port 55421), volumes capmodel-pg19-data and capmodel-pg19-dumps,
removed with `docker rm -v` at the end. Timing phases hold bench/.timing.lock (shared with the benchmark agent).

Reuses: bench/bench_lib.py (SIZE_SQL, ENC_SQL, wal_snapshot, wal_delta, codecs, dod_enc), bench/sql/tde-init.sql,
bench/pgbackrest.conf (settings), the image schema-bench-pg19:19.0.1-3.
"""
import json
import math
import os
import random
import re
import struct
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np
import psycopg

MW = os.path.dirname(os.path.realpath(__file__))
BENCH = os.path.abspath(os.environ.get("CAP_BENCH", os.path.join(MW, "..", "bench")))
sys.path.insert(0, BENCH)
import bench_lib as L  # noqa: E402
from pcodec import standalone as pco  # noqa: E402

LOCK = BENCH + "/.timing.lock"
NAME = "capmodel-pg19"
# record families whose rows reference an interned app (PROPOSAL 4.1), and the app rows each interns per device
# (1,000 per device in all, PROPOSAL 4.1's order of magnitude)
APP_REFS = {"android_usage_events": 600, "android_network_usage_buckets": 200, "android_notification_events": 200}
IMG = "schema-bench-pg19:19.0.1-3"
VOL = "capmodel-pg19-data"
VOLD = "capmodel-pg19-dumps"
PORT = 55421
TARGET = os.environ.get("CARGO_TARGET_DIR", os.path.join(os.path.dirname(MW), "target"))
CLI = os.environ.get("CAP_CLI", os.path.join(TARGET, "release", "capacity-model"))
PROBE = os.environ.get("CAP_PROBE", os.path.join(TARGET, "release", "capacity-probe"))
PASS = MW + "/secret/pgpass"
KEYRING = MW + "/keyring"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
NATIVE = {"wisdm": 20, "hapt_acc": 50, "hapt_gyro": 50, "synthetic": 50,
          "tablet_acc": 50, "tablet_gyro": 50, "tablet_gravity": 50, "tablet_linacc": 50, "tablet_mag": 50}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def sh(args, check=True, capture=True, timeout=None):
    r = subprocess.run(args, capture_output=capture, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"{args[:4]} exit {r.returncode}: {r.stderr[-800:]}")
    return r


def df_free_gib():
    st = os.statvfs(MW)
    return st.f_bavail * st.f_frsize / 2**30


# ------------------------------------------------------------------------------------------------- timing lock

class TimingLock:
    """bench/.timing.lock through bench/bench_lock.py (waits while another agent holds it; logged in
    bench/logs/timing-lock.log). A no-op when the run is not timed."""

    def __init__(self, what, on=True):
        self.what = "capacity-model:" + what
        self.on = on

    def __enter__(self):
        if self.on:
            log(f"acquiring timing lock ({self.what})")
            sh([sys.executable, "-I", BENCH + "/bench_lock.py", "acquire", self.what, "10"])
            log("timing lock held")
        return self

    def __exit__(self, *exc):
        if self.on:
            sh([sys.executable, "-I", BENCH + "/bench_lock.py", "release", self.what], check=False)


# ------------------------------------------------------------------------------------------------- server

def pg_args(cfg):
    p = cfg["postgres"]
    a = {
        "shared_buffers": f"{int(p['shared_buffers_mb'])}MB",
        "effective_cache_size": f"{int(p['effective_cache_size_mb'])}MB",
        "work_mem": f"{max(64, int(p['work_mem_mb'] * 1024))}kB",
        "hash_mem_multiplier": str(p["hash_mem_multiplier"]),
        "maintenance_work_mem": f"{int(p['maintenance_work_mem_mb'])}MB",
        "autovacuum_work_mem": "-1" if p["autovacuum_work_mem_mb"] < 0 else f"{int(p['autovacuum_work_mem_mb'])}MB",
        "autovacuum_max_workers": str(p["autovacuum_max_workers"]),
        "max_connections": str(p["max_connections"]),
        "max_parallel_workers_per_gather": str(p["max_parallel_workers_per_gather"]),
        "wal_buffers": f"{int(p['wal_buffers_mb'])}MB",
        "wal_compression": p["wal_compression"],
        "wal_level": p["wal_level"],
        "max_wal_size": f"{int(p['max_wal_size_mb'])}MB",
        "min_wal_size": f"{int(p['min_wal_size_mb'])}MB",
        "max_slot_wal_keep_size": f"{int(p['max_slot_wal_keep_size_mb'])}MB",
        "checkpoint_timeout": f"{int(p['checkpoint_timeout_s'])}s",
        "checkpoint_completion_target": str(p["checkpoint_completion_target"]),
        "full_page_writes": "on" if p["full_page_writes"] else "off",
        "random_page_cost": "1.1",
        "effective_io_concurrency": str(p["effective_io_concurrency"]),
        "shared_preload_libraries": "pg_tde,pg_stat_statements",
        "statement_timeout": "0",
        "lock_timeout": "30000",
        "track_io_timing": "on",
        "log_checkpoints": "on",
    }
    if cfg["backup"]["engine"] == "pgbackrest" and cfg["backup"]["wal_archive"]:
        a["archive_mode"] = "on"
        a["archive_command"] = "pgbackrest --config=/dumps/pgbackrest.conf --stanza=cap archive-push %p"
    out = []
    for k, v in a.items():
        out += ["-c", f"{k}={v}"]
    return out


def q(conn, sql, params=None):
    with conn.cursor(binary=True) as cur:
        cur.execute(sql, params)
        try:
            return cur.fetchall()
        except psycopg.ProgrammingError:
            return None


def one(conn, sql, params=None):
    r = q(conn, sql, params)
    return r[0] if r else None


def connect(db="chronicle"):
    pw = open(PASS).read().strip()
    return psycopg.connect(host="127.0.0.1", port=PORT, user="chronicle", password=pw, dbname=db, autocommit=True)


READY_WAIT = "poll 0.1 s, two answers in a row"


def wait_ready(settle=3.0):
    """Ready when SELECT 1 answers, and again `settle` seconds later. A fresh container's entrypoint answers from a
    temporary server during initdb and then restarts, so the first start keeps the 3 s settle. The storage move's
    restart (existing data directory, no initdb) uses settle=0 and polls every 0.1 s: until 8 Dec it also slept 3 s,
    and 1 s between tries, and those sleeps counted in the move's downtime (runs without raw.move.ready_wait)."""
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        r = sh(["docker", "exec", NAME, "psql", "-X", "-qAt", "-U", "chronicle", "-d", "chronicle", "-c", "SELECT 1"], check=False)
        if r.returncode == 0:
            time.sleep(settle)
            r = sh(["docker", "exec", NAME, "psql", "-X", "-qAt", "-U", "chronicle", "-d", "chronicle", "-c", "SELECT 1"], check=False)
            if r.returncode == 0:
                return
        time.sleep(0.1 if settle == 0 else 1.0)
    raise RuntimeError("database not ready: " + sh(["docker", "logs", "--tail", "40", NAME], check=False).stdout)


def snapshot_sql(snapshot, sql):
    if snapshot is None:
        return sql
    if not re.fullmatch(r"[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+", snapshot):
        raise ValueError("invalid PostgreSQL snapshot identifier")
    return f"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET TRANSACTION SNAPSHOT '{snapshot}'; {sql}"


def psql(sql, db="chronicle", *, container=NAME, role="chronicle", snapshot=None):
    return sh(["docker", "exec", container, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-U", role,
               "-d", db, "-c", snapshot_sql(snapshot, sql)]).stdout.strip()


# MERGED.md MEASURE 6 / PROPOSAL's restore check: the text form of a COPY fixed by the session (UTC, ISO dates, shortest
# exact floats, hex bytea)
COPY_OPTS = "-c TimeZone=UTC -c DateStyle=ISO,YMD -c IntervalStyle=postgres -c extra_float_digits=1 -c bytea_output=hex"
# every table of the application (partitioned tables as one; partitions are read through their parent) with its
# primary key's columns in key order
APP_RELATIONS_SQL = r"""SELECT c.*, n.nspname, format('%I.%I', n.nspname, c.relname) AS label
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_%'
    AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')"""
TABLES_PK_SQL = f"""WITH app AS ({APP_RELATIONS_SQL})
SELECT json_build_array(nspname, relname, label, coalesce((SELECT string_agg(quote_ident(a.attname), ', ' ORDER BY k.ord)
    FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
    WHERE i.indrelid = c.oid AND i.indisprimary AND k.ord <= i.indnkeyatts), ''))
  FROM app c WHERE c.relkind IN ('r', 'p', 'm') AND NOT c.relispartition ORDER BY c.label"""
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
RESTORE_SETTINGS_SQL = "SELECT current_setting('pg_tde.enforce_encryption') || '|' || current_setting('default_table_access_method')"


def relation_inventory(db, *, container=NAME, role="chronicle", snapshot=None):
    return [json.loads(line) for line in psql(RELATION_INVENTORY_SQL, db, container=container,
                                               role=role, snapshot=snapshot).splitlines()]


def restore_manifest(db, *, container=NAME, role="chronicle", snapshot=None):
    inventory = relation_inventory(db, container=container, role=role, snapshot=snapshot)
    tables = [json.loads(line) for line in psql(TABLES_PK_SQL, db, container=container,
                                                role=role, snapshot=snapshot).splitlines()]
    fingerprints = {label: table_digest(schema, table, key, db, container=container, role=role, snapshot=snapshot)
                    for schema, table, label, key in tables}
    return {"inventory": inventory, "fingerprints": fingerprints}


def manifest_fingerprints(manifest):
    """Check durable manifest structure and return canonical (rows, SHA-256) pairs."""
    if not isinstance(manifest, dict):
        raise ValueError("invalid restore manifest object")
    inventory, fingerprints = manifest.get("inventory"), manifest.get("fingerprints")
    if not isinstance(inventory, list) or not inventory or not isinstance(fingerprints, dict) or not fingerprints:
        raise ValueError("invalid restore manifest inventory or fingerprints")
    labels = set()
    for row in inventory:
        if not isinstance(row, list) or len(row) != 7:
            raise ValueError("invalid restore manifest relation")
        label, kind, owner, parents, stored, toast, encrypted = row
        if (not isinstance(label, str) or not label or label in labels
                or not isinstance(kind, str) or len(kind) != 1 or owner is not None and not isinstance(owner, str)
                or not isinstance(parents, list) or any(not isinstance(parent, str) for parent in parents)
                or type(stored) is not bool or type(toast) is not bool
                or (type(encrypted) is not bool if stored else encrypted is not None)):
            raise ValueError("invalid restore manifest relation fields")
        labels.add(label)
    normalized = {}
    for label, value in fingerprints.items():
        if label not in labels or not isinstance(value, (tuple, list)) or len(value) != 2:
            raise ValueError("invalid restore manifest fingerprint entry")
        rows, sha = value
        if type(rows) is not int or rows < 0 or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("invalid restore manifest fingerprint fields")
        normalized[label] = (rows, sha)
    return normalized


def verify_restore(expected, db, *, container=NAME, role="chronicle"):
    source_fp = manifest_fingerprints(expected)
    actual = restore_manifest(db, container=container, role=role)
    # Each map value holds the kind, owning table, partition parents, and whether there is physical storage.
    source = {row[0]: row[1:-1] for row in expected["inventory"]}
    target = {row[0]: row[1:-1] for row in actual["inventory"]}
    missing = sorted(source.keys() - target.keys())
    unexpected = sorted(target.keys() - source.keys())
    changed = sorted(label for label in source.keys() & target.keys() if source[label] != target[label])
    inventory_matches = (bool(source) and source == target and
                         len(source) == len(expected["inventory"]) and len(target) == len(actual["inventory"]))
    plain = sorted(row[0] for row in actual["inventory"] if row[4] and row[6] is not True)
    target_fp = actual["fingerprints"]
    differ = sorted(label for label in source_fp.keys() | target_fp.keys() if source_fp.get(label) != target_fp.get(label))
    checked = sum(row[4] for row in actual["inventory"])
    return {"verified": bool(source_fp and checked and inventory_matches and not differ and not plain),
            "tables": len(source_fp), "fingerprints_differ": differ, "plain_relations": plain,
            "expected_relations": len(source), "expected_stored_relations": sum(row[4] for row in expected["inventory"]),
            "expected_toast_relations": sum(row[5] for row in expected["inventory"]),
            "relations_checked": checked, "toast_relations_checked": sum(row[5] for row in actual["inventory"]),
            "inventory_matches": inventory_matches, "missing_relations": missing, "unexpected_relations": unexpected,
            "changed_relations": changed, "digest": "sha256 of COPY in key order, streamed"}


def import_archive(db, path, *, container=NAME, role="chronicle", data_only=False, options=()):
    # Partition parent OWNER TO and ATTACH fail under enforcement, even when every heap uses tde_heap.
    # Only this reviewed archive process receives the override. verify_restore checks what was created.
    args = ["docker", "exec", "-e", "PGOPTIONS=-c pg_tde.enforce_encryption=off", container,
            "pg_restore", "-U", role, "-d", db, "--exit-on-error", *options]
    if data_only:
        args.append("--data-only")
    return sh([*args, path], check=False)


def table_digest(schema, table, key, db, *, container=NAME, role="chronicle", snapshot=None):
    """(rows, sha256) of the table's text-format COPY in key order, hashed as it streams (no aggregate value, so no
    1 GB single-value limit: 36 M rows of 32-byte hashes had exceeded it; Sol, 77a9714c)."""
    import hashlib
    order = key or '(x.*)::text COLLATE "C"'
    schema, table = schema.replace('"', '""'), table.replace('"', '""')
    sql = f'COPY (SELECT * FROM "{schema}"."{table}" x ORDER BY {order}) TO STDOUT'
    args = ["docker", "exec", "-e", f"PGOPTIONS={COPY_OPTS}", container, "psql", "-X", "-qAt", "-v",
            "ON_ERROR_STOP=1", "-U", role, "-d", db, "-c", snapshot_sql(snapshot, sql)]
    h, n = hashlib.sha256(), 0
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        for chunk in iter(lambda: p.stdout.read(1 << 20), b""):
            h.update(chunk)
            n += chunk.count(b"\n")
        err = p.stderr.read().decode(errors="replace")
        if p.wait() != 0:
            raise RuntimeError(f"COPY of {schema}.{table} in {db} failed: {err[-300:]}")
    return n, h.hexdigest()


def cleanup():
    sh(["docker", "rm", "-f", "-v", NAME], check=False)
    sh(["docker", "rm", "-f", "-v", NAME + "-helper"], check=False)
    for v in (VOL, VOLD, VOL + "-moved"):
        sh(["docker", "volume", "rm", v], check=False)
    for f in ("db.per", "global.per", "restored.per"):
        p = f"{KEYRING}/{f}"
        if os.path.exists(p):
            os.remove(p)


def start_server(cfg):
    cleanup()
    os.makedirs(KEYRING, exist_ok=True)
    os.makedirs(MW + "/secret", exist_ok=True)
    os.chmod(KEYRING, 0o700)
    os.chmod(MW + "/secret", 0o700)
    if not os.path.exists(PASS):
        fd = os.open(PASS, os.O_CREAT | os.O_WRONLY, 0o600)
        os.write(fd, "".join(random.SystemRandom().choice("abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(32)).encode())
        os.close(fd)
    mem = int(cfg["postgres"]["mem_limit_mb"])
    sh(["docker", "volume", "create", VOL])
    sh(["docker", "volume", "create", VOLD])
    sh(["docker", "run", "--rm", "-u", "0", "--entrypoint", "chown", "-v", f"{VOLD}:/dumps", IMG, "26:26", "/dumps"])
    sh(["docker", "run", "-d", "--name", NAME, "-p", f"127.0.0.1:{PORT}:5432", "--memory", f"{mem}m",
        "-e", "POSTGRES_USER=chronicle", "-e", "POSTGRES_DB=chronicle", "-e", f"POSTGRES_PASSWORD={open(PASS).read().strip()}",
        "-e", "POSTGRES_HOST_AUTH_METHOD=scram-sha-256",
        "-e", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust --encoding=UTF8 --locale=C.UTF-8",
        "-v", f"{VOL}:/data/db", "-v", f"{VOLD}:/dumps", "-v", f"{KEYRING}:/var/lib/postgresql/tde-keyring",
        "-v", f"{MW}:/mw:ro", IMG, "postgres", *pg_args(cfg)])
    wait_ready()
    psql("CREATE EXTENSION IF NOT EXISTS pg_tde")
    psql("SELECT pg_tde_add_database_key_provider_file('cap_keyring', '/var/lib/postgresql/tde-keyring/db.per')")
    psql("SELECT pg_tde_create_key_using_database_key_provider('cap_key', 'cap_keyring')")
    psql("SELECT pg_tde_set_key_using_database_key_provider('cap_key', 'cap_keyring')")
    psql("ALTER DATABASE chronicle SET default_table_access_method = tde_heap")
    psql("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
    psql("CREATE EXTENSION IF NOT EXISTS pgstattuple")
    psql("CREATE EXTENSION IF NOT EXISTS pg_walinspect")
    restart = False
    if cfg["postgres"]["wal_encrypt"]:
        psql("SELECT pg_tde_add_global_key_provider_file('cap_global', '/var/lib/postgresql/tde-keyring/global.per')")
        psql("SELECT pg_tde_create_key_using_global_key_provider('cap_server_key', 'cap_global')")
        psql("SELECT pg_tde_set_server_key_using_global_key_provider('cap_server_key', 'cap_global')")
        psql("ALTER SYSTEM SET pg_tde.wal_encrypt = on")
        restart = True
    if cfg["postgres"]["enforce_encryption"]:
        psql("ALTER SYSTEM SET pg_tde.enforce_encryption = on")
    if cfg["backup"]["engine"] == "pgbackrest":
        conf = open(BENCH + "/pgbackrest.conf").read().replace("[bench]", "[cap]").replace("/dumps/pgbackrest-repo", "/dumps/pgbr-repo")
        p = subprocess.run(["docker", "exec", "-i", NAME, "tee", "/dumps/pgbackrest.conf"], input=conf, text=True, capture_output=True)
        if p.returncode != 0:
            raise RuntimeError(p.stderr)
        sh(["docker", "exec", NAME, "mkdir", "-p", "/dumps/pgbr-repo", "/dumps/pgbr-log", "/dumps/pgbr-lock"])
    if restart:
        sh(["docker", "restart", NAME])
        wait_ready()
    if cfg["backup"]["engine"] == "pgbackrest":
        sh(["docker", "exec", NAME, "pgbackrest", "--config=/dumps/pgbackrest.conf", "--stanza=cap", "stanza-create"])
    # in-container sampler: cgroup memory and CPU, pg_wal and base sizes
    sh(["docker", "exec", "-d", NAME, "bash", "/mw/sampler.sh"])


def cgroup():
    """(cpu usage_usec, anon, shmem, file, memory.current, memory.peak) of the container's cgroup."""
    r = sh(["docker", "exec", NAME, "sh", "-c", "cat /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/memory.stat; echo current $(cat /sys/fs/cgroup/memory.current); echo peak $(cat /sys/fs/cgroup/memory.peak 2>/dev/null || echo 0)"])
    d = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            d[parts[0]] = int(parts[1])
    return d


def samples():
    r = sh(["docker", "exec", NAME, "cat", "/dumps/samples.tsv"], check=False)
    out = []
    for line in r.stdout.splitlines():
        p = line.split("\t")
        if len(p) >= 7 and p[0][0].isdigit():
            try:
                out.append([float(x) for x in p[:7]])
            except ValueError:
                pass
    return out  # epoch, cpu_usec, anon, shmem, file, pg_wal bytes, base bytes


def window(samp, t0, t1):
    return [s for s in samp if t0 <= s[0] <= t1]


# ------------------------------------------------------------------------------------------------- schema

def ddl(cfg, conn, part_bounds):
    sch = cfg["schema"]
    sid = "bigint" if sch["stream_id"] == "int8" else "integer"
    q(conn, """CREATE TABLE devices (device_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY, study_id uuid NOT NULL,
        random_device_id uuid NOT NULL, platform text NOT NULL, UNIQUE (study_id, random_device_id))""")
    q(conn, f"""CREATE TABLE streams (stream_id {sid} GENERATED ALWAYS AS IDENTITY PRIMARY KEY, device_id integer NOT NULL,
        source_id smallint NOT NULL, study_id uuid NOT NULL, participant_id text NOT NULL, UNIQUE (device_id, source_id))""")
    q(conn, "CREATE INDEX streams_participant ON streams (study_id, participant_id)")
    q(conn, """CREATE TABLE uploads (received_at timestamptz NOT NULL, upload_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        device_id integer NOT NULL, app_build integer NOT NULL, settings_revision integer NOT NULL, decision_seq integer NOT NULL,
        records_sent integer NOT NULL, records_stored integer NOT NULL, records_duplicate integer NOT NULL,
        records_rejected integer NOT NULL, body_bytes integer NOT NULL, wire_bytes integer NOT NULL, family smallint NOT NULL,
        outcome smallint NOT NULL)""")
    q(conn, "CREATE INDEX uploads_device ON uploads (device_id, received_at)")
    q(conn, f"""CREATE TABLE stream_status (stream_id {sid} PRIMARY KEY, last_received_at timestamptz NOT NULL,
        last_upload_id bigint NOT NULL, bursts bigint NOT NULL, readings bigint NOT NULL) WITH (fillfactor = 70)""")
    q(conn, f"""CREATE TABLE stream_days (stream_id {sid} NOT NULL, day date NOT NULL, readings bigint NOT NULL,
        bursts bigint NOT NULL, first_at timestamptz NOT NULL, last_at timestamptz NOT NULL, flags integer NOT NULL DEFAULT 0,
        PRIMARY KEY (stream_id, day)) WITH (fillfactor = 90)""")
    lay = sch["sensor_layout"]
    opts = [f"fillfactor = {sch['fillfactor']}", "autovacuum_vacuum_insert_scale_factor = 0.02", "autovacuum_freeze_min_age = 0"]
    if lay in ("S4", "S5"):
        opts.append(f"toast_tuple_target = {sch['toast_tuple_target']}")
        if sch["burst_columns"] == "final":
            # PROPOSAL 5.1 as written (8 Dec), in its column order
            cols = f"""received_at timestamptz NOT NULL, burst_start timestamptz NOT NULL, burst_end timestamptz NOT NULL,
                upload_id bigint NOT NULL, stream_id {sid} NOT NULL, capture_seq bigint NOT NULL, zone_id integer NOT NULL,
                offset_seconds integer NOT NULL CHECK (offset_seconds BETWEEN -64800 AND 64800), build_id smallint NOT NULL,
                reading_count smallint NOT NULL, value_count smallint NOT NULL, codec smallint NOT NULL,
                quality_flags smallint NOT NULL DEFAULT 0, {'burst_uuid uuid NOT NULL,' if sch['burst_key'] == 'uuid_per_burst' else ''}
                payload bytea NOT NULL, PRIMARY KEY (stream_id, burst_start, capture_seq, received_at)"""
        elif sch["burst_columns"] == "proposal":
            cols = f"""received_at timestamptz NOT NULL, burst_start timestamptz NOT NULL, burst_end timestamptz NOT NULL,
                upload_id bigint NOT NULL, stream_id {sid} NOT NULL, reading_count smallint NOT NULL, value_count smallint NOT NULL,
                zone_id integer NOT NULL, utc_offset_minutes smallint NOT NULL, codec smallint NOT NULL,
                quality_flags smallint NOT NULL DEFAULT 0, {'burst_uuid uuid NOT NULL,' if sch['burst_key'] == 'uuid_per_burst' else ''}
                payload bytea NOT NULL, PRIMARY KEY (stream_id, burst_start, received_at)"""
        else:
            cols = """burst_start timestamptz NOT NULL, received_at timestamptz NOT NULL, stream_id integer NOT NULL,
                n smallint NOT NULL, payload bytea NOT NULL, PRIMARY KEY (stream_id, burst_start)"""
        storage = {"external": "EXTERNAL", "extended": "EXTENDED", "main": "MAIN"}[sch["payload_storage"]]
        if lay == "S5" and sch["partition"] != "none":
            # pg_tde.enforce_encryption = on refuses ATTACH PARTITION on a parent with a primary key (logs/
            # enforce-attach-test*.log) and ALTER on the parent, so partitions are made by PARTITION OF and the
            # payload storage is set per partition
            q(conn, f"CREATE TABLE android_sensor_bursts ({cols}) PARTITION BY RANGE (received_at)")
            for i, (lo, hi) in enumerate(part_bounds):
                p = f"android_sensor_bursts_p{i:02d}"
                q(conn, f"CREATE TABLE {p} PARTITION OF android_sensor_bursts FOR VALUES FROM ('{lo.isoformat()}') TO ('{hi.isoformat()}') WITH ({', '.join(opts)})")
                q(conn, f"ALTER TABLE {p} ALTER payload SET STORAGE {storage}")
        else:
            q(conn, f"CREATE TABLE android_sensor_bursts ({cols}) WITH ({', '.join(opts)})")
            q(conn, f"ALTER TABLE android_sensor_bursts ALTER payload SET STORAGE {storage}")
        if sch["burst_key"] == "uuid_per_burst":
            q(conn, "CREATE UNIQUE INDEX android_sensor_bursts_uuid ON android_sensor_bursts (burst_uuid" + (", received_at)" if lay == "S5" and sch["partition"] != "none" else ")"))
    elif lay == "S1":
        # one real column per value: four, and a fifth when a selected sensor has five (the rotation vector), as the
        # model's S1 heap and WAL price it (Sol, db279ed1)
        v5 = ", v real" if max((s_["values"] for s_ in cfg["sensors"] if s_.get("on", True)), default=4) >= 5 else ""
        q(conn, f"""CREATE TABLE android_sensor_bursts (t timestamptz NOT NULL, stream_id {sid} NOT NULL, x real, y real, z real, w real{v5},
            PRIMARY KEY (stream_id, t)) WITH ({', '.join(opts[:1])})""")
    elif lay == "S6b":
        q(conn, """CREATE TABLE android_sensor_bursts (first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
            received_max timestamptz NOT NULL, stream_id integer NOT NULL, day date NOT NULL, n integer NOT NULL,
            value_count smallint NOT NULL, payload bytea NOT NULL, PRIMARY KEY (stream_id, day))""")
        q(conn, "ALTER TABLE android_sensor_bursts ALTER payload SET STORAGE EXTERNAL")
    # record tables: PROPOSAL 5.2 frame + family columns (calc.py), PK (stream_id, record_id)
    frame = f"recorded_at timestamptz NOT NULL, upload_id bigint NOT NULL, record_id uuid NOT NULL, stream_id {sid} NOT NULL, zone_id integer NOT NULL, utc_offset_minutes smallint NOT NULL"
    fam = {
        "android_usage_events": "app_component_id integer NOT NULL, event_type smallint NOT NULL, device_user_id integer NOT NULL, is_uncertain_reread boolean NOT NULL",
        "ios_screen_time_captures": "observation_start_at timestamptz NOT NULL, observation_end_at timestamptz NOT NULL, capture_sequence bigint NOT NULL, capture_sequence_generation uuid NOT NULL, screen_time_item_id integer NOT NULL, duration_seconds integer NOT NULL, notification_count integer NOT NULL, pickup_count integer NOT NULL, first_pickup_at timestamptz, longest_activity_start_at timestamptz, longest_activity_end_at timestamptz, pickups_without_app_count integer, screen_time_updated_at timestamptz",
        "android_network_usage_buckets": "bucket_start_at timestamptz NOT NULL, bucket_end_at timestamptz NOT NULL, rx_bytes bigint NOT NULL, tx_bytes bigint NOT NULL, app_component_id integer NOT NULL, network_type smallint NOT NULL",
        "android_notification_events": "app_component_id integer NOT NULL, event_type smallint NOT NULL, category_id smallint NOT NULL, importance smallint NOT NULL, is_ongoing boolean NOT NULL",
        "android_battery_readings": "battery_level smallint NOT NULL, battery_scale smallint NOT NULL, charging_state smallint NOT NULL, plug_type smallint NOT NULL, health smallint NOT NULL, temperature_deci_c smallint NOT NULL, voltage_millivolts smallint NOT NULL, is_low_power_mode boolean",
        "android_settings_snapshots": "storage_free_bytes bigint NOT NULL, storage_total_bytes bigint NOT NULL, font_scale real NOT NULL, " + ", ".join(f"s{i} smallint NOT NULL" for i in range(11)) + ", " + ", ".join(f"b{i} boolean NOT NULL" for i in range(7)),
    }
    q(conn, f"""CREATE TABLE app_components (stream_id {sid} NOT NULL, app_component_id integer GENERATED ALWAYS AS IDENTITY,
        package text NOT NULL, activity_class text, label text NOT NULL, PRIMARY KEY (app_component_id),
        UNIQUE (stream_id, app_component_id), UNIQUE (stream_id, package, activity_class, label))""")
    for e in cfg["events"]:
        if not e["on"]:
            continue
        if e["layout"] == "upload_diagnostics":
            q(conn, """CREATE TABLE upload_diagnostics (first_occurred_at timestamptz NOT NULL, last_occurred_at timestamptz NOT NULL,
                upload_id bigint NOT NULL, device_id integer NOT NULL, diagnostic_day date NOT NULL, occurrence_count integer NOT NULL,
                module_family smallint NOT NULL, issue_code smallint NOT NULL, http_status smallint, error_type smallint,
                capture_hold_reason smallint, PRIMARY KEY (device_id, diagnostic_day, module_family, issue_code, upload_id))""")
        else:
            fk = ", FOREIGN KEY (stream_id, app_component_id) REFERENCES app_components (stream_id, app_component_id)" if e["layout"] in APP_REFS else ""
            q(conn, f"CREATE TABLE {e['layout']} ({frame}, {fam[e['layout']]}, PRIMARY KEY (stream_id, record_id){fk})")


# ------------------------------------------------------------------------------------------------- data

class Profile:
    cache = {}

    @classmethod
    def get(cls, name, hz):
        key = (name, hz)
        if key not in cls.cache:
            a = np.fromfile(f"{MW}/raw/{name}.f32", dtype="<f4").reshape(-1, 3)
            k = max(1, int(round(NATIVE[name] / max(hz, 1e-9))))
            cls.cache[key] = np.ascontiguousarray(a[::k])
        return cls.cache[key]


def sensor_plan(cfg):
    st = cfg["study"]
    active = min(24.0, max(0.0, st["screen_on_hours"])) * 3600 if st["screen_on_only"] else 86400.0
    out = []
    for i, s in enumerate(x for x in cfg["sensors"] if x["on"]):
        if s["mode"] == "schedule":
            n = max(1, round(s["hz"] * s["burst_s"]))
            every = max(s["every_s"], s["burst_s"])
            bursts = int(active // every)
            hz = s["hz"]
        else:
            bursts = int(max(1, s["bursts_per_day"]))
            n = max(1, round(s["readings_per_day"] / bursts))
            every = 86400.0 / bursts
            hz = n / 300.0
            active = 86400.0
        out.append({"source": i + 1, "name": s["name"], "values": s["values"], "n": n, "hz": hz, "every": every,
                    "bursts": bursts, "profile": s["data_profile"], "window": active if s["mode"] == "schedule" else 86400.0})
    return out


def make_payload(vals, off, codec):
    """Codec 1 (pcodec): header (codec, flags, n) + length-prefixed pco arrays, values then offsets."""
    n = len(off)
    if codec == "pcodec":
        out = bytearray(struct.pack("<BBH", 3, 0, n))
        for a in list(vals) + [off]:
            c = pco.simple_compress(np.ascontiguousarray(a), L.PCO_CFG)
            out += struct.pack("<I", len(c)) + c
        return bytes(out)
    body = b"".join(v.astype("<f4").tobytes() for v in vals) + L.dod_enc(off)
    if codec == "raw":
        return struct.pack("<BBH", 0, 0, n) + body
    if codec == "zstd19_plain":
        import compression.zstd as zstd
        return struct.pack("<BBH", 4, 0, n) + zstd.compress(body, level=19)
    if codec == "zstd3_shuffle":
        import compression.zstd as zstd
        body = b"".join(L.shuffle4(v) for v in vals) + L.dod_enc(off)
        return struct.pack("<BBH", 1, 0, n) + zstd.compress(body, level=3)
    raise ValueError(codec)


def varint_len(u):
    u = np.asarray(u, dtype=np.uint64)
    n = np.ones(len(u), dtype=np.int64)
    t = u >> np.uint64(7)
    while t.any():
        n += (t > 0)
        t = t >> np.uint64(7)
    return n


def ns_offsets(off, base_us, rng):
    """bench/ns_times.add_ns, "android-us": ns offsets from the floored-microsecond start, for one burst."""
    n = len(off)
    ts = (base_us + off.astype(np.int64)) * 1000 + rng.integers(0, 1000, n)
    d = rng.integers(500_000, 8_000_001, n)
    w = ts + d
    t = (w - w % 1000) - d
    if np.any(np.diff(t) <= 0):
        t = np.maximum.accumulate(t) + np.arange(n)
    return (t - (t[0] // 1000) * 1000).astype(np.int64)


def wire_size_ns(vals, off_ns):
    """PROPOSAL 10.2's current sensor message (as calib_payload.wire_burst_ns): source, capture_seq, burst_start seconds
    + nanos, timezone, offset_seconds, build, delta_ns packed sint64, value_count, values packed fixed32, accuracy."""
    t = off_ns - off_ns[0]
    d = np.diff(t, prepend=0)
    zz = ((d << 1) ^ (d >> 63)).astype(np.uint64)
    deltas = int(varint_len(zz).sum())
    nv = len(vals) * len(off_ns) * 4
    n = len(off_ns)
    msg = (2 + 4 + 6 + 5 + 18 + 4 + 2 + (1 + len(L.varint_enc([deltas])) + deltas) + 2
           + (1 + len(L.varint_enc([nv])) + nv) + (1 + len(L.varint_enc([n])) + n))
    return msg + 1 + len(L.varint_enc([msg]))


def wire_size(vals, off):
    """Protobuf sensor message of PROPOSAL 10.2 (as calib_payload.wire_burst), size only, plus the bytes for DEFLATE."""
    d = np.diff(off, prepend=0)
    zz = ((d << 1) ^ (d >> 63)).astype(np.uint64)
    deltas = int(varint_len(zz).sum())
    nv = len(vals) * len(off) * 4
    n = len(off)
    msg = 2 + 10 + 18 + 3 + (1 + len(L.varint_enc([deltas])) + deltas) + 2 + (1 + len(L.varint_enc([nv])) + nv) + (1 + len(L.varint_enc([n])) + n)
    return msg + 1 + len(L.varint_enc([msg]))


def gen_device(args):
    """Bursts of one device: list of (source, burst_start_us, n, values, payload, wire_bytes, raw_body) per sensor."""
    cfg, plan, dev, start_us, days, seed = args
    rng = np.random.default_rng(seed)
    ns = cfg["schema"].get("offsets", "us") == "ns"
    rng_ns = np.random.default_rng(seed + 7_000_003)  # nanosecond digits: a separate stream, the us offsets stay as they were
    out = []
    for s in plan:
        prof = Profile.get(s["profile"], s["hz"])
        pos = int(rng.integers(0, len(prof)))
        for d in range(days):
            day0 = start_us + d * 86_400_000_000 + 18 * 3_600_000_000  # collection window starts 18:00 UTC
            for b in range(s["bursts"]):
                base = day0 + int(b * s["every"] * 1e6)
                n = s["n"]
                if pos + n > len(prof):
                    pos = 0
                chunk = prof[pos:pos + n]
                pos += n
                vals = [np.ascontiguousarray(chunk[:, k % 3]) for k in range(s["values"])]
                if s["values"] > 3:
                    # values past the profile's three come from another stretch of the recording: a rolled copy of a
                    # column in the same burst is matched by DEFLATE's back-references, which real extra values are not
                    for k in range(3, s["values"]):
                        o = (pos + 7919 * k) % max(1, len(prof) - n)
                        vals[k] = np.ascontiguousarray(prof[o:o + n, k % 3])
                g = np.maximum(1, int(round(1e6 / s["hz"])) + np.rint(rng.normal(0, 300, n - 1)).astype(np.int64))
                off = np.concatenate(([0], np.cumsum(g))).astype(np.int64)
                # nanosecond offsets (PROPOSAL 5.1 codec 1): bench/ns_times.add_ns's "android-us" model, as calib_payload.py
                off_ns = ns_offsets(off, base, rng_ns) if ns else None
                payload = make_payload(vals, off_ns if ns else off, cfg["schema"]["codec"]) if cfg["schema"]["sensor_layout"] in ("S4", "S5") else None
                body = (b"".join(v.astype("<f4").tobytes() for v in vals) + L.varint_enc(((np.diff(off, prepend=0) << 1) ^ (np.diff(off, prepend=0) >> 63)).astype(np.uint64))) if dev < 2 else None
                out.append((s["source"], base, n, s["values"], payload, wire_size_ns(vals, off_ns) if ns else wire_size(vals, off), body,
                            vals if cfg["schema"]["sensor_layout"] in ("S1", "S6b") else None, off if cfg["schema"]["sensor_layout"] in ("S1", "S6b") else None))
    return dev, out


# ------------------------------------------------------------------------------------------------- load

def us_dt(us):
    return EPOCH + timedelta(microseconds=int(us))


def plan_uploads(cfg, plan, bursts_by_dev, n_android, n_ios, start_us, days):
    """Uploads in receive order: (recv_us, device, [burst indexes], {table: rows})."""
    up = cfg["upload"]
    rng = random.Random(4)
    ival = int(up["android_interval_min"] * 60e6)
    events = [e for e in cfg["events"] if e["on"]]
    uploads = []
    for dev in range(n_android + n_ios):
        android = dev < n_android
        iv = ival if android else int(up["ios_interval_min"] * 60e6)
        phase = rng.randint(0, iv - 1)
        bl = bursts_by_dev.get(dev, [])
        ends = [b[1] + int((b[2] - 1) * 1e6 / max(1e-9, next(p["hz"] for p in plan if p["source"] == b[0]))) for b in bl]
        order = sorted(range(len(bl)), key=lambda i: ends[i])
        k = 0
        acc = {e["layout"]: 0.0 for e in events}
        t = start_us + phase
        # until every burst is sent: a collection window that starts at 18:00 runs past the last day's midnight
        end = max([start_us + days * 86_400_000_000] + ends) + iv
        while t <= end:
            batch = []
            while k < len(order) and ends[order[k]] <= t:
                batch.append(order[k])
                k += 1
            recs = {}
            for e in events:
                if e["platform"] == "android" and not android or e["platform"] == "ios" and android:
                    continue
                if t > start_us + days * 86_400_000_000:
                    continue  # records cover the study days; only late bursts are sent after them
                acc[e["layout"]] += e["rows_per_device_day"] * iv / 86_400_000_000
                r = int(acc[e["layout"]])
                acc[e["layout"]] -= r
                if r:
                    recs[e["layout"]] = r
            recv = t + rng.randint(5_000_000, 120_000_000) if not up["synchronized"] else t + rng.randint(0, int(up["arrival_spread_s"] * 1e6))
            # one request per family (PROPOSAL 5.3): the sensor bursts, then each record family with rows
            maxi = up["max_items_per_request"]
            for i in range(0, len(batch), maxi):
                uploads.append((recv, dev, batch[i:i + maxi], {}))
            for j, (table, nrows) in enumerate(recs.items()):
                uploads.append((recv + 1000 * (j + 1), dev, [], {table: nrows}))
            t += iv
    uploads.sort(key=lambda u: u[0])
    return uploads


class Loader:
    def __init__(self, cfg, plan, streams, bursts_by_dev, part_of):
        self.cfg, self.plan, self.streams, self.bursts, self.part_of = cfg, plan, streams, bursts_by_dev, part_of
        self.hz = {p["source"]: p["hz"] for p in plan}
        self.capture_seq = {}
        self.rng = np.random.default_rng(11)
        self.lock = threading.Lock()
        self.uuid_rng = random.Random(5)
        self.app_ids = {}

    def apps(self, sid, n):
        ids = self.app_ids[int(sid)]
        return [ids[i] for i in self.rng.integers(0, len(ids), n)]

    def records(self, table, n, sid, recv, upload_id):
        rng = self.rng
        ms = (int(recv.timestamp() * 1000) - rng.integers(0, 900_000, n)).astype(np.int64)
        ms.sort()
        ids = []
        for m in ms:
            b = bytearray(int(m).to_bytes(6, "big") + self.uuid_rng.getrandbits(80).to_bytes(10, "big"))
            b[6] = (b[6] & 0x0F) | 0x70
            b[8] = (b[8] & 0x3F) | 0x80
            ids.append(bytes(b))
        rec = [us_dt(int(m) * 1000) for m in ms]
        import uuid as U
        uid = [U.UUID(bytes=i) for i in ids]
        if table == "android_usage_events":
            return ("INSERT INTO android_usage_events SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::uuid[], %s::bigint[], %s::int[], %s::smallint[], %s::int[], %s::smallint[], %s::int[], %s::boolean[]) ON CONFLICT DO NOTHING",
                    [rec, [upload_id] * n, uid, [sid] * n, [1] * n, [-180] * n, self.apps(sid, n), rng.integers(1, 30, n).tolist(), [1] * n, [False] * n])
        if table == "ios_screen_time_captures":
            nulls = [None] * n
            return ("INSERT INTO ios_screen_time_captures SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::uuid[], %s::bigint[], %s::int[], %s::smallint[], %s::timestamptz[], %s::timestamptz[], %s::bigint[], %s::uuid[], %s::int[], %s::int[], %s::int[], %s::int[], %s::timestamptz[], %s::timestamptz[], %s::timestamptz[], %s::int[], %s::timestamptz[]) ON CONFLICT DO NOTHING",
                    [rec, [upload_id] * n, uid, [sid] * n, [1] * n, [-180] * n, rec, rec, rng.integers(1, 10**9, n).tolist(), uid, rng.integers(1, 500, n).tolist(), rng.integers(0, 3600, n).tolist(), rng.integers(0, 50, n).tolist(), rng.integers(0, 50, n).tolist(), nulls, nulls, nulls, nulls, nulls])
        if table == "android_network_usage_buckets":
            return ("INSERT INTO android_network_usage_buckets SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::uuid[], %s::bigint[], %s::int[], %s::smallint[], %s::timestamptz[], %s::timestamptz[], %s::bigint[], %s::bigint[], %s::int[], %s::smallint[]) ON CONFLICT DO NOTHING",
                    [rec, [upload_id] * n, uid, [sid] * n, [1] * n, [-180] * n, rec, rec, rng.integers(0, 10**8, n).tolist(), rng.integers(0, 10**7, n).tolist(), self.apps(sid, n), [1] * n])
        if table == "android_notification_events":
            return ("INSERT INTO android_notification_events SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::uuid[], %s::bigint[], %s::int[], %s::smallint[], %s::int[], %s::smallint[], %s::smallint[], %s::smallint[], %s::boolean[]) ON CONFLICT DO NOTHING",
                    [rec, [upload_id] * n, uid, [sid] * n, [1] * n, [-180] * n, self.apps(sid, n), [1] * n, [2] * n, [3] * n, [False] * n])
        if table == "android_battery_readings":
            return ("INSERT INTO android_battery_readings SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::uuid[], %s::bigint[], %s::int[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[], %s::boolean[]) ON CONFLICT DO NOTHING",
                    [rec, [upload_id] * n, uid, [sid] * n, [1] * n, [-180] * n, rng.integers(0, 100, n).tolist(), [100] * n, [1] * n, [0] * n, [2] * n, [250] * n, [4000] * n, [None] * n])
        if table == "android_settings_snapshots":
            cols = [rec, [upload_id] * n, uid, [sid] * n, [1] * n, [-180] * n, rng.integers(10**9, 10**11, n).tolist(), [128 * 10**9] * n, [1.0] * n] + [[3] * n for _ in range(11)] + [[True] * n for _ in range(7)]
            return ("INSERT INTO android_settings_snapshots SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::uuid[], %s::bigint[], %s::int[], %s::smallint[], %s::bigint[], %s::bigint[], %s::real[]" + ", %s::smallint[]" * 11 + ", %s::boolean[]" * 7 + ") ON CONFLICT DO NOTHING", cols)
        if table == "upload_diagnostics":
            return ("INSERT INTO upload_diagnostics SELECT * FROM unnest(%s::timestamptz[], %s::timestamptz[], %s::bigint[], %s::int[], %s::date[], %s::int[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[]) ON CONFLICT DO NOTHING",
                    [rec, rec, [upload_id] * n, [int(sid)] * n, [r.date() for r in rec], [1] * n, rng.integers(1, 20, n).tolist(), list(range(n)), [None] * n, [None] * n, [None] * n])
        raise ValueError(table)

    def run_upload(self, cur, up):
        recv_us, dev, idxs, recs = up
        recv = us_dt(recv_us)
        cfg = self.cfg
        lay = cfg["schema"]["sensor_layout"]
        bl = self.bursts.get(dev, [])
        items = [bl[i] for i in idxs]
        stmts = 0
        with cur.connection.transaction():
            cur.execute("INSERT INTO uploads (received_at, device_id, app_build, settings_revision, decision_seq, records_sent, records_stored, records_duplicate, records_rejected, body_bytes, wire_bytes, family, outcome) VALUES (%s, %s, 1, 1, 1, %s, %s, 0, 0, %s, %s, 1, 1) RETURNING upload_id",
                        (recv, dev + 1, len(items), len(items), sum(b[5] for b in items), sum(b[5] for b in items)))
            upload_id = cur.fetchone()[0]
            stmts += 1
            if items and lay in ("S4", "S5", "S1"):
                sids = sorted({self.streams[(dev, b[0])] for b in items})
                cur.execute("SELECT stream_id FROM streams WHERE stream_id = ANY(%s) ORDER BY stream_id FOR NO KEY UPDATE", (sids,))
                cur.fetchall()
                stmts += 1
                if lay in ("S4", "S5"):
                    sid = [self.streams[(dev, b[0])] for b in items]
                    starts = [us_dt(b[1]) for b in items]
                    cur.execute("SELECT stream_id, burst_start FROM android_sensor_bursts WHERE (stream_id, burst_start) IN (SELECT * FROM unnest(%s::bigint[], %s::timestamptz[]))", (sid, starts))
                    cur.fetchall()
                    ends = [us_dt(b[1] + int((b[2] - 1) * 1e6 / self.hz[b[0]])) for b in items]
                    if cfg["schema"]["burst_columns"] == "final":
                        # capture_seq: the stream's burst number, counted here in the order the device sends them
                        seqs = []
                        for b, k in zip(items, sid):
                            self.capture_seq[k] = self.capture_seq.get(k, 0) + 1
                            seqs.append(self.capture_seq[k])
                        extra = ""
                        params = [[recv] * len(items), starts, ends, [upload_id] * len(items), sid, seqs, [1] * len(items), [-10800] * len(items),
                                  [1] * len(items), [b[2] for b in items], [b[3] for b in items], [1] * len(items), [0] * len(items)]
                        if cfg["schema"]["burst_key"] == "uuid_per_burst":
                            import uuid as U
                            params.append([U.uuid4() for _ in items])
                            extra = ", %s::uuid[]"
                        params.append([b[4] for b in items])
                        # Only an optional UUID placeholder is appended. All values are bound in params.
                        # nosemgrep: sql-interpolation-python
                        cur.execute("INSERT INTO android_sensor_bursts SELECT * FROM unnest(%s::timestamptz[], %s::timestamptz[], %s::timestamptz[], %s::bigint[], %s::bigint[], %s::bigint[], %s::int[], %s::int[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[], %s::smallint[]" + extra + ", %s::bytea[])", params)
                    elif cfg["schema"]["burst_columns"] == "proposal":
                        extra = ""
                        params = [[recv] * len(items), starts, ends, [upload_id] * len(items), sid, [b[2] for b in items], [b[3] for b in items],
                                  [1] * len(items), [-180] * len(items), [1] * len(items), [0] * len(items)]
                        if cfg["schema"]["burst_key"] == "uuid_per_burst":
                            import uuid as U
                            params.append([U.uuid4() for _ in items])
                            extra = ", %s::uuid[]"
                        params.append([b[4] for b in items])
                        # Only an optional UUID placeholder is appended. All values are bound in params.
                        # nosemgrep: sql-interpolation-python
                        cur.execute("INSERT INTO android_sensor_bursts SELECT * FROM unnest(%s::timestamptz[], %s::timestamptz[], %s::timestamptz[], %s::bigint[], %s::bigint[], %s::smallint[], %s::smallint[], %s::int[], %s::smallint[], %s::smallint[], %s::smallint[]" + extra + ", %s::bytea[])", params)
                    else:
                        cur.execute("INSERT INTO android_sensor_bursts SELECT * FROM unnest(%s::timestamptz[], %s::timestamptz[], %s::int[], %s::smallint[], %s::bytea[])",
                                    (starts, [recv] * len(items), sid, [b[2] for b in items], [b[4] for b in items]))
                    stmts += 2
                else:  # S1: one row per reading
                    t, s_, x, y, z, w, v5 = [], [], [], [], [], [], []
                    five = max((s2["values"] for s2 in self.cfg["sensors"] if s2.get("on", True)), default=4) >= 5
                    for b in items:
                        sidv = self.streams[(dev, b[0])]
                        vals, off = b[7], b[8]
                        for j in range(len(off)):
                            t.append(us_dt(b[1] + int(off[j])))
                            s_.append(sidv)
                            x.append(float(vals[0][j]))
                            y.append(float(vals[1][j]) if len(vals) > 1 else None)
                            z.append(float(vals[2][j]) if len(vals) > 2 else None)
                            w.append(float(vals[3][j]) if len(vals) > 3 else None)
                            v5.append(float(vals[4][j]) if len(vals) > 4 else None)
                    if five:
                        cur.execute("INSERT INTO android_sensor_bursts SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::real[], %s::real[], %s::real[], %s::real[], %s::real[])", (t, s_, x, y, z, w, v5))
                    else:
                        cur.execute("INSERT INTO android_sensor_bursts SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::real[], %s::real[], %s::real[], %s::real[])", (t, s_, x, y, z, w))
                    stmts += 1
                per = {}
                for b in items:
                    k = self.streams[(dev, b[0])]
                    per.setdefault(k, [0, 0])
                    per[k][0] += 1
                    per[k][1] += b[2]
                ks = sorted(per)
                cur.execute("""INSERT INTO stream_status SELECT s, %s, %s, b, r FROM unnest(%s::bigint[], %s::bigint[], %s::bigint[]) AS u(s, b, r)
                    ON CONFLICT (stream_id) DO UPDATE SET last_received_at = EXCLUDED.last_received_at, last_upload_id = EXCLUDED.last_upload_id,
                    bursts = stream_status.bursts + EXCLUDED.bursts, readings = stream_status.readings + EXCLUDED.readings""",
                            (recv, upload_id, ks, [per[k][0] for k in ks], [per[k][1] for k in ks]))
                day = recv.date()
                cur.execute("""INSERT INTO stream_days SELECT s, %s, r, b, %s, %s, 0 FROM unnest(%s::bigint[], %s::bigint[], %s::bigint[]) AS u(s, b, r)
                    ON CONFLICT (stream_id, day) DO UPDATE SET readings = stream_days.readings + EXCLUDED.readings,
                    bursts = stream_days.bursts + EXCLUDED.bursts, last_at = EXCLUDED.last_at""",
                            (day, recv, recv, ks, [per[k][0] for k in ks], [per[k][1] for k in ks]))
                stmts += 2
            for table, n in recs.items():
                sid = self.streams[(dev, 1000 + [e["layout"] for e in cfg["events"] if e["on"]].index(table))]
                sql, params = self.records(table, n, sid, recv, upload_id)
                cur.execute(sql, params)
                stmts += 1
        return stmts


def load_s6b(conn, cfg, plan, streams, bursts_by_dev):
    """S6b: day rows built directly (the nightly re-pack's output), as RESULTS.md's S6b did."""
    rows = 0
    with conn.cursor() as cur:
        for dev, bl in bursts_by_dev.items():
            by = {}
            for b in bl:
                by.setdefault((b[0], us_dt(b[1]).date()), []).append(b)
            for (src, day), items in sorted(by.items()):
                vals = [np.concatenate([b[7][k] for b in items]) for k in range(items[0][3])]
                off = np.concatenate([b[1] - items[0][1] + b[8] for b in items]).astype(np.int64)
                payload = struct.pack("<BBI", 3, 0, len(off))
                for a in vals + [off]:
                    c = pco.simple_compress(np.ascontiguousarray(a), L.PCO_CFG)
                    payload += struct.pack("<I", len(c)) + c
                cur.execute("INSERT INTO android_sensor_bursts VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                            (us_dt(items[0][1]), us_dt(items[-1][1]), us_dt(items[-1][1]), streams[(dev, src)], day, len(off), items[0][3], payload))
                rows += 1
    return rows


# ------------------------------------------------------------------------------------------------- measurements

SIZE_SQL = L.SIZE_SQL


def sizes(conn, rel):
    try:
        return L.sizes(conn, rel)
    except Exception:
        return None


def all_sizes(conn, cfg):
    out = {"android_sensor_bursts": sizes(conn, "android_sensor_bursts")}
    rec = {"heap": 0, "maps": 0, "toast": 0, "toast_idx": 0, "idx": 0, "total": 0}
    for e in cfg["events"]:
        if e["on"]:
            s = sizes(conn, e["layout"])
            out[e["layout"]] = s
            for k in rec:
                rec[k] += s[k]
    out["records"] = rec
    out["uploads"] = sizes(conn, "uploads")
    small = 0
    for t in ("stream_days", "streams", "stream_status", "devices", "app_components"):
        small += one(conn, "SELECT pg_total_relation_size(%s::regclass)", (t,))[0]
    out["small_tables"] = small
    out["database"] = one(conn, "SELECT pg_database_size(current_database())")[0]
    out["pg_wal"] = one(conn, "SELECT coalesce(sum(size), 0)::bigint FROM pg_ls_waldir()")[0]
    # every B-tree's leaf count and density (pgstattuple), partitions and record tables included
    try:
        out["btree"] = [list(r) for r in q(conn, """SELECT c.relname, t.relname, s.leaf_pages, s.internal_pages, s.avg_leaf_density
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace, LATERAL pgstatindex(c.oid) s
            WHERE n.nspname = 'public' AND c.relkind = 'i' ORDER BY s.leaf_pages DESC""") or []]
    except Exception as e:  # a diagnostic: never fail the run on it
        out["btree"] = f"error: {e}"
    return out


def checkpoints(conn):
    r = one(conn, "SELECT num_timed, num_requested, num_done FROM pg_stat_checkpointer")
    return {"timed": r[0], "requested": r[1], "done": r[2]}


def stat_statements(conn):
    rows = q(conn, "SELECT query, calls, total_exec_time, rows FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 40")
    return [{"query": r[0][:120], "calls": r[1], "total_ms": r[2], "rows": r[3]} for r in rows]


def probe_export(sql, csv=True):
    r = sh([PROBE, "export", "--pass-file", PASS, "--port", str(PORT), "--sql", sql] + (["--csv"] if csv else []))
    return json.loads(r.stdout.strip().splitlines()[-1])


def median_of(fn, n=3):
    vals = []
    res = None
    for _ in range(n):
        t0 = time.perf_counter()
        res = fn()
        vals.append(time.perf_counter() - t0)
    vals.sort()
    return vals[len(vals) // 2], res


# ------------------------------------------------------------------------------------------------- main run

def run(cfg_path, outdir, phases):
    os.makedirs(outdir, exist_ok=True)
    cfg = json.loads(sh([CLI, "resolve", cfg_path]).stdout)
    # nanosecond offsets only for pcodec burst rows; profiles need a raw/<profile>.f32 file (three values)
    sch = cfg["schema"]
    if sch.get("offsets", "us") == "ns" and not (sch["sensor_layout"] in ("S4", "S5") and sch["codec"] == "pcodec"):
        raise SystemExit(f"{cfg_path}: nanosecond offsets are built for pcodec burst rows only")
    for s in cfg["sensors"]:
        if s["on"] and not os.path.exists(f"{MW}/raw/{s['data_profile']}.f32"):
            raise SystemExit(f"{cfg_path}: sensor {s['name']}: no raw/{s['data_profile']}.f32 (three-value profiles only)")
    name = os.path.basename(outdir.rstrip("/"))
    res = {"name": name, "config_path": cfg_path, "config": cfg, "measured": {}, "raw": {}, "run": {}}
    # the Mac's load average (1, 5, 15 min) at the start, when the timed load begins and at the end: contention is
    # visible beside the timings (8 Dec: the morning's runs ran at a load of 470-550)
    res["conditions"] = {"started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "loadavg_start": list(os.getloadavg())}
    M, RAW = res["measured"], res["raw"]
    free = df_free_gib()
    log(f"{name}: {free:.0f} GiB free")
    if free < 30:
        raise SystemExit("below the 30 GiB floor")
    st = cfg["study"]
    plan = sensor_plan(cfg)
    n_android, n_ios = st["android_devices"], st["ios_devices"]
    days = max(1, int(math.ceil(st["collection_days"])))
    part = cfg["schema"]["partition"]
    # start so that the receive span crosses a partition boundary in the middle
    if part == "week":
        boundary = datetime(2026, 11, 16, tzinfo=timezone.utc)  # a Monday
    else:
        boundary = datetime(2026, 12, 1, tzinfo=timezone.utc)
    start = boundary - timedelta(days=days / 2)
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    start_us = (start - EPOCH) // timedelta(microseconds=1)
    if part == "week":
        bounds = [(boundary + timedelta(days=7 * k), boundary + timedelta(days=7 * (k + 1))) for k in range(-3, 4)]
    else:
        months = [datetime(2026, m, 1, tzinfo=timezone.utc) for m in (9, 10, 11, 12)] + [datetime(2027, m, 1, tzinfo=timezone.utc) for m in (1, 2, 3)]
        bounds = list(zip(months[:-1], months[1:]))
    # data
    t0 = time.perf_counter()
    jobs = [(cfg, plan, d, start_us, days, 1000 + d) for d in range(n_android)]
    bursts_by_dev = {}
    with ProcessPoolExecutor(max_workers=min(12, max(1, n_android))) as ex:
        for dev, bl in ex.map(gen_device, jobs):
            bursts_by_dev[dev] = bl
    readings = sum(b[2] for bl in bursts_by_dev.values() for b in bl)
    nb = sum(len(bl) for bl in bursts_by_dev.values())
    payload_bytes = sum(len(b[4]) for bl in bursts_by_dev.values() for b in bl if b[4] is not None)
    log(f"generated {readings:,} readings in {nb:,} bursts, payload {payload_bytes / max(1, readings):.3f} B/reading, {time.perf_counter() - t0:.0f} s")
    # each sensor's payload sizes by percentile: in the runs where only a tail of the bursts crosses the inline limit
    # (V3, V7, V11) the TOASTed bytes depend on it (Sol, db279ed1)
    by_src = {}
    for bl in bursts_by_dev.values():
        for b in bl:
            if b[4] is not None:
                by_src.setdefault(b[0], []).append(len(b[4]))
    RAW["payload_bytes_percentiles"] = {src: dict(zip(("p1", "p5", "p25", "p50", "p75", "p95", "p99", "p99.5", "max"),
        [float(x) for x in np.percentile(v, [1, 5, 25, 50, 75, 95, 99, 99.5, 100])])) for src, v in by_src.items()}
    # network: wire bytes per device-day (sum of protobuf messages), DEFLATE per request on devices 0-1
    wire_dd = sum(b[5] for b in bursts_by_dev.get(0, [])) / days
    deflate_in = deflate_out = 0
    for dev in (0, 1):
        bl = bursts_by_dev.get(dev, [])
        per_req = max(1, int(cfg["upload"]["android_interval_min"] * 60 / max(1e-9, min(p["every"] for p in plan)) * len(plan))) if plan else 1
        for i in range(0, len(bl), per_req):
            body = b"".join(b[6] for b in bl[i:i + per_req] if b[6] is not None)
            if body:
                c = zlib.compressobj(6, zlib.DEFLATED, -15)
                deflate_in += len(body)
                deflate_out += len(c.compress(body) + c.flush())
    ratio = deflate_out / deflate_in if deflate_in else 1.0
    M["net.sensor_upload_per_device_day"] = wire_dd * ratio
    RAW["net"] = {"wire_per_device_day": wire_dd, "deflate_ratio_values": ratio}
    RAW["data"] = {"readings": readings, "bursts": nb, "payload_bytes": payload_bytes}

    uploads = plan_uploads(cfg, plan, bursts_by_dev, n_android, n_ios, start_us, days)
    # create only the partitions that receive rows (an empty partition still has index and TOAST metapages)
    bounds = [b for b in bounds if any(b[0] <= us_dt(u[0]) < b[1] for u in uploads)]
    start_server(cfg)
    conn = connect()
    ddl(cfg, conn, bounds)
    # devices and streams
    import uuid as U
    study = U.UUID("7b0e6c0a-5d1f-4f43-9d0a-3d7f5a1c2e10")
    streams = {}
    rec_layouts = [e["layout"] for e in cfg["events"] if e["on"]]
    with conn.cursor() as cur:
        for dev in range(n_android + n_ios):
            cur.execute("INSERT INTO devices (study_id, random_device_id, platform) VALUES (%s, %s, %s) RETURNING device_id",
                        (study, U.uuid4(), "android" if dev < n_android else "ios"))
            did = cur.fetchone()[0]
            srcs = [p["source"] for p in plan] if dev < n_android else []
            srcs += [1000 + i for i in range(len(rec_layouts))]
            for s in srcs:
                cur.execute("INSERT INTO streams (device_id, source_id, study_id, participant_id) VALUES (%s, %s, %s, %s) RETURNING stream_id",
                            (did, s, study, f"P{dev:04d}"))
                streams[(dev, s)] = cur.fetchone()[0]
    RAW["empty_db_bytes"] = one(conn, "SELECT pg_database_size(current_database())")[0]
    with conn.cursor() as cur:
        # interned app components: 1,000 rows per device (PROPOSAL 4.1's order of magnitude)
        app_ids, nlk = {}, 0
        # every device with a referencing family's stream interns its apps (usage rows come from both platforms)
        for dev in range(n_android + n_ios):
            for i, lay in enumerate(rec_layouts):
                if lay not in APP_REFS:
                    continue
                sid = streams[(dev, 1000 + i)]
                cur.execute("INSERT INTO app_components (stream_id, package, activity_class, label) SELECT %s, 'com.example.app' || g, 'com.example.app' || g || '.MainActivity', 'App ' || g FROM generate_series(1, %s) g RETURNING app_component_id",
                            (sid, APP_REFS[lay]))
                app_ids[sid] = [r[0] for r in cur.fetchall()]
                nlk += APP_REFS[lay]
    RAW["lookups"] = {"rows": nlk, "bytes": one(conn, "SELECT pg_total_relation_size('app_components')")[0]}
    recv_span = (uploads[-1][0] - uploads[0][0]) / 86_400_000_000 if uploads else days
    parts_used = sorted({i for u in uploads for i, (lo, hi) in enumerate(bounds) if lo <= us_dt(u[0]) < hi})
    clients = max(1, int((cfg.get("run") or {}).get("clients", 1) or 1))
    s5_parts = part != "none" and cfg["schema"]["sensor_layout"] == "S5"
    part_rows = [sum(len(u[2]) for u in uploads if lo <= us_dt(u[0]) < hi) for lo, hi in bounds] if s5_parts else []
    # each device's first sensor request against its largest one (its phase in the upload interval)
    first_share = []
    for dev in range(n_android):
        sizes = [len(u[2]) for u in uploads if u[1] == dev and u[2]]
        first_share.append(sizes[0] / max(sizes) if sizes else 1.0)
    # hours from the first collection window (18:00 of day 0, the model's request-cycle origin) to each partition
    origin_us = start_us + 18 * 3_600_000_000
    part_start = [max(0.0, ((lo - EPOCH) // timedelta(microseconds=1) - origin_us) / 3.6e9) for lo, hi in bounds] if s5_parts else []
    res["run"] = {"clients": clients, "receive_span_days": recv_span, "partitions": len(parts_used) if s5_parts else 1, "partition_rows": part_rows,
                  "first_request_share": first_share, "partition_start_h": part_start,
                  "statements": len(uploads), "readings": readings, "bursts": nb}
    loader = Loader(cfg, plan, streams, bursts_by_dev, None)
    loader.app_ids = app_ids
    q(conn, "SELECT pg_stat_statements_reset()")
    # a physical slot keeps the load's WAL until pg_walinspect has read it (checkpoints would remove segments);
    # pg_wal therefore holds the whole load's WAL during it, and the run's pg_wal peak is not a steady-state figure
    q(conn, "SELECT pg_create_physical_replication_slot('capmodel_wal', true)")
    ckpt_every = int((cfg.get("run") or {}).get("forced_checkpoint_every", 0) or 0)
    # the lock first: the CPU, WAL and checkpoint counters below cover the load only, not a wait for the lock (C6
    # waited 1 h 54 min on 8 Dec and its idle server's CPU, checkpoints and WAL were counted as the load's)
    lock = TimingLock(name, "timing" in phases)
    lock.__enter__()
    res["conditions"]["loadavg_load_start"] = list(os.getloadavg())
    q(conn, "CHECKPOINT")
    ck0 = checkpoints(conn)
    w0 = L.wal_snapshot(conn)
    cg0 = cgroup()
    t_load0 = time.time()
    stmts = [0]
    if cfg["schema"]["sensor_layout"] == "S6b":
        RAW["s6b_rows"] = load_s6b(conn, cfg, plan, streams, bursts_by_dev)
        # records and uploads through the write path without bursts
        with conn.cursor() as cur:
            for u in uploads:
                stmts[0] += loader.run_upload(cur, (u[0], u[1], [], u[3]))
    else:
        # one process per session (8 Dec): threads of one Python process held the GIL and capped the scaling (the
        # bench's item 14 breakdown: 0.94 of a core in the client at 8 threads). Each session is a forked process
        # with its own connection and its own devices (device index mod sessions); they connect, meet at a barrier
        # with this process, and the load's wall time runs from the barrier to the last session's end.
        import multiprocessing as mp
        ctx = mp.get_context("fork")
        barrier = ctx.Barrier(clients + 1)
        done_q = ctx.Queue()

        def worker(k):
            try:
                loader.rng = np.random.default_rng(11 + 1000 * k)
                loader.uuid_rng = random.Random(5 + 1000 * k)
                c = connect()
                n_done = 0
                n_stmts = 0
                barrier.wait(timeout=300)
                with c.cursor() as cur:
                    for i, u in enumerate(uploads):
                        if u[1] % clients != k:
                            continue
                        n_stmts += loader.run_upload(cur, u)
                        n_done += 1
                        if ckpt_every and k == 0 and n_done % ckpt_every == 0:
                            c.execute("CHECKPOINT")
                c.close()
                done_q.put((k, n_stmts, time.time(), n_done, time.process_time()))
            except BaseException as e:
                done_q.put((k, -1, time.time(), repr(e)))
                raise

        procs = [ctx.Process(target=worker, args=(k,)) for k in range(clients)]
        for p_ in procs:
            p_.start()
        barrier.wait(timeout=300)
        t_load0 = time.time()
        ends = [done_q.get(timeout=6 * 3600) for _ in procs]
        failed = [e for e in ends if e[1] < 0]
        if failed:
            raise RuntimeError(f"load sessions failed: {failed}")
        for p_ in procs:
            p_.join()
        bad = [p_.exitcode for p_ in procs if p_.exitcode != 0]
        if bad:
            raise RuntimeError(f"load sessions failed: exit codes {bad}")
        stmts[0] = sum(e[1] for e in ends)
        RAW["load_sessions"] = {"mode": "process per session", "ends_s": sorted(e[2] - t_load0 for e in ends),
                                # each session's end in session order (session k at index k), beside its uploads, so a
                                # straggler is tied to its session's devices (Sol, 77a9714c: sorted ends lost that)
                                "ends_by_session_s": [e[2] - t_load0 for e in sorted(ends)],
                                "uploads": [e[3] for e in sorted(ends)],
                                # each session's client CPU seconds (encoding, protocol), apart from the server's cgroup
                                # CPU (RAW.load.cpu_s), so the load's elapsed time can be split by stage
                                "client_cpu_s": [e[4] for e in sorted(ends)]}
        # session 0 issues the forced CHECKPOINTs, one per forced_checkpoint_every of its own uploads; it loads the
        # devices whose index is a multiple of the sessions, whose upload counts differ by platform (Neon, db279ed1)
        res["run"]["first_session_uploads"] = sorted(ends)[0][3]
    t_load1 = max(e[2] for e in ends) if cfg["schema"]["sensor_layout"] != "S6b" else time.time()
    res["conditions"]["loadavg_load_end"] = list(os.getloadavg())
    cg1 = cgroup()
    w1 = L.wal_snapshot(conn)
    ck1 = checkpoints(conn)
    wal = L.wal_delta(conn, w0, w1)
    try:
        # which pages the load's full-page images came from (pg_walinspect), per relation and fork
        RAW["fpi_by_rel"] = [list(r) for r in q(conn, """SELECT coalesce(pg_filenode_relation(CASE WHEN reltablespace = 1663 THEN 0
                ELSE reltablespace END, relfilenode)::regclass::text, relfilenode::text) AS rel, relforknumber,
                count(*), count(DISTINCT relblocknumber), sum(block_fpi_length)::bigint
            FROM pg_get_wal_block_info(%s::pg_lsn, %s::pg_lsn, false) WHERE block_fpi_length > 0
            GROUP BY 1, 2 ORDER BY 5 DESC""", (w0["lsn"], w1["lsn"])) or []]
    except Exception as e:  # a diagnostic: never fail the run on it
        RAW["fpi_by_rel"] = f"error: {e}"
    try:
        # WAL by resource manager and record type over the load (pg_walinspect), so freeze and visibility records
        # (Heap2 FREEZE_PAGE, VISIBLE) and their images can be told from insert and index records (Sol, db279ed1)
        RAW["wal_by_record_type"] = [list(r) for r in q(conn, """SELECT "resource_manager/record_type", count, record_size, fpi_size, combined_size
            FROM pg_get_wal_stats(%s::pg_lsn, %s::pg_lsn, true) WHERE count > 0 ORDER BY combined_size DESC""", (w0["lsn"], w1["lsn"])) or []]
    except Exception as e:  # a diagnostic: never fail the run on it
        RAW["wal_by_record_type"] = f"error: {e}"
    q(conn, "SELECT pg_drop_replication_slot('capmodel_wal')")
    if isinstance(RAW["fpi_by_rel"], list):
        # pg_stat_wal's counters include stats that setup backends flush after the starting snapshot; the WAL in the
        # load's LSN range is exact
        wal["fpi_stat"], wal["fpi_bytes_stat"] = wal["fpi"], wal["fpi_bytes"]
        wal["fpi"] = sum(r[2] for r in RAW["fpi_by_rel"])
        wal["fpi_bytes"] = sum(r[4] for r in RAW["fpi_by_rel"])
    load_s = t_load1 - t_load0
    res["run"]["load_wall_s"] = load_s
    res["run"]["checkpoints"] = {k: ck1[k] - ck0[k] for k in ck0}
    RAW["load"] = {"wall_s": load_s, "wal": wal, "cpu_s": (cg1["usage_usec"] - cg0["usage_usec"]) / 1e6,
                   "uploads": len(uploads), "statements": stmts[0], "readings_per_s": readings / load_s}
    RAW["stat_statements"] = stat_statements(conn)
    # when autovacuum ran on the sensor relations during the load (V12: it froze a third of the TOAST pages after a
    # checkpoint inside a 31 s load, which the model's run rule did not expect); the replay can use it
    RAW["autovacuum"] = [list(r) for r in q(conn, "SELECT c.relname, s.autovacuum_count, s.autoanalyze_count, "
        "extract(epoch FROM s.last_autovacuum) FROM pg_stat_all_tables s JOIN pg_class c ON c.oid = s.relid "
        "WHERE c.relname LIKE 'android_sensor_bursts%' OR c.oid IN (SELECT reltoastrelid FROM pg_class WHERE relname LIKE 'android_sensor_bursts%') ORDER BY 1")]
    RAW["autovacuum_load_window"] = [t_load0, t_load1]
    # which TOAST table belongs to which sensor partition (the replay maps raw.autovacuum's TOAST rows by it)
    RAW["sensor_toast_of"] = {r[0]: r[1] for r in q(conn, "SELECT c.relname, t.relname FROM pg_class c JOIN pg_class t ON t.oid = c.reltoastrelid "
        "WHERE c.relname LIKE 'android_sensor_bursts_p%' AND c.relkind = 'r'")}
    samp = samples()
    sw = window(samp, t_load0, t_load1)
    RAW["load"]["pg_wal_peak"] = max((s[5] for s in sw), default=0)
    RAW["load"]["anon_shmem_peak"] = max((s[2] + s[3] for s in sw), default=0)
    RAW["load"]["anon_shmem_median"] = float(np.median([s[2] + s[3] for s in sw])) if sw else 0
    M["wal.total"] = wal["wal_bytes"]
    M["wal.fpi_total"] = wal["fpi_bytes"]
    M["wal.records_total"] = wal["wal_bytes"] - wal["fpi_bytes"]
    M["wal.checkpoints_per_day"] = (ck1["done"] - ck0["done"]) / days
    M["tput.load_wall_s"] = load_s
    M["disk.pg_wal"] = RAW["load"]["pg_wal_peak"]
    M["cpu.insert_core_s_total"] = RAW["load"]["cpu_s"]
    M["tput.load_readings_s"] = readings / load_s
    log(f"load: {len(uploads)} uploads, {load_s:.1f} s, {readings / load_s:,.0f} readings/s, WAL {wal['wal_bytes'] / max(1, readings):.2f} B/reading "
        f"(fpi {wal['fpi']}, {wal['fpi_bytes']} B), checkpoints {res['run']['checkpoints']}, PG CPU {RAW['load']['cpu_s']:.1f} s")

    # the load stored every burst once (S1: every reading once; S6b: day rows)
    stored = one(conn, "SELECT count(*) FROM android_sensor_bursts")[0]
    expect = {"S1": readings, "S6b": RAW.get("s6b_rows", stored)}.get(cfg["schema"]["sensor_layout"], nb)
    RAW["stored_rows"] = stored
    if stored != expect:
        raise RuntimeError(f"stored {stored} sensor rows, expected {expect}")
    # sizes
    q(conn, "VACUUM (ANALYZE)")
    S = all_sizes(conn, cfg)
    RAW["sizes"] = S
    s = S["android_sensor_bursts"] or {"heap": 0, "maps": 0, "toast": 0, "toast_idx": 0, "idx": 0, "total": 0}
    M["disk.sensor.heap"] = s["heap"] + s["maps"]
    M["disk.sensor.toast"] = s["toast"] + s["toast_idx"]
    M["disk.sensor.indexes"] = s["idx"]
    M["disk.sensor.total"] = s["total"]
    M["disk.records.total"] = S["records"]["total"]
    for e in cfg["events"]:
        if e["on"]:
            M[f"disk.records.{e['layout']}"] = S[e["layout"]]["total"]
    M["disk.uploads"] = S["uploads"]["total"]
    M["disk.small"] = S["small_tables"] + RAW["empty_db_bytes"]
    M["disk.database"] = S["database"]
    enc = L.encryption(conn, "android_sensor_bursts")
    RAW["encryption"] = enc
    log(f"sizes: sensor {s['total'] / max(1, readings):.3f} B/reading (heap {s['heap'] / max(1, readings):.3f}, toast {(s['toast'] + s['toast_idx']) / max(1, readings):.3f}, idx {s['idx'] / max(1, readings):.3f}); "
        f"records {S['records']['total'] / 1e6:.1f} MB; db {S['database'] / 1e6:.1f} MB; encrypted {enc['encrypted']}/{enc['relations']}")

    # memory: idle backends
    if "mem" in phases:
        held = []
        base = cgroup()
        n_idle = min(cfg["containers"]["pool_size"], cfg["postgres"]["max_connections"] - 5)
        for _ in range(n_idle):
            c = connect()
            q(c, "SELECT count(*) FROM stream_status")
            held.append(c)
        time.sleep(2)
        after = cgroup()
        RAW["mem"] = {"idle_connections": n_idle, "anon_before": base["anon"], "anon_after": after["anon"],
                      "shmem": after["shmem"], "per_backend": (after["anon"] - base["anon"]) / max(1, n_idle)}
        M["ram.pg.idle_backends"] = after["anon"] - base["anon"]
        M["ram.pg.shm_touched"] = after["shmem"]
        res["run"]["idle_connections"] = n_idle
        # typical: shared memory + idle backends + one export running
        ctx = q(held[0], "SELECT sum(total_bytes)::bigint FROM pg_backend_memory_contexts")[0][0]
        RAW["mem"]["backend_contexts_bytes"] = ctx
        log(f"memory: {n_idle} idle backends add {(after['anon'] - base['anon']) / 2**20:.1f} MiB; shmem {after['shmem'] / 2**20:.0f} MiB; one backend's contexts {ctx / 2**20:.1f} MiB")
        sh_t0 = time.time()
        first_sid = streams[(0, plan[0]["source"])] if plan else None
        if first_sid and cfg["schema"]["sensor_layout"] in ("S4", "S5") and cfg["schema"]["codec"] == "pcodec":
            ths = [threading.Thread(target=probe_export, args=("SELECT stream_id, burst_start, value_count, payload FROM android_sensor_bursts ORDER BY stream_id, burst_start",)) for _ in range(cfg["workload"]["concurrent_heavy_queries"])]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
        time.sleep(1)
        sw = window(samples(), sh_t0, time.time())
        M["ram.pg.typical"] = max((x[2] + x[3] for x in sw), default=after["anon"] + after["shmem"])
        for c in held:
            c.close()

    # latency (timed: hold the lock)
    if "latency" in phases and plan and cfg["schema"]["sensor_layout"] in ("S4", "S5"):
        if True:
            p0 = plan[0]
            sid = streams[(0, p0["source"])]
            t_from = us_dt(start_us)
            t_to = us_dt(start_us + 7 * 86_400_000_000)
            sql_week = f"SELECT stream_id, burst_start, value_count, payload FROM android_sensor_bursts WHERE stream_id = {sid} AND burst_start >= '{t_from.isoformat()}' AND burst_start < '{t_to.isoformat()}' ORDER BY stream_id, burst_start"
            runs = [probe_export(sql_week, csv=False) for _ in range(3)]
            runs.sort(key=lambda r: r["total_s"])
            M["lat.download_week_stream"] = runs[1]["total_s"]
            RAW["download_week_stream"] = runs[1]
            sids = [streams[(0, p["source"])] for p in plan]
            sql_all = f"SELECT stream_id, burst_start, value_count, payload FROM android_sensor_bursts WHERE stream_id = ANY(ARRAY{sids}::bigint[]) AND burst_start >= '{t_from.isoformat()}' AND burst_start < '{t_to.isoformat()}' ORDER BY stream_id, burst_start"
            runs = sorted((probe_export(sql_all, csv=True) for _ in range(3)), key=lambda r: r["total_s"])
            M["lat.download_week_all"] = runs[1]["total_s"]
            RAW["download_week_all"] = runs[1]
            sql_part = f"SELECT stream_id, burst_start, value_count, payload FROM android_sensor_bursts WHERE stream_id = ANY(ARRAY{sids}::bigint[]) ORDER BY stream_id, burst_start"
            r = probe_export(sql_part, csv=True)
            M["lat.export_participant"] = r["total_s"]
            RAW["export_participant"] = r
            M["lat.export_study_bytes"] = r["csv_bytes"] * n_android
            RAW["csv_bytes_per_reading"] = r["csv_bytes"] / max(1, r["readings"])
            dash_sql = ["SELECT stream_id, last_received_at FROM stream_status", "SELECT stream_id, day, readings FROM stream_days"]
            t, _ = median_of(lambda: [q(conn, x) for x in dash_sql], 5)
            M["lat.dashboard"] = t
            RAW["dashboard"] = {"s": t, "streams": len(streams), "stream_days": one(conn, "SELECT count(*) FROM stream_days")[0]}
            log(f"latency: week/stream {M['lat.download_week_stream'] * 1000:.1f} ms, week/all {M['lat.download_week_all'] * 1000:.1f} ms, participant {M['lat.export_participant']:.2f} s, dashboard {t * 1000:.2f} ms")

    # maintenance (timed)
    if "maint" in phases:
        if True:
            # erase participant 1 (device 1) and VACUUM the sensor table
            sids = [streams[k] for k in streams if k[0] == 1]
            t0 = time.perf_counter()
            q(conn, "DELETE FROM android_sensor_bursts WHERE stream_id = ANY(%s)", (sids,))
            for e in rec_layouts:
                if e != "upload_diagnostics":
                    q(conn, f"DELETE FROM {e} WHERE stream_id = ANY(%s)", (sids,))
            RAW["erase_s"] = time.perf_counter() - t0
            t0 = time.perf_counter()
            q(conn, "VACUUM android_sensor_bursts")
            M["maint.vacuum_after_erasure"] = time.perf_counter() - t0
            if cfg["schema"]["sensor_layout"] == "S5" and part != "none":
                parts = q(conn, "SELECT c.relname, pg_total_relation_size(c.oid)::bigint FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = 'android_sensor_bursts'::regclass ORDER BY 2 DESC")
                pname, pbytes = parts[0]
                res["run"]["repack_partition_bytes"] = pbytes
                db0 = one(conn, "SELECT pg_database_size(current_database())")[0]
                wal0 = L.wal_snapshot(conn)
                tmp0 = one(conn, "SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()")[0]
                ta = time.time()
                t0 = time.perf_counter()
                q(conn, f"REPACK (CONCURRENTLY) {pname}")
                toast = one(conn, "SELECT reltoastrelid::regclass::text FROM pg_class WHERE relname = %s", (pname,))[0]
                q(conn, f"REINDEX INDEX CONCURRENTLY {toast}_index")
                M["maint.repack_partition"] = time.perf_counter() - t0
                tb = time.time()
                wal1 = L.wal_snapshot(conn)
                tmp1 = one(conn, "SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()")[0]
                time.sleep(2.5)
                sw = window(samples(), ta - 1, tb + 2)
                base0 = next((x[6] + x[5] for x in reversed(window(samples(), 0, ta))), 0)
                peak = max((x[6] + x[5] for x in sw), default=base0)
                # extra disk REPACK needs at its peak: the new copy (heap, TOAST, indexes) while the old one still
                # exists, plus the WAL it writes; both measured exactly (the 0.5 s sampler misses short peaks)
                size_after = one(conn, "SELECT pg_total_relation_size(%s::regclass)", (pname,))[0]
                M["maint.repack_free_needed"] = size_after + L.wal_delta(conn, wal0, wal1)["wal_bytes"]
                RAW["repack"] = {"partition": pname, "bytes": pbytes, "size_after": size_after, "sampled_peak_extra": peak - base0, "wal": L.wal_delta(conn, wal0, wal1)["wal_bytes"], "temp_bytes": tmp1 - tmp0,
                                 "peak_extra": peak - base0, "db_before": db0, "s": M["maint.repack_partition"],
                                 "encrypted_after": L.encryption(conn, pname)}
                M["disk.temp"] = tmp1 - tmp0
                log(f"maintenance: VACUUM {M['maint.vacuum_after_erasure']:.2f} s; REPACK {pname} ({pbytes / 1e6:.1f} MB) {M['maint.repack_partition']:.2f} s, "
                    f"WAL {RAW['repack']['wal'] / 1e6:.1f} MB, peak extra {RAW['repack']['peak_extra'] / 1e6:.1f} MB, temp {RAW['repack']['temp_bytes']}")

    # backup and restore
    if "backup" in phases:
        eng = cfg["backup"]["engine"]
        if True:
            dbb = one(conn, "SELECT pg_database_size(current_database())")[0]
            cgb0 = cgroup()
            if eng == "pgbackrest":
                t0 = time.perf_counter()
                sh(["docker", "exec", NAME, "pgbackrest", "--config=/dumps/pgbackrest.conf", "--stanza=cap", "--type=full", "backup"])
                M["maint.backup_time"] = time.perf_counter() - t0
                repo = int(sh(["docker", "exec", NAME, "du", "-sb", "/dumps/pgbr-repo/backup"]).stdout.split()[0])
                M["backup.full_copy"] = repo
                cgb1 = cgroup()
                RAW["backup"] = {"engine": eng, "repo_backup_bytes": repo, "db_bytes": dbb, "cpu_s": (cgb1["usage_usec"] - cgb0["usage_usec"]) / 1e6}
                # restore into a fresh volume (copy only; no start)
                sh(["docker", "volume", "create", VOL + "-moved"])
                sh(["docker", "run", "--rm", "-u", "0", "--entrypoint", "chown", "-v", f"{VOL}-moved:/data/db", IMG, "26:26", "/data/db"])
                t0 = time.perf_counter()
                sh(["docker", "run", "--rm", "--name", NAME + "-helper", "-u", "26", "--entrypoint", "pgbackrest", "-v", f"{VOL}-moved:/data/db",
                    "-v", f"{VOLD}:/dumps", IMG, "--config=/dumps/pgbackrest.conf", "--stanza=cap", "restore"])
                M["maint.restore_time"] = time.perf_counter() - t0
                # a file copy only: PostgreSQL is not started on the restored volume, so neither the pg_tde keyring,
                # WAL replay nor row counts are checked here (the pg_dump paths check rows; Neon, db279ed1)
                RAW["restore_check"] = {"engine": "pgbackrest", "verified": False, "what": "pgbackrest restore into an empty volume, files only"}
                sh(["docker", "volume", "rm", VOL + "-moved"], check=False)
            else:
                with conn.transaction():
                    q(conn, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    snapshot = one(conn, "SELECT pg_export_snapshot()")[0]
                    t0 = time.perf_counter()
                    sh(["docker", "exec", NAME, "pg_dump", "-U", "chronicle", "-d", "chronicle",
                        "-Fc", f"--snapshot={snapshot}", "-f", "/dumps/full.dump"])
                    M["maint.backup_time"] = time.perf_counter() - t0
                    cgb1 = cgroup()
                    expected = restore_manifest("chronicle", snapshot=snapshot)
                size = int(sh(["docker", "exec", NAME, "stat", "-c", "%s", "/dumps/full.dump"]).stdout.strip())
                M["backup.full_copy"] = size
                RAW["backup"] = {"engine": eng, "dump_bytes": size, "db_bytes": dbb, "cpu_s": (cgb1["usage_usec"] - cgb0["usage_usec"]) / 1e6}
                psql("CREATE DATABASE restored")
                psql("CREATE EXTENSION IF NOT EXISTS pg_tde", "restored")
                psql("SELECT pg_tde_add_database_key_provider_file('cap_keyring_r', '/var/lib/postgresql/tde-keyring/restored.per')", "restored")
                psql("SELECT pg_tde_create_key_using_database_key_provider('cap_key_r', 'cap_keyring_r')", "restored")
                psql("SELECT pg_tde_set_key_using_database_key_provider('cap_key_r', 'cap_keyring_r')", "restored")
                psql("ALTER DATABASE restored SET default_table_access_method = tde_heap", "restored")
                psql("ALTER DATABASE restored SET pg_tde.enforce_encryption = on", "restored")
                t0 = time.perf_counter()
                rr = import_archive("restored", "/dumps/full.dump")
                restore_s = time.perf_counter() - t0
                if rr.returncode != 0 or re.search(r"^(?:pg_restore: )?error:", rr.stderr, re.IGNORECASE | re.MULTILINE):
                    raise RuntimeError(f"pg_restore exit {rr.returncode}: {rr.stderr[-800:]}")
                if psql(RESTORE_SETTINGS_SQL, "restored") != "on|tde_heap":
                    raise RuntimeError("normal restore target sessions must enforce tde_heap")
                check = verify_restore(expected, "restored")
                if not check["verified"]:
                    raise RuntimeError(f"logical restore verification failed: {check}")
                RAW["restore_check"] = dict(check, exit=rr.returncode, stderr_tail="")
                M["maint.restore_time"] = restore_s
                psql("DROP DATABASE restored")
                if eng == "pgdump_restic":
                    stage = f"{MW}/restic-stage-{name}"
                    repo = f"{MW}/restic-repo-{name}"
                    os.makedirs(stage, exist_ok=True)
                    sh(["docker", "cp", f"{NAME}:/dumps/full.dump", f"{stage}/full.dump"])
                    env = dict(os.environ, RESTIC_REPOSITORY=repo, RESTIC_PASSWORD_FILE=PASS)
                    subprocess.run(["restic", "init"], env=env, capture_output=True)
                    t0 = time.perf_counter()
                    subprocess.run(["restic", "backup", "--quiet", stage], env=env, capture_output=True)
                    RAW["restic_s"] = time.perf_counter() - t0
                    RAW["restic_repo_bytes"] = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(repo) for f in fs)
                    M["backup.per_location_one_set"] = RAW["restic_repo_bytes"]
            log(f"backup ({eng}): {M['backup.full_copy'] / 1e6:.1f} MB in {M['maint.backup_time']:.1f} s; restore {M['maint.restore_time']:.1f} s")

    # storage move: stop, copy the data volume, checksum both sides, start on the copy
    if "move" in phases:
        if True:
            conn.close()
            t_all = time.perf_counter()
            sh(["docker", "stop", NAME])
            sh(["docker", "volume", "create", VOL + "-moved"])
            t0 = time.perf_counter()
            sh(["docker", "run", "--rm", "--name", NAME + "-helper", "-u", "0", "--entrypoint", "cp", "-v", f"{VOL}:/src:ro", "-v", f"{VOL}-moved:/dst", IMG, "-a", "/src/.", "/dst/"])
            t_copy = time.perf_counter() - t0
            t0 = time.perf_counter()
            sh(["docker", "run", "--rm", "--name", NAME + "-helper", "-u", "0", "--entrypoint", "bash", "-v", f"{VOL}:/src:ro", "-v", f"{VOL}-moved:/dst:ro", "-v", f"{MW}:/mw:ro", IMG, "/mw/checksum.sh"])
            t_sum = time.perf_counter() - t0
            # start on the copy
            sh(["docker", "rm", "-f", NAME])
            t0 = time.perf_counter()
            sh(["docker", "run", "-d", "--name", NAME, "-p", f"127.0.0.1:{PORT}:5432", "--memory", f"{int(cfg['postgres']['mem_limit_mb'])}m",
                "-e", f"POSTGRES_PASSWORD={open(PASS).read().strip()}", "-v", f"{VOL}-moved:/data/db", "-v", f"{VOLD}:/dumps",
                "-v", f"{KEYRING}:/var/lib/postgresql/tde-keyring", "-v", f"{MW}:/mw:ro", IMG, "postgres", *pg_args(cfg)])
            wait_ready(settle=0)
            t_start = time.perf_counter() - t0
            M["maint.storage_move_downtime"] = time.perf_counter() - t_all
            # the volume's size, read after the downtime (until 8 Dec this du ran inside it)
            bytes_moved = int(sh(["docker", "run", "--rm", "-u", "0", "--entrypoint", "du", "-v", f"{VOL}:/src:ro", IMG, "-sb", "/src"]).stdout.split()[0])
            res["run"]["copy_bytes_per_s"] = bytes_moved / t_copy
            RAW["move"] = {"bytes": bytes_moved, "copy_s": t_copy, "checksum_s": t_sum, "start_s": t_start, "total_s": M["maint.storage_move_downtime"], "ready_wait": READY_WAIT}
            # what the volume held at the move, by directory (base, pg_wal, global, ...): the model's pre-move volume
            # estimate is compared with the total, and the split says which part a miss is in (Sol, db279ed1)
            split = sh(["docker", "run", "--rm", "-u", "0", "--entrypoint", "du", "-v", f"{VOL}:/src:ro", IMG, "-b", "--max-depth=2", "/src"]).stdout
            RAW["move"]["by_dir"] = {ln.split("\t", 1)[1]: int(ln.split("\t", 1)[0]) for ln in split.splitlines() if "\t" in ln}
            log(f"move: {bytes_moved / 1e6:.1f} MB copied in {t_copy:.1f} s, checksums {t_sum:.1f} s, start {t_start:.1f} s, total {M['maint.storage_move_downtime']:.1f} s")
            conn = connect()
            n = one(conn, "SELECT count(*) FROM android_sensor_bursts")[0]
            RAW["move"]["rows_after"] = n
    conn.close()
    lock.__exit__()
    known = ("load_wall_s", "clients", "receive_span_days", "partitions", "statements", "idle_connections",
             "repack_partition_bytes", "forced_checkpoint_every", "copy_bytes_per_s", "partition_rows", "first_request_share",
             "partition_start_h", "first_session_uploads")
    run_cfg = dict(cfg.get("run") or {})
    run_cfg.update({k: v for k, v in res["run"].items() if k in known})
    run_cfg["forced_checkpoint_every"] = ckpt_every
    # the maintenance phase runs REPACK (CONCURRENTLY) whatever the configuration's repack_tool says (V12 recorded the
    # default, pg_repack, which it did not run)
    res["config"] = dict(cfg, run=run_cfg, maintenance=dict(cfg.get("maintenance") or {}, repack_tool="repack_concurrently"))
    res["description"] = DESC.get(name.split("-")[0], "")
    # untimed runs (no lock) give bytes, WAL, memory and counts only; their times are not used
    res["timed"] = "timing" in phases
    res["conditions"]["ended"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    res["conditions"]["loadavg_end"] = list(os.getloadavg())
    def finite(x):
        # NaN and Infinity (pgstatindex of an empty index) are not JSON: written as null
        if isinstance(x, float) and not math.isfinite(x):
            return None
        if isinstance(x, dict):
            return {k: finite(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [finite(v) for v in x]
        return x
    with open(f"{outdir}/result.json", "w") as fh:
        json.dump(finite(res), fh, indent=1, default=str, allow_nan=False)
    log(f"wrote {outdir}/result.json")


DESC = {}
try:
    with open(MW + "/runs.txt") as runs:
        DESC = {line.split(":", 1)[0].strip(): line.split(":", 1)[1].strip()
                for line in runs if ":" in line and not line.startswith("#")}
except OSError:
    pass


def main():
    if len(sys.argv) < 4 or sys.argv[1] != "run":
        print(__doc__)
        sys.exit(2)
    phases = "load,sizes,latency,maint,backup,move,mem,timing"
    if "--phases" in sys.argv:
        phases = sys.argv[sys.argv.index("--phases") + 1]
    try:
        run(sys.argv[2], sys.argv[3], set(phases.split(",")))
    finally:
        # a timed run that stopped while holding the lock; untimed runs never take it
        me = "capacity-model:" + os.path.basename(sys.argv[3].rstrip("/"))
        try:
            holder = json.load(open(BENCH + "/.timing.lock")).get("holder")
        except (OSError, ValueError):
            holder = None
        if holder == me:
            sh([sys.executable, "-I", BENCH + "/bench_lock.py", "release", me], check=False)
        if "--keep" not in sys.argv:
            cleanup()
            for d in os.listdir(MW):
                if d.startswith("restic-"):
                    import shutil
                    shutil.rmtree(os.path.join(MW, d), ignore_errors=True)


if __name__ == "__main__":
    main()
