"""MEASURE-QUEUE item 98 (coordinator, 8 Dec): WAL per reading at a study's checkpoint rate.

MEASURE 10 (mq10_freeze.py, run 3) loaded 5.18 M bursts with only size-driven checkpoints (9 per run over about 9 GB
of load WAL). In service the default study's checkpoints come from checkpoint_timeout = 15 min. Here the same set-up
(own container schema-bench-pg19-mq98 from c30-server.sh: checkpoint_timeout = 15min, max_wal_size = 4GB,
wal_compression = zstd, pg_tde.wal_encrypt = on, data checksums on; 5.1's burst row, month partitions, 150 per burst,
100 devices x 6 streams x 30 days) loads in chunks and issues a CHECKPOINT each time the table has grown by
CKPT_BYTES, the default study's sensor-table growth in 15 minutes:
  calc.py: default study (200 Android devices, 6 motion sensors at 50 Hz x 30 s bursts while the screen is on 8 h,
  plus light) = 8,645,979 readings per device-day ("default study per device-day"), 1,729,195,800 a day for 200
  devices; V18 sensor bytes 8.521 B per reading (model db279ed1 8.50 + retry index 0.0212) -> 14,734,477,412 B a day
  -> 153,484,140 B per 15 minutes.
Then run 3's vacuum phases: wait for autovacuum on the filled partitions, CHECKPOINT, plain VACUUM, CHECKPOINT,
VACUUM (FREEZE), CHECKPOINT. Two runs, vacuum_freeze_min_age 0 and the default, each from an empty table.
Per phase: WAL bytes (insert-LSN distance), records, FPI count and pre-compression FPI bytes (pg_stat_wal), and from
pg_walinspect's pg_get_wal_stats the stored record and FPI bytes (after zstd), summed over each checkpoint interval of
the load (read before its CHECKPOINT, while the WAL is still in pg_wal) and over each vacuum phase (wal_keep_size =
WAL_KEEP so the phase's WAL is kept); checkpoints timed and requested, with the script's own CHECKPOINTs counted apart.
usage: python -I mq98_ckpt.py [--small]      results: logs/mq98_ckpt[.small].json

--byrel (Neon and Sol, re-audits of 90d6ef01): the load's stored full-page images were 1.37 GB, rising from 7.5 MB
in the second checkpoint interval to 31 MB in the last, and the totals cannot say which pages they came from (repeat
images of pages written before a checkpoint, index leaves, or an autovacuum running during the load). With --byrel
each load interval's WAL is also read block by block (pg_get_wal_block_info) and its images grouped by relation, fork
and WAL record type, with the autovacuum count and running vacuums at each checkpoint; only the default
vacuum_freeze_min_age run (the service setting). --burst 1500: the default study's row shape (50 Hz x 30 s bursts of
1,500 readings, TOASTed payloads) at the same readings, 29 bursts a stream-day instead of 288 of 150.
results: logs/mq98_ckpt.byrel[.b1500][.small].json"""
import datetime
import json
import os
import sys
import time

import numpy as np
from psycopg import sql as pgsql

sys.path.insert(0, os.path.abspath(os.environ.get("CAP_BENCH", os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "..", "bench"))))
os.environ["BENCH_PG_PORT"] = "55432"
import bench_lib as L
import mq2_retry as M2
import run_item14_cap as C
import run_scale as S

SMALL = "--small" in sys.argv
BYREL = "--byrel" in sys.argv
BURST = int(sys.argv[sys.argv.index("--burst") + 1]) if "--burst" in sys.argv else 150
# --blocks (Sol, re-audit of 77a9714c): each load interval's images also by page fill (pd_upper - pd_lower of the
# restored image), and every image's block kept per phase in an unlogged table, so the pages imaged in two phases can
# be counted exactly
BLOCKS = "--blocks" in sys.argv
# --service (Sol, re-audit of 77a9714c): a replay of the decided design used to fit the retry-index image price
# and inform the index ramp. Weekly partitions with PROPOSAL 5.1's storage parameters, the retry index, and
# autovacuum emulated at the service's frequency (each relation, heap and TOAST apart, vacuumed with
# vacuum_freeze_min_age 0 once its inserts since the last vacuum reach 1,000 + 0.02 x its rows, checked about 19 times
# per checkpoint interval, where autovacuum's 60 s naptime checks 15 times per 15-minute checkpoint), and the partition
# job's VACUUM (FREEZE, ANALYZE) of a week once the load has passed its end by 3 h 10 min; no vacuum phases after
SERVICE = "--service" in sys.argv
# --iid-payload: each burst's payload drawn independently from the pool, in place of the fixture's (k * 7 + stream) mod
# pool order, under which every stream takes neighbouring pool chunks at the same time (HAPT's chunks come in
# activity order, so the whole load's payload sizes rise and fall together over days). Tests whether the sensor heap's
# images at 150 a burst come from that ordering (the model takes sizes independent of time)
IID = "--iid-payload" in sys.argv
NAME = "schema-bench-pg19-mq98"
DB = "mq98"
OUT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "logs", "mq98_ckpt") + (".byrel" if BYREL else "") + (f".b{BURST}" if BURST != 150 else "") + (".blk" if BLOCKS else "") + (".service" if SERVICE else "") + (".iid" if IID else "") + (".small" if SMALL else "") + ".json"
READINGS_DAY = 8_645_979 * 200
BYTES_PER_READING = 8.521
DAY_BYTES = READINGS_DAY * BYTES_PER_READING
CKPT_BYTES = int(DAY_BYTES / 96) if not SMALL else 2_000_000
CHUNK = (20_000 if not SMALL else 2_000) * 150 // BURST  # bursts per COPY chunk (about 33 MB at 150 per burst)
WAL_KEEP = "8GB"


def say(m):
    print(f"{time.strftime('%H:%M:%S')} {m}", flush=True)


def settings(conn):
    return dict(L.rows(conn, "SELECT name, setting || coalesce(unit, '') || ' (' || source || ')' FROM pg_settings WHERE name IN "
                             "('checkpoint_timeout', 'max_wal_size', 'vacuum_freeze_min_age', 'autovacuum', 'full_page_writes', "
                             "'wal_compression', 'pg_tde.wal_encrypt', 'autovacuum_naptime', 'data_checksums', 'wal_keep_size')"))


def snap(conn):
    w = L.wal_snapshot(conn)
    w["ckpt"] = L.one(conn, "SELECT num_timed, num_requested FROM pg_stat_checkpointer")
    return w


def walstats(conn, a_lsn, b_lsn):
    """pg_walinspect over [a, b): stored record bytes, stored FPI bytes, records. None with the error if it cannot read."""
    try:
        r = L.one(conn, "SELECT coalesce(sum(count), 0), coalesce(sum(record_size), 0), coalesce(sum(fpi_size), 0), coalesce(sum(combined_size), 0) "
                        "FROM pg_get_wal_stats(%s::pg_lsn, %s::pg_lsn, false)", (a_lsn, b_lsn))
        return {"records": int(r[0]), "record_bytes": int(r[1]), "fpi_stored_bytes": int(r[2]), "combined_bytes": int(r[3])}
    except Exception as e:  # noqa: BLE001
        return {"error": repr(e)[:300]}


BYREL_SQL = """SELECT coalesce(c.relname, b.relfilenode::text), coalesce(c.relkind::text, '?'), coalesce(t.relname, ''), b.relforknumber,
    b.resource_manager || '/' || b.record_type, count(*), coalesce(sum(b.block_fpi_length), 0), count(DISTINCT b.relblocknumber)
  FROM pg_get_wal_block_info(%s::pg_lsn, %s::pg_lsn, false) b
  LEFT JOIN pg_class c ON c.oid = pg_filenode_relation(CASE WHEN b.reltablespace = 1663 THEN 0 ELSE b.reltablespace END, b.relfilenode)
  LEFT JOIN pg_class t ON t.reltoastrelid = c.oid
  WHERE b.block_fpi_length > 0 GROUP BY 1, 2, 3, 4, 5 ORDER BY 7 DESC"""


FILL_SQL = """SELECT coalesce(c.relname, b.relfilenode::text), coalesce(c.relkind::text, '?'), coalesce(t.relname, ''), b.relforknumber,
    b.resource_manager || '/' || b.record_type, width_bucket(u.used, 0, 8193, 8), count(*), coalesce(sum(b.block_fpi_length), 0), sum(u.used)
  FROM pg_get_wal_block_info(%s::pg_lsn, %s::pg_lsn, true) b
  CROSS JOIN LATERAL (SELECT 8192 - ((get_byte(b.block_fpi_data, 14) + 256 * get_byte(b.block_fpi_data, 15))
                                   - (get_byte(b.block_fpi_data, 12) + 256 * get_byte(b.block_fpi_data, 13))) AS used) u
  LEFT JOIN pg_class c ON c.oid = pg_filenode_relation(CASE WHEN b.reltablespace = 1663 THEN 0 ELSE b.reltablespace END, b.relfilenode)
  LEFT JOIN pg_class t ON t.reltoastrelid = c.oid
  WHERE b.block_fpi_length > 0 AND b.relforknumber = 0 GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 1, 5, 6"""

KEEP_SQL = """INSERT INTO cap_imgblk SELECT %s, %s, coalesce(c.relname, b.relfilenode::text), coalesce(c.relkind::text, '?'), b.relforknumber,
    b.relblocknumber, b.resource_manager || '/' || b.record_type, count(*), sum(b.block_fpi_length)
  FROM pg_get_wal_block_info(%s::pg_lsn, %s::pg_lsn, false) b
  LEFT JOIN pg_class c ON c.oid = pg_filenode_relation(CASE WHEN b.reltablespace = 1663 THEN 0 ELSE b.reltablespace END, b.relfilenode)
  WHERE b.block_fpi_length > 0 GROUP BY 3, 4, 5, 6, 7"""


def fill(conn, a_lsn, b_lsn):
    """Main-fork images over [a, b) by relation, record type and page fill (eighths of the restored page's used bytes)."""
    try:
        return [{"rel": r[0], "kind": r[1], "toast_of": r[2], "fork": int(r[3]), "record": r[4], "fill_bin": int(r[5]),
                 "images": int(r[6]), "fpi_stored_bytes": int(r[7]), "used_bytes": int(r[8])} for r in L.rows(conn, FILL_SQL, (a_lsn, b_lsn))]
    except Exception as e:  # noqa: BLE001
        return [{"error": repr(e)[:300]}]


KEEP_DDL = """CREATE UNLOGGED TABLE IF NOT EXISTS cap_imgblk (ord int, phase text, rel text, relkind text, fork int, blk bigint,
    rec text, n bigint, bytes bigint)"""


def keep(conn, ord_, label, a_lsn, b_lsn):
    """Every image's block over [a, b), kept under the phase's label and order (unlogged: the inserts write no WAL)."""
    conn.execute(KEEP_SQL, (ord_, label, a_lsn, b_lsn))


def overlaps(conn, tb):
    """Distinct blocks imaged per phase and relation class, and the blocks imaged in a phase that an earlier phase had
    already imaged (exact: by relation, fork and block number)."""
    cls = f"""CASE WHEN relkind = 'i' THEN 'index' WHEN rel LIKE '{tb.t}_%' THEN 'sensor heap' WHEN rel LIKE 'pg_toast_%' THEN 'toast'
              ELSE 'other' END"""
    out = {"per_phase": [list(r) for r in L.rows(conn, f"SELECT phase, {cls}, fork, count(DISTINCT (rel, blk)), sum(n), sum(bytes) FROM cap_imgblk GROUP BY 1, 2, 3 ORDER BY 1, 2, 3")]}
    out["repeat"] = [list(r) for r in L.rows(conn, f"""SELECT a.phase, {cls.replace('relkind', 'a.relkind').replace('rel LIKE', 'a.rel LIKE')}, a.fork,
        count(DISTINCT (a.rel, a.blk)), sum(a.n), sum(a.bytes)
      FROM cap_imgblk a WHERE EXISTS (SELECT 1 FROM cap_imgblk b WHERE b.rel = a.rel AND b.fork = a.fork AND b.blk = a.blk AND b.ord < a.ord)
      GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""")]
    return out


def byrel(conn, a_lsn, b_lsn):
    """Stored full-page images over [a, b) by relation (TOAST tables with their parent), fork and WAL record type."""
    try:
        return [{"rel": r[0], "kind": r[1], "toast_of": r[2], "fork": int(r[3]), "record": r[4], "images": int(r[5]),
                 "fpi_stored_bytes": int(r[6]), "blocks": int(r[7])} for r in L.rows(conn, BYREL_SQL, (a_lsn, b_lsn))]
    except Exception as e:  # noqa: BLE001
        return [{"error": repr(e)[:300]}]


def vac_state(conn):
    """Autovacuum runs so far on this database's tables and the vacuums running now (relation, phase, blocks scanned)."""
    n = int(L.one(conn, "SELECT coalesce(sum(autovacuum_count), 0) FROM pg_stat_user_tables")[0])
    running = [list(r) for r in L.rows(conn, "SELECT relid::regclass::text, phase, heap_blks_scanned, heap_blks_total FROM pg_stat_progress_vacuum")]
    return {"autovacuum_count": n, "running": running}


def addw(acc, w):
    if "error" in w:
        acc.setdefault("errors", []).append(w["error"])
        return
    for k, v in w.items():
        acc[k] = acc.get(k, 0) + v


def phase(conn, w0, explicit=0):
    w1 = snap(conn)
    d = L.wal_delta(conn, w0, w1)
    d["checkpoints_timed"] = w1["ckpt"][0] - w0["ckpt"][0]
    d["checkpoints_requested"] = w1["ckpt"][1] - w0["ckpt"][1]
    d["checkpoints_script"] = explicit
    return d, w1


def table_bytes(conn, tb):
    return int(L.one(conn, f"SELECT coalesce(sum(pg_total_relation_size(inhrelid)), 0) FROM pg_inherits WHERE inhparent = '{tb.t}'::regclass")[0])


def has_pages(conn, rel):
    """Whether the relation has a page, from its size (reading a row would set hint bits and log an image)."""
    return int(L.one(conn, "SELECT pg_relation_size(%s::regclass)", (rel,))[0]) > 0


def ins_rows(conn, rel):
    """Rows inserted into the relation, from the cumulative statistics (no heap page is read)."""
    return int(L.one(conn, "SELECT coalesce(n_tup_ins, 0) FROM pg_stat_user_tables WHERE relid = %s::regclass", (rel,))[0])


def frozen(conn, tb):
    pages = frz = vis = 0
    for p in tb.parts:
        if not has_pages(conn, p):
            continue
        v = L.one(conn, "SELECT all_visible, all_frozen FROM pg_visibility_map_summary(%s::regclass)", (p,))
        vis, frz = vis + int(v[0]), frz + int(v[1])
        pages += int(L.one(conn, "SELECT pg_relation_size(%s::regclass) / 8192", (p,))[0])
    return {"heap_pages": pages, "all_visible": vis, "all_frozen": frz}


def vac_phase(conn, tb, label, sql, res, key):
    w0 = snap(conn)
    t = time.perf_counter()
    conn.execute(sql)
    res[key + "_s"] = time.perf_counter() - t
    conn.execute("CHECKPOINT")
    d, w1 = phase(conn, w0, 1)
    d["walinspect"] = walstats(conn, w0["lsn"], w1["lsn"])
    if BYREL:
        d["byrel"] = byrel(conn, w0["lsn"], w1["lsn"])
    if BLOCKS:
        tb.ord += 1
        keep(conn, tb.ord, key, w0["lsn"], w1["lsn"])
    res[key] = d
    res["after_" + key] = frozen(conn, tb)
    say(f"{label}: {key} {res[key + '_s']:.0f} s; WAL {d['wal_bytes'] / 2**30:.2f} GiB, FPI {d['fpi']:,} ({d['fpi_bytes'] / 2**30:.2f} GiB before zstd, "
        f"stored {d['walinspect'].get('fpi_stored_bytes', 0) / 2**30:.2f} GiB); pages {res['after_' + key]}")


STORAGE = ("fillfactor = 100, autovacuum_enabled = false, toast.autovacuum_enabled = false, autovacuum_vacuum_insert_scale_factor = 0.02, "
           "toast.autovacuum_vacuum_insert_scale_factor = 0.02, autovacuum_freeze_min_age = 0, toast.autovacuum_freeze_min_age = 0")
INSERT_THRESHOLD, INSERT_SCALE = 1000, 0.02
CLOSE_AFTER_US = int((3 * 3600 + 10 * 60) * 1e6)
SERVICE_PIECE = 100  # bursts per COPY under --service (about 1 MB at 1,500 a burst; 150 per checkpoint interval)


def service_setup(conn, tb):
    """PROPOSAL 5.1's partition storage parameters (autovacuum switched off on them: it is emulated at the service's
    cadence, so the load's compressed time does not decide when vacuums run) and the retry index."""
    for part in tb.parts:
        statement = pgsql.SQL("ALTER TABLE {} SET ({})").format(pgsql.Identifier(part), pgsql.SQL(STORAGE))
        conn.execute(statement)
    statement = pgsql.SQL("CREATE INDEX ON {} (stream_id, capture_seq)").format(pgsql.Identifier(tb.t))
    conn.execute(statement)
    conn.execute("SET vacuum_freeze_min_age = 0")
    tb.toast = {part: L.one(conn, "SELECT reltoastrelid::regclass::text FROM pg_class WHERE oid = %s::regclass", (part,))[0] for part in tb.parts}
    tb.closed = set()


def service_vacuums(conn, tb):
    """Autovacuum's insert rule per relation (heap and TOAST apart): vacuum once the inserts since the last vacuum
    reach 1,000 + 0.02 x reltuples."""
    conn.execute("SELECT pg_stat_force_next_flush()")
    conn.execute("SELECT 1")
    done = []
    for part in tb.parts:
        if part in tb.closed:
            continue
        for rel, sql in ((part, f"VACUUM (PROCESS_TOAST false) {part}"), (tb.toast[part], f"VACUUM {tb.toast[part]}")):
            r = L.one(conn, "SELECT coalesce(s.n_ins_since_vacuum, 0), greatest(c.reltuples, 0) FROM pg_class c "
                            "LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid WHERE c.oid = %s::regclass", (rel,))
            if int(r[0]) >= INSERT_THRESHOLD + INSERT_SCALE * float(r[1]):
                conn.execute(sql)
                done.append([rel, int(r[0])])
    return done


def service_close(conn, tb, loaded_to_us, final=False):
    """The partition job: VACUUM (FREEZE, ANALYZE) of each week the load has passed by 3 h 10 min (all at the end)."""
    done = []
    for part in tb.parts:
        if part in tb.closed:
            continue
        # the partition's name carries its first day (Table5p: <table>_YYYY_MM_DD); a week ends 7 days later
        start = datetime.datetime.strptime(part[-10:], "%Y_%m_%d").replace(tzinfo=datetime.timezone.utc)
        end = (start + datetime.timedelta(days=7)).timestamp() * 1e6
        if final or loaded_to_us >= float(end) + CLOSE_AFTER_US:
            if has_pages(conn, part):
                statement = pgsql.SQL("VACUUM (FREEZE, ANALYZE) {}").format(pgsql.Identifier(part))
                conn.execute(statement)
                done.append(part)
            tb.closed.add(part)
    return done


def run(conn, fx, seq, label, min_age, *, vacuum_every=1, close_open_at_end=True, capture_catalog=False):
    tb = C.Table5p("mq98_bursts", "week" if SERVICE else "month")
    tb.create(conn, fx)
    if SERVICE:
        service_setup(conn, tb)
    if BLOCKS:
        conn.execute("DROP TABLE IF EXISTS cap_imgblk")
        conn.execute(KEEP_DDL)
    if min_age is None:
        conn.execute("ALTER SYSTEM RESET vacuum_freeze_min_age")
    else:
        statement = pgsql.SQL("ALTER SYSTEM SET vacuum_freeze_min_age = {}").format(pgsql.Literal(min_age))
        conn.execute(statement)
    conn.execute("SELECT pg_reload_conf()")
    time.sleep(2)
    res = {"run": label, "settings": settings(conn), "partitions": len(tb.parts), "ckpt_bytes": CKPT_BYTES}
    if capture_catalog:
        res["relations"] = {
            "heap": tb.parts,
            "toast": [name.rsplit(".", 1)[-1] for name in tb.toast.values()],
            "pk": [],
            "retry": [],
        }
        for part in tb.parts:
            for name, primary in L.rows(conn, "SELECT c.relname, i.indisprimary FROM pg_index i "
                                       "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s::regclass ORDER BY c.relname", (part,)):
                res["relations"]["pk" if primary else "retry"].append(name)
    conn.execute("CHECKPOINT")
    w0 = snap(conn)
    t0 = time.perf_counter()
    order = np.argsort(fx.recv, kind="stable")
    last_ckpt = snap(conn)
    size_at_ckpt = table_bytes(conn, tb)
    explicit = 0
    wi = {}
    intervals = []
    vac_log, close_log = [], []
    pieces = 0
    def ckpt_if_due(last):
        """A CHECKPOINT once the table has grown CKPT_BYTES since the last one (or at the end of the load), with the
        closed interval's WAL by relation."""
        nonlocal last_ckpt, size_at_ckpt, explicit, vac_log, close_log
        size = table_bytes(conn, tb)
        if not (size - size_at_ckpt >= CKPT_BYTES or last):
            return
        now = L.wal_snapshot(conn)
        w = walstats(conn, last_ckpt["lsn"], now["lsn"])
        addw(wi, w)
        conn.execute("CHECKPOINT")
        explicit += 1
        iv = {"table_growth": size - size_at_ckpt, "wal_bytes": L.wal_delta(conn, last_ckpt, now)["wal_bytes"],
              "fpi_stored_bytes": w.get("fpi_stored_bytes")}
        if BYREL:
            iv["t_s"] = time.perf_counter() - t0
            iv["vacuum"] = vac_state(conn)
            iv["byrel"] = byrel(conn, last_ckpt["lsn"], now["lsn"])
            iv["record_bytes"] = w.get("record_bytes")
        if BLOCKS:
            iv["fill"] = fill(conn, last_ckpt["lsn"], now["lsn"])
            keep(conn, len(intervals) + 1, "load", last_ckpt["lsn"], now["lsn"])
        if SERVICE:
            iv["vacuums"], iv["closes"] = vac_log, close_log
            vac_log, close_log = [], []
        intervals.append(iv)
        last_ckpt = snap(conn)
        size_at_ckpt = size

    def sub_of(sel):
        sub = type("Sub", (), {})()
        sub.n, sub.pool = sel.size, fx.pool
        sub.recv, sub.bs, sub.pidx, sub.sid = fx.recv[sel], fx.bs[sel], fx.pidx[sel], fx.sid[sel]
        return sub

    for a in range(0, fx.n, CHUNK):
        idx = order[a:a + CHUNK]
        if SERVICE:
            # pieces of SERVICE_PIECE bursts: half, the insert-vacuum check and the partition job, the other half, then
            # the checkpoint test. The vacuums and the checkpoints so fall at different points of the load: with the
            # vacuum check and the checkpoint at the same chunk ends (the first --service run, 9 Dec) a checkpoint
            # mostly followed a vacuum at once and imaged nothing, a third of the pages an independent phase gives
            for q in np.array_split(np.arange(idx.size), max(1, idx.size // SERVICE_PIECE)):
                h = q.size // 2
                for k, part in enumerate((q[:h], q[h:])):
                    if part.size:
                        tb.load(conn, sub_of(idx[part]), seq[idx[part]])
                    if k == 0:
                        if pieces % vacuum_every == 0:
                            vac_log.extend(service_vacuums(conn, tb))
                        if part.size:
                            close_log.extend(service_close(conn, tb, int(fx.recv[idx[part]].max())))
                pieces += 1
                ckpt_if_due(a + CHUNK >= fx.n and q[-1] == idx.size - 1)
        else:
            tb.load(conn, sub_of(idx), seq[idx])
            ckpt_if_due(a + CHUNK >= fx.n)
    res["load_s"] = time.perf_counter() - t0
    res["load"], _ = phase(conn, w0, explicit)
    res["load"]["walinspect"] = wi
    res["load_intervals"] = {"n": len(intervals), "table_growth_median": int(np.median([x["table_growth"] for x in intervals])),
                             "wal_median": int(np.median([x["wal_bytes"] for x in intervals])), "first": intervals[:2], "last": intervals[-2:]}
    if BYREL:
        res["load_intervals"]["all"] = intervals
    res["table_bytes_after_load"] = table_bytes(conn, tb)
    say(f"{label}: loaded {fx.n:,} bursts in {res['load_s']:.0f} s with {explicit} checkpoints (every {CKPT_BYTES:,} B of table growth); "
        f"WAL {res['load']['wal_bytes'] / 2**30:.2f} GiB, FPI {res['load']['fpi']:,} ({res['load']['fpi_bytes'] / 2**30:.2f} GiB before zstd, "
        f"stored {wi.get('fpi_stored_bytes', 0) / 2**30:.2f} GiB); checkpoints requested {res['load']['checkpoints_requested']}, timed {res['load']['checkpoints_timed']}")
    if SERVICE:
        # the weeks still open at the end of the load are closed by the partition job, as at the end of a study
        w1 = snap(conn)
        res["close_end_parts"] = service_close(conn, tb, 0, final=True) if close_open_at_end else []
        if close_open_at_end:
            conn.execute("CHECKPOINT")
        res["close_end"], w1b = phase(conn, w1, int(close_open_at_end))
        res["close_end"]["walinspect"] = walstats(conn, w1["lsn"], w1b["lsn"])
        res["close_end"]["byrel"] = byrel(conn, w1["lsn"], w1b["lsn"])
        if BLOCKS:
            keep(conn, len(intervals) + 1, "close_end", w1["lsn"], w1b["lsn"])
            res["blocks"] = overlaps(conn, tb)
        res["after_close"] = frozen(conn, tb)
        res["total"], _ = phase(conn, w0, explicit + int(close_open_at_end))
        res["table_bytes"] = table_bytes(conn, tb)
        res["index_bytes"] = int(L.one(conn, f"SELECT coalesce(sum(pg_indexes_size(inhrelid)), 0) FROM pg_inherits WHERE inhparent = '{tb.t}'::regclass")[0])
        res["readings"] = fx.readings
        say(f"{label}: service total WAL {res['total']['wal_bytes'] / 2**30:.2f} GiB; table {res['table_bytes'] / 2**30:.2f} GiB")
        statement = pgsql.SQL("DROP TABLE {} CASCADE").format(pgsql.Identifier(tb.t))
        conn.execute(statement)
        statement = pgsql.SQL("DROP TABLE {}").format(pgsql.Identifier(tb.t + "_streams"))
        conn.execute(statement)
        return res
    # autovacuum over every partition with rows (as run 3), then the first plain VACUUM and the aggressive freeze
    w1 = snap(conn)
    t1 = time.perf_counter()
    # partitions that reached autovacuum's insert threshold (1,000 rows + 0.2 x the rows): a partition holding a few
    # hundred late rows is never vacuumed, and waiting for it ran into the deadline (the --burst 1500 run, 9 Dec)
    # A count(*) here logged 688,474 FPI_FOR_HINT images (4.67 GB) for the September heap under that run's hint-bit
    # conditions. The later explicit VACUUM (FREEZE) reported 540,013 images in pg_stat_wal across relations and
    # forks. These are distinct events; that trace lacks block overlap. Read row counts from statistics, which
    # receive the loaders' counters within PGSTAT_IDLE_INTERVAL (10 s).
    time.sleep(12)
    filled = [p for p in tb.parts if ins_rows(conn, p) > 1250]
    deadline = time.time() + (600 if SMALL else 2400)
    done = 0
    while time.time() < deadline:
        done = int(L.one(conn, "SELECT count(*) FROM pg_stat_user_tables WHERE relname = ANY(%s) AND autovacuum_count > 0", (filled,))[0])
        if done == len(filled):
            break
        time.sleep(15)
    res["autovacuumed_partitions"] = f"{done}/{len(filled)}"
    res["autovacuum_wait_s"] = time.perf_counter() - t1
    conn.execute("CHECKPOINT")
    res["autovacuum"], w1b = phase(conn, w1, 1)
    res["autovacuum"]["walinspect"] = walstats(conn, w1["lsn"], w1b["lsn"])
    if BYREL:
        res["autovacuum"]["byrel"] = byrel(conn, w1["lsn"], w1b["lsn"])
    if BLOCKS:
        keep(conn, len(intervals) + 1, "autovacuum", w1["lsn"], w1b["lsn"])
        tb.ord = len(intervals) + 1
    res["after_autovacuum"] = frozen(conn, tb)
    say(f"{label}: autovacuum {res['autovacuumed_partitions']} in {res['autovacuum_wait_s']:.0f} s; WAL {res['autovacuum']['wal_bytes'] / 2**30:.2f} GiB; "
        f"pages {res['after_autovacuum']}")
    vac_phase(conn, tb, label, pgsql.SQL("VACUUM {}").format(pgsql.Identifier(tb.t)), res, "vacuum_first")
    vac_phase(conn, tb, label, pgsql.SQL("VACUUM (FREEZE) {}").format(pgsql.Identifier(tb.t)), res, "vacuum_freeze")
    if BLOCKS:
        res["blocks"] = overlaps(conn, tb)
    res["total"], _ = phase(conn, w0, explicit + 3)
    res["table_bytes"] = table_bytes(conn, tb)
    res["readings"] = fx.readings
    say(f"{label}: total WAL {res['total']['wal_bytes'] / 2**30:.2f} GiB; table {res['table_bytes'] / 2**30:.2f} GiB")
    statement = pgsql.SQL("DROP TABLE {} CASCADE").format(pgsql.Identifier(tb.t))
    conn.execute(statement)
    statement = pgsql.SQL("DROP TABLE {}").format(pgsql.Identifier(tb.t + "_streams"))
    conn.execute(statement)
    return res


def main():
    # 150 readings at 5 Hz (HAPT's 50 Hz decimated by 10), or 1,500 at 50 Hz with a tenth of the bursts a day
    pool = S.Pool(150, 10) if BURST == 150 else S.Pool(BURST, 1)
    per_day = 288 if BURST == 150 else round(288 * 150 / BURST)
    fx = S.Fixture(pool, devices=10 if SMALL else 100, days=3 if SMALL else 30, per_day=per_day, stagger_days=0)
    if IID:
        import numpy as np
        fx.pidx = np.random.default_rng(20261209).integers(0, pool.n, fx.n).astype(np.int32)
    seq = M2.seq_of(fx)
    out = {"bursts": fx.n, "readings": fx.readings, "container": NAME, "ckpt_bytes": CKPT_BYTES, "default_day_bytes": DAY_BYTES,
           "default_readings_day": READINGS_DAY, "bytes_per_reading_used": BYTES_PER_READING, "burst": BURST, "byrel": BYREL,
           "payload_bytes_mean": pool.payload_bytes, "runs": []}
    with L.connect() as admin:
        admin.execute("ALTER SYSTEM SET pg_tde.wal_encrypt = on")
        statement = pgsql.SQL("ALTER SYSTEM SET wal_keep_size = {}").format(pgsql.Literal(WAL_KEEP))
        admin.execute(statement)
    import subprocess
    subprocess.run(["docker", "restart", NAME], check=True, capture_output=True)
    for _ in range(120):
        if subprocess.run(["docker", "exec", NAME, "psql", "-X", "-qAt", "-U", "chronicle", "-d", "chronicle", "-c", "SELECT 1"],
                          capture_output=True, check=False).returncode == 0:
            break
        time.sleep(1)
    time.sleep(3)
    with L.connect() as admin:
        statement = pgsql.SQL("DROP DATABASE IF EXISTS {}").format(pgsql.Identifier(DB))
        admin.execute(statement)
        statement = pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(DB))
        admin.execute(statement)
    subprocess.run(["docker", "exec", NAME, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "chronicle", "-d", DB, "-v",
                    f"keyname=bench_key_{DB}_{os.getpid()}_{int(time.time())}",  # pg_tde keys cannot be recreated in a file provider
                    "-f", "/sql/tde-init.sql"], check=True, capture_output=True)
    with L.connect(DB) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS pg_visibility")
        conn.execute("CREATE EXTENSION IF NOT EXISTS pg_walinspect")
        out["settings_before"] = settings(conn)
        try:
            for label, age in ((("default", None),) if BYREL else (("min_age_0", 0), ("default", None))):
                say(S.df_line())
                if S.free_gib() < 40:
                    say(f"STOP: {S.free_gib()} GiB free")
                    break
                out["runs"].append(run(conn, fx, seq, label, age))
                with open(OUT, "w") as fh:
                    json.dump(out, fh, indent=1, default=str)
        finally:
            conn.execute("ALTER SYSTEM RESET vacuum_freeze_min_age")
            conn.execute("SELECT pg_reload_conf()")
    with open(OUT, "w") as fh:
        json.dump(out, fh, indent=1, default=str)


if __name__ == "__main__":
    main()
