"""Leaf fill of the sensor PK (stream_id, burst_start, received_at) under the upload write pattern.

    python -I btree_fill.py OUT.jsonl [VARIANT ...]

Starts its own container (capmodel-fill, port 55422, volume capmodel-fill-data), loads one table per variant through
per-request INSERTs the way the write path does (one statement per device request, b bursts per sensor, the device's
sensors interleaved in time order or sorted by stream), and records pgstatindex. Removes the container and its
volume at the end. Plain heap (no pg_tde): leaf fill does not depend on page encryption.

Variant name: <order>-<filler bytes>-k<sensors>-b<bursts per stream per request>-d<devices>-r<rows per stream>
"""
import os
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import psycopg

NAME, VOL, PORT, IMG = "capmodel-fill", "capmodel-fill-data", 55422, "schema-bench-pg19:19.0.1-3"
MW = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
PASS = MW + "/secret/pgpass"
DEFAULT = ["time-7000-k6-b30-d20-r1200", "stream-7000-k6-b30-d20-r1200", "time-2500-k6-b30-d20-r1200",
           "time-300-k6-b30-d20-r1200", "stream-300-k6-b30-d20-r1200", "time-300-k2-b30-d60-r1200",
           "time-300-k6-b1-d20-r1200", "time-7000-k6-b30-d5-r4800", "time-300-k6-b30-d5-r4800",
           "time-1200-k3-b30-d6-r120"]


def sh(args):
    return subprocess.run(args, check=True, capture_output=True, text=True)


def parse(v):
    o, f, k, b, d, r, *key = v.split("-")
    return {"order": o, "filler": int(f), "k": int(k[1:]), "b": int(b[1:]), "d": int(d[1:]), "r": int(r[1:]), "key": key[0] if key else "p3"}


def load(conn, v):
    p = parse(v)
    conn.execute("DROP TABLE IF EXISTS t")
    # p3: PROPOSAL 5.1 (stream_id bigint, burst_start, received_at), 36 B items; i4ts: (int4, timestamptz), 28 B, the
    # widest nbtsplitloc's split-after-new-item accepts; i8uuid: the record PK (stream_id bigint, record_id uuid v7), 36 B
    keydef = {"p3": ("bigint", "timestamptz", "stream_id, burst_start, received_at"), "i4ts": ("integer", "timestamptz", "stream_id, burst_start"),
              "i8uuid": ("bigint", "uuid", "stream_id, burst_start")}[p["key"]]
    # The variant selects a fixed tuple of SQL types and column names from keydef.
    # nosemgrep: sql-interpolation-python
    conn.execute(f"""CREATE TABLE t (received_at timestamptz NOT NULL, burst_start {keydef[1]} NOT NULL, stream_id {keydef[0]} NOT NULL,
        filler bytea NOT NULL, PRIMARY KEY ({keydef[2]}))""")
    conn.execute("ALTER TABLE t ALTER filler SET STORAGE PLAIN")
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    requests = p["r"] // p["b"]
    import random
    rnd = random.Random(7)
    n = 0
    w0 = time.time()
    with conn.cursor() as cur:
        for q in range(requests):  # request round q: every device sends once, devices in turn
            for dev in range(p["d"]):
                recv = t0 + timedelta(minutes=15 * q, seconds=dev)
                rows = []
                for j in range(p["b"]):
                    for s in range(p["k"]):
                        sid = dev * p["k"] + s + 1
                        rows.append((sid, t0 + timedelta(seconds=30 * (q * p["b"] + j), milliseconds=s)))
                if p["order"] == "stream":
                    rows.sort()
                if p["key"] == "i8uuid":
                    # UUIDv7-shaped: 48-bit milliseconds, then random bits; time-ordered within a stream
                    import uuid as U
                    vals = [U.UUID(int=(int(r[1].timestamp() * 1000) << 80) | (0x7 << 76) | (rnd.getrandbits(62) | (2 << 62)) | (rnd.getrandbits(12) << 64)) for r in rows]
                    cur.execute("INSERT INTO t SELECT %s, u.b, u.s, convert_to(repeat('x', %s), 'UTF8') FROM unnest(%s::bigint[], %s::uuid[]) AS u(s, b)",
                                (recv, p["filler"], [r[0] for r in rows], vals))
                else:
                    cur.execute("INSERT INTO t SELECT %s, u.b, u.s, convert_to(repeat('x', %s), 'UTF8') FROM unnest(%s::bigint[], %s::timestamptz[]) AS u(s, b)",
                                (recv, p["filler"], [r[0] for r in rows], [r[1] for r in rows]))
                n += len(rows)
    r = conn.execute("SELECT leaf_pages, internal_pages, avg_leaf_density, leaf_fragmentation, index_size FROM pgstatindex('t_pkey')").fetchone()
    heap = conn.execute("SELECT pg_relation_size('t')").fetchone()[0]
    return {"variant": v, **p, "rows": n, "leaf_pages": r[0], "internal_pages": r[1], "avg_leaf_density": float(r[2]),
            "leaf_fragmentation": float(r[3]), "index_size": r[4], "heap_bytes": heap, "rows_per_leaf": n / max(1, r[0]),
            "load_s": time.time() - w0}


def main():
    out = sys.argv[1]
    variants = sys.argv[2:] or DEFAULT
    pw = open(PASS).read().strip()
    sh(["docker", "volume", "create", VOL])
    try:
        sh(["docker", "run", "-d", "--name", NAME, "-p", f"127.0.0.1:{PORT}:5432", "-e", "POSTGRES_USER=chronicle", "-e", "POSTGRES_DB=chronicle",
            "-e", f"POSTGRES_PASSWORD={pw}", "-v", f"{VOL}:/data/db", IMG, "postgres", "-c", "max_wal_size=4GB", "-c", "shared_buffers=512MB"])
        for _ in range(120):
            try:
                conn = psycopg.connect(host="127.0.0.1", port=PORT, user="chronicle", password=pw, dbname="chronicle", autocommit=True)
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise SystemExit("server did not start")
        conn.execute("CREATE EXTENSION IF NOT EXISTS pgstattuple")
        for v in variants:
            res = load(conn, v)
            print(json.dumps(res), flush=True)
            with open(out, "a") as f:
                f.write(json.dumps(res) + "\n")
            conn.execute("DROP TABLE t")
            conn.execute("CHECKPOINT")
        conn.close()
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", NAME], capture_output=True)
        subprocess.run(["docker", "volume", "rm", VOL], capture_output=True)


if __name__ == "__main__":
    main()
