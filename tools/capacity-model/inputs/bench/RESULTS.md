# Storage benchmark for the Chronicle schema redesign (8 December 2026)

Everything here was measured on this Mac by the scripts in this folder; raw output is in `logs/`. Numbers are bytes
**per reading** for sensor data and **per row** for event tables unless a column says otherwise.

## Image, versions, machine

- Image `schema-bench-pg19:19.0.1-3` (id `sha256:f660b32803a3…`, 971,735,935 bytes, linux/arm64), built from
  `Dockerfile` here: a copy of `docker/hetzner/percona/Dockerfile` (the source of `chronicle-selfhost-postgres`) moved
  to `docker.io/percona/percona-distribution-postgresql:19.0.1-3@sha256:2af146d94fab…` (Docker Hub, pushed 2026-12-07).
  The build asserts `percona-postgresql19-server` 19.0.1-7.1.el9 and `percona-pg_tde19` 2.3.0 and that no telemetry
  package is present; it keeps the HEALTHCHECK and `USER 26`. The curl source rebuild and the python3 upgrade of the
  deployment Dockerfile were left out (no storage effect; they download from curl.se and the Oracle Linux repos).
  Build and pull output: `logs/build.log`, `logs/pull.log`.
- Server: `PostgreSQL 19.0 - Percona Server for PostgreSQL 19.0.1 on aarch64-unknown-linux-gnu`, `pg_tde 2.3.0`,
  pg_repack 1.5.3, pg_cron 1.6 (package 1.6.8), pgstattuple 1.5. Built with lz4 and zstd. Defaults seen:
  `default_toast_compression = lz4`, `pg_tde.cipher = aes_128`, data checksums on, `io_method = worker`.
- Container `schema-bench-pg19`: `--memory 2g`, the Compose file's settings (shared_buffers 512MB,
  effective_cache_size 1536MB, work_mem 8MB, maintenance_work_mem 128MB, wal_buffers 16MB, max_wal_size 2GB,
  min_wal_size 512MB, random_page_cost 1.1, effective_io_concurrency 200,
  shared_preload_libraries = pg_tde,pg_stat_statements, max_parallel_workers_per_gather 0), cluster initialised
  UTF8 / C.UTF-8. Key setup as `init-tde.sh` does it (`sql/tde-init.sql`): file key provider, database key, then
  `ALTER DATABASE … SET default_table_access_method = tde_heap`. Every benchmark table was checked with
  `pg_tde_is_encrypted` (heap, TOAST, TOAST index, indexes, partitions) after the load and after `pg_restore`.
- Machine: Apple M3 Ultra, 32 cores, 512 GiB RAM, internal APFS SSD (3.6 TiB volume, 155-179 GiB free during the
  runs). Docker is OrbStack 29.8.2 (VM: 32 CPUs, 31.4 GiB). Client: Python 3.14.9 with psycopg 3.3.10 (binary
  result format), numpy 2.5.5, pcodec 1.1.0, zstd 1.5.7 (`compression.zstd`). Client and server share the machine.

## Step 1: smoke tests (`smoke.sh`; logs `logs/smoke-main.log`, `smoke-wal.log`, `smoke-wal-recovery.log`, `smoke-cron.log`)

Method: two tables of 2,000 rows, `smoke_plain` (`USING heap`) and `smoke_enc` (default `tde_heap`), each row a
`PLAINMARK-n` marker and a 3,000-byte `TOASTMARK-…` value forced out of line (`STORAGE EXTERNAL`). After each
operation: `CHECKPOINT`, then every file of the table (heap, TOAST heap, TOAST index, indexes) is listed with
`pg_tde_is_encrypted` and grepped for both markers. The TOAST index holds no marker text, so it is checked by
copying the file out and looking for the B-tree metapage magic `0x053162` in block 0 and for the chunk ids as
4-byte little-endian values (`filecheck.py`).

Baseline (plain table: markers readable; encrypted table: none):

```
-- files of smoke_plain: relname | relkind | am | pg_tde_is_encrypted | path | PLAINMARK count | TOASTMARK count
   pg_toast_16435 | t | heap | false | base/16384/16440 | 0 | 598000
   smoke_plain    | r | heap | false | base/16384/16435 | 2000 | 0
-- files of smoke_enc
   pg_toast_16445       | t | tde_heap | true | base/16384/16450 | 0 | 0
   smoke_enc            | r | tde_heap | true | base/16384/16445 | 0 | 0
   pg_toast_16445_index | i | btree    | true | base/16384/16451 | 0 | 0
-- TOAST index of smoke_plain: pg_tde_is_encrypted=f; zero_share=0.652 btree_magic_block0=yes chunk_ids_found=2000/2000
-- TOAST index of smoke_enc:   pg_tde_is_encrypted=t; zero_share=0.004 btree_magic_block0=no  chunk_ids_found=0/2000
```

### Q1. Does `REPACK (CONCURRENTLY)` run on a `tde_heap` table, and are the rewritten files encrypted?

It runs, and the new heap, TOAST heap and indexes are encrypted, **but the rewritten TOAST table's index is
written in plaintext.** The same holds for plain `REPACK` and `REPACK … USING INDEX`. No replication slot is left
behind.

```
$ psql -c "REPACK (CONCURRENTLY, VERBOSE) smoke_enc"
INFO:  repacking "public.smoke_enc" in physical order
INFO:  "public.smoke_enc": found 0 removable, 1000 nonremovable row versions in 18 pages
REPACK
   pg_toast_16445       | t | tde_heap | true  | base/16384/20459 | 0 | 0
   smoke_enc            | r | tde_heap | true  | base/16384/20456 | 0 | 0
   pg_toast_16445_index | i | btree    | false | base/16384/20460 | 0 | 0
   smoke_enc_marker_idx | i | btree    | true  | base/16384/21463 | 0 | 0
   smoke_enc_pkey       | i | btree    | true  | base/16384/21461 | 0 | 0
-- TOAST index [enc-after-repack-concurrently]: pg_tde_is_encrypted=f; zero_share=0.724 btree_magic_block0=yes chunk_ids_found=1000/1000
```

The TOAST index holds only (chunk_id, chunk_seq) pairs, not data, but it is an unencrypted relation file of an
encrypted table.

**Correction (8 Dec, after MEASURE-QUEUE item 7).** An earlier version of this section said `REINDEX INDEX
[CONCURRENTLY]` of the TOAST index, or `REINDEX TABLE`, encrypts it again. That was wrong. In `smoke.sh` those
commands ran only after the pg_repack client had already re-encrypted the index, so they were never tested from the
plaintext state. Tested from the plaintext state (`toastidx-fix.sh`, `sql/toastidx-*.sql`, logs
`logs/toastidx-partition.log`, `logs/toastidx-sessions.log`, `logs/toastidx-fix.log`), on a plain table, on a partition
made by `PARTITION OF`, and on one made by `LIKE` + `ATTACH`:

| Command run on a TOAST index left in plaintext by `REPACK (CONCURRENTLY)` | TOAST index encrypted after |
|---|---|
| `REINDEX INDEX CONCURRENTLY pg_toast.<toast index>` (same session or a new one) | no |
| `REINDEX INDEX pg_toast.<toast index>` | no |
| `REINDEX TABLE <partition>` | no |
| `VACUUM FULL <partition>` | no |
| pg_repack 1.5.3 client, `pg_repack -t <table>` or `--parent-table <parent>` | **yes** |
| `ALTER TABLE ... SET ACCESS METHOD heap`, then `tde_heap` | yes, but the first step rewrites the table unencrypted on disk, so it is not a fix |

So once a TOAST index is plaintext, PostgreSQL's own rebuilds keep it plaintext; only the pg_repack client, which
builds a new table, brings it back. `REINDEX INDEX CONCURRENTLY` of an already encrypted TOAST index keeps it
encrypted. Files: `logs/files/`.

### Q2. `REINDEX CONCURRENTLY` and `VACUUM FULL`

Both run. Heap, TOAST heap and table indexes stay encrypted; **both again leave the TOAST index in plaintext**:

```
$ psql -c "REINDEX TABLE CONCURRENTLY smoke_enc"
REINDEX
   pg_toast_16445_index | i | btree | false | base/16384/22489 | 0 | 0
   smoke_enc_marker_idx | i | btree | true  | base/16384/22488 | 0 | 0
-- TOAST index [enc-after-reindex-table-concurrently]: pg_tde_is_encrypted=f; btree_magic_block0=yes chunk_ids_found=1000/1000
$ psql -c "VACUUM FULL smoke_enc"
VACUUM
-- TOAST index [enc-after-vacuum-full]: pg_tde_is_encrypted=f; zero_share=0.724 btree_magic_block0=yes chunk_ids_found=1000/1000
$ psql -c "REINDEX INDEX CONCURRENTLY pg_toast.pg_toast_16445_index"
REINDEX
-- TOAST index [enc-after-reindex-toastidx-concurrently]: pg_tde_is_encrypted=t; zero_share=0.004 btree_magic_block0=no chunk_ids_found=0/1000
```

`REINDEX INDEX CONCURRENTLY` of an ordinary index stays encrypted. The last command above ran on a TOAST index that
the pg_repack client had already re-encrypted (see the correction under Q1). Consequence for maintenance: do not run
`REPACK`, `REINDEX TABLE [CONCURRENTLY]` or `VACUUM FULL` on a `tde_heap` table that has a TOAST table; use the
pg_repack client, and check `pg_tde_is_encrypted` on the TOAST index afterwards.

### Q3. Partitions

Encrypted in every path tried: `CREATE TABLE … PARTITION OF`; a standalone `CREATE TABLE … (LIKE parent INCLUDING
ALL)` + `CHECK` + `ATTACH PARTITION`, before and after an index exists on the parent; indexes created on the parent
or on one partition; each partition's TOAST table and TOAST index. The partitioned parent itself has no access method
and no file. `DETACH PARTITION … CONCURRENTLY` of an encrypted partition works and it stays encrypted.

```
$ psql -c "CREATE TABLE smoke_part_2026_11 (LIKE smoke_part INCLUDING ALL)"
$ psql -c "ALTER TABLE smoke_part_2026_11 ADD CONSTRAINT smoke_part_2026_11_bound CHECK (ts >= '2026-11-01' AND ts < '2026-12-01')"
$ psql -c "ALTER TABLE smoke_part ATTACH PARTITION smoke_part_2026_11 FOR VALUES FROM ('2026-11-01') TO ('2026-12-01')"
   smoke_part_2026_09 | r | tde_heap | true | base/16384/23575 | 0 | 0      (PARTITION OF)
   smoke_part_2026_11 | r | tde_heap | true | base/16384/23600 | 0 | 0      (standalone + ATTACH)
   pg_toast_23600_index          | i | btree | true | … | 0 | 0
   smoke_part_2026_11_marker_idx | i | btree | true | … | 0 | 0
   smoke_part | p | - | - | (no file) | - | -
```

A standalone table made `USING heap` can be attached and stays plaintext; after that, pg_tde refuses recursive DDL on
the parent:

```
$ psql -c "CREATE TABLE smoke_part_2026_12 (LIKE smoke_part INCLUDING ALL) USING heap"
$ psql -c "ALTER TABLE smoke_part ATTACH PARTITION smoke_part_2026_12 FOR VALUES FROM ('2026-12-01') TO ('2027-01-01')"
ALTER TABLE
 smoke_part_2026_12 | f
$ psql -c "CREATE INDEX smoke_part_ts_idx ON smoke_part (ts)"
ERROR:  Recursive CREATE INDEX on a mix of encrypted and unencrypted relations is not supported
$ psql -c "ALTER TABLE smoke_part DETACH PARTITION smoke_part_2026_12"
ERROR:  Recursive ALTER TABLE on a mix of encrypted and unencrypted relations is not supported
$ psql -c "SET pg_tde.enforce_encryption = on; CREATE TABLE smoke_enforced (a int) USING heap"
ERROR:  pg_tde.enforce_encryption is ON, only the tde_heap access method is allowed.
```

(`DROP TABLE` of the plaintext partition works.) A partition-creating job must therefore never say `USING heap`;
`pg_tde.enforce_encryption = on` makes that impossible.

### Q4. WAL encryption on 19.0.1

Works. Setup is the global-provider path: `pg_tde_add_global_key_provider_file`,
`pg_tde_create_key_using_global_key_provider`, `pg_tde_set_server_key_using_global_key_provider`,
`ALTER SYSTEM SET pg_tde.wal_encrypt = on`, restart.

```
$ psql -c "INSERT INTO smoke_wal (marker) SELECT 'WALMARK-BEFORE-' || g FROM generate_series(1, 200) g"
-- current WAL segment 000000010000000000000006: WALMARK-BEFORE occurrences = 200
$ psql -c "ALTER SYSTEM SET pg_tde.wal_encrypt = on"   + restart
$ psql -c "INSERT INTO smoke_wal (marker) SELECT 'WALMARK-AFTER-' || g FROM generate_series(1, 200) g"
-- current WAL segment 000000010000000000000006: WALMARK-AFTER occurrences = 0
$ psql -c "INSERT INTO smoke_wal (marker) SELECT 'WALMARK-CRASH-' || g FROM generate_series(1, 5000) g"
$ docker kill --signal KILL schema-bench-pg19; docker start schema-bench-pg19
LOG:  database system was not properly shut down; automatic recovery in progress
LOG:  redo starts at 0/06F6E018
LOG:  redo done at 0/0703CC08
 crash_rows | all_rows
       5000 |     5400
```

It can be switched off again (`ALTER SYSTEM SET pg_tde.wal_encrypt = off`, restart; all 5,400 rows readable).
Cost in insert throughput and WAL bytes: see "WAL encryption" under Step 2.

### Q5. `wal_compression`, extensions, TOAST compression

- `wal_compression` accepts `zstd`, `lz4`, `pglz`, `on` (shown as `zstd`) and `off`:
  `SET wal_compression = zstd; SHOW wal_compression` → `zstd`.
- pgstattuple 1.5: `pgstattuple`, `pgstattuple_approx` and `pgstatindex` work on `tde_heap` tables and their indexes
  (`pgstattuple('smoke_enc')` → table_len 73728, tuple_count 1000; `pgstatindex('smoke_enc_pkey')` →
  avg_leaf_density 81.94).
- pg_repack 1.5.3: extension and client present and working (Q1).
- pg_cron 1.6: packaged, but `CREATE EXTENSION pg_cron` fails until it is preloaded
  (`ERROR: unrecognized configuration parameter "cron.database_name"`). With
  `shared_preload_libraries = pg_tde,pg_stat_statements,pg_cron` and `cron.database_name = chronicle` (second
  container `schema-bench-pg19-cron`, removed afterwards) it installs and `cron.schedule` / `cron.unschedule` work
  beside pg_tde. The deployment would have to add both settings.
- TOAST compression: `pglz` and `lz4` accepted (default `lz4`); **`zstd` is refused**:
  `CREATE TABLE smoke_comp_zstd (c text COMPRESSION zstd)` → `ERROR: invalid compression method "zstd"`;
  `SET default_toast_compression = zstd` → `HINT: Available values: pglz, lz4.`

## Step 2: sensor layouts (`run_sensor.py`, `bench_lib.py`; logs `logs/sensor-run.log`, `logs/sensor_results.jsonl`)

**Dataset.** WISDM v1.1 raw accelerometer (`data/wisdm/`), 36 users → 6 participants (`CL-P0`…`CL-P5`, six WISDM
users each, one device and one stream each), 1,098,207 readings cut into 7,324 bursts of 150. Offsets inside a
burst are the WISDM gaps ×4 (gaps outside (0, 1 s] set to 200 ms), then 0-999 µs subtracted from every reading after
the first, because Android recorded times carry microsecond digits (`SensorGateway.wallClockTimestamp()` subtracts a
nanosecond age from `Instant.now()`); a 2-byte millisecond offset would lose them. One burst every 300 s (+0-3 s).
Receive time: the hourly upload after the burst ends plus 5-120 s per (stream, upload); 2% of bursts arrive 1-48
uploads late. Bursts are inserted grouped per (receive time, stream): 643 upload statements, median 12 bursts =
1,800 readings. The nine special bit patterns (-0.0, smallest subnormal, -largest subnormal, a mid subnormal,
±FLT_MAX, smallest normal, `0x15ae43fd`, `0x95ae43fd`) are planted 10 times each.

**Per candidate**, in order:
1. load in the 643 statements (each returns its receipt), timed, with WAL from `pg_current_wal_insert_lsn()` and
   FPI from `pg_stat_wal`;
2. `VACUUM ANALYZE`, sizes from `pg_relation_size`/`pg_indexes_size` summed over partitions, `pg_tde_is_encrypted`
   on every relation;
3. read every reading back (binary result format), decode, compare bits with the source;
4. download participant P1's first week in time order (184,259 readings, decoded, bit-checked; median of 3);
5. dashboard: "last upload per stream" by scanning the table, and, for the new layouts, from the `last_received_at`
   column kept in the stream table by the insert;
6. per-day counts per stream;
7. `pg_dump -Fc` of the candidate's tables, restore into a fresh database initialised by `tde-init.sql`, check
   encryption there;
8. erase participant P2 (every row), then the per-participant cutoff on P4 at reading 75 of a burst, on the phone's
   recorded time (burst layouts: the straddling burst is decoded, trimmed and re-encoded, or trimmed by array slice
   in S2);
9. read everything back again and compare with the source minus P2 minus P4's readings before the cutoff.

<!-- TABLE sensor -->
Dataset: 1,098,207 readings, 7,324 bursts, 643 upload statements (median 1800 readings each).

| | heap | TOAST (+idx) | indexes | **total** | WAL load | insert readings/s | dump -Fc | dump s | restore s | download P1 week ms | dashboard ms (scan / kept column) | day counts ms | erase P2 ms | cutoff P4 ms | bit-exact load / download / after erasure | encrypted |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| S0 | 174.30 | 0.01 | 90.47 | **264.85** | 434.5 | 24,853 | 39.17 | 3.75 | 5.61 | 178 | 163.9 | 176.4 | 368 | 319 | yes/yes/yes | 5/5, restored 5/5 |
| S1 | 52.18 | 0.00 | 32.42 | **84.63** | 204.5 | 57,118 | 12.39 | 1.86 | 1.45 | 154 | 0.4 / 0.14 | 110.3 | 58 | 31 | yes/yes/yes | 2/2, restored 2/2 |
| S2a | 13.52 | 4.36 | 0.22 | **18.16** | 18.2 | 72,707 | 9.93 | 1.98 | 0.68 | 205 | 4.0 / 0.53 | 4.2 | 32 | 11 | yes/yes/yes | 4/4, restored 4/4 |
| S2b | 0.90 | 17.77 | 0.22 | **18.95** | 21.8 | 37,849 | 9.92 | 2.15 | 1.05 | 346 | 3.2 / 2.33 | 4.5 | 16 | 16 | yes/yes/yes | 4/4, restored 4/4 |
| S3a | 8.22 | 7.02 | 0.22 | **15.52** | 14.9 | 232,403 | 9.02 | 1.54 | 0.47 | 28 | 9.7 / 3.72 | 20.4 | 14 | 24 | yes/yes/yes | 4/4, restored 4/4 |
| S3b | 0.46 | 13.75 | 0.22 | **14.49** | 15.5 | 115,230 | 8.96 | 1.53 | 0.72 | 37 | 2.4 / 0.81 | 1.8 | 15 | 18 | yes/yes/yes | 4/4, restored 4/4 |
| S3c | 13.53 | 0.01 | 0.22 | **13.79** | 14.3 | 111,767 | 9.06 | 1.88 | 0.36 | 31 | 2.9 / 1.05 | 3.1 | 16 | 6 | yes/yes/yes | 4/4, restored 4/4 |
| S4a | 13.11 | 0.24 | 0.22 | **13.63** | 13.5 | 193,848 | 13.58 | 1.05 | 0.35 | 66 | 6.1 / 2.86 | 6.6 | 47 | 24 | yes/yes/yes | 4/4, restored 4/4 |
| S4b | 13.05 | 0.12 | 0.22 | **13.45** | 13.2 | 164,722 | 13.25 | 0.79 | 0.33 | 37 | 4.1 / 0.72 | 3.9 | 10 | 10 | yes/yes/yes | 4/4, restored 4/4 |
| S4c | 8.38 | 0.02 | 0.22 | **8.68** | 9.1 | 277,842 | 7.82 | 0.60 | 0.29 | 18 | 2.8 / 0.34 | 3.2 | 8 | 9 | yes/yes/yes | 4/4, restored 4/4 |
| S4d | 10.73 | 0.01 | 0.22 | **11.00** | 11.5 | 141,536 | 11.30 | 0.93 | 0.62 | 39 | 4.1 / 0.70 | 3.4 | 64 | 15 | yes/yes/yes | 4/4, restored 4/4 |
| S4e | 8.68 | 0.01 | 0.22 | **8.94** | 9.5 | 152,542 | 9.08 | 0.61 | 0.27 | 42 | 9.1 / 0.42 | 3.2 | 11 | 31 | yes/yes/yes | 4/4, restored 4/4 |
| S5 | 8.46 | 0.05 | 0.32 | **8.98** | 9.3 | 224,697 | 7.83 | 0.67 | 0.34 | 18 | 3.1 / 0.33 | 3.2 | 7 | 7 | yes/yes/yes | 12/12, restored 12/12 |
| S6b | 0.01 | 6.35 | 0.01 | **6.43** | 6.6 | 3,198,207 | 6.91 | 0.50 | 0.25 | 5 | 1.0 / 0.52 | 0.7 | 28 | 22 | yes/yes/yes | 4/4, restored 4/4 |

All byte columns are bytes per reading. Descriptions:

- **S0**: today's android_sensor_data (V1): 14 columns, PK sample_id uuid, index (study_id, participant_id, sample_timestamp), statement guard triggers; RLS policies omitted (superuser bypasses them)
- **S1**: slim row per reading: (t timestamptz, stream_id int4, x, y, z, w real), PK (stream_id, t); stream lookup table
- **S2a**: one row per burst: (burst_start, received_at, stream_id, n, t_off_us int4[], x, y, z real[], w real[]); default storage (PG19 default_toast_compression lz4, toast_tuple_target 2040)
- **S2b**: one row per burst: (burst_start, received_at, stream_id, n, t_off_us int4[], x, y, z real[], w real[]); toast_tuple_target = 128
- **S3a**: one row per burst, payload bytea = float32 LE planes x|y|z + delta-of-delta zigzag varint offsets (us), uncompressed by the app; default storage (EXTENDED, lz4, toast_tuple_target 2040)
- **S3b**: S3a with toast_tuple_target = 128 (lz4 TOAST compression attempted on every row)
- **S3c**: S3a with payload STORAGE MAIN (lz4 inline, out of line only as a last resort)
- **S4a**: payload = zstd level 3 of byte-shuffled float32 planes + varint offsets, compressed by the app
- **S4b**: payload = zstd level 19 of byte-shuffled planes + varint offsets
- **S4c**: payload = pcodec 1.1.0 (level 8) per axis and per offsets array
- **S4d**: payload = zstd level 19 of plain (unshuffled) planes + varint offsets
- **S4e**: payload = zstd level 19 with a 64 KiB dictionary trained on P0-P2 bursts (dictionary row stored in a side table)
- **S5**: S4c partitioned by server receive month (received_month date; partitions created standalone + CHECK + ATTACH); key (stream_id, burst_start, received_month) plus NOT EXISTS for retries across months
- **S6b**: one row per stream and UTC day: (first_t, last_t, received_max, stream_id, day, n int4, payload bytea STORAGE EXTERNAL), PK (stream_id, day); payload pco day; built by a nightly re-pack of closed days
<!-- /TABLE sensor -->

Every candidate passed all three bit-exact checks, including the planted values, and every relation (heap, TOAST,
TOAST index, indexes, each partition) was encrypted after the load and after `pg_restore`.

**Reading the table.**
- Today's row (S0) costs **264.9 B per reading** on disk, 434.5 B of WAL per reading and 39.2 B in the dump.
- **S4c (one row per burst, pcodec payload) costs 8.68 B per reading: 30.5× smaller on disk, 48× less WAL, 5.0×
  smaller dump.** It also had the fastest insert path and the fastest decoded download (18 ms for a
  participant-week of 184k readings). The payload is 7.62 B per reading: x 1.82, y 1.79, z 1.93 and offsets 2.04.
  The other 1.06 B is per-row overhead (tuple header, burst_start, received_at, stream_id, n, the (stream_id,
  burst_start) key) spread over 150 readings.
- S4e (zstd-19 with a 64 KiB dictionary) comes within 0.26 B, but encoding costs 15 s per million readings against
  pcodec's 2.2 s, and it needs a dictionary table that has to be versioned and kept forever.
- S5 (S4c partitioned by receive month) adds 0.30 B per reading (per-partition indexes and pages) and costs nothing
  measurable on download, erasure or the dashboard.
- **S6b (one row per stream per UTC day, pcodec) is the smallest at 6.43 B per reading** (dump 6.91), but it can only
  hold closed days. It needs a burst table for the open day and a nightly job that rewrites closed days, so its insert
  figure is the rewrite of 28 day-rows, not an upload path. Its bytes are what a nightly repack of S4c would reach: a
  saving of 2.25 B per reading (26%).
- PostgreSQL's own compression does little on float32: real[] arrays (S2) 18.2 B; raw planes with lz4 TOAST (S3)
  13.8-15.5 B. App-side zstd at level 3 or 19 on byte-shuffled planes (S4a/S4b) comes to 13.5 B, worse than plain
  planes at level 19 (S4d, 11.0 B). zstd TOAST compression is not available (Q5).
- Erasure in every burst layout took 7-64 ms for 265k readings, against 368 ms for S0. The cutoff took 6-31 ms.

**Encode/decode CPU** (`codec_cpu.py`, single core, Python bindings; `logs/codec_cpu.log`). Bytes per reading of the
payload alone; seconds per million readings including packing. Synthetic = `synthetic_modern()` from `prep.py`
(1,000,000 readings):

| codec | WISDM B/rdg | synthetic B/rdg | encode s/M (WISDM) | decode s/M (WISDM) |
|---|---:|---:|---:|---:|
| raw float32 planes + delta-of-delta varint offsets (S3) | 14.22 | 13.83 | 0.30 | 0.11 |
| zstd-3, byte-shuffled planes (S4a) | 11.97 | 10.40 | 0.46 | 0.17 |
| zstd-19, byte-shuffled planes (S4b) | 11.64 | 10.28 | 1.67 | 0.19 |
| **pcodec 1.1.0, level 8, per axis and offsets (S4c)** | **7.62** | **7.06** | 2.20 | 0.07 |
| zstd-19, plain planes (S4d) | 9.94 | 8.44 | 2.12 | 0.15 |
| zstd-19 + 4 KiB dictionary (trained on P0-P2; held-out P3-P5) | 8.79 (8.74) | | 2.02 | 0.16 |
| zstd-19 + 16 KiB dictionary | 8.68 (8.64) | | 3.31 | 0.28 |
| zstd-19 + 64 KiB dictionary (S4e) | 7.96 (7.94) | | 13.83 | 0.15 |
| stream-day zstd-19 plain | 6.36 | 5.40 | 2.83 | 0.07 |
| stream-day zstd-19 shuffled | 9.26 | 8.15 | 1.88 | 0.11 |
| **stream-day pcodec (S6b)** | **6.09** | **5.31** | 0.11 | 0.01 |

Every decode in the table reproduced every bit.

**Float text results are not bit-exact** (`float_text_check.py`, `logs/float_text_check.json`). Reading a `real`
column in text format and parsing it as a double, as psycopg does by default, changes 2 of the 2,155 distinct values
in the dataset: exactly the planted `0x15ae43fd` (`7.038531e-26`, read back as `0x15ae43fe`) and `0x95ae43fd`.
Binary format gave 0 mismatches. An offline sweep of 9,961,053 random finite float32 values found 0 mismatches either
way, so the failure is rare but real. Any export path that reads `real` columns as text and parses them as doubles
can change bits.

### WAL encryption cost (`run_sensor.py walenc S4c`; `logs/walenc-run.log`, `logs/walenc_results.json`)

<!-- TABLE walenc -->
WAL encryption on S4c: 5 alternating rounds, 3 measured loads per phase after one warm-up load, restart at each switch.

| pg_tde.wal_encrypt | loads | median readings/s | min | max | median WAL B/reading | bit-exact |
|---|---:|---:|---:|---:|---:|---|
| off | 15 | 227,541 | 128,892 | 344,462 | 9.15 | True |
| on | 15 | 250,762 | 53,971 | 564,236 | 9.15 | True |
<!-- /TABLE walenc -->

WAL bytes are identical with and without encryption (pg_tde encrypts in place). Throughput showed **no measurable
cost**: the median with encryption on was higher than with it off, and the spread between loads with the same setting
(54k to 564k readings/s) was far larger than any difference. The Mac was shared with other workloads (load average
167-301 on 32 cores during these runs: iOS simulators, a llama.cpp server), so every throughput figure in this file
carries that noise. Byte counts do not. A first attempt (3 loads off, then 3 on, no alternation; kept in
`logs/walenc-run.first.log`) showed the same: 72k-242k off, 70k-174k on.

## Step 3: event tables (`run_events.py`; logs `logs/events-run.log`, `logs/events-e3-run.log`, `logs/event_results.jsonl`)

**Usage events, 1,000,237 synthetic rows.**
- 40 participants, one Android device each, 26-28 days each, about 900 events a day.
- Sessions: a Zipf(1.1) app out of 300 package names (with labels), 1-6 activity classes per app, then Activity
  Resumed, 0-3 User Interaction, Activity Paused, Activity Stopped.
- Between sessions: screen, keyguard, standby-bucket and configuration events from package `android`, plus
  foreground-service pairs. Event-type codes and names are those of `UsageEventsChronicleSensor.kt`.
- Times at millisecond precision. One zone per participant; two participants change zone half-way. Device user is
  90% "Study participant", 5% "Someone else", 5% "Not set".
- client_event_id is a random UUID in E0-E2 (v7 in E3, below), usage_identity_version 2, uncertain re-read 0.5%.
- Hourly uploads 5-120 s after the hour, with 2% of events 1-48 uploads late: 25,835 upload statements, median
  38 rows.

**iOS Screen Time, 398,885 synthetic rows.** 30 iPhones × 56 days × 24 hourly captures. Each capture has one
deviceHour row plus that hour's application, webDomain and category rows: Zipf over 200 apps, 150 domains and 15
categories, with counters cumulative within the day. Grouped into 40,320 upload statements (median 11 rows).

Each table goes through the same steps as Step 2:
- timed load with WAL;
- sizes, with lookup tables counted separately;
- a full content round trip of every column against the source;
- participant-week download;
- dashboard, with and without a kept `last_received_at`;
- day counts;
- `pg_dump -Fc` and restore with an encryption check;
- erasure of one participant, then a cutoff on another at day 14 (20 for Screen Time) on recorded time, then the
  round trip again.

Erasure in E1/E2/I1 includes the sweep that deletes lookup rows no remaining event uses. E0 and I0 carry V1's
statement guard triggers.

<!-- TABLE events -->
- usage: 1,000,237 rows in 25,835 upload statements (median 38 rows), 301 packages, 1298 activity classes
- screen_time: 398,885 rows in 40,320 upload statements (median 11 rows)
- usage: 1,000,237 rows in 25,835 upload statements (median 38 rows), 301 packages, 1298 activity classes

| | rows | heap | indexes | **total** | lookups | WAL load | insert rows/s | dump -Fc | dump s | restore s | download week rows / ms | dashboard ms (scan / kept column) | day counts ms | erase ms (orphan sweep ms) | cutoff ms | content round trip load / after erasure | encrypted |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| E0 | 1,000,237 | 273.5 | 291.9 | **565.5** | 0.00 | 971.2 | 4,715 | 40.6 | 3.46 | 9.19 | 6,696 / 19 | 149.5 | 171.1 | 81 | 27 | yes / yes | 9/9, restored 9/9 |
| E1 | 1,000,237 | 87.7 | 83.5 | **171.2** | 0.67 | 344.6 | 7,358 | 34.3 | 2.72 | 2.24 | 6,696 / 18 | 77.7 / 0.46 | 116.9 | 147 (128) | 13 | yes / yes | 3/3, restored 3/3 |
| E2 | 1,000,237 | 93.1 | 85.0 | **178.2** | 0.65 | 349.1 | 6,780 | 34.6 | 2.62 | 2.51 | 6,696 / 20 | 88.2 / 0.50 | 127.9 | 163 (144) | 12 | yes / yes | 9/9, restored 9/9 |
| I0 | 398,885 | 265.9 | 312.5 | **578.6** | 0.00 | 1010.9 | 2,110 | 52.2 | 2.18 | 2.67 | 1,682 / 4 | 62.6 | 55.9 | 35 | 15 | yes / yes | 6/6, restored 6/6 |
| I1 | 398,885 | 115.4 | 93.2 | **208.8** | 0.64 | 1188.8 | 2,061 | 38.5 | 1.32 | 1.21 | 1,682 / 5 | 31.9 / 0.19 | 45.2 | 19 (2) | 7 | yes / yes | 3/3, restored 3/3 |
| E3 | 1,000,237 | 84.5 | 69.1 | **153.6** | 11.92 | 312.3 | 3,253 | 29.0 | 2.29 | 1.88 | 6,696 / 21 | 2.5 / 0.20 | 119.0 | 1516 | 8 | yes / yes | 2/2, restored 2/2 |

Byte columns are bytes per row (total includes TOAST and maps; lookups = all side tables with their indexes). Descriptions:

- **E0**: today's chronicle_usage_events: 15 columns (study_id varchar(36), texts per row, client_event_id text), no primary key, six indexes (two partial legacy indexes empty for version-2 rows), CHECK, statement guard triggers
- **E1**: lookup tables for stream (study, participant, device), app (package, label), activity class, zone, device user, interaction type; row (event_timestamp, uploaded_at, client_event_id uuid, stream_id, app_id, activity_id, event_type int2, interaction_id int2, zone_id int2, user_id int2, uncertain_reread); PK (stream_id, client_event_id); index (stream_id, event_timestamp)
- **E2**: E1 partitioned by server receive month (received_month date; standalone + CHECK + ATTACH); PK (stream_id, client_event_id, received_month) and NOT EXISTS for retries in a later month
- **I0**: today's ios_screen_time_usage: 27 columns incl. generated sha256 capture_labels_hash and identity capture_order, no primary key, observation index, 12-column unique capture key (rows with no capture sequence), sequenced record key (empty here), CHECKs, statement guard triggers
- **I1**: lookups: stream (study, participant, device, device_model), label tuple (row_kind, app_name, bundle_identifier, web_domain, category_name), zone; row (observation_start, observation_end, captured_at, uploaded_at, record_id uuid, stream_id, label_id, duration_seconds, notification_count, pickup_count, zone_id int2, deviceHour fields nullable, capture sequence nullable); two indexes: (stream_id, observation_start, captured_at) and unique capture key (stream_id, label_id, observation_start, observation_end, captured_at)
- **E3**: PROPOSAL.md 5.2 android_usage_events: (recorded_at, upload_id int8, record_id uuid v7 [time = recorded_at ms, low 74 bits HMAC-SHA-256 of package, activity, event type, ms, occurrence with a per-device key], stream_id int4, zone_id int2, utc_offset_minutes int2, app_component_id int4, event_type int2, device_user_id int2, is_uncertain_reread bool); PK (stream_id, record_id) only; CHECK uuid time = recorded_at ms; fillfactor 100; FKs to streams and per-stream app_components (stream_id, app_component_id); uploads table; time windows and cutoffs as PK ranges via uuid_lower(); burn-free interning
<!-- /TABLE events -->

**Reading the table.**
- Today's usage table (E0) measured 565.5 B per row on this data. PROPOSAL.md's 990 B per row was measured on the
  dedicated server, whose rows have longer package and activity strings and a history of updates. Indexes are 52% of
  the bytes here (291.9 B per row); on the dedicated server they are 72% (715 B of 990).
- Lookup tables plus two indexes (E1) cut that to 171.2 B per row (3.3×), with 0.67 B per row in the lookup
  tables. Partitioning by receive month (E2) adds 7 B per row on this month-and-a-half of data.
- Screen Time: today's table (I0) 578.6 B per row → 208.8 B per row with lookups (I1).
- **I1 wrote more WAL than I0** (1,189 against 1,011 B per row) although it is 2.8× smaller, because of full-page
  images: 7,688 FPIs, 128 B per row, against 159 for I0. Its capture key `(stream_id, label_id, observation_start,
  …)` puts each hourly upload's rows on pages spread across the index. Every checkpoint during the 190 s load then
  forces a full-page image of each page touched again. Small uploads (median 11 rows) add per-statement WAL as well
  (11.7 WAL records per row against 6.7). The proposal's Screen Time layout keys on `(stream_id, record_id v7)`,
  which appends per stream; E3 below and Step 4b measure that key shape.
- Every load and post-erasure round trip matched the source in every column, and every relation was encrypted after
  the load and after restore.

<!-- STEP3B -->
### E3: the proposed usage table with v7 record ids (`run_events.py E3`; log `logs/events-e3-run.log`; timed under the lock as `bench-e3`, 08:50-08:56)

The same 1,000,237 usage events loaded into PROPOSAL.md 5.2's `android_usage_events`:
- columns `(recorded_at, upload_id int8, record_id uuid v7, stream_id int4, zone_id int2, utc_offset_minutes int2,
  app_component_id int4, event_type, device_user_id, is_uncertain_reread)`, PK `(stream_id, record_id)`;
- `record_id`: time = `recorded_at` ms; low 74 bits = HMAC-SHA-256 of package, activity, event type, ms and
  occurrence, with a per-device key.

| | rows | heap B/row | PK B/row | **total B/row** | lookups B/row | WAL B/row | FPI | rows/s | dump B/row | erase ms | content round trip load / after erasure | encrypted |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| E3 | 1,000,237 | 84.5 | 69.1 | **153.6** | 11.92 | 312.3 | 434 | 3,253 | 29.0 | 1,516 | yes / yes | 2/2, restored 2/2 |
| E1 (Step 3, for comparison) | 1,000,237 | 87.7 | 83.5 | 171.2 | 0.67 | 344.6 | | 7,358 | 34.3 | 147 | yes / yes | 3/3 |

- E3 is 10% smaller than E1 and 3.7× smaller than today's E0 (565.5 B/row).
- Its lookups are larger (11.92 against 0.67 B/row) because app components are interned per stream (968 rows for
  the erased participant alone), as 4.2 specifies.
- Erasure takes 1.5 s against 0.15 s for E1. The extra time is deleting the erased streams' 968 `app_components`
  rows in the same transaction.
- Download of a participant-week: 21 ms. Dashboard from the kept column: 0.20 ms.
- **MEASURE-QUEUE 16:** the PK is 69.1 B/row, not 40.0 (no leaf density recorded in E3; Step 4b KB1 below measures
  50.8% on the same key shape).
- **MEASURE-QUEUE 23 (bytes):** see the I-variant figures in Step 3 (I1 208.8 B/row); the v7 Screen Time capture
  layout is not in E3.

### Step 4: key types at 20M rows (`run_keys.py`; log `logs/keys-rerun.log`, `logs/key_results.jsonl`; lock `bench-keys-rerun`, 16:54:45-18:02:46, post-restart; the 07:48-08:38 run overlapped smoke runs, see "Runs outside the timing lock")

<!-- TABLE keys -->
20,000,000 parent rows, 1,998,694 child rows, batches of 1000, CHECKPOINT every 2,000,000 rows; uuidv7() present: True.

| | key | order | heap B/row | PK B/row | PK leaf density % | PK frag % | secondary B/row | secondary density % | WAL B/row | FPI B/row | insert rows/s | checkpoints s | child insert s (FK) | child FK idx B/row | delete 1% s | VACUUM s | PK B/row after | PK density after % | secondary density after % |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| K1 | int8 identity | time | 60.2 | 22.5 | 90.0 | 0.0 | 31.6 | 89.9 | 272.7 | 37.4 | 46,794 | 23.6 | 21.1 | 22.5 | 13.92 | 46.84 | 22.5 | 89.1 | 89.9 |
| K2 | uuid v4, gen_random_uuid() | time | 68.3 | 40.4 | 70.4 | 49.8 | 31.6 | 89.8 | 429.0 | 161.0 | 28,621 | 34.5 | 29.8 | 40.2 | 16.60 | 22.26 | 40.4 | 69.7 | 89.8 |
| K3 | uuid v7, server uuidv7() | time | 68.3 | 31.5 | 90.0 | 0.0 | 31.6 | 89.8 | 304.7 | 54.8 | 86,459 | 9.0 | 13.7 | 31.6 | 5.90 | 14.71 | 31.5 | 89.1 | 89.8 |
| K4 | uuid v4 stored as text | time | 93.1 | 76.7 | 69.3 | 50.0 | 31.7 | 89.8 | 1112.4 | 782.8 | 27,248 | 25.6 | 66.5 | 76.3 | 7.26 | 19.83 | 76.7 | 68.6 | 89.8 |
| K5 | composite (stream_id int4, t timestamptz), no surrogate | time | 52.2 | 37.6 | 75.6 | 0.3 | 31.6 | 89.9 | 276.4 | 37.9 | 99,492 | 8.1 | 13.6 | 32.8 | 3.79 | 8.33 | 37.6 | 75.5 | 89.9 |
| K1o | int8 identity | arrival (t + 0-600 s) | 60.2 | 22.5 | 90.0 | 0.0 | 52.7 | 54.1 | 309.7 | 38.7 | 121,994 | 7.4 | 10.0 | 28.4 | 4.61 | 9.73 | 22.5 | 89.1 | 54.1 |
| K2o | uuid v4, gen_random_uuid() | arrival (t + 0-600 s) | 68.3 | 40.6 | 70.0 | 49.8 | 52.8 | 54.0 | 519.6 | 236.4 | 57,217 | 16.4 | 24.3 | 40.3 | 5.59 | 41.10 | 40.6 | 69.3 | 54.0 |
| K3o | uuid v7, server uuidv7() | arrival (t + 0-600 s) | 68.3 | 31.5 | 90.0 | 0.0 | 52.8 | 54.0 | 333.4 | 64.7 | 103,230 | 7.4 | 12.1 | 38.0 | 4.82 | 11.92 | 31.5 | 89.1 | 54.0 |
| K3co | uuid v7 made by the client from the recorded time | arrival (t + 0-600 s) | 68.3 | 41.7 | 68.2 | 49.5 | 52.8 | 54.0 | 334.9 | 52.5 | 95,429 | 7.2 | 11.3 | 31.6 | 4.88 | 12.71 | 41.7 | 67.5 | 54.0 |
| K5o | composite (stream_id int4, t timestamptz), no surrogate | arrival (t + 0-600 s) | 52.2 | 52.2 | 54.5 | 0.3 | 52.6 | 54.2 | 317.1 | 47.0 | 115,423 | 6.2 | 11.7 | 32.8 | 3.31 | 7.31 | 52.2 | 54.5 | 54.2 |
<!-- /TABLE keys -->

- Server-made v7 (K3) packs its PK like int8 identity: 90.0% leaf density, 0 fragmentation, 31.5 B/row (int8:
  22.5, the 8 extra key bytes). Random v4 (K2) settles at 70.4% density and 49.8% fragmentation, 40.4 B/row, and
  writes 429 B of WAL per row against v7's 305 (FPI 161 against 55). v4 stored as text (K4): 76.7 B/row PK and
  1,112 B/row WAL.
- In arrival order (rows reach the server up to 600 s after their recorded time), a v7 made by the client from the
  recorded time (K3co) behaves like v4 in the PK: 68.2% density, 49.5% fragmentation, 41.7 B/row. Server-made v7
  (K3o) stays at 90.0%. The composite `(stream_id, t)` key (K5o) falls to 54.5% density, 52.2 B/row.
- The secondary index on `t` drops from about 90% to 54% density in every arrival-order run, whatever the key.
- Insert rows/s: the five time-order runs (K1-K5) ran first and are slower than their arrival-order twins (K1 46,794
  against K1o 121,994, with identical PK sizes). The cause was not measured; compare rows/s only within one order.
- A 1% delete with cascade and VACUUM changes no PK size; densities move by at most 0.9 points.

### Step 4b: record-table keys and sequence burn (`run_records.py`; log `logs/records-run.log`, `logs/record_results.jsonl`; timed under the lock as `bench-records`, 08:56-09:25)

**Fixture (KB1-KB3, KB5).**
- A class-B table shaped like 5.2 `android_usage_events`: 50 streams × 200,000 rows = 10,000,000 rows,
  `recorded_at` ms, about 60 days.
- Uploads of 500 consecutive rows per stream, sent in upload-time order with the streams interleaved.
- 10% of uploads re-send an earlier upload of the same stream: 1,005,500 conflicts under `ON CONFLICT DO NOTHING`.

| option | key | rows/s | WAL B/row (FPI) | heap B/row | PK B/row (leaf density) | other index B/row (density) | stream-week read ms (buffers) | after deleting 10% and adding 1 M rows: PK B/row (density) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| a | PK (stream_id int4, record_id uuid v7) | 55,794 | 320.8 (53.5) | 84.5 | 72.4 (50.8%) | | 4.04 (496) | 79.7 (50.9%) |
| b | PK (stream_id int8, record_id v7) | 57,470 | 316.8 (41.2) | 84.5 | 72.4 (50.8%) | | 3.75 (496) | 79.7 (50.9%) |
| c | PK (stream_id, record_id v4) + index (stream_id, recorded_at) | 45,640 | 430.1 (95.9) | 84.5 | 52.4 (69.9%) | 31.6 (89.9%) | 1.89 (378) | 57.8 (69.6%) |
| d | int8 identity PK + UNIQUE (stream_id, record_id v7) | 58,793 | 381.9 (36.8) | 93.1 | 22.5 (90.0%) | 72.4 (50.8%) | 3.64 (518) | 24.7 + 79.7 |
| e | PK (stream_id, recorded_at, app_component_id, event_type), no record_id | 44,694 | 280.2 (29.7) | 68.3 | 72.3 (50.7%) | | 2.01 (443) | 79.5 (50.8%) |
| a_heap | option a on plain heap (KB5) | 36,248 | 274.6 (8.0) | 84.5 | 72.4 (50.8%) | | 3.77 (496) | 79.7 (50.9%) |

- **MEASURE-QUEUE 16:** the PK `(stream_id, record_id v7)` is **72.4 B/row at 50.8% leaf fill**, not 40.0 B at
  90%.
  - v7 ids grow within each stream, but with many streams interleaved the insert point is the right end of each
    stream's key range, in the middle of the index.
  - B-tree splits there are 50/50: only the index's rightmost page gets the fillfactor split.
  - E3 shows the same (69.1 B/row on real-shaped usage data). The 4.2/5.2 figures for this key should use about
    70 B/row.
- **MEASURE-QUEUE 17:** in this layout, v4 keys settle at **69.9%** (c), above the v7 keys' 50.8%.
  - The vendor's "68% full" is confirmed for v4.
  - v4 wrote 1.34× the WAL of v7 (430.1 against 320.8 B/row) and 1.8× the FPI bytes (95.9 against 53.5).
  - v7's advantage here is locality (fewer pages touched, fewer FPIs), not leaf density.
  - Step 4 (K2/K3 below) measures the single-stream case, where v7 appends at the rightmost page.
- KB2: deleting 10% and VACUUM leave the density unchanged. The 1 M new rows did not reuse the freed space: the
  heap size is unchanged, because the deleted participant's pages are not on the other streams' insert paths.
- KB3: every option reads a stream-week in 2-4 ms from 380-520 buffers. The separate time index (c) and the
  natural key (e) are fastest.
- KB5: tde_heap and heap give identical bytes. tde_heap wrote 46 B/row more WAL (FPI 53.5 against 8.0).
- The throughput pair is not usable: the plain-heap run (36,248 rows/s) was slower than tde_heap (55,794).
  - The step does not record per-option times, so whether the plain-heap run overlapped the offline Python test
    of the nanosecond change (`.work-nstest.py`, 09:12-09:14, single-threaded, no database, outside the lock) is not
    known.
  - Both options' rows/s are kept only as recorded.
  - Step 2's sensor loads and Q4 give the encryption cost instead.

**Sequence burn (KB4 and coordinator item 7's first half).**
- Fixture: 1,000 uploads of 500,000 rows across 50 streams, sent once and then 10 more times, with no client
  cache. Every upload goes through get-or-create of its stream and its app components, then inserts into option
  d's identity table.

| pattern | streams last_value / rows | components last_value / rows | records last_value / rows | first send s | 10 re-sends s |
|---|---:|---:|---:|---:|---:|
| `INSERT ... ON CONFLICT DO NOTHING RETURNING`, then SELECT | 11,000 / 50 | 1,441,011 / 14,956 | 5,500,000 / 500,000 | 9.0 | 99.5 |
| `INSERT ... ON CONFLICT DO SELECT RETURNING` (PG 19) | 11,000 / 50 | 1,441,011 / 14,956 | 5,500,000 / 500,000 | 9.4 | 81.1 |
| SELECT, then `INSERT ... WHERE NOT EXISTS ... ON CONFLICT DO NOTHING` for the missing (burn-free) | 50 / 50 | 14,956 / 14,956 | 500,000 / 500,000 | 8.3 | 49.6 |

- `ON CONFLICT`, including PG 19's `DO SELECT`, takes a sequence value for every row it tries. Under retries it
  burned 96× the rows in the components sequence and 11× in the records sequence.
- The burn-free pattern burned none and was the fastest on re-sends.
- The 1,000-replay version is `run_burn1000.py`, under MEASURE-QUEUE 24 below.



## MEASURE-QUEUE items, Mac (queue of 8 Dec: `run-queue.sh`, `logs/queue.log`; lock log `logs/timing-lock.log`)

Every step below ran under the shared timing lock (`bench_lock.py`), with its holder name and times in
`logs/timing-lock.log`. Item numbers are MEASURE-QUEUE.md's.

### Items 18, 19 (bytes part), 40: record tables today against proposed (`run_eventbytes.py`; `logs/eventbytes-run.log`, `logs/eventbytes_results.jsonl`; lock `bench-eventbytes`, 09:26-09:46)

Fixture:
- 100 devices × 30 days at the dedicated server's measured rows per device-day.
- Uploads every 6 hours, by COPY.
- Text values shaped like today's columns.
- Today: V1 columns, PK and indexes (no RLS or triggers). Proposed: PROPOSAL.md 5.2 frame plus family columns, PK
  `(stream_id, record_id v7)`.

| table | rows | today B/row (dedicated server) | proposed B/row: heap + PK = total | + lookups and uploads | proposal computed | today dump B/row (table/dump) | proposed dump B/row (table/dump) | WAL B/row today → proposed |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| usage | 321,000 | 584.1 (990.4) | 93.1 + 71.7 = **164.9** | 196.5 | 133 | 43.2 (13.5×) | 31.3 (5.3×) | 900 → 188 |
| screen_time | 2,469,000 | 683.7 (405.7) | 126.0 + 86.1 = **212.2** | 212.4 | 181 | 50.6 (13.5×) | 37.1 (5.7×) | 1003 → 301 |
| network | 891,000 | 410.0 (363.8) | 117.0 + 72.2 = **189.3** | 195.1 | 157 | 47.8 (8.6×) | 41.6 (4.5×) | 498 → 212 |
| notification | 288,000 | 387.2 (487.6) | 94.9 + 71.3 = **166.3** | 182.4 | 133 | 38.9 (10.0×) | 31.8 (5.2×) | 480 → 190 |
| upload_diagnostics | 240,000 | 449.8 (520.9) | 100.0 + 71.5 = **171.6** | 172.0 | 108 | 43.8 (10.3×) | 36.0 (4.8×) | 634 → 196 |
| settings | 69,000 | 433.0 (564.3) | 134.4 + 68.4 = **203.3** | 205.0 | 174 | 53.2 (8.1×) | 45.3 (4.5×) | 542 → 240 |
| battery | 63,000 | 426.8 (543.9) | 95.4 + 65.7 = **161.6** | 163.6 | 141 | 50.0 (8.5×) | 37.4 (4.3×) | 530 → 208 |

- **Item 18:** the proposed tables measure **162-212 B/row**, 20-60 B above the computed 108-181.
  - The difference is the PK: 65-72 B/row at about 51% leaf fill (Step 4b), where 5.2 assumed 40 B.
  - Heaps are within a few bytes of the computed figures.
- Fixture versus the dedicated server, today's layout:
  - heaps are within 10-50 B/row (usage 279 against 265);
  - indexes differ widely: usage 305 against 715 here, because the server's indexes carry history and bloat;
    Screen Time 400 against 115, because the fixture builds today's capture key on every row.
  - So "today" is compared on heaps; the proposed figures stand on their own.
- **Item 19:** rescale 3.3's record-table GB with these B/row. The rates are item 52's (tablet, or Cannot), so only
  the bytes factor is measured here.
- **Item 40:** `pg_dump -Fc` compresses the proposed record tables **4.3-5.7×** (table bytes / dump bytes), not
  about 3×. Today's tables compress 8-13.5×, because their text columns repeat.

### Item 8: pcodec in Rust, single core (`pco-bench/` (crate `pco = "=1.1.0"`, release, LTO), `pco_input.py`, `pco-bench.sh`; `logs/pco-bench.log`, `logs/pco_bench_results.jsonl`; locks `bench-pco-*`)

Method:
- Each burst is stored as S4c/S5 store it: `simple_compress` of x, y and z (f32) and of the offsets (i64), default
  ChunkConfig (level 8), with a 4-byte length prefix each.
- 10 runs per dataset; medians over the whole dataset.
- The input files are written by the benchmark's own dataset code. The Python binding's sizes are computed from the
  same bursts.

| dataset | readings (bursts) | B/reading x / y / z / offsets | encode s per M readings | decode s per M readings | bit-exact | same bytes as the Python binding | 1-min load average at the time |
|---|---:|---|---:|---:|---|---|---:|
| WISDM, 150 per burst | 1,098,207 (7,324) | 1.823 / 1.791 / 1.934 / 2.045 | 0.677 | 0.051 | yes | yes | 37.8 |
| HAPT accelerometer, 1,500 per burst | 1,122,772 (776) | 1.601 / 1.021 / 1.037 / 1.351 | 0.241 | 0.016 | yes | yes | 153.6 |
| HAPT gyroscope, 1,500 per burst | 1,122,772 (776) | 2.385 / 2.388 / 2.252 / 1.351 | 0.308 | 0.015 | yes | yes | 147.3 |

- The Rust crate writes the same bytes as the Python binding, so all byte figures elsewhere in this file hold for a
  Rust or JVM encoder on the same library version.
- 5.1's "encode 2.2 s, decode 0.07 s per million" was the Python path. The library call in Rust is 0.68 s and
  0.05 s at 150 per burst, and 0.24-0.31 s and 0.015 s at 1,500 per burst (fewer chunk headers per reading).
- CPU per second of collection: at the default schedule's 43,200 readings per sensor-day × 6 sensors (5.1's planning
  rate, pending item 1), encode is 0.68 s × 0.26 M = 0.18 s per device-day. At 50 Hz with 1,500-reading bursts it is
  0.24-0.31 s per million readings.
- Not measured here: amd64. The dedicated server is amd64; this figure is arm64 (Apple silicon). The load average
  was high while the HAPT runs ran: other agents' work on this Mac, outside the lock's scope. The runs are
  single-threaded on a 32-core machine.

### Item 24 (single-session part, proxy before build step 3), coordinator item 7: 1,000 replays (`run_burn1000.py`; `logs/burn1000-run.log`, `logs/burn1000_results.jsonl`; lock `bench-burn1000`, 09:49-10:13)

- Fixture: 50 streams × 2 uploads × 500 rows = 50,000 records (100 uploads), sent once and then replayed 1,000
  times through `run_records.py`'s write-path statements.

| pattern | streams last_value / rows | components last_value / rows | records last_value / rows | excess share (records) | 1,000 replays s |
|---|---:|---:|---:|---:|---:|
| burn-free (SELECT, then `INSERT ... WHERE NOT EXISTS ... ON CONFLICT DO NOTHING`) | 50 / 50 | 9,227 / 9,227 | 50,000 / 50,000 | **0** | 548.0 |
| naive `INSERT ... ON CONFLICT DO NOTHING` | 100,100 / 50 | 13,069,056 / 9,227 | 50,050,000 / 50,000 | 1,000× | 891.6 |

- **Pass:** single-session excess is 0 on all three sequences after 1,000 replays.
- The naive pattern burns one value per attempted row per replay. That is 13 M component values for 9,227 rows, so
  an int4 component sequence would run out after about 160,000 such replays of this 50-stream fixture (2^31 / 13,060 per replay).
- The concurrent part (8 sessions × 125 rounds from empty tables) runs after the queue (`run_burn_concurrent.py`,
  `late-queue2.sh`). Its 2-round smoke gave:
  - burn-free: excess 10 of 50 streams, 317 of 9,227 components, 0 of 50,000 records;
  - naive: 31×, 21.6× and 15×.
  - Under concurrency, two sessions that both miss the SELECT both reach `nextval`. The burn-free pattern burns
    only on those races.
- Concurrent part, full run (`run_burn_concurrent.py`; `logs/burn-concurrent.log`, `logs/burn_concurrent_results.jsonl`;
  lock `bench-burn-concurrent`, 16:30:12-16:42:25, post-restart): 8 sessions x 125 rounds, every session sending the
  whole fixture in its own shuffled order from empty tables, 1,000 replays in all, no errors.

| pattern | streams last_value / rows (excess) | components last_value / rows (excess) | records last_value / rows (excess) | seconds |
|---|---:|---:|---:|---:|
| burn-free | 57 / 50 (7, 14%) | 9,507 / 9,227 (280, 3.0%) | 50,000 / 50,000 (0) | 293.7 |
| naive | 100,000 / 50 (1,999x) | 13,056,000 / 9,227 (1,414x) | 50,000,000 / 50,000 (999x) | 438.0 |

  - The burn-free pattern's concurrent excess is the first-round races only (7 streams, 280 components, no records):
    later rounds find every row by the SELECT. That is item 24's measured tolerance: 14% of the stream sequence and
    3.0% of the component sequence once per new stream or component under 8-way races, 0 for records; it does not
    grow with replays. MEASURE-QUEUE's 1% fails for streams and components under this worst-case race; 0 holds
    for records and for every single-session replay.

### Items 33, 73-77: one-command checks (`mq-small.sh`; `logs/mq-small.log`; lock `bench-mqsmall`, 10:14-10:16)

| item | check | result |
|---|---|---|
| 33 | 1,000,000 random float32 values written as CSV text (Java `Float.toString` form), read with pandas 3.1.2 | default `read_csv` gives float64, and **975,773 of 1,000,000 (97.6%)** differ from the float32 value as a double; narrowed back to float32 all 1,000,000 are bit-exact; `dtype=float32` gives 0 differences. "Most" holds: 97.6% |
| 74 | `SELECT system_identifier FROM pg_control_system()` against `pg_controldata` | equal (7716910745246904347) |
| 75 | `uuid_extract_timestamp` on v4, v7, v8 (and v1) | NULL for v4 and v8; a time for v7 and for v1. Pass |
| 76 | `ANALYZE ONLY sb_s5` on the partitioned S5 parent | the parent's `last_analyze` moved (16:14:53 → 16:14:55), the three partitions' did not; 6 `pg_statistic` rows for the parent. Pass |
| 77 | `DETACH PARTITION ... CONCURRENTLY` with a DEFAULT partition | refused: `cannot detach partitions concurrently when a default partition exists`; after dropping the DEFAULT, it succeeds. Pass |
| 73 | Flyway 11.20.3, `V2__idx.sql` = `CREATE INDEX CONCURRENTLY`, with and without `V2__idx.sql.conf` (`executeInTransaction=false`) | **both failed** after the server's `lock_timeout` (30 s): `canceling statement due to lock timeout, waiting for ShareLock on virtual transaction`, leaving an INVALID index `fw_t_v_idx`. The statement ran outside a transaction in both cases (Flyway recognises it as non-transactional even without the conf). It waited for a transaction Flyway itself holds open |

### Nanosecond device times (coordinator, 8 Dec; item 5 on the tablet; `ns_times.py`, `tablet_ds.py`, `run_sensor.py` S5ns/S6bns; logs `logs/tablet-rerun-runs.log`, `logs/ns-*.log`)

**The decision.** The user decided device times are stored losslessly to the nanosecond: a timestamptz floored to
the microsecond plus a 0-999 ns remainder. For bursts the offsets inside the payload become nanoseconds.

**How it is stored here.**
- S5ns: `burst_start` stays the floored microsecond. The payload's offsets are int64 nanoseconds from
  `burst_start × 1000`, so the first offset is the burst start's 0-999 ns remainder. They go through pcodec like
  the other arrays.
- S6bns does the same from `first_t`. No column is added.

**Checks.**
- After load, and after erasure plus cutoff, every stored nanosecond time is decoded and compared with the source:
  `ns_exact_load`, `ns_exact_after_erasure`.
- The microsecond check of the harness runs as well.

**Where the nanoseconds come from.**
- Tablet: the battery agent's raw exports (`runs/<condition>/raw/<sensor>.bin`), which hold the app's stored
  wall-clock epoch nanoseconds, used as they are.
- Those times have real sub-µs digits: 779-796 distinct values of `t mod 1000` in 1,927 readings.
- Spacing at 5 Hz is 199.587 ms with a 5-95% spread of ±23 µs. So the wall-clock part (`Instant.now()` in
  `SensorGateway.wallClockTimestamp`, chronicle 5c1ba7fc) has at least microsecond resolution on this tablet. There
  is no millisecond jitter.
- For the 1,500-per-burst datasets (WISDM, HAPT), `ns_times.add_ns` builds times the way that function does:
  - sensor timestamp with ns digits;
  - a 0.5-8 ms callback age;
  - `Instant.now()` truncated to 1 ms (`android-ms`) or 1 µs (`android-us`).
  - The tablet matches `android-us`.

<!-- TABLE nsburst -->
| source | readings | bursts (median size) | S5 payload B/reading us → ns (+) | S5 total B/reading us → ns | S6b payload B/reading us → ns (+) | S6b total us → ns | WAL B/reading S5 us → ns | ns times bit-exact load / after erasure | log |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| hapt_acc_1500_ns-android-ms | 1,122,772 | 776 (1500) | 5.11 → 6.35 (+1.24) | 5.96 → 7.32 | 4.39 → 5.64 (+1.25) | 4.66 → 5.95 | 5.7 → 7.1 | yes | logs/sensor_results_hapt_acc_1500_ns-android-ms.jsonl |
| hapt_acc_1500_ns-android-us | 1,122,772 | 776 (1500) | 5.01 → 6.26 (+1.25) | 5.87 → 7.25 | 4.30 → 5.54 (+1.25) | 4.56 → 5.85 | 5.6 → 7.0 | yes | logs/sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_gyro_1500_ns-android-ms | 1,122,772 | 776 (1500) | 8.47 → 9.72 (+1.24) | 9.51 → 10.77 | 6.97 → 8.22 (+1.25) | 7.33 → 8.62 | 9.3 → 10.7 | yes | logs/sensor_results_hapt_gyro_1500_ns-android-ms.jsonl |
| hapt_gyro_1500_ns-android-us | 1,122,772 | 776 (1500) | 8.38 → 9.62 (+1.25) | 9.40 → 10.73 | 6.88 → 8.12 (+1.25) | 7.23 → 8.53 | 9.2 → 10.6 | yes | logs/sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| tablet-acc30-accelerometer_ns-given | 108,818 | 120 (899) | 3.59 → 4.83 (+1.24) | 7.45 → 9.03 | 2.75 → 4.00 (+1.25) | 3.84 → 5.12 | 4.5 → 6.0 | yes | logs/sensor_results_tablet-acc30-accelerometer_ns-given.jsonl |
| tablet-acc50-accelerometer_ns-given | 180,906 | 121 (1499) | 2.11 → 3.36 (+1.25) | 4.53 → 5.57 | 1.91 → 3.16 (+1.25) | 2.58 → 3.85 | 2.7 → 4.1 | yes | logs/sensor_results_tablet-acc50-accelerometer_ns-given.jsonl |
| tablet-current-accelerometer_ns-given | 1,927 | 13 (148) | 5.66 → 6.89 (+1.24) | 72.27 → 72.27 | 4.17 → 5.41 (+1.24) | 38.26 → 63.77 | 20.5 → 20.7 | yes | logs/sensor_results_tablet-current-accelerometer_ns-given.jsonl |
| tablet-current-gravity_ns-given | 1,922 | 13 (148) | 8.14 → 9.39 (+1.25) | 72.46 → 72.46 | 7.52 → 8.76 (+1.24) | 63.93 → 63.93 | 21.9 → 25.1 | yes | logs/sensor_results_tablet-current-gravity_ns-given.jsonl |
| tablet-current-gyroscope_ns-given | 1,926 | 13 (148) | 3.94 → 5.18 (+1.24) | 68.05 → 68.05 | 3.00 → 4.24 (+1.24) | 34.03 → 38.28 | 16.3 → 15.9 | yes | logs/sensor_results_tablet-current-gyroscope_ns-given.jsonl |
| tablet-current-linearAcceleration_ns-given | 1,924 | 13 (148) | 9.46 → 10.69 (+1.24) | 72.38 → 76.64 | 8.58 → 9.83 (+1.25) | 63.87 → 68.12 | 25.0 → 28.6 | yes | logs/sensor_results_tablet-current-linearAcceleration_ns-given.jsonl |
| tablet-current-magnetometer_ns-given | 1,937 | 13 (149) | 7.75 → 8.99 (+1.24) | 71.90 → 71.90 | 6.39 → 7.63 (+1.24) | 63.44 → 63.44 | 21.1 → 25.3 | yes | logs/sensor_results_tablet-current-magnetometer_ns-given.jsonl |
| tablet-current-rotationVector_ns-given | 1,913 | 13 (147) | 7.78 → 9.01 (+1.23) | 72.80 → 72.80 | 7.13 → 8.37 (+1.24) | 64.23 → 64.23 | 24.9 → 24.4 | yes | logs/sensor_results_tablet-current-rotationVector_ns-given.jsonl |
| tablet-gated_acc30-accelerometer_ns-given | 88,266 | 99 (899) | 3.69 → 4.93 (+1.24) | 8.17 → 9.65 | 2.83 → 4.07 (+1.25) | 4.18 → 5.48 | 4.8 → 6.4 | yes | logs/sensor_results_tablet-gated_acc30-accelerometer_ns-given.jsonl |
| tablet-m6_50_cipher-accelerometer_ns-given | 183,960 | 123 (1497) | 2.19 → 3.43 (+1.25) | 4.50 → 5.61 | 1.90 → 3.15 (+1.25) | 2.58 → 3.83 | 2.8 → 4.2 | yes | logs/sensor_results_tablet-m6_50_cipher-accelerometer_ns-given.jsonl |
| tablet-m6_50_cipher-gravity_ns-given | 185,340 | 123 (1509) | 5.79 → 7.04 (+1.25) | 7.91 → 9.90 | 5.60 → 6.85 (+1.25) | 6.45 → 7.73 | 6.7 → 8.1 | yes | logs/sensor_results_tablet-m6_50_cipher-gravity_ns-given.jsonl |
| tablet-m6_50_cipher-gyroscope_ns-given | 185,112 | 127 (1507) | 1.50 → 2.75 (+1.25) | 3.54 → 5.40 | 1.35 → 2.60 (+1.25) | 1.99 → 3.27 | 2.1 → 3.5 | yes | logs/sensor_results_tablet-m6_50_cipher-gyroscope_ns-given.jsonl |
| tablet-m6_50_cipher-linearAcceleration_ns-given | 185,315 | 123 (1509) | 8.23 → 9.47 (+1.25) | 10.87 → 12.69 | 7.85 → 9.10 (+1.25) | 8.75 → 10.08 | 9.3 → 10.7 | yes | logs/sensor_results_tablet-m6_50_cipher-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_cipher-magnetometer_ns-given | 185,574 | 123 (1511) | 3.90 → 5.14 (+1.25) | 6.05 → 7.24 | 2.93 → 4.17 (+1.25) | 3.62 → 4.90 | 4.6 → 5.9 | yes | logs/sensor_results_tablet-m6_50_cipher-magnetometer_ns-given.jsonl |
| tablet-m6_50_cipher-rotationVector_ns-given | 185,087 | 123 (1507) | 5.59 → 6.84 (+1.25) | 7.57 → 9.91 | 5.41 → 6.65 (+1.25) | 6.24 → 7.52 | 6.4 → 7.8 | yes | logs/sensor_results_tablet-m6_50_cipher-rotationVector_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer_ns-given | 184,149 | 123 (1497) | 2.34 → 3.58 (+1.24) | 4.58 → 5.83 | 2.03 → 3.28 (+1.25) | 2.71 → 3.96 | 3.0 → 7.4 | yes | logs/sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-gravity_ns-given | 185,012 | 123 (1505) | 5.87 → 7.11 (+1.25) | 7.97 → 9.92 | 5.69 → 6.94 (+1.25) | 6.55 → 7.79 | 6.7 → 8.1 | yes | logs/sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope_ns-given | 184,833 | 126 (1504) | 1.56 → 2.81 (+1.25) | 3.59 → 5.45 | 1.41 → 2.66 (+1.25) | 2.04 → 3.32 | 2.1 → 3.5 | yes | logs/sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration_ns-given | 185,010 | 123 (1505) | 8.33 → 9.58 (+1.25) | 10.89 → 12.71 | 8.00 → 9.24 (+1.25) | 8.90 → 10.23 | 9.4 → 10.7 | yes | logs/sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer_ns-given | 185,264 | 123 (1507) | 3.80 → 5.05 (+1.24) | 5.88 → 7.16 | 2.90 → 4.15 (+1.25) | 3.58 → 4.86 | 4.5 → 5.9 | yes | logs/sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector_ns-given | 184,777 | 123 (1503) | 5.66 → 6.91 (+1.24) | 7.63 → 9.93 | 5.48 → 6.73 (+1.25) | 6.34 → 7.63 | 6.5 → 7.9 | yes | logs/sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| tablet-motion6_50-accelerometer_ns-given | 196,518 | 132 (1497) | 2.08 → 3.33 (+1.25) | 4.38 → 5.29 | 1.84 → 3.08 (+1.25) | 2.46 → 3.75 | 2.6 → 4.0 | yes | logs/sensor_results_tablet-motion6_50-accelerometer_ns-given.jsonl |
| tablet-motion6_50-gravity_ns-given | 197,931 | 132 (1509) | 5.78 → 7.02 (+1.25) | 7.78 → 9.77 | 5.58 → 6.83 (+1.25) | 6.37 → 7.66 | 6.6 → 8.0 | yes | logs/sensor_results_tablet-motion6_50-gravity_ns-given.jsonl |
| tablet-motion6_50-gyroscope_ns-given | 197,673 | 133 (1506) | 1.48 → 2.72 (+1.24) | 3.48 → 5.30 | 1.31 → 2.56 (+1.25) | 1.91 → 3.19 | 2.1 → 3.4 | yes | logs/sensor_results_tablet-motion6_50-gyroscope_ns-given.jsonl |
| tablet-motion6_50-linearAcceleration_ns-given | 197,942 | 132 (1509) | 8.17 → 9.42 (+1.25) | 10.80 → 12.54 | 7.71 → 8.96 (+1.25) | 8.57 → 9.89 | 9.3 → 10.6 | yes | logs/sensor_results_tablet-motion6_50-linearAcceleration_ns-given.jsonl |
| tablet-motion6_50-magnetometer_ns-given | 198,219 | 132 (1511) | 3.71 → 4.96 (+1.24) | 5.66 → 6.98 | 2.92 → 4.17 (+1.25) | 3.55 → 4.92 | 4.4 → 5.7 | yes | logs/sensor_results_tablet-motion6_50-magnetometer_ns-given.jsonl |
| tablet-motion6_50-rotationVector_ns-given | 197,735 | 132 (1507) | 5.58 → 6.82 (+1.25) | 7.46 → 9.78 | 5.39 → 6.64 (+1.25) | 6.17 → 7.46 | 6.4 → 7.8 | yes | logs/sensor_results_tablet-motion6_50-rotationVector_ns-given.jsonl |
| wisdm_1500_ns-android-ms | 1,098,207 | 735 (1500) | 6.14 → 7.39 (+1.25) | 6.93 → 8.53 | 6.72 → 7.96 (+1.24) | 7.07 → 8.36 | 6.8 → 8.2 | yes | logs/sensor_results_wisdm_1500_ns-android-ms.jsonl |
| wisdm_1500_ns-android-us | 1,098,207 | 735 (1500) | 6.08 → 7.33 (+1.24) | 6.85 → 8.50 | 6.66 → 7.91 (+1.25) | 7.01 → 8.30 | 6.8 → 8.1 | yes | logs/sensor_results_wisdm_1500_ns-android-us.jsonl |
<!-- /TABLE nsburst -->

- Not loaded: `runs/raw3_50/raw` (battery agent, written 17:43 with `DONE`). Its `.meta` files list 182,676
  (accelerometer), 183,760 (gyroscope) and 184,050 (magnetometer) rows of 20 bytes, but `accelerometer.bin` is 0
  bytes and `gyroscope.bin`/`magnetometer.bin` 65,520 bytes (3,276 rows). `tablet_ds.py` fails on them (IndexError,
  `logs/tablet-rerun-runs.log`). `logs/tablet-rerun.log` prints "exit 0" for these: its `end ... exit $?` takes `$?`
  after `$(date)` ran inside the same `echo`, so the exit codes in that log (and in `s52-run.sh`'s lines in
  `logs/queue3.log`) are `date`'s, not the run's; results were read from the run logs. The scripts that capture
  `rc=$?` first (`step()` in the queue scripts, `gaps-run.sh`, `s5final-150b.sh`) are not affected.

**Reading the table.**
- The payload column is the figure to use.
  - The tablet's "current" exports are 13 bursts per sensor (about 1,900 readings), so their total bytes per
    reading are page overhead, not layout.
  - The 1,500-per-burst rows have about 1.1 M readings each.
- Nanosecond offsets add **1.23-1.25 B per reading** on every tablet sensor, in both S5 and S6b. That is the
  entropy of the sub-µs digits: about 10 bits per reading.
- The rotation vector keeps its first three floats here; its other two are not stored by the S5 codec in this
  benchmark.
- Every row, tablet or 1,500-per-burst, adds 1.23-1.25 B per reading for nanoseconds; `android-ms` and
  `android-us` time models differ by at most 0.1 B/reading in the microsecond figure and not in the increment.
  All ns round trips are bit-exact after load and after erasure plus cutoff.
- These rows are also Step 2's S5/S6b at 1,500 per burst (WISDM, HAPT accelerometer and gyroscope; the "us" column)
  and item 5 on the tablet's own data at real burst sizes: the 50 Hz conditions (acc50, motion6_50, m6_50_plain)
  cut about 1,500-reading bursts, where S5's payload is 1.5-8.3 B/reading depending on the sensor (gyroscope
  lowest, linear acceleration highest), 2.1-3.6 B/reading for the accelerometer. The 1,500-per-burst runs and the
  tablet conditions after `current`/`acc30` ran after the restart (locks `bench-burst-rerun-*`, `bench-ns-*`,
  `bench-tablet-*` in `logs/timing-lock.log`, 14:40-15:48); the table holds bytes, not timings.


### Items 6, 7, 9, 10: burst size, TOAST and REPACK on a 1,500-reading partition (`run_burstsizes.py`; `logs/burst-sizes.log`, `logs/burstsizes_results.jsonl`, files `logs/files/burst-1500-*.bin`; lock `bench-burstsizes`, 10:17-10:19)

**Fixture.**
- UCI HAPT accelerometer and gyroscope (Galaxy S II, 50 Hz, float32 as delivered), 1,122,772 readings per sensor,
  cut into bursts of 150, 900 and 1,500.
- S5 (pcodec payload, partitioned by receive month) in three variants:
  - default storage;
  - `STORAGE EXTERNAL` with `toast_tuple_target = 8160`;
  - default plus a `burst_uuid uuid` column (item 9).

| source | readings per burst | variant | payload B/reading | heap | TOAST + its index | PK | **total** | rows in TOAST | rows lz4-compressed by PostgreSQL | dump B/reading | bit-exact load / after erasure |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| hapt_acc | 150 | default | 6.56 | 7.25 | 0.02 | 0.34 | **7.70** | 0/7514 | 0 | 6.63 | yes / yes |
| hapt_acc | 150 | external8160 | 6.56 | 7.25 | 0.02 | 0.33 | **7.69** | 0/7514 | 0 | 6.62 | yes / yes |
| hapt_acc | 150 | uuid | 6.56 | 7.38 | 0.02 | 0.34 | **7.82** | 0/7514 | 0 | 6.80 | yes / yes |
| hapt_acc | 900 | default | 5.16 | 0.11 | 5.73 | 0.09 | **6.10** | 1261/1277 | 1240 | 5.68 | yes / yes |
| hapt_acc | 900 | external8160 | 5.16 | 6.46 | 0.09 | 0.09 | **6.79** | 5/1277 | 0 | 5.68 | yes / yes |
| hapt_acc | 900 | uuid | 5.16 | 0.12 | 5.74 | 0.09 | **6.13** | 1261/1277 | 1240 | 5.71 | yes / yes |
| hapt_acc | 1500 | default | 5.01 | 0.08 | 5.54 | 0.07 | **5.87** | 763/776 | 682 | 5.57 | yes / yes |
| hapt_acc | 1500 | external8160 | 5.01 | 3.39 | 2.60 | 0.07 | **6.24** | 290/776 | 0 | 5.57 | yes / yes |
| hapt_acc | 1500 | uuid | 5.01 | 0.08 | 5.55 | 0.07 | **5.88** | 763/776 | 682 | 5.59 | yes / yes |
| hapt_gyro | 150 | default | 9.46 | 10.40 | 0.02 | 0.33 | **10.84** | 0/7514 | 0 | 10.02 | yes / yes |
| hapt_gyro | 150 | external8160 | 9.46 | 10.40 | 0.02 | 0.33 | **10.84** | 0/7514 | 0 | 10.02 | yes / yes |
| hapt_gyro | 150 | uuid | 9.46 | 10.52 | 0.02 | 0.33 | **10.96** | 0/7514 | 0 | 10.20 | yes / yes |
| hapt_gyro | 900 | default | 8.42 | 0.11 | 9.63 | 0.09 | **10.00** | 1265/1277 | 678 | 9.37 | yes / yes |
| hapt_gyro | 900 | external8160 | 8.42 | 3.68 | 6.36 | 0.09 | **10.29** | 662/1277 | 0 | 9.36 | yes / yes |
| hapt_gyro | 900 | uuid | 8.42 | 0.12 | 9.59 | 0.09 | **9.97** | 1265/1277 | 678 | 9.40 | yes / yes |
| hapt_gyro | 1500 | default | 8.38 | 0.07 | 9.09 | 0.07 | **9.41** | 766/776 | 286 | 9.36 | yes / yes |
| hapt_gyro | 1500 | external8160 | 8.38 | 1.49 | 7.65 | 0.07 | **9.39** | 561/776 | 0 | 9.36 | yes / yes |
| hapt_gyro | 1500 | uuid | 8.38 | 0.08 | 9.11 | 0.07 | **9.43** | 766/776 | 286 | 9.38 | yes / yes |

**Item 6.**
- At 1,500 per burst with default storage, 98% of rows go to TOAST.
- PostgreSQL's lz4 still compresses most of them: 682 of 776 accelerometer payloads; pcodec output is not
  incompressible to lz4 at the chunk level.
- Per-row overhead (total minus payload) per reading:

| readings per burst | accelerometer | gyroscope |
|---:|---:|---:|
| 150 | 1.14 | 1.38 |
| 900 | 0.94 | 1.58 |
| 1,500 | 0.86 | 1.03 |

- The overhead does not fall to a sixth or a tenth, as 3.3 computed. The TOAST chunk headers and the TOAST index
  replace the inline row overhead.
- `STORAGE EXTERNAL` with target 8160 keeps 900-reading payloads inline: 5 of 1,277 rows out of line, TOAST
  0.09 B/reading, which passes section 14's 0.1 B rule. But the total is **larger**:
  - accelerometer: 6.79 against 6.10 B/reading;
  - gyroscope: 10.29 against 10.00.
  - One 6-7 KB row per 8 KB page leaves the rest of the page empty, and lz4 no longer runs.
  - On bytes, default storage wins at 900 and 1,500.

**Item 9:** a `uuid` per burst costs:

| readings per burst | accelerometer, B/reading | gyroscope, B/reading |
|---:|---:|---:|
| 150 | 0.12 | 0.12 |
| 900 | 0.03 | -0.03 (noise) |
| 1,500 | 0.01 | 0.02 |

- The computed figure was 0.39 B at 150. The measured 0.12 is 16 B / 150 plus alignment.

**Item 10.** The fixed part of a burst row, from `pageinspect` `heap_page_items` (in the item 10 lines of the log):
- Inline row: `lp_len − octet_length(payload)` = **52 B** on every row (24 B tuple header, key columns, varlena
  header, alignment), plus the 4 B line pointer: 56 B in all.
- TOASTed row: `lp_len` 68 B. That is 50 B of fixed part plus the 18 B TOAST pointer.
- 5.1's 72 B becomes 56 B inline. Out of line the cost is 68 + 4 B in the heap plus TOAST chunk overhead.

**Item 7** (`sb_s5_2026_10`, accelerometer, 1,500 per burst, 201 of 206 payloads in TOAST):

| step | heap | TOAST | TOAST index | PK |
|---|---|---|---|---|
| before | encrypted | encrypted | encrypted | encrypted |
| after `REPACK (CONCURRENTLY)` | encrypted | encrypted | **plaintext** (B-tree magic in block 0; 201 of 201 chunk ids readable) | encrypted |
| after `REINDEX INDEX CONCURRENTLY` of the TOAST index | encrypted | encrypted | **plaintext** | encrypted |
| after the pg_repack client (`pg_repack -t sb_s5_2026_10`) | encrypted | encrypted | encrypted | encrypted |

- Bit-exact after all steps: 855,560 readings, 5 streams.
- **Fail for the plan as written** (REPACK then TOAST-index REINDEX). This is the same result as the Step 1
  correction above, now on a real 1,500-reading partition.
- The upkeep step for a TOASTed partition is the pg_repack client, followed by a `pg_tde_is_encrypted` check of the
  TOAST index.

### Items 15, 20, 21, 22, 25: event-table variants (`run_eventvariants.py`; `logs/event-variants.log`, `logs/eventvariants_results.jsonl`; lock `bench-eventvariants`, 10:19-11:04)

**Item 15** (Step 3's 1,000,237 usage events with v7 ids, loaded by COPY in their upload batches).

| layout | heap B/row | indexes B/row | **total B/row** | computed in 5.2 |
|---|---:|---:|---:|---:|
| N1: today's 15 columns, two indexes (UNIQUE (study_id, participant_id, client_event_id) 198.4 + (study_id, participant_id, event_timestamp) 132.8) | 273.6 | 331.2 | **604.8** | 469 |
| N2: stream frame, text inline, PK (stream_id, record_id) | 166.1 | 69.1 | **235.3** | 212 |
| L: N2 with zone, app component and device user in insert-only lookups | 93.1 | 69.1 | **162.2** (173.4 with lookups) | 133 |

- L with its lookups is 26.3% smaller than N2, so section 14's 25% rule **picks L**.
- The 1,000-event smoke run of the same script had picked N2. At full size the per-stream lookups are a smaller
  share.
- All three are above the computed figures, by the PK difference of Step 4b: 69 B against 40.

**Item 20:** `uploads` is **150.2 B/row**, against 146 computed (1,000,000 rows: heap 93.1, PK 22.5,
`(device_id, received_at)` 34.5).
- The fixture is 200 devices × 635 uploads per device-day with every column filled. The tablet's upload log does
  not exist yet.
- All columns are fixed-width, so only NULLs would change it.

**Item 21:** `utc_offset_minutes` adds **8.68 B/row on usage and 8.11 B/row on notifications**.
- It costs 0 on screen_time, network, settings and battery, where it lands in alignment padding.
- 5.2's "no row grows" holds for four of six tables. Usage and notification need their column order rechecked: a
  smallint placed next to the other 2-byte columns.
- Item 21 with the user's choice, `offset_seconds int4` (coordinator, 8 Dec; `run_eventvariants.py 21s`;
  `logs/item21s.log`, `logs/eventvariants_results.jsonl`; smoke 5,000 rows, then 100,000 rows; lock
  `bench-item21s-smoke`, `bench-item21s`, 15:47:47-15:50:37, post-restart):

| table | none: heap / total B/row | int2 minutes: heap / total | int4 seconds: heap / total |
|---|---|---|---|
| usage | 84.46 / 153.11 | 93.14 / 161.79 (+8.68) | 93.14 / 161.79 (+8.68) |
| notification | 86.75 / 155.65 | 94.86 / 163.76 (+8.11) | 94.86 / 163.76 (+8.11) |

  int4 seconds costs the same as int2 minutes on both tables: the row's tuple is padded to 8 bytes, so a 2- or
  4-byte column crosses the same 8-byte boundary.

**Item 22:** the 7 booleans as one smallint bitmask save **8.26 B/row** on `android_settings_snapshots`.
- That is 14,065,664 B on 1,702,000 rows (200 devices × 370 days × 23), about 14 MB per 12 months at 200
  devices.
- The computed figures were 6 B/row and about 10 MB.

**Item 25:** one device-day of 635 uploads, each getting-or-creating its streams, and the device-day's event rows
interning their lookups.

| pattern | day 1 excess (streams, app components, screen-time items, zones, device users) | day 2 sequence advance (steady state) |
|---|---|---:|
| `INSERT ... ON CONFLICT DO NOTHING` | 4,646 (4,338, 121, 169, 15, 3) | **5,134** (streams 4,349) |
| burn-free (SELECT, `INSERT ... WHERE NOT EXISTS`, SELECT) | 0 | **0** |

- The measured burn per device-day is 5,134, against lead8's computed 4,445. That is about 375 M values a year at
  200 devices.
- The burn-free path burns none.

**Item 73 retest** (`mq-flyway2.sh`; `logs/mq-flyway2.log`; lock `bench-flyway2`):

| `V2__idx.sql.conf` (`executeInTransaction=false`) | `-postgresql.transactional.lock` | result | seconds | index |
|---|---|---|---:|---|
| present | true (default) | lock timeout | 37 | INVALID |
| present | false | applied | 3 | valid |
| absent | true (default) | lock timeout | 33 | INVALID |
| absent | false | applied | 2 | valid |

- **Item 73 result:** `executeInTransaction=false` is accepted, but it is neither sufficient nor needed. Flyway
  11.20.3 already runs `CREATE INDEX CONCURRENTLY` outside a transaction ("[non-transactional]").
- What decides it is `postgresql.transactional.lock` (`flyway.postgresql.transactional.lock=false`).
  - With the default (true), Flyway holds its schema-history lock in an open transaction on a second connection.
  - `CREATE INDEX CONCURRENTLY` waits for that transaction. Without the Compose `lock_timeout` of 30 s it would
    wait forever.
  - On failure it leaves an INVALID index that a rerun must drop first.
- 8's migration setting should be `postgresql.transactional.lock=false`, with the `.sql.conf` optional.

### Items 47, 48, 49, 50 and coordinator item 3: what pg_tde leaves in plaintext (`tde-coverage.sh`; `logs/tde-coverage.log`; lock `bench-tdecoverage`, 11:08)

| item | test | result |
|---|---|---|
| 47 | `tde_heap` tables of 200,000 marker strings each, `work_mem = 64kB`, a sort and a hash join held open by cursors, then a grep of `base/pgsql_tmp` | **temp files are plaintext**: 200,834 marker hits during the sort and 192,362 during the hash join. The plain-heap control sort gives the same 200,834. 12.3's verdict line: temp files of sorts and hashes over encrypted tables are not encrypted |
| 48 | `ANALYZE` of a `tde_heap` table whose most common value is a marker, `CHECKPOINT`, grep of `pg_statistic`'s file (`base/16384/2619`) | **pg_statistic is plaintext**: the MCV value and the histogram markers are in its file; the table's own file has none |
| 49 | unique violation, CHECK failure and cancelled statement, each with a marker | **Compose settings** (`log_error_verbosity=terse`, `log_min_error_statement=panic`): 0 marker lines in `docker logs`, only the ERROR lines with sqlstate. **Defaults**: 5 marker lines (DETAIL with the key or row, STATEMENT with the SQL). Pass for the Compose settings |
| 50 | the keyring file is a plaintext key on the system disk | covered by item 70 (below): a new container with only the kit's keyring file and the backup restores and reads the data, and with an empty keyring it does not start |

**TOAST index follow-up** (coordinator item 3; partitions `ti_p1`, `ti_p2` and plain table `ti_plain`, each with
TOASTed rows):
- `REPACK (CONCURRENTLY)` leaves all three TOAST indexes plaintext.
- The pg_repack client re-encrypts the ones it repacks (`ti_p1`, `ti_plain`).
- `REINDEX INDEX CONCURRENTLY` keeps an encrypted index encrypted, but does not encrypt a plaintext one.
- `VACUUM FULL` leaves `ti_p2` plaintext. `ALTER TABLE ... SET ACCESS METHOD tde_heap` encrypts it.
- The pg_repack client on the parent (`--parent-table`) re-encrypts every partition's TOAST index.
- The same as the Step 1 correction and item 7.

### Item 59 follow-up: `pgbackrest verify` on this benchmark's own repositories

- The restore from the two Linux repositories that gave error 029 is not run here. At the user's request their
  machine (`chronicle-storage-test`) is being deleted, and the Linux agent reproduces xfs and NFS no_root_squash in a
  fresh machine and restores there.
- On the Mac, `pgbr-verify.sh` runs `pgbackrest verify` after the backup steps on:
  - backup-smoke's repo1, whose restore is backup-smoke's PITR restore (item 43);
  - the 30-day repository of item 41/43, whose restore is `emergency-kit.sh`'s C part (item 70: fingerprint and
    `pg_tde_is_encrypted` check).
- If verify reports [029] on either, that repository's restore result answers whether it comes back bit-exact and
  encrypted.

## Interruption: OrbStack restart, 8 Dec 12:28 (user's order)

- Every container stopped, `schema-bench-pg19` included. Restarted with `docker restart` (`server.sh restart`) at
  12:29:59 local (18:29:59 UTC); database, keyring and settings intact (`pg_tde.wal_encrypt` off, `archive_mode` off, as before).
- Invalid and rerun: the scale step (died in its monthly part at item 13; `logs/scale-run.crashed.log`) and walenc10
  (started 12:28:43, killed; `logs/walenc10-run.crashed.log`). Leftovers dropped: `sc_month*` tables and the restore
  database `r_s5_hapt_acc_1500_default` left by the 09:25 burst failure.
- Kept from the crashed scale run: item 36 (record tables next to the 200-device month; it finished before the crash
  and is not rerun, `run_scale.py --skip36`). Items 11, 12, 35 are measured again in the rerun; the crashed run's
  figures are in `logs/scale_results.jsonl` before the line `{"part": "monthly", "error": ...}`.
- The rest of `run-queue.sh` and every follow-up queue run from `run-queue2.sh` (log `logs/queue2.log`), each step
  under the timing lock.

## Runs outside the timing lock (`logs/outside-lock-runs.log`)

| when (8 Dec) | what | timing affected |
|---|---|---|
| 07:48-08:33 | smoke runs of the queue scripts (eventbytes, burstsizes, eventvariants, tde-coverage, scale, storage-move, backup30, emergency-kit, export_parity) | Step 4 keys run (lock `bench-step4-keys`); rerun as `keys-rerun` in `run-queue2.sh` |
| 08:37-08:38 | `run_hot.py --small` (2,000 uploads) | Step 4 keys run, as above |
| 09:12-09:14 | `.work-nstest.py` (offline Python, no database) | records step, CPU only |
| 10:14:06-10:14:23 | `run_burn_concurrent.py --small` (8 database sessions) | the capacity-model agent's C1 (it held the lock 10:13:22-10:14:27); C1 timing should be rerun |

## Timing after the OrbStack restart (coordinator check; `restart-check.sh`, log `logs/restart-check.log`; lock `restart-check`, 14:33:13-14:34:08)

Question: are timings after the 12:28 restart about 1.8x slower (monthly load 465 s against 260 s)? Two short steps
timed under the lock before the restart were rerun under the lock after it.

| control | before restart | after restart | logs |
|---|---|---|---|
| pcodec 1.1.0 in Rust, HAPT acc 1,500/burst, 10 runs, host CPU only (no Docker) | encode 0.2412, decode 0.0156 s/M readings | encode 0.2295, decode 0.0149 s/M | `logs/pco_bench_results.jsonl`, `logs/pco_bench_results.postrestart.jsonl` |
| `run_burstsizes.py`, 18 loads of 1,277-7,514 rows (items 6, 7, 9, 10) | lock `bench-burstsizes` 10:17-10:19 | 14:33:17-14:34:08 | `logs/burst-sizes.log`, `logs/burstsizes_results.prerestart.jsonl` against `logs/burst-sizes.postrestart.log`, the last 18 records of `logs/burstsizes_results.jsonl` |
| burstsizes load time, before / after | | median 2.7x faster after (1.1x to 9.7x) | same |
| burstsizes week download (client) | 6-21 ms | 5-15 ms | same |
| burstsizes dump / restore | 0.42-0.96 s / 0.24-1.56 s | 0.36-0.96 s / 0.15-1.37 s | same |
| sizes | | 17 of 18 identical B/reading; the first (S5 hapt_acc 150 default) 7.705 -> 7.690 | same |

- Nothing is slower after the restart; the database steps are faster. The monthly load's 465 s is one pause: rows
  3M-5M took 293 s (12:34:21-12:39:14), every other million took 16-24 s (before the restart: 20-36 s). The flat load
  (13:48-13:51, same 10.4 M rows) ran at a steady 14-23 s per million with no pause. Item 11 downloads after the
  restart: 159-176 ms, before: about 197 ms.
- During the pause the other 71 containers in OrbStack were starting on their restart policies (Supabase stacks,
  chronicle-selfhost-3, layer8, surrealdb, others; several read 0.5-2 GB at start). The capacity model's C4-8
  (12:31-12:33) also ran in that window. This is the likely cause; it was not isolated.
- Unchanged by the restart: the same container (created 06:34, `--memory 2g`, no CPU limit), the VM (32 CPUs,
  31.4 GiB), the Postgres settings, the data on named volumes in the VM's btrfs disk (bind mounts are only `keyring/`
  and `sql/`).
- Consequence: timings measured before the restart are the slower ones (burstsizes loads 1.1-9.7x slower then). They
  stay as recorded, with their lock times; timings are compared only within one run. Rows timed after the restart
  are marked "post-restart" in their section heading. The monthly load's 465 s is not used as a rate; the flat load's
  rate is.

### Item 14 breakdown: where an 8-session upload's time goes (coordinator; `run_item14_breakdown.py`, `item14-breakdown.sh`; `logs/item14-breakdown.log`, `logs/item14_breakdown.jsonl`, sampler counts `logs/item14_breakdown.sampler-<variant>.json`; lock `item14-breakdown`, 14:34:56-14:39:29, post-restart)

Same fixture and statements as item 14's monthly-partition run (200 devices x 30 days, starts over 335 days, 15
partitions, `run_scale.upload`), 200 rounds per variant, one Python driver process with one thread per session.
Times are client-observed per step (ms, p50 / mean). "same-N": N sessions upload overlapping bursts of one device's 6
streams at once (item 14's design). "distinct-8": 8 sessions, 8 different devices per round.

| variant | total p50 | total p95 | begin | lock (incl. wait) | params | insert | classify | update | commit | driver CPU (cores) | fsyncs / upload | fsync ms / upload |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| same-1 | 4.4 | 5.5 | 0.10 / 0.11 | 0.15 / 0.17 | 0.07 / 0.07 | 2.40 / 2.48 | 0.43 / 0.46 | 0.17 / 0.18 | 1.06 / 1.13 | 0.31 | 1.04 | 0.98 |
| same-2 | 7.3 | 10.0 | 0.14 / 0.15 | 3.39 / 2.27 | 0.07 / 0.07 | 2.22 / 2.29 | 0.57 / 0.58 | 0.17 / 0.18 | 1.03 / 1.15 | 0.33 | 1.01 | 0.95 |
| same-4 | 13.0 | 21.7 | 0.25 / 0.29 | 8.04 / 7.47 | 0.07 / 0.07 | 2.16 / 2.25 | 0.93 / 0.88 | 0.19 / 0.21 | 1.33 / 1.59 | 0.32 | 1.01 | 1.30 |
| same-8 | 23.4 | 45.5 | 0.49 / 0.71 | 17.68 / 18.35 | 0.07 / 0.07 | 2.05 / 2.13 | 1.03 / 1.04 | 0.21 / 0.23 | 1.44 / 1.72 | 0.34 | 1.00 | 1.43 |
| distinct-8 | 14.1 | 18.8 | 0.58 / 1.01 | 3.40 / 3.85 | 0.07 / 0.08 | 4.31 / 4.65 | 0.99 / 1.24 | 0.32 / 0.46 | 3.01 / 3.32 | 0.94 | 0.34 | 0.54 |

Server execution time per statement (`pg_stat_statements`, mean ms) and wait samples (`pg_stat_activity` polled by a
separate process, share of samples of the upload sessions):

| variant | lock SELECT ... FOR NO KEY UPDATE | INSERT | classify SELECT | UPDATE | top waits while active |
|---|---|---|---|---|---|
| same-1 | 0.029 | 1.088 | 0.085 | 0.021 | IO:WalSync 12.0% |
| same-2 | 2.104 | 0.911 | 0.287 | 0.028 | Lock:transactionid 14.9%, IO:WalSync 8.0% |
| same-4 | 7.208 | 0.815 | 0.491 | 0.030 | Lock:transactionid 14.2%, Lock:tuple 14.0%, IO:WalSync 5.8% |
| same-8 | 17.94 | 0.679 | 0.583 | 0.030 | Lock:tuple 28.2%, Lock:transactionid 9.6%, IO:WalSync 3.6% |
| distinct-8 | 0.466 | 1.167 | 0.117 | 0.028 | LWLock:WALWrite 14.2%, IO:WalSync 3.2%, Lock:transactionid 1.9%; "idle in transaction" (server waiting for the client) 33.0% |

- The other ~22 ms of item 14's 8-session upload (24.6 ms p50 against insert 2.0 ms) is the wait for the stream row
  lock. Every session locks the same device's 6 `<t>_streams` rows (`FOR NO KEY UPDATE`, PROPOSAL.md 5.1), so the 8
  uploads of a round run one after another: the lock step is 17.7 ms p50 at 8 sessions (server time 17.9 ms, waits
  `Lock:tuple` and `Lock:transactionid`), 8.0 ms at 4, 3.4 ms at 2, 0.15 ms at 1. The rest of the upload stays at its
  one-session cost (insert, classify, update, commit about 4-5 ms; it is what each holder keeps the lock for).
- Commit is one WAL fsync per upload (1.00-1.04 fsyncs, 0.95-1.43 ms). Parameter building is 0.07 ms. Network and
  driver work around the INSERT (about 1.4 ms: client insert 2.05-2.40 ms against server 0.68-1.09 ms) is the bytea
  payloads (about 50 bursts of about 1.4 kB) going to the server and the RETURNING rows coming back.
- Not the Mac's CPU count: with the lock queue (same-8) the driver uses 0.34 of a core, the Mac has 32 cores and the
  VM 32 CPUs. Without the lock queue (distinct-8) the single Python driver process reaches 0.94 of a core: one
  thread at a time holds Python's GIL, and the server waits for the client ("idle in transaction" 33% of samples;
  lock step 3.4 ms client-side against 0.47 ms server-side). There, concurrent commits also share WAL flushes (0.34
  fsyncs per upload, `LWLock:WALWrite` 14%). `item14-breakdown-mp.sh` repeats same-8 and distinct-8 with one client
  process per session to take the GIL out (below).
- For a scaling coefficient: concurrent uploads of the same device's streams serialise by design, so their time grows
  with the number of concurrent uploads per device (about +2.2 ms per extra session here), not with the server's
  cores. Item 14's test sends every session the same device; a real server sees one phone's uploads one at a time,
  and different devices do not share stream rows.

One client process per session (`item14-breakdown-mp.sh`, `run_item14_breakdown.py --mp`; `logs/item14-breakdown-mp.log`,
`logs/item14_breakdown.mp.jsonl`; lock `item14-breakdown-mp`, 14:40:38-14:45:52, post-restart; the same plans as the
threaded run: same seeds):

| variant | total p50 | total p95 | begin | lock (incl. wait) | insert | classify | update | commit | largest client process CPU (cores) | fsyncs / upload | fsync ms / upload | server ms: lock / INSERT | top waits while active |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| same-8-procs | 25.0 | 53.5 | 0.37 | 19.19 | 2.11 | 1.04 | 0.20 | 1.47 | 0.04 | 1.00 | 2.11 | 21.34 / 0.73 | Lock:tuple 29.6%, Lock:transactionid 9.6%, IO:WalSync 4.6% |
| distinct-8-procs | 10.1 | 15.1 | 0.32 | 0.41 | 5.25 | 0.77 | 0.37 | 2.43 | 0.14 | 0.39 | 0.63 | 0.39 / 2.81 | LWLock:WALWrite 13.5%, Lock:extend 5.3%, IO:WalSync 3.7%; idle in transaction 13.6% |
| same-1-procs | 7.8 | 20.0 | 0.30 | 0.43 | 3.03 | 0.95 | 0.45 | 2.27 | 0.21 | 1.01 | 3.01 | 0.05 / 1.25 | IO:WalSync 16.2% |

- Taking the GIL out changes nothing for same-8: 25.0 ms, of which the stream-lock wait is 19.2 ms. Item 14's extra
  time is the lock queue, with one client process or eight.
- distinct-8 goes from 14.1 to 10.1 ms: the threaded run's lock step (3.4 ms client, 0.47 ms server) was the GIL; with
  one process per session it is 0.41 ms. What remains above one session is server-side: the 8 INSERTs into the same
  open partition wait for each other on relation extension (`Lock:extend` 5.3%) and on the WAL write lock
  (`LWLock:WALWrite` 13.5%; commits share flushes, 0.39 fsyncs per upload), server INSERT 2.81 ms against 1.09-1.25.
- same-1-procs (7.8 ms) is slower than the threaded same-1 (4.4 ms) on the same plans: its fsyncs took 3.0 ms each
  against 0.98 ms at 14:39. Nothing of this benchmark ran outside the lock then; the other containers in OrbStack
  write to the same VM disk without the lock. Single-upload latency here varies with fsync time by about 2x between
  runs minutes apart; compare variants within one run.

### Items 11, 12, 13, 14, 35, 36, 37, 38, 39 and coordinator item 5: S5 at study scale, post-restart (`run_scale.py --skip36`; `logs/scale-run.log`, `logs/scale_results.jsonl` records after the `{"part": "monthly", "error": ...}` line; lock `bench-scale`, 12:33:07-14:33:13; item 36 from the run before the restart, `logs/scale-run.crashed.log`, lock `bench-scale` 11:09-12:28)

Fixture (item 11): 200 devices x 30 days, six motion streams at 5 Hz (30 s every 300 s), 150 readings per burst:
10,368,000 burst rows, 1,555,200,000 readings, payload 1,382 B per burst (HAPT readings, pcodec). Encryption
checked after every build: 28/28 relations encrypted (monthly), 4/4 after every pg_repack.

| item | measure | figure | proposal figure | pass |
|---|---|---|---|---|
| 11 | participant-week download, devices 0-2 (1,814,400 readings each), median of 3 | client 159-177 ms (server execution 7.6-10.0 ms), bit-exact | 18 ms from 1.1 M readings | replaces it; the client time is fetching about 17 MB of payloads and decoding pcodec in Python |
| 11 | erase one participant (51,840 bursts, 7.78 M readings), devices 10-12 | 1.61, 3.11, 3.00 s | 7 ms per 265k readings (205 ms at this size) | replaces it: 8-15x the scaled figure |
| 11 | cutoff (17,286 bursts), devices 13-15 | 0.90-2.17 s | 7 ms | replaces it |
| 12 | partitioned (7 monthly, 3 empty future) against flat, B/reading | 10.937 against 10.784: +0.153 (index +0.134, TOAST +0.012, heap +0.007) | +0.30 | replaces 0.30 |
| 35 | peak `pg_wal` during the load, no slot | 2.70 GiB (2,902,458,368 B; `max_wal_size` 2GB) | 8 GB headroom | pass |
| 35 | peak `pg_wal`, physical slot reserved and never read (flat build) | 4.17 GiB (4,479,516,672 B); the slot was lost at `max_slot_wal_keep_size` 4GB | 8 GB | pass (bounded by `max_slot_wal_keep_size`) |
| 36 | `pg_database_size` with the record tables of the same 200 devices x 30 days (pre-restart run) | 19.51 GB (sensor table 17.01 GB; records 1.71 GB), `pg_wal` 2.15 GB | 16 GB data, 34 GB disk | fails the 5% data figure (+22%); disk 21.66 GB is inside 34 GB |
| 13 | closed months all-frozen after an hour of uploads into the open month | 3/3 closed partitions 100% all-frozen; 0 autovacuum runs on them; VACUUM VERBOSE scanned 1 page of each | all-frozen, not re-scanned | pass, with one condition (below) |
| 14 | 2, 4, 8 sessions x 1,000 rounds, 2% re-sent from closed months, 1% same key with other content | 0 duplicate rows, 0 wrong outcomes, 0 errors at every session count and at 15 and 56 partitions | 0 duplicates, all correct | pass; latency below and in "Item 14 breakdown" |
| coordinator 5 | 1,500-reading bursts at 50 Hz: 200 participants x 1 accelerometer x 30 days x 96 bursts a day (576,000 bursts, 864 M readings) | 7.310 B/reading (TOAST 7.126, TOAST index 0.082, heap 0.051, index 0.048); load 57 s | | recorded |

- Item 13's condition: the first VACUUM after the load ran with the default `vacuum_freeze_min_age` (a manual VACUUM
  does not use the table's `autovacuum_freeze_min_age = 0`) and left the closed partitions 85%, 89% and 97%
  all-frozen. A VACUUM with `vacuum_freeze_min_age = 0` (43 s for the whole table) made them 100%; after that the
  hour of uploads (14,400 bursts) touched none of them. The partition job's own VACUUM needs `FREEZE` or the session
  setting; autovacuum alone applies the table setting.
- Item 14 latency (ms, p50 / p95 / p99):

| partitions | sessions | insert probe | upload |
|---|---|---|---|
| 15 (12 monthly + 3) | 2 | 2.4 / 2.9 / 3.2 | 9.9 / 17.5 / 27.2 |
| 15 | 4 | 2.1 / 2.5 / 2.8 | 13.3 / 24.4 / 49.4 |
| 15 | 8 | 2.0 / 2.6 / 3.3 | 24.6 / 51.8 / 167.6 |
| 56 (52 weekly + 4) | 2 | 3.8 / 4.6 / 5.2 | 12.0 / 19.0 / 21.9 |
| 56 | 4 | 3.6 / 4.3 / 4.9 | 19.6 / 34.5 / 41.2 |
| 56 | 8 | 3.6 / 4.4 / 5.0 | 37.8 / 72.1 / 86.2 |

  The PK in this layout is `(stream_id, burst_start, received_period)`; MEASURE-QUEUE's `capture_seq` column is not in
  S5, so "two bursts of one stream with the same microsecond start" is the same key here (CONTENT_DIFFERS).
- Item 37, the same fixture spread over 12 months, built twice:

| build | B/reading | export planning ms | export execution ms | option A dump, all partitions | largest partition dump | insert probe p50 (2-8 sessions) |
|---|---|---|---|---|---|---|
| 12 monthly (15 partitions) | 10.925 | 0.27-0.34 | 8.23-8.26 | 15,147,627,056 B | 2,049,420,850 B | 2.0-2.4 ms |
| 52 weekly (56 partitions) | 10.924 | 0.77-0.82 | 8.03-9.16 | 15,147,824,081 B | 537,204,313 B | 3.6-3.8 ms |

  Weekly partitions: the same total dump, a 3.8x smaller largest partition, planning +0.5 ms, insert probe +1.4 ms.
- Items 38, 39 on the closed partition `sc_month_2026_09_01` (3.67 GB; it holds only the participants enrolled in
  September, so one participant is about 1.3% of it, not 0.5%):

| erased now (total) | share of partition in fixture | rows deleted | dead % after DELETE | free % after VACUUM | size before / after VACUUM | export scan s, warm | pg_repack s | peak extra disk | WAL | size after repack |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 (1) | 1.27% | 51,912 | 1.12 | 11.55 | 3,665,059,840 / same | 0.74 | 22.6 | 3.25 GiB | 6.25 GiB | 3,398,172,672 |
| 4 (5) | 3.82% | 207,648 | 3.80 | 8.45 | 3,398,172,672 / same | 0.81 | 22.1 | 3.12 GiB | 6.00 GiB | 3,256,762,368 |
| 15 (20) | 13.70% | 778,680 | 14.11 | 18.65 | 3,256,762,368 / same | 0.55 | 18.8 | 2.62 GiB | 5.10 GiB | 2,771,230,720 |
| 20 (40) | 17.01% | 1,038,240 | 20.43 | 24.98 | 2,771,230,720 / same | 0.42 | 13.2 | 2.06 GiB | 4.13 GiB | 2,174,500,864 |

  VACUUM never shrinks the file (item 38's prediction holds). The dead share is near the erased participants' share (1.12 against 1.27%, 20.43 against 17.01%; MEASURE-QUEUE's ±0.1 point is not met because the share is sampled from the fixture and pgstattuple counts page overhead)
  A repack costs about 0.9x the partition in extra disk and 1.8x in WAL. The scan after each repack
  (5.4-8.2 s) read the new files cold and is not comparable with the warm scans before it.
- Coordinator item 5: erasing 1 of 200 participants deleted 2,880 rows in 199 ms; dead TOAST 27.7 MiB (0.47%);
  VACUUM 0.06 s; cutoff 33 ms; pg_repack of the 6.0 GB partition 30.6 s, peak extra 5.8 GiB, WAL 5.8 GiB,
  6,012 -> 5,961 MiB, encrypted 4/4.
- Timing: the monthly load (465 s) includes the 12:34-12:39 pause after the restart; the flat load (184 s, 8.4 M
  readings/s) is the clean rate. Item 11's timings before the restart (download about 197 ms, erase 1.6-7.1 s,
  cutoff 0.75-1.1 s) are in the crashed run's records.

### Item 46: WAL encryption cost, 10 alternating rounds, post-restart (`run_sensor.py walenc10 S4c`; `logs/walenc10-run.log`; lock `bench-walenc10`, 14:47:49-14:50:32)

| `pg_tde.wal_encrypt` | median readings/s | min | max | WAL B/reading (median) |
|---|---|---|---|---|
| off | 997,636 | 623,390 | 1,356,015 | 9.15 |
| on | 968,095 | 472,605 | 1,366,557 | 9.15 |

- Medians differ by 3% while single rounds of the same setting differ by 2x: no throughput cost measurable on this
  shared arm64 Mac (the other containers in OrbStack run without the lock). WAL bytes are identical. Item 46's amd64
  figure needs an amd64 host: Cannot here.

### Coordinator item 4 and item 66 (Mac, without G2): moving the data directory (`storage-move.sh`; `logs/storage-move.log`; lock `bench-storagemove`, 14:52:22-14:53:48, post-restart)

| case | what happened | log section |
|---|---|---|
| (a) empty bind-mounted directory, no guard | postgres ran initdb into it: 1,278 files in the formerly empty directory | (a) |
| (b) storage-check sentinel, empty directory | refused ("no PG_VERSION"); postgres container left in "created"; 0 files written | (b) |
| (b) storage-check sentinel, foreign cluster id | refused ("cluster id some-other-cluster is not chronicle-bench-..."); 2 files (the foreign ones) | (b) |
| (c) `create_host_path: false`, path missing | Docker refuses the bind mount; the path is not created | (c) |
| rehearsal: old disk (S5 fixture + 2 GB filler, 3.22 GB logical) to a new path | `rsync -aHAX` 7.2 s (451 MB/s); checksum lists 1,374 files each, 0 differences (4.3 s); start on the new path through the guard 4.1 s; 7,324 bursts and 2,000,000 filler rows, 21/21 relations encrypted | rehearsal |
| (d) / item 66: new disk gone (empty mount point), `docker restart` | postgres started on the empty directory and ran initdb (1,278 files); `depends_on` (the guard) not consulted | (d) |
| (d) `docker compose restart postgres` | same: initdb on the empty directory | (d) |
| (d) restart policy `unless-stopped` after the postmaster exits | same: restarted on the empty directory (restarts=1) | (d) |
| (d) contrast: `docker compose up -d` | the guard refused; 0 files | (d) |

- Item 66 without G2 is confirmed on the Mac: restarts that bypass `compose up` skip `depends_on` and initdb an empty
  directory. The G2 half (the wrapper) and the Docker daemon restart are VM items (Docker daemon restart is not run
  here: it would restart every container on this Mac).

### Items 43, 44, 51 and coordinator A: pgBackRest with pg_tde, post-restart (`backup-smoke.sh`; `logs/backup-smoke.log`; lock `bench-backup`, 14:54:18-14:56:01)

S5 fixture (7,324 bursts, 1,098,207 readings) plus a marker table; `pg_tde.wal_encrypt = on` and `archive_mode = on`
set by the script, server restarted; repo1 plain, repo2 `repo2-cipher-type=aes-256-cbc`.

| measure | figure | pass |
|---|---|---|
| database bytes (sum of `pg_database_size`) / data directory incl. `pg_wal` | 908,008,043 / 2,470,827,993 | |
| full backup (repo1) | 2.33 s; 867.7 MB backup set; repository backup directory 910,436,043 B (1.00x the databases) | item 43: a full is about the database's size: yes |
| incremental after one new receive-month partition | 1.00 s; repository grew 6,722,500 B (new partition with indexes and TOAST 1,441,792 B) | item 43: small: yes |
| PITR to a named restore point, with the keyring | server up after 1.72 s; md5 over (stream_id, burst_start, n, payload) of every row equal (f5fb3aaf…); 38/38 relations encrypted | item 43: yes |
| same restore with an empty keyring directory | the server exits (no start) | item 43: restore needs the key: yes |
| repo2 full (aes-256-cbc) | 3.51 s, 912,229,928 B | item 44: option accepted: yes |
| plaintext scan, repo2 backups and WAL archive | 0 hits for the planted float pattern, 0 `PLAINMARK` | item 44: pass |
| plaintext scan, repo1 backups | 0 float-pattern hits; `PLAINMARK` (the `pg_description` row, not `tde_heap`) in 2 files | item 51: fails without a repository cipher |
| plaintext scan, repo1 WAL archive | 467 float-pattern hits, all in the first archived segment (…72000000B8), which holds WAL written before the restart that turned `wal_encrypt` on | item 51: fails for WAL written before WAL encryption was on |

### Items 41, 42, 51: 30 days of backups, post-restart (`run_backup30.py`; `logs/backup30.log`, `logs/backup30_results.jsonl`; lock `bench-backup30`, 14:56:51-15:27:34)

Database `bk30` (its own key): 10 devices x 30 days (518,400 bursts at the end before erasure, 77.76 M readings,
plus record tables), one participant erased on day 20; after each day today's scheme (`pg_dump -Fc`), option A
(daily set + one `pg_dump -Fd` per closed partition), A + B (option A's files in restic) and C (pgBackRest, full
weekly, incrementals between, `repo1-retention-full=2`, no repository cipher).

| after day 30 | bytes |
|---|---|
| database (`pg_database_size`) | 912,857,631 |
| today's scheme, retained dumps | 8,456,971,178 (9.3x the database) |
| option A, retained (daily sets + partition files) | 4,235,913,284 (4.6x) |
| A + B, restic repository (30 snapshots; compression ratio 1.0002) | 4,621,822,756 (5.1x) |
| C, pgBackRest backup directory + WAL archive | 5,802,828,623 + 704,653,260 (7.1x) |
| time on day 30: today's dump / option A / restic / pgBackRest incr | 38.3 s / 38.6 s / 2.9 s / 2.7 s |

- Item 41: "A + B ≈ 1 x the data" does not hold here: 5.1x after 30 days. The payloads are pcodec (restic compresses
  nothing, ratio 1.0002) and each day's daily set holds the whole open month again; restic deduplicates only the
  closed partition's file. The 1-month default row of the backup table takes these bytes.
- Item 42: pass. The closed partition `bk_s5_2026_09_01`'s dump file hashed identical on days 17-19 and 21-30, and
  changed only on day 20 (the erasure).
- Item 51 (scan of every file after day 30):

| store | files | planted float pattern, raw / decompressed | `PLAINMARK` | encrypted-table row marker, decompressed |
|---|---|---|---|---|
| today's `-Fc` (day 30) | 1 | 0 / 256 | 1 | 1 |
| option A daily sets | 406 | 0 / 7,680 | 30 | 30 |
| option A partition files | 4 | 0 / 0 | 0 | 0 |
| A + B restic repository | 365 | 0 / 0 | 0 | 0 |
| C pgBackRest (no repository cipher) | 4 with a hit | | 4 | 0 |

  Item 51 fails for the logical dumps and for pgBackRest without `repo1-cipher-type`: a `pg_dump` file is
  plaintext by design (the encrypted table's rows are in it once decompressed). It passes for restic and for
  pgBackRest with `aes-256-cbc` (item 44).

### Coordinator B: restic round trip (`backup-restic.sh`; `logs/backup-restic.log`; lock `bench-restic`, 15:28:05-15:28:21, post-restart)

- Two runs (3, then 4 partitions dumped): restic backup 0.90 s and 0.97 s; repository 8,599,884 then 14,456,792 B.
- Restore of the latest snapshot into a fresh database: md5 equal (f5fb3aaf…), 20/20 relations encrypted.
- Finding: `pg_restore` of each partition's `-t` dump after the parent's schema reports `multiple primary keys for
  table "sb_s5_2026_09" are not allowed` (4 of 4 partitions). The rows load; the partition's own PK cannot be
  created because ATTACH gave it the parent's. Option A's restore procedure must restore partition files with
  `--data-only`, as `emergency-kit.sh` does (no such error there).

### Coordinator item 6, items 70, 71: restore from the emergency kit alone (`emergency-kit.sh`; `logs/emergency-kit.log`; lock `bench-emergency-rerun`, 15:39:12, post-restart)

The first run (15:29-15:32, lock `bench-emergency`, `logs/emergency-kit.fp-failed.log`) is void: its fingerprint
query joined every payload into one string, which passed PostgreSQL's 1 GB limit at 30 days, and the script
compared two identical error messages as "equal". The fingerprint now hashes each row first and a failed one never
counts as equal.

| case | result |
|---|---|
| C: `pgbackrest restore` of the backup30 repository with only the kit (config, keyring, passphrases) | exit 0 in 10.0 s; server ready after 1.4 s; fingerprint of `bk_s5` (482,889 rows) and four record tables equal; 27/27 relations encrypted |
| C with an empty keyring directory | the restore writes files (exit 0, 17.8 s) but the server exits and never starts |
| A + B: restic restore with only the kit's password, then `pg_restore` of the daily set and the partition file (`--data-only`) | 2.5 s + 69.6 s; fingerprint equal |
| restic with a wrong password | exit 12, "wrong password or no key found" |
| item 71: pgBackRest restore into a directory on this Mac's disk, replay to the consistent point, pause, check | exit 0 in 14.2 s; fingerprint equal at the pause point |

### Item 59 follow-up: `pgbackrest verify` result (`pgbr-verify.sh`; `logs/pgbr-verify.log`; lock `bench-pgbr-verify`, 15:32:12-15:32:13)

| repository | `info` | `verify` |
|---|---|---|
| backup-smoke's repo1 (`/dumps/pgbackrest-repo`) | ok | exit 0 |
| backup30's repository (`/dumps/pgbr-bk30-132213`) | ok | exit 29: `ERROR: [029]: wal segment size is 3656194580 but must be a power of two between 1048576 and 1073741824 inclusive` |

- Error 029 happens on the Mac too, on an APFS-backed OrbStack volume, not only on the Linux machine's xfs and NFS.
  Cause, from the first page header of every archived WAL file (`walhdr.sh`, read-only, `od` in the container):
  every segment archived with `pg_tde.wal_encrypt = on` has an encrypted header (random `xlp_magic`, random
  `xlp_seg_size`); the only plain header is the smoke repository's first segment …72000000B8 (magic 0xD122,
  segment size 16,777,216), written before its restart turned WAL encryption on. The backup30 repository's first
  segment …730000005C has `xlp_seg_size` 3,656,194,580, the exact number in the error. This fits `verify` taking the segment
  size from the first archived WAL file's header (inferred from these two repositories, not from pgBackRest's source): it passes when that file predates WAL encryption (smoke) and
  fails with 029 when it is encrypted (backup30). The Linux variant ("first page header in WAL file is expected to
  be in long format") reads the same encrypted header.
- The restore from the repository that fails `verify` is bit-exact and stays encrypted (the C row above:
  fingerprints equal, 27/27 encrypted). `verify`'s 029 does not mean the backup is unusable.

### Coordinator item 1: export parity (`export_parity.py`; `logs/export-parity.log`, `logs/export_parity.json`, files in `export/`; lock `bench-export`, 15:32:13-15:34:59, post-restart; reclassified by `export_reclass.py`, lock `bench-export-reclass`, 15:37:05-15:37:37)

Today's sensor CSV export (chronicle-server 5309f619, Jackson CSV 2.22.3 on JDK 25) against the same export written
from S5 and S6b, 1,098,207 WISDM readings:

| new export | bytes (today 284,804,811) | rows in the same position | `sample_id` differs | `-0.0` kept (correction 1) | `uploaded_at` differs | unexplained |
|---|---|---|---|---|---|---|
| S5, today's order | 284,806,789 | 1,098,207 | 1,098,207 | 1,978 | 0 | 0 |
| S5, stream order | 284,806,789 | 1,098,207 | 1,098,207 | 1,978 | 0 | 0 |
| S6b, today's order | 284,808,887 | 1,098,207 | 1,098,207 | 1,978 | 1,093,348 | 0 |
| S6b, stream order | 284,808,887 | 1,098,207 | 1,098,207 | 1,978 | 1,093,348 | 0 |

- Every difference is a listed correction or by design: `sample_id` is name-based instead of random; `-0.0` is
  written as `-0.0`; S6b keeps one receive time per stream-day. Today's export took 13.3 s.
- The first classification left 23 cells "unexplained"; all were `-0.0` cells next to a value such as `-0.04`,
  which the substring test rewrote. `only_negzero` compares element by element (tested in place); the reclassified
  result has 0 unexplained.

### Items 18, 21 with PROPOSAL.md 5.2's final frame, and the packed column order (coordinator, 8 Dec; `run_eventbytes.py --final`; `logs/eventbytes-final.log`, `logs/eventbytes_final_results.jsonl`; smoke `logs/eventbytes-final.small.log`; lock `bench-final-rerun`, 15:54:38-16:10:09, post-restart)

Final frame: `occurred_at`, `upload_id`, `record_id` (v7), `stream_id`, `zone_id`, `offset_seconds int4`,
`build_id smallint`, `occurred_ns smallint` (0-999), then each table's family columns as 5.2 lists them (usage adds
`recorded_at` and `recorded_ns`, `device_user_id smallint`; network's bucket start is `occurred_at`; battery level
and scale int4); layout L, PK `(stream_id, record_id)`, lookups separate. The same rows (same seeds; a hash of every
row compared) were loaded a second time with the columns reordered: 8-byte types and uuid first, then 4-byte,
2-byte, boolean, variable-length, PROPOSAL.md's order inside each group (`packed_layout`).

| table | rows | earlier proposed frame (`logs/eventbytes_results.jsonl`): total B/row | final frame, PROPOSAL.md order: heap / index / total B/row | lookups B/row | packed order: heap / total B/row | packed against PROPOSAL.md order | same rows | encrypted (both) |
|---|---|---|---|---|---|---|---|---|
| usage | 321,000 | 164.9 | 109.23 / 71.66 / 181.02 | 31.62 | 101.14 / 172.90 | -8.12 | yes | yes |
| screen_time | 2,469,000 | 212.2 | 134.30 / 86.13 / 220.47 | 0.18 | 132.13 / 218.30 | -2.17 | yes | yes |
| network | 891,000 | 189.3 | 117.03 / 72.17 / 189.27 | 5.86 | 117.03 / 189.27 | +0.00 | yes | yes |
| notification | 288,000 | 166.3 | 94.86 / 71.31 / 166.29 | 16.10 | 94.86 / 166.29 | +0.00 | yes | yes |
| upload_diagnostics | 240,000 | 171.6 | 100.01 / 71.48 / 171.62 | 0.41 | 100.01 / 171.62 | +0.00 | yes | yes |
| settings | 69,000 | 203.3 | 141.28 / 68.39 / 210.14 | 1.78 | 134.40 / 203.26 | -6.89 | yes | yes |
| battery | 63,000 | 161.6 | 103.64 / 65.67 / 169.82 | 1.95 | 103.64 / 169.82 | +0.00 | yes | yes |

- The final frame costs 0 to +16 B/row against the earlier proposed frame (usage +16.1: `recorded_at` and
  `recorded_ns` are new; screen_time +8.3; settings +6.8; battery +8.2; network, notification and
  upload_diagnostics unchanged). Range 166-220 B/row with PROPOSAL.md's order, 166-218 packed.
- Packing saves 8.12 B/row on usage, 6.89 on settings and 2.17 on screen_time, and nothing on the other four
  (their 2-byte columns already fill the gap before the next 8-byte boundary, or there is none after them). Packing
  never costs bytes here. Column orders that change:

  - usage: PROPOSAL.md `occurred_at, upload_id, record_id, stream_id, zone_id, offset_seconds, build_id, occurred_ns, recorded_at, app_component_id, event_type, device_user_id, recorded_ns, is_uncertain_reread`; packed `occurred_at, upload_id, record_id, stream_id, recorded_at, zone_id, offset_seconds, app_component_id, build_id, occurred_ns, event_type, device_user_id, recorded_ns, is_uncertain_reread`
  - screen_time: PROPOSAL.md `occurred_at, upload_id, record_id, stream_id, zone_id, offset_seconds, build_id, occurred_ns, observation_start_at, observation_end_at, first_pickup_at, longest_activity_start_at, longest_activity_end_at, screen_time_updated_at, capture_sequence, capture_sequence_generation, screen_time_item_id, duration_seconds, notification_count, pickup_count, pickups_without_app_count`; packed `occurred_at, upload_id, record_id, stream_id, observation_start_at, observation_end_at, first_pickup_at, longest_activity_start_at, longest_activity_end_at, screen_time_updated_at, capture_sequence, capture_sequence_generation, zone_id, offset_seconds, screen_time_item_id, duration_seconds, notification_count, pickup_count, pickups_without_app_count, build_id, occurred_ns`
  - settings: PROPOSAL.md `occurred_at, upload_id, record_id, stream_id, zone_id, offset_seconds, build_id, occurred_ns, storage_free_bytes, storage_total_bytes, font_scale, screen_brightness, media_volume, media_volume_max, ring_volume, ring_volume_max, notification_volume, notification_volume_max, alarm_volume, alarm_volume_max, thermal_status, ringer_mode, is_dark_mode, is_accessibility_enabled, is_dnd_active, is_battery_saver, is_auto_rotate, is_location_enabled, is_screen_brightness_auto`; packed `occurred_at, upload_id, record_id, stream_id, storage_free_bytes, storage_total_bytes, zone_id, offset_seconds, font_scale, build_id, occurred_ns, screen_brightness, media_volume, media_volume_max, ring_volume, ring_volume_max, notification_volume, notification_volume_max, alarm_volume, alarm_volume_max, thermal_status, ringer_mode, is_dark_mode, is_accessibility_enabled, is_dnd_active, is_battery_saver, is_auto_rotate, is_location_enabled, is_screen_brightness_auto`
- The first smoke (15:53, `logs/eventbytes-final.small.failed-1553.log`) refused every table: `packed_layout`
  read `attgenerated` as a non-empty "char" through psycopg; it now compares in SQL (`attgenerated <> ''`).

### Items 18, 21: record tables built from PROPOSAL.md 5.2's DDL in R15 order (coordinator, 8 Dec; `run_eventbytes.py --s52`, `s52-run.sh`; `logs/eventbytes-s52.log`, `logs/eventbytes_s52_results.jsonl`; smoke `logs/eventbytes-s52.small.log`; lock `bench-s52`, 18:03:22-18:09:23, post-restart)

Each table's columns, types and extra indexes are taken from 5.2 as written (`S52_DDL` in `run_eventbytes.py`),
loaded with the same rows and seeds as the final-frame run, layout L, PK `(stream_id, record_id)`. Values for the
columns 5.2 adds: usage `recorded_offset_seconds`; screen_time `observation_start_ns`/`_end_ns` and their
`_offset_seconds`; network `recorded_at` as the row time with `bucket_start_ns`/`_end_ns` and offsets; upload_diagnostics
without a zone, with `first_occurred_ns`/`last_occurred_ns` and smallint counts. "R15 order" is a catalog check that
the created table's columns are ordered 8-byte and uuid, 4-byte, 2-byte, boolean, variable-length.

| table | rows | heap / index / total B/row (no lookups) | lookups B/row | total with lookups B/row | final frame, packed (section above): total B/row | 5.2 against packed final frame | WAL B/row | R15 order | encrypted relations |
|---|---|---|---|---|---|---|---|---|---|
| usage | 321,000 | 109.23 / 71.66 / 181.02 | 31.62 | 212.63 | 172.90 | +8.12 | 203.1 | yes | 2/2 |
| screen_time | 2,469,000 | 142.95 / 86.13 / 229.13 | 0.18 | 229.31 | 218.30 | +10.83 | 316.8 | yes | 3/3 |
| network | 891,000 | 134.30 / 72.17 / 206.54 | 5.86 | 212.39 | 189.27 | +17.27 | 227.3 | yes | 2/2 |
| notification | 288,000 | 94.86 / 71.31 / 166.29 | 16.10 | 182.39 | 166.29 | 0.00 | 193.9 | yes | 2/2 |
| upload_diagnostics | 240,000 | 117.04 / 71.48 / 188.65 | 0.41 | 189.06 | 171.62 | +17.03 | 213.1 | yes | 2/2 |
| settings | 69,000 | 134.40 / 68.39 / 203.26 | 1.78 | 205.04 | 203.26 | 0.00 | 241.1 | yes | 2/2 |
| battery | 63,000 | 103.64 / 65.67 / 169.82 | 1.95 | 171.77 | 169.82 | 0.00 | 222.9 | yes | 2/2 |

- 5.2 as written costs 166-229 B/row without lookups and 171-229 with them. Every table was created in R15 order.
- Usage's one new int4 (`recorded_offset_seconds`) costs 8.12 B/row: the packed row had 23 B of 4-, 2- and 1-byte
  columns after the 8-byte ones, and 4 more cross the next 8-byte boundary (row data is padded to a multiple of 8).
- screen_time +10.83 (two int4 offsets and two smallint `_ns` for the observation window); network +17.27
  (`recorded_at` beside the bucket start and end, their offsets and `_ns`); upload_diagnostics +17.03 (first and
  last occurrence times with `_ns`). notification, settings and battery are unchanged from the packed final frame.
- screen_time's second index (`eb_prop_screen_time_obs`) is 13.7 B/row of its 86.13 B/row of index.
- Per-row column orders as created are in `column_order` of each record in `logs/eventbytes_s52_results.jsonl`.
- MEASURE-QUEUE item 21 is done with this run and S5final at 150 per burst (section "S5final ... three gaps").
  MEASURE-QUEUE.md is outside the bench directory and was not edited. Proposed replacement for the item's text from
  "**Done in part**" to the end of the cell: "**Done** (RESULTS.md, items 18, 21 with 5.2's DDL, and S5final): 5.2's
  tables as written cost 166-229 B/row without lookups (usage 181.0, screen_time 229.1, network 206.5,
  notification 166.3, upload_diagnostics 188.7, settings 203.3, battery 169.8), all in R15 order;
  `recorded_offset_seconds` costs 8.12 B/row on usage (8-byte alignment). S5final against S5ns: +0.38 B per reading
  at 150 per burst (WISDM), at most +0.02 at 900 and 1,500. PROPOSAL.md 3.3 uses per-sensor figures at each
  configuration's burst size."

### S5final (PROPOSAL.md 5.1's final burst row) and the coordinator's three gaps (8 Dec; `run_sensor.py burst ... S5ns S5final`, `s5final-rerun.sh`, `gaps-run.sh`; logs `logs/s5final-tablet.log`, `logs/s5final-hapt.log`, `logs/gaps.small.log`, `logs/gaps-hapt_acc.log`, `logs/gaps-hapt_gyro.log`, `logs/gaps-m6_50_plain-<sensor>.log`; locks `bench-s5final-*` 16:54:09-16:54:44 and `bench-gaps-*` 18:13:38-18:16:26, post-restart)

S5final is S5ns's burst row with PROPOSAL.md 5.1's further columns (`burst_end`, `upload_id`, `build_id`,
`value_count`, `zone_id`, `offset_seconds int4`, `codec`, `quality_flags`), partitioned by `received_at` month,
nanosecond offsets in the pcodec payload. Each run loads S5ns and S5final from the same bursts.

**Gap 1: dump and WAL bytes per reading at about 1,500 per burst.** `pg_dump -Fc` of the partitioned table;
option A's per-partition dumps (`pg_dump -Fd -t <partition>`, one directory per partition, bytes summed, as
`run_backup30.py` takes them; added to `run_sensor.py dump_restore`); WAL from `pg_current_wal_insert_lsn()` around
the load. HAPT with `ns=android-us` times; the tablet's own bursts (1,497-1,507 readings) and wall-clock ns times.

| source | candidate | readings | bursts (median size) | payload B/reading | table total B/reading | pg_dump -Fc B/reading | per-partition -Fd B/reading (partitions) | WAL B/reading | bit-exact load, ns times, after erasure | further values bit-exact | restored encrypted | log |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| hapt_acc | S5ns | 1,122,772 | 776 (1500) | 6.26 | 7.25 | 7.00 | 7.00 (3) | 6.98 | yes | | 12/12 | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_acc | S5final | 1,122,772 | 776 (1500) | 6.26 | 7.25 | 7.01 | 7.01 (3) | 7.02 | yes | | 12/12 | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_gyro | S5ns | 1,122,772 | 776 (1500) | 9.62 | 10.73 | 10.80 | 10.79 (3) | 10.59 | yes | | 12/12 | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| hapt_gyro | S5final | 1,122,772 | 776 (1500) | 9.62 | 10.75 | 10.81 | 10.81 (3) | 10.63 | yes | | 12/12 | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| tablet-m6_50_plain-accelerometer | S5ns | 184,149 | 123 (1497) | 3.58 | 5.83 | 4.05 | 4.05 (3) | 7.43 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer | S5final | 184,149 | 123 (1497) | 3.58 | 5.83 | 4.08 | 4.07 (3) | 4.35 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5ns | 185,012 | 123 (1505) | 7.11 | 9.92 | 8.12 | 8.12 (3) | 8.08 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5final | 185,012 | 123 (1505) | 7.11 | 9.92 | 8.15 | 8.14 (3) | 8.10 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5ns | 184,833 | 126 (1504) | 2.81 | 5.45 | 3.19 | 3.18 (3) | 3.53 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5final | 184,833 | 126 (1504) | 2.81 | 5.45 | 3.21 | 3.21 (3) | 3.52 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5ns | 185,010 | 123 (1505) | 9.58 | 12.71 | 10.91 | 10.91 (3) | 10.73 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5final | 185,010 | 123 (1505) | 9.58 | 12.71 | 10.94 | 10.94 (3) | 10.77 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5ns | 185,264 | 123 (1507) | 5.05 | 7.16 | 5.63 | 5.62 (3) | 5.85 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5final | 185,264 | 123 (1507) | 5.05 | 7.16 | 5.66 | 5.65 (3) | 5.84 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector | S5ns | 184,777 | 123 (1503) | 6.91 | 9.93 | 7.88 | 7.88 (3) | 7.93 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector | S5final | 184,777 | 123 (1503) | 6.91 | 9.93 | 7.91 | 7.90 (3) | 7.88 | yes | | 12/12 | sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector, all 5 values | S5ns | 184,777 | 123 (1503) | 7.81 | 10.06 | 8.88 | 8.88 (3) | 8.80 | yes | yes (123 bursts) | 12/12 | sensor_results_tablet-m6_50_plain-rotationVector-all_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector, all 5 values | S5final | 184,777 | 123 (1503) | 7.81 | 10.06 | 8.91 | 8.91 (3) | 8.80 | yes | yes (123 bursts) | 12/12 | sensor_results_tablet-m6_50_plain-rotationVector-all_ns-given.jsonl |
| tablet-acc30-accelerometer (900 per burst) | S5ns | 108,818 | 120 (899) | 4.83 | 9.03 | 5.38 | | 5.95 | yes | | | sensor_results_tablet-acc30-accelerometer_ns-given.jsonl (16:54 run, before per-partition dumps) |
| tablet-acc30-accelerometer (900 per burst) | S5final | 108,818 | 120 (899) | 4.83 | 9.03 | 5.43 | | 6.01 | yes | | | same |
| wisdm (150 per burst) | S5 | 1,098,207 | 7,324 (150) | 7.59 | 8.91 | 7.79 | 7.79 (3) | 9.2 | yes | | 12/12 | sensor_results_wisdm_150_ns-android-us.jsonl (`logs/s5final-wisdm150b.log`) |
| wisdm (150 per burst) | S5ns | 1,098,207 | 7,324 (150) | 8.83 | 10.32 | 9.26 | 9.26 (3) | 10.4 | yes | | 12/12 | same |
| wisdm (150 per burst) | S5final | 1,098,207 | 7,324 (150) | 8.83 | 10.70 | 9.32 | 9.32 (3) | 10.7 | yes | | 12/12 | same |

- S5final against S5ns at about 1,500 per burst: table total +0.00 to +0.02 B/reading, `-Fc` dump +0.01 to +0.03,
  per-partition dumps +0.00 to +0.03, WAL within ±0.05 apart from the one outlier below.
- At 150 per burst (WISDM, item 21's short-burst case) S5final costs **+0.38 B/reading** over S5ns in the table
  (heap 10.17 against 9.79: about 57 B more per row, spread over 150 readings), +0.06 in the dump and +0.3 in WAL.
  The WISDM rows come from the 18:17:47-18:18:19 rerun (lock `bench-s5final-150b`); the 18:11:55 run
  (`logs/s5final-wisdm150.log`) measured the same table sizes but its dump step failed in the new per-partition
  code (`pg_dump -Fd` does not create the parent directory; fixed with `mkdir -p`), so it has no dump, erasure or
  cutoff figures.
- `pg_dump -Fc` and option A's per-partition `-Fd` dumps are the same size within 0.01 B/reading at these sizes:
  the payload is already compressed, and three partitions add only a few kB of per-file headers.
- The dump is smaller than the table: 4.05-10.94 B/reading against 5.45-12.71 on the tablet. The dump holds the
  payload plus about 0.4-1.3 B/reading of row data; the table adds TOAST page fill, indexes and maps (gap 3).
- WAL outlier: tablet accelerometer S5ns 7.43 B/reading in this run (1,367,584 bytes, 0 full-page images), against
  4.27 B/reading for the same load in the tablet rerun (first S5ns record of the same file) and 4.35 for S5final
  here. Not explained. Every other S5ns/S5final load that was repeated (tablet sensors, HAPT acc and gyro) agrees
  with its earlier load within 0.04 B/reading.

**Gap 2: rotation vector with every value.** The m6_50_plain export has 5 floats per reading
(`rotationVector.meta`, `floatsPerRow=5`); earlier runs kept the first three (`extra_floats_dropped` 2). Run with
`tablet_ds.py`'s `SENSOR+all`: values 4 and 5 are stored as two further pcodec arrays after the offsets in the same
payload (header flags byte = their count; `bench_lib.Codec.decode_extra`), checked bit for bit after load in all
123 bursts. In this export value 4 is the quaternion's scalar part (x² + y² + z² + w² between 0.9999999 and
1.0000001) and value 5 is -1 in every reading (Android's "heading accuracy unavailable").
- Payload 7.81 B/reading against 6.91 with three values: **+0.90 B/reading** for the two values. Table total
  10.06 against 9.93 (+0.13): at about 10.4 and 11.7 kB per burst both payloads fill 6 TOAST chunks of 1,996 B,
  so the extra bytes go into the last chunk's unused space. `-Fc` dump 8.88 against 7.88 (+1.00), WAL 8.80 against
  7.93 (+0.87).

**Gap 3: tablet payload apart from the table overhead.** I reported the split rather than repeating the fixtures
to 1.1M readings (`gap3_split.py`; last record per candidate in each file). Columns: payload bytes; TOAST beyond
the payload (chunk headers and how full the last chunk and each page are); heap + PK + TOAST index (a few pages per
partition, 3 partitions here); FSM/VM maps. HAPT at 1,500 per burst and 1.12M readings for comparison.

| source | candidate | readings | rows | payload B/reading | TOAST beyond payload B/reading | heap + PK + TOAST index B/reading | FSM/VM maps B/reading | overhead total B/reading | table total B/reading | log |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| tablet-m6_50_plain-accelerometer | S5 | 184149 | 123 | 2.34 | 0.51 | 0.67 | 0.53 | 2.24 | 4.58 | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer | S6b | 184149 | 6 | 2.03 | 0.11 | 0.22 | 0.18 | 0.69 | 2.71 | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer | S5ns | 184149 | 123 | 3.58 | 0.51 | 0.67 | 0.53 | 2.24 | 5.83 | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer | S6bns | 184149 | 6 | 3.28 | 0.11 | 0.22 | 0.18 | 0.68 | 3.96 | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer | S5final | 184149 | 123 | 3.58 | 0.51 | 0.67 | 0.53 | 2.24 | 5.83 | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5 | 185012 | 123 | 5.87 | 0.37 | 0.66 | 0.53 | 2.10 | 7.97 | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S6b | 185012 | 6 | 5.69 | 0.20 | 0.31 | 0.18 | 0.86 | 6.55 | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5ns | 185012 | 123 | 7.11 | 1.08 | 0.66 | 0.53 | 2.80 | 9.92 | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S6bns | 185012 | 6 | 6.94 | 0.19 | 0.31 | 0.18 | 0.86 | 7.79 | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5final | 185012 | 123 | 7.11 | 1.08 | 0.66 | 0.53 | 2.80 | 9.92 | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5 | 184833 | 126 | 1.56 | 0.30 | 0.66 | 0.53 | 2.03 | 3.59 | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S6b | 184833 | 6 | 1.41 | 0.05 | 0.22 | 0.18 | 0.63 | 2.04 | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5ns | 184833 | 126 | 2.81 | 0.92 | 0.66 | 0.53 | 2.65 | 5.45 | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S6bns | 184833 | 6 | 2.66 | 0.09 | 0.22 | 0.18 | 0.67 | 3.32 | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5final | 184833 | 126 | 2.81 | 0.92 | 0.66 | 0.53 | 2.65 | 5.45 | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5 | 185010 | 123 | 8.33 | 0.74 | 0.75 | 0.53 | 2.56 | 10.89 | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S6b | 185010 | 6 | 8.00 | 0.24 | 0.31 | 0.18 | 0.90 | 8.90 | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5ns | 185010 | 123 | 9.58 | 1.31 | 0.75 | 0.53 | 3.13 | 12.71 | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S6bns | 185010 | 6 | 9.24 | 0.28 | 0.35 | 0.18 | 0.98 | 10.23 | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5final | 185010 | 123 | 9.58 | 1.31 | 0.75 | 0.53 | 3.13 | 12.71 | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5 | 185264 | 123 | 3.80 | 0.35 | 0.66 | 0.53 | 2.08 | 5.88 | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S6b | 185264 | 6 | 2.90 | 0.10 | 0.22 | 0.18 | 0.68 | 3.58 | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5ns | 185264 | 123 | 5.05 | 0.39 | 0.66 | 0.53 | 2.12 | 7.16 | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S6bns | 185264 | 6 | 4.15 | 0.14 | 0.22 | 0.18 | 0.72 | 4.86 | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5final | 185264 | 123 | 5.05 | 0.39 | 0.66 | 0.53 | 2.12 | 7.16 | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector-all | S5ns | 184777 | 123 | 7.81 | 0.52 | 0.67 | 0.53 | 2.25 | 10.06 | sensor_results_tablet-m6_50_plain-rotationVector-all_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector-all | S5final | 184777 | 123 | 7.81 | 0.52 | 0.67 | 0.53 | 2.25 | 10.06 | sensor_results_tablet-m6_50_plain-rotationVector-all_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector | S5 | 184777 | 123 | 5.66 | 0.24 | 0.67 | 0.53 | 1.97 | 7.63 | sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector | S6b | 184777 | 6 | 5.48 | 0.19 | 0.31 | 0.18 | 0.86 | 6.34 | sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector | S5ns | 184777 | 123 | 6.91 | 1.30 | 0.67 | 0.53 | 3.03 | 9.93 | sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector | S6bns | 184777 | 6 | 6.73 | 0.23 | 0.31 | 0.18 | 0.89 | 7.63 | sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector | S5final | 184777 | 123 | 6.91 | 1.30 | 0.67 | 0.53 | 3.03 | 9.93 | sensor_results_tablet-m6_50_plain-rotationVector_ns-given.jsonl |
| hapt_acc | S5 | 1122772 | 776 | 5.01 | 0.41 | 0.27 | 0.09 | 0.85 | 5.87 | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_acc | S6b | 1122772 | 12 | 4.30 | 0.12 | 0.09 | 0.03 | 0.26 | 4.56 | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_acc | S5ns | 1122772 | 776 | 6.26 | 0.54 | 0.28 | 0.09 | 0.99 | 7.25 | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_acc | S6bns | 1122772 | 12 | 5.54 | 0.15 | 0.10 | 0.03 | 0.31 | 5.85 | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_acc | S5final | 1122772 | 776 | 6.26 | 0.51 | 0.30 | 0.09 | 0.99 | 7.25 | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_gyro | S5 | 1122772 | 776 | 8.38 | 0.55 | 0.30 | 0.09 | 1.03 | 9.40 | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| hapt_gyro | S6b | 1122772 | 12 | 6.88 | 0.18 | 0.12 | 0.03 | 0.36 | 7.23 | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| hapt_gyro | S5ns | 1122772 | 776 | 9.62 | 0.61 | 0.31 | 0.09 | 1.10 | 10.73 | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| hapt_gyro | S6bns | 1122772 | 12 | 8.12 | 0.22 | 0.13 | 0.03 | 0.41 | 8.53 | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| hapt_gyro | S5final | 1122772 | 776 | 9.62 | 0.61 | 0.34 | 0.09 | 1.12 | 10.75 | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |

- Tablet overhead for S5/S5ns/S5final: 1.97-3.13 B/reading, against 0.85-1.12 on HAPT. Of that:
  - FSM/VM maps 0.53 B/reading (32 kB per table at 185k readings) against 0.09 on HAPT;
  - heap + PK + TOAST index 0.66-0.75 against 0.27-0.34 on HAPT: mostly the minimum pages of 3 partitions
    (about 120 kB), shared by 185k readings instead of 1.12M;
  - TOAST beyond the payload 0.24-1.31 against 0.41-0.61 on HAPT. This part depends on how a burst's payload
    divides into 1,996-byte chunks, not on the number of readings, so it varies by sensor and does not shrink.
- Computed, not measured: with the first two parts scaled to 1.1M readings (about 1.2 B/reading × 185/1,100 ≈ 0.2),
  a tablet sensor's table would be about payload + TOAST beyond payload + 0.2 B/reading, for example gyroscope S5ns
  2.81 + 0.92 + 0.2 ≈ 3.9 and linearAcceleration S5ns 9.58 + 1.31 + 0.2 ≈ 11.1.

### Reviews (8 Dec): S5p, PROPOSAL.md 5.1's burst row as written (`run_sensor.py` `SBProp`; `reviews-run.sh`; logs `logs/rev-s5p*.log`; locks `bench-rev-s5p-*`, 19:57:26-19:58:33, post-restart)

Fable F24, astra and neon found that S5final has no `capture_seq`, a 3-column key and `build_id` in another place,
so it is not 5.1's row. S5p is the table as 5.1 writes it: `received_at, burst_start, burst_end, upload_id,
stream_id bigint, capture_seq bigint, zone_id, offset_seconds, build_id, reading_count, value_count, codec,
quality_flags, payload`, PK `(stream_id, burst_start, capture_seq, received_at)`, partitioned by `received_at` month
(no foreign key to `streams`, as in every S5 variant). `capture_seq` numbers a stream's bursts 1, 2, ... in burst
order; `value_count` is the number of value arrays stored (5 for the rotation vector with all values); the payload is
5.1's codec 1: nanosecond offsets and the value arrays through pcodec, then the accuracy part as run-length pairs
(varint count, int8). The exports carry no accuracy, so every burst has one pair with accuracy 3 (assumed; a sensor
whose accuracy changes inside a burst adds 2-3 B per change). The insert's retry probe is 5.1's `NOT EXISTS` on
`(stream_id, burst_start, capture_seq)`. Checks added for S5p: the column order and PK read from the catalog; the
accuracy part of every stored payload; and, in a transaction rolled back afterwards, a second burst with the same
stream and microsecond start and its own `capture_seq` is stored (2 rows under that start), while re-sending either
one (same start and `capture_seq`, also with `received_at` 40 days later, in another partition where one exists)
stores nothing.

| source | candidate | readings | bursts (median size) | heap / TOAST / index / total B/reading | payload B/reading | pg_dump -Fc B/reading | per-partition -Fd B/reading | WAL B/reading | bit-exact load, ns times, after erasure | 5.1 columns, accuracy part, same-start cases | all values bit-exact | log |
|---|---|---:|---:|---|---:|---:|---:|---:|---|---|---|---|
| wisdm | S5ns | 1,098,207 | 7,324 (150) | 9.79 / 0.07 / 0.32 / 10.32 | 8.83 | 9.26 | 9.26 | 10.43 | yes |  |  | sensor_results_wisdm_150_ns-android-us.jsonl |
| wisdm | S5final | 1,098,207 | 7,324 (150) | 10.17 / 0.07 / 0.32 / 10.70 | 8.83 | 9.32 | 9.32 | 10.66 | yes |  |  | sensor_results_wisdm_150_ns-android-us.jsonl |
| wisdm | S5p | 1,098,207 | 7,324 (150) | 10.25 / 0.08 / 0.37 / 10.88 | 8.85 | 9.35 | 9.35 | 10.77 | yes | yes |  | sensor_results_wisdm_150_ns-android-us.jsonl |
| tablet-acc30-accelerometer | S5ns | 108,818 | 120 (899) | 0.23 / 6.55 / 0.45 / 9.03 | 4.83 | 5.38 | 5.37 | 6.09 | yes |  |  | sensor_results_tablet-acc30-accelerometer_ns-given.jsonl |
| tablet-acc30-accelerometer | S5final | 108,818 | 120 (899) | 0.23 / 6.55 / 0.45 / 9.03 | 4.83 | 5.43 | 5.42 | 6.05 | yes |  |  | sensor_results_tablet-acc30-accelerometer_ns-given.jsonl |
| tablet-acc30-accelerometer | S5p | 108,818 | 120 (899) | 0.23 / 6.55 / 0.45 / 9.03 | 4.83 | 5.43 | 5.42 | 5.98 | yes | yes |  | sensor_results_tablet-acc30-accelerometer_ns-given.jsonl |
| hapt_acc | S5ns | 1,122,772 | 776 (1500) | 0.07 / 6.93 / 0.07 / 7.25 | 6.26 | 7.00 | 7.00 | 6.98 | yes |  |  | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_acc | S5final | 1,122,772 | 776 (1500) | 0.09 / 6.90 / 0.07 / 7.25 | 6.26 | 7.01 | 7.01 | 7.02 | yes |  |  | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_acc | S5p | 1,122,772 | 776 (1500) | 0.09 / 6.94 / 0.08 / 7.29 | 6.26 | 7.02 | 7.01 | 7.02 | yes | yes |  | sensor_results_hapt_acc_1500_ns-android-us.jsonl |
| hapt_gyro | S5ns | 1,122,772 | 776 (1500) | 0.07 / 10.40 / 0.07 / 10.73 | 9.62 | 10.80 | 10.79 | 10.59 | yes |  |  | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| hapt_gyro | S5final | 1,122,772 | 776 (1500) | 0.09 / 10.40 / 0.07 / 10.75 | 9.62 | 10.81 | 10.81 | 10.62 | yes |  |  | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| hapt_gyro | S5p | 1,122,772 | 776 (1500) | 0.09 / 10.40 / 0.08 / 10.75 | 9.63 | 10.82 | 10.82 | 10.63 | yes | yes |  | sensor_results_hapt_gyro_1500_ns-android-us.jsonl |
| tablet-m6_50_plain-accelerometer | S5ns | 184,149 | 123 (1497) | 0.13 / 4.36 / 0.27 / 5.83 | 3.58 | 4.05 | 4.05 | 4.29 | yes |  |  | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer | S5final | 184,149 | 123 (1497) | 0.13 / 4.36 / 0.27 / 5.83 | 3.58 | 4.08 | 4.07 | 4.35 | yes |  |  | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-accelerometer | S5p | 184,149 | 123 (1497) | 0.13 / 4.36 / 0.27 / 5.83 | 3.59 | 4.09 | 4.08 | 4.32 | yes | yes |  | sensor_results_tablet-m6_50_plain-accelerometer_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5ns | 185,012 | 123 (1505) | 0.13 / 8.46 / 0.27 / 9.92 | 7.11 | 8.12 | 8.12 | 8.11 | yes |  |  | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5final | 185,012 | 123 (1505) | 0.13 / 8.46 / 0.27 / 9.92 | 7.11 | 8.15 | 8.14 | 8.11 | yes |  |  | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gravity | S5p | 185,012 | 123 (1505) | 0.13 / 8.46 / 0.27 / 9.92 | 7.12 | 8.15 | 8.15 | 8.11 | yes | yes |  | sensor_results_tablet-m6_50_plain-gravity_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5ns | 184,833 | 126 (1504) | 0.13 / 3.99 / 0.27 / 5.45 | 2.81 | 3.19 | 3.18 | 3.50 | yes |  |  | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5final | 184,833 | 126 (1504) | 0.13 / 3.99 / 0.27 / 5.45 | 2.81 | 3.21 | 3.21 | 3.53 | yes |  |  | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-gyroscope | S5p | 184,833 | 126 (1504) | 0.13 / 3.99 / 0.27 / 5.45 | 2.81 | 3.22 | 3.21 | 3.48 | yes | yes |  | sensor_results_tablet-m6_50_plain-gyroscope_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5ns | 185,010 | 123 (1505) | 0.13 / 11.25 / 0.27 / 12.71 | 9.58 | 10.91 | 10.91 | 10.78 | yes |  |  | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5final | 185,010 | 123 (1505) | 0.13 / 11.25 / 0.27 / 12.71 | 9.58 | 10.94 | 10.94 | 10.76 | yes |  |  | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-linearAcceleration | S5p | 185,010 | 123 (1505) | 0.13 / 11.25 / 0.27 / 12.71 | 9.58 | 10.95 | 10.94 | 10.75 | yes | yes |  | sensor_results_tablet-m6_50_plain-linearAcceleration_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5ns | 185,264 | 123 (1507) | 0.13 / 5.70 / 0.27 / 7.16 | 5.05 | 5.63 | 5.62 | 5.86 | yes |  |  | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5final | 185,264 | 123 (1507) | 0.13 / 5.70 / 0.27 / 7.16 | 5.05 | 5.66 | 5.65 | 5.90 | yes |  |  | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-magnetometer | S5p | 185,264 | 123 (1507) | 0.13 / 5.70 / 0.27 / 7.16 | 5.05 | 5.66 | 5.65 | 5.86 | yes | yes |  | sensor_results_tablet-m6_50_plain-magnetometer_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector-all | S5ns | 184,777 | 123 (1503) | 0.13 / 8.60 / 0.27 / 10.06 | 7.81 | 8.88 | 8.88 | 8.80 | yes |  | yes (123 bursts) | sensor_results_tablet-m6_50_plain-rotationVector-all_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector-all | S5final | 184,777 | 123 (1503) | 0.13 / 8.60 / 0.27 / 10.06 | 7.81 | 8.91 | 8.91 | 8.85 | yes |  | yes (123 bursts) | sensor_results_tablet-m6_50_plain-rotationVector-all_ns-given.jsonl |
| tablet-m6_50_plain-rotationVector-all | S5p | 184,777 | 123 (1503) | 0.13 / 8.60 / 0.27 / 10.06 | 7.81 | 8.92 | 8.91 | 8.85 | yes | yes | yes (123 bursts) | sensor_results_tablet-m6_50_plain-rotationVector-all_ns-given.jsonl |

- 5.1 as written against S5final: +0.18 B per reading at 150 per burst (WISDM: table 10.88 against 10.70; heap
  +0.08, index +0.05, payload +0.02 for the accuracy pair), +0.00 to +0.04 at 900 and 1,500 per burst; `pg_dump -Fc`
  +0.00 to +0.03; WAL +0.11 at 150 and within ±0.07 at 900 and 1,500. Against S5ns: +0.56 B at 150, +0.00 to +0.04 at 900 and 1,500.
- Every check passed on every source: columns in 5.1's order, the 4-column PK, the accuracy part exact in every row,
  the same-start and retry cases, readings and nanosecond times bit-exact after load and after erasure and cutoff,
  12/12 relations encrypted after restore; the rotation vector's five values bit-exact in all 123 bursts.
- The cutoff in this benchmark keeps the burst's original `burst_start` (F11's re-keyed retry is not run here).

### Reviews (8 Dec): Screen Time with `capture_sequence` set and `_ns`/`_offset_seconds` on every device time (`run_eventbytes.py --st-full`; `logs/rev-stfull.log`, smoke `logs/rev-stfull.small.log`; `logs/eventbytes_stfull_results.jsonl`; lock `bench-rev-stfull`, 19:58:36-20:00:48, post-restart)

neon found that the 5.2 run loaded `capture_sequence` and `capture_sequence_generation` as NULL, and 5.2 says every
device time carries its own `_ns` and offset. This run uses 5.2's Screen Time DDL with `capture_sequence bigint NOT
NULL` (a stream's captures numbered in order; the rows of one capture, those with one `screen_time_updated_at`,
share it) and `capture_sequence_generation uuid NOT NULL` (one v4 UUID per stream), and adds
`<name>_offset_seconds integer` and `<name>_ns smallint` for `first_pickup_at`, `longest_activity_start_at`,
`longest_activity_end_at` and `screen_time_updated_at` beside the observation window's pairs, each in its R15 group
and NULL when its time is NULL. Same rows and seeds as the 5.2 run (2,469,000 rows, 200 devices); the three pickup and
longest-activity times are set on device-hour rows only (one per capture of up to 34 rows), the update time on every row.

| table | rows | heap / index / total B/row (no lookups) | lookups B/row | total with lookups | 5.2 run (capture_sequence NULL, window pairs only) | difference | WAL B/row | R15 order | encrypted |
|---|---|---|---|---|---|---|---|---|---|
| screen_time | 2,469,000 | 174.31 / 86.16 / 260.53 | 0.19 | 260.71 | 229.13 / 229.31 | +31.40 | 348.4 | yes | 3/3 |

- The non-null `capture_sequence` and generation are 24 B per row (8 + 16, previously only null-bitmap bits); the
  update time's offset and `_ns` are on every row (6 B); the other three pairs only on device-hour rows. Together
  +31.4 B per row, 260.5 B without lookups and 260.7 with them, against 229.1 and 229.3.
- Index unchanged (86.2 B/row: PK 72.5, `(stream_id, observation_start_at)` 13.7).
- Column order as created is in the record's `column_order`; the R15 catalog check passed.

### Reviews (8 Dec): option C in Percona's documented WAL-encryption set-up, smoke scale (Fable F4, neon; `backup-percona.sh`, made from `backup-smoke.sh` by `make_backup_percona.py`; `logs/rev-backup-percona.log`, `logs/backup-percona/`; lock `bench-backup-percona`, 20:00:48-20:02:24, post-restart)

Set-up from Percona's pages (fetched 8 Dec into `refs/`): `archive_command = 'pg_tde_archive_decrypt %f %p
"pgbackrest ... archive-push %%p"'`, `restore_command` (pgBackRest `recovery-option`) `pg_tde_restore_encrypt %f %p
"pgbackrest ... archive-get %%f %%p"`, and `archive-async=n`, `archive-header-check=n`, `checksum-page=n`. repo1
aes-256-cbc, repo2 without a cipher, both posix, bundled, `repo-block=n`. Same steps as the 14:54 smoke: S5 fixture
(1,098,207 readings) plus markers in the main container (cluster 959 MB), full backup, a new receive-month partition,
incremental, named restore point between two marker rows, restore from repo1 to that point with the keyring copy, the
same without a keyring, the plaintext scan. Both wrappers are in the image (`/usr/pgsql-19/bin`).

| check | direct push (14:54 smoke, 15:32 verify, 30-day run) | Percona's set-up (this run) |
|---|---|---|
| `pgbackrest check` | ok | ok (twice) |
| full / incremental backup, repo1 | ok | 3.33 s / 1.54 s; repo1 backup directory 963,365,910 then 972,309,229 B (new partition 1,441,792 B) |
| `pgbackrest verify` | exit 29 on the 30-day repository (encrypted segment header) | **repo1 exit 0 (0.63 s), repo2 exit 0 (0.62 s)** |
| archived WAL first page header | random `xlp_magic` and `xlp_seg_size` (encrypted) | `xlp_magic` 0xD122, `xlp_seg_size` 16,777,216 in every segment read (repo2, 6 of 9): the archive holds **decrypted** WAL |
| plaintext float pattern, WAL archive | no cipher: 467 hits, all in segment …B8, written before the restart that turned WAL encryption on; 0 in encrypted segments; cipher repo 0 | repo1 (cipher) 0; repo2 (no cipher) 504 hits in segment …6A, the first one archived, which also holds WAL from before the restart that turned encryption on (the markers were inserted before it). Conclusive instead: the text `before restore point`, inserted after the restart, is readable in segment …71 of repo2's archive, and in no file of repo1 |
| PLAINMARK (catalog-row marker) | no cipher: 2 occurrences in 2 files; cipher repo 0 | repo1 (cipher) 0; repo2 (no cipher) 4 occurrences in 3 files (segment …6A and two backup bundle files: `pg_description` is a plain catalog) |
| plaintext float pattern, backups | 0 | 0 in both (data files are pg_tde pages) |
| restore to the restore point with the keyring | md5 equal | exit 0 in 4.44 s; restore_command written as the wrapper; up in 1.34 s; only the row before the restore point (rp_marker, created after the incremental, so replayed from the archive through the wrapper); **md5 over every sb_s5 row equal** |
| restore without a keyring | exits | the server exits: `FATAL: key "bench_server_key" not found in key provider "bench_global"` |

- With Percona's wrappers `verify` passes on both repositories; error 029 came from the direct push writing
  encrypted segments into the archive, as F4 said.
- The archive then holds plaintext WAL: on a repository without a cipher the planted pattern and the catalog marker
  are readable in the archived segments. Under this set-up the repository cipher is what protects the archive
  (`repo-cipher-type`), and the rule "WAL is encrypted from the first byte, or the archive leaks" no longer describes
  the archive.
- The server log of the restored container went to its logging collector (`log/` in the data directory), so this
  run's count of "restored log file" lines from `docker logs` (0) does not show the replay; the marker row does.
  `emergency-kit.sh` now reads the collector's files as well.
- The 30-day rerun in this set-up (items 41, 70, 71) and F5's like-for-like and block-incremental runs follow in
  their own section.

### Reviews (8 Dec): item 14 with 5.1's four-column key (`run_item14_cap.py`; `logs/rev-item14cap.log`, smoke `logs/rev-item14cap.small.log`; `logs/item14_cap_results.jsonl`; lock `bench-rev-item14cap`, 20:02:33-20:15:51, post-restart)

Fable F24: item 14 ran on the S5 key `(stream_id, burst_start, received_period)`, so two bursts with the same
microsecond start were one key. This run repeats it on 5.1's table (S5p's columns, PK `(stream_id, burst_start,
capture_seq, received_at)`, partitioned by `received_at`): the same fixture (200 devices x 6 streams x 30 days at 150
per burst, starts over 335 days; 10,368,000 bursts, `capture_seq` numbered per stream in burst order), the same
upload model (one device per round, each session sends a random 70% of its 72 new bursts, 2% re-sent bursts from the
fixture with a quarter of them changed, 1% of new bursts sent by one session with other content), 1,000 rounds at 2,
4 and 8 sessions, 15 monthly and 56 weekly partitions. Added: 1% of new bursts get a sibling with the same stream
and microsecond start, its own `capture_seq` and other content. Probe: 5.1's `NOT EXISTS` on `(stream_id,
burst_start, capture_seq)` across every partition, under `FOR NO KEY UPDATE` on the stream rows; outcomes judged per
`(stream_id, burst_start, capture_seq)`.

| partitions | sessions | uploads | duplicate rows | wrong outcomes | errors | same-start siblings sent | starts holding two rows (cumulative in the table) | STORED / DUPLICATE / CONTENT_DIFFERS | insert probe ms p50 / p95 / p99 | upload ms p50 / p95 / p99 |
|---|---|---:|---:|---:|---:|---:|---:|---|---|---|
| 15 (monthly) | 2 | 2,000 | 0 | 0 | 0 | 722 | 596 | 66,069 / 36,903 / 802 | 2.5 / 3.0 / 3.3 | 9.2 / 13.4 / 17.2 |
| 15 (monthly) | 4 | 4,000 | 0 | 0 | 0 | 708 | 1296 | 72,088 / 133,776 / 1,772 | 2.2 / 2.8 / 3.0 | 15.7 / 25.8 / 29.7 |
| 15 (monthly) | 8 | 8,000 | 0 | 0 | 0 | 725 | 2021 | 72,720 / 340,058 / 2,712 | 2.0 / 2.6 / 3.0 | 23.8 / 43.9 / 52.4 |
| 56 (weekly) | 2 | 2,000 | 0 | 0 | 0 | 722 | 596 | 66,069 / 36,903 / 802 | 4.2 / 5.1 / 5.8 | 13.8 / 20.0 / 23.3 |
| 56 (weekly) | 4 | 4,000 | 0 | 0 | 0 | 708 | 1296 | 72,088 / 133,804 / 1,744 | 3.9 / 4.7 / 5.4 | 22.5 / 37.7 / 42.8 |
| 56 (weekly) | 8 | 8,000 | 0 | 0 | 0 | 725 | 2021 | 72,720 / 340,018 / 2,752 | 3.9 / 4.6 / 5.3 | 41.4 / 75.6 / 84.9 |

- 0 duplicate rows, 0 wrong outcomes and 0 errors at every session count and partition count; every same-start
  sibling that a session sent was stored beside its burst. "Starts holding two rows" is lower than "siblings sent"
  at 2 sessions because a sibling or its burst is sent by neither session in about 17% of cases (each session sends
  70%); the count is cumulative over the three session runs in one table.
- Against the 3-column run (the table above in "Items 11-14 ... at study scale"): insert probe p50 2.0-2.5 ms
  (monthly) and 3.9-4.2 ms (weekly) against 2.0-2.4 and 3.6-3.8, a difference of 0.0-0.4 ms; upload p50 -0.8 to
  +2.4 ms at 15 partitions and +1.8 to +3.6 ms at 56 (one run each, so these include run-to-run variation).

### Reviews (8 Dec): option C at 30 days in Percona's set-up, bk30 alone in its cluster, block incremental off and on (Fable F4/F5; MEASURE-QUEUE items 41, 43, 44, 51, 70, 71; MERGED.md MEASURE 4; `run_backup30.py --percona`, `c30-server.sh`, `c30-queue.sh`, `emergency-kit.sh` with `KIT_LAST=logs/backup30_percona_last.json`; logs `logs/c30-run.log`, `logs/c30-kit.log`, `logs/backup-percona30/`, `logs/backup30-percona-verify-repo{1,2}.log`, `logs/backup30_percona_results.jsonl`; smoke `logs/c30-run.small.log`, `logs/c30-kit.small.log`, `logs/backup30_percona_results.small.jsonl`; locks `bench-c30-*`, 20:18:53-20:44:48)

Container `schema-bench-pg19-c30`: a cluster holding only `bk30` beside the image's empty default databases (day 30:
database 912,824,863 B, cluster 944,630,411 B). Same data and days as "Items 41, 42, 51: 30 days of backups" above
(10 devices x 30 days, device 3 erased on day 20). Option C in Percona's documented set-up: `archive_command`
through `pg_tde_archive_decrypt`, `restore_command` through `pg_tde_restore_encrypt` (a pgBackRest
`recovery-option`), `archive-async=n`, `archive-header-check=n`, `checksum-page=n`, `pg_tde.wal_encrypt = on`, two
repositories, both `aes-256-cbc`, bundled, `retention-full=2`, `compress-type=zst`: repo1 `block=n`, repo2 `block=y`.
Each day both repositories were backed up, timed apart (full on days 1, 8, 15, 22, 29). The smoke (3 devices, 9
days) ran with `compress-type=none`.

| after day 30 | bytes | x database |
|---|---:|---:|
| database (`pg_database_size`) | 912,824,863 | 1.00 |
| today's scheme, retained `-Fc` dumps | 8,457,098,203 | 9.26 |
| option A, retained (daily `-Fd` sets + partition files) | 4,235,992,205 | 4.64 |
| A + B, restic repository (30 snapshots) | 4,962,691,390 | 5.44 |
| C repo1 (`block=n`): backup directory + WAL archive | 4,133,120,601 + 102,326,884 = 4,235,447,485 | 4.64 |
| C repo2 (`block=y`): backup directory + WAL archive | 1,862,608,759 + 102,327,710 = 1,964,936,469 | 2.15 |
| earlier run (main cluster, no repository cipher, `compress-type=none`) | 5,802,828,623 + 704,653,260 | 7.1 |

| per day | repo1 (`block=n`) | repo2 (`block=y`) |
|---|---:|---:|
| incremental backup, growth of the backup directory, median of 25 incremental days | 275,686,639 B | 47,288,735 B |
| backup time, median of 30 days / day 30 | 1.9 s / 2.0 s | 1.5 s / 2.0 s |
| WAL archived per incremental day, zstd, median (mean; day 20 with the erasure) | 12,973,046 B (21,261,802; 160,934,938) | same archive |
| WAL segments cut per incremental day, median (mean; min-max; day 20) | 7 (9; 7-33; 33) | same |
| archived bytes per segment on day 30 (zstd) | 1,705,448 of 16,777,216 (10.2%) | |
| uncompressed (smoke, 3 devices, `compress-type=none`) | 67,110,472 B per day = 4 segments of 16 MiB | |

- The day-30 log line of each day is in `logs/c30-run.log` (`day 30: ... pgBackRest incr backup dir 3942 MiB + archive
  98 MiB (60 segments), repo2 (block) 1776 MiB + 98 MiB in 2.0 s`).
- Block incremental cuts repo2's incrementals to 17% of repo1's (47 against 276 MB a day) and the day-30 total from
  4.64x to 2.15x the database. Both totals include two full backups (retention-full=2).
- WAL with zstd is about a tenth of its uncompressed size here. Segments cut per day include the switch at the start
  and end of each of the two backups. The archive shrinks on full days, when retention expires the oldest full and
  its WAL.
- `pgbackrest verify`: exit 0 on both repositories, no ERROR or WARN lines (the `verify` entry of
  `logs/backup30_percona_results.jsonl`'s summary row; the per-repository files `logs/backup30-percona-verify-repo{1,2}.log` were
  overwritten by the later chain run and now hold that run's, also exit 0, kept as `logs/backup30-percona-chain-verify-repo{1,2}.log`).
- Item 42: pass. `bk_s5_2026_09_01`'s dump file hashed identical on days 18, 19 and 21-30 and changed on day 20 only.
- Item 51: no `PLAINMARK` and no encrypted-row marker in any file of either repository (archive included: the
  wrapper decrypts WAL, so the archive holds plaintext WAL under the repository cipher only). The restic repository:
  0 hits. Today's `-Fc` and option A's daily sets hold the marker once decompressed, as in the earlier run.
- Times on day 30: today's dump 34.4 s, option A 21.2 s, restic 2.3 s, C 2.0 s per repository.

Kit drill (items 70, 71; `logs/c30-kit.log`), from the kit only (keyring files, restic password, the pgBackRest
config with both repository paths and the wrapped `restore_command`):

| restore | result |
|---|---|
| C from repo1, fresh volume | `pgbackrest restore` 6.9 s (901.2 MB, 1,644 files); ready 1.3 s after start; 4 WAL segments through `restore_command`; md5 fingerprint and full fingerprint equal (10 tables, 888,136 rows); 27 of 27 relations encrypted; same system identifier |
| C from repo2 (block incremental) | restore 5.7 s; 3 segments; both fingerprints equal; 27 of 27 encrypted |
| C with an empty keyring directory | server exits: `FATAL: key "bench_server_key" not found in key provider "bench_global"` |
| A + B (restic restore, then `pg_restore` of the day-30 set and the partition file into a fresh cluster) | restic 1.6 s, `pg_restore` 14.9 s; both fingerprints equal |
| restic with a wrong password | exit 12, `Fatal: wrong password or no key found` |
| 71: restore into a directory on this Mac's disk, `--type=immediate --target-action=pause` | restored and paused 4.2 s; both fingerprints equal at the pause point; promoted; 14.7 s in all |

- The restored servers' logs carry six `password authentication failed for user "postgres"` lines from 20:19-20:21
  (02:19-02:21 UTC). They are the source server's own log files, copied in the data directory (the logging collector
  writes under PGDATA), not events of the restore.

### Reviews (8 Dec): MEASURE 6, the kit drill with a full fingerprint (`emergency-kit.sh`, `fp_stream.sh`, `hashlines.py`; logs `logs/c30-kit.log`, `logs/backup-percona30/fullfp-*.txt`; lock `bench-c30-kit`, 20:42:52-20:44:48)

`fp_stream.sh` fingerprints every table of a database in schema `public` (a partitioned table as one): `COPY (SELECT *
FROM t ORDER BY <primary key>) TO STDOUT` per table, with `TimeZone=UTC`, `DateStyle=ISO,YMD`,
`extra_float_digits=1` and `bytea_output=hex`, streamed to this Mac and hashed with SHA-256 as it arrives (no
`string_agg`, so no 1 GB value limit); one line per table with its rows and hash. Any error, any missing table or any
differing hash fails the comparison and names the table. It ran inside the 30-day kit drill above, on the c30
repositories (C from repo1 and repo2, A + B, and 71's paused restore).

| compared with the source (10 tables, 888,136 rows) | full fingerprint | earlier md5 fingerprint |
|---|---|---|
| C, repo1 | equal | equal |
| C, repo2 | equal | equal |
| A + B | equal | equal |
| 71 at the pause point | equal | equal |
| C, repo1, after `UPDATE rec_screen_time SET duration_seconds = duration_seconds + 1` on one row | **NO: `rec_screen_time`** | equal (missed) |

- Tables: `bk_s5` 482,889, `bk_s5_streams` 60, `plant_marker` 1, `rec_battery` 5,891, `rec_network` 83,156,
  `rec_notification` 26,845, `rec_screen_time` 230,521, `rec_settings` 6,435, `rec_upload_diagnostics` 22,409,
  `rec_usage` 29,929.
- Pass: the altered row fails the full fingerprint and names its table. The earlier md5 fingerprint hashes only
  `record_id` for `rec_screen_time` (and covers five of the ten tables), so it reported "equal" for the altered
  restore.

### Reviews (8 Dec): MEASURE 9, TOAST-index encryption after TRUNCATE, a rewriting ALTER TABLE and CLUSTER (`mq9-toastidx.sh`; `logs/mq9-run.log`; dumped index files `logs/toastidx-mq9-*.bin`; lock `bench-mq9`, 20:44:58-20:45:32)

Q2's smoke set-up (`sql/smoke-setup.sql`): `smoke_enc` (`tde_heap`, 2,000 rows each with a TOASTed value, so the
TOAST index holds 2,000 chunk ids) and the `heap` control `smoke_plain`. After each step: `pg_tde_is_encrypted` on
the table, its TOAST table and every index, and the TOAST index's file read from disk (B-tree magic in block 0, chunk
ids found in clear).

| step on `smoke_enc` | table | TOAST | TOAST index | TOAST index on disk | PK and other index |
|---|---|---|---|---|---|
| initial | encrypted | encrypted | encrypted | no magic, 0/2,000 chunk ids | encrypted |
| control `smoke_plain` (heap) | | | not encrypted | magic, 2,000/2,000 | |
| `TRUNCATE`, then 2,000 rows again | encrypted | encrypted | encrypted | no magic, 0/2,000 | encrypted |
| `ALTER TABLE ... ALTER COLUMN n TYPE bigint` (relfilenode 5,370,703 -> 5,372,710) | encrypted | encrypted | encrypted | no magic, 0/2,000 | encrypted |
| `CLUSTER smoke_enc USING smoke_enc_marker_idx` | encrypted | encrypted | **not encrypted** | **magic, 2,000/2,000 chunk ids in clear** | encrypted |

- **Fail for CLUSTER**: like `REPACK (CONCURRENTLY)` and `REINDEX` of the TOAST index (Q2 above), `CLUSTER` leaves
  the TOAST index in plaintext on pg_tde 2.3.0. TRUNCATE and the rewriting ALTER TABLE keep it encrypted.
- So the upkeep rule stands as written for REPACK (the pg_repack client, then a `pg_tde_is_encrypted` check of the
  TOAST index), and CLUSTER belongs on the same list of commands not to run on an encrypted table with TOAST.

### Reviews (8 Dec): MEASURE 7 (MEASURE-QUEUE item 84), every float32 bit pattern through pco 1.1.0 and pco-jni 1.0.3, and decode time (`mq7-run.sh`, `pco-bench/src/bin/allbits.rs`, `mq7/src/AllBits.java`; `logs/mq7-run.log`, `logs/mq7_results.jsonl`, samples `mq7/samples/`; lock `bench-mq7`, 20:46:40-20:49:28)

Rust: the `pco` crate 1.1.0 (`simple_compress`/`simple_decompress`, default `ChunkConfig`). Java: `io.github.pcodec:pco-jni`
1.0.3 from Maven Central (SHA-1 matches Maven's `.sha1`; SHA-256 a5bb53d3...2972b02) with its dependency
`org.questdb:jar-jni` 1.2.0 (SHA-1 b8e5ae97...d1379, matches), on this Mac's OpenJDK 17.0.21 (darwin-aarch64 native
library from the jar). Values go into Java through `Float.intBitsToFloat` into a `float[]` and come back through
`Float.floatToRawIntBits`, the path a Kotlin caller with `SensorEvent.values` takes. All 2^32 patterns, two ways:
`seq` (burst k = patterns k x 1,500 ... in order, 2,863,312 bursts) and `perm` (bursts of 150 of `fmix32(i)`, a
bijection, so values from all over the range sit together, 28,633,116 bursts). 32 threads each.

| encoder | bursts | values checked | NaN values among them | bursts not bit-identical after decode | compressed bytes | wall s |
|---|---:|---:|---:|---:|---:|---:|
| Rust pco 1.1.0, `seq` 1,500 | 2,863,312 | 4,294,967,296 (all) | 16,777,214 | **0** | 83,036,216 | 7.1 |
| pco-jni 1.0.3, `seq` 1,500 | 2,863,312 | 4,294,967,296 (all) | 16,777,214 | **0** | 83,036,066 | 9.8 |
| Rust pco 1.1.0, `perm` 150 | 28,633,116 | 4,294,967,296 (all) | 16,777,214 | **0** | 17,867,063,968 | 54.9 |
| pco-jni 1.0.3, `perm` 150 | 28,633,116 | 4,294,967,296 (all) | 16,777,214 | **0** | 17,867,063,968 | 67.9 |

| cross-decode (every 4,096th burst plus every burst holding 0, -0.0, +-Inf, the quiet and signalling NaN edges, 0xFFFFFFFF, the smallest subnormal) | bursts | values | mismatched |
|---|---:|---:|---:|
| pco-jni decodes Rust's `seq` | 706 | 1,058,296 | 0 |
| Rust decodes pco-jni's `seq` | 706 | 1,058,296 | 0 |
| pco-jni decodes Rust's `perm` | 7,000 | 1,050,000 | 0 |
| Rust decodes pco-jni's `perm` | 7,000 | 1,050,000 | 0 |

- **Pass:** every one of the 2^32 patterns, every NaN payload (16,777,214), both infinities and -0.0 come back
  bit-identical from both libraries, in both burst shapes, and each library decodes the other's bursts.
- The two encoders do not write the same bytes: the order-free hash over all bursts differs in both modes (in the
  first 2,000 bursts of each mode the bytes were identical), and on real data the sizes differ (next table). pco-jni
  1.0.3 is a different encoder version from the `pco` 1.1.0 crate; the jar's native library does not name its `pco`
  version.

Decode time (10 runs each, single thread, the arrays of one burst decoded as S5 stores them: x, y, z as f32 and the
offsets as i64; the same input files as MEASURE-QUEUE item 8):

| data, per burst | coder | x / y / z / offsets B per reading | decode s per million readings | decode µs per burst | encode s per million |
|---|---|---|---:|---:|---:|
| WISDM, 150 | Rust pco 1.1.0 | 1.8231 / 1.7905 / 1.9337 / 2.0446 (7.59) | 0.0459 | 6.9 | 0.634 |
| WISDM, 150 | pco-jni 1.0.3 | 2.0570 / 2.3899 / 1.9906 / 2.0442 (8.48) | 0.1166 | 17.5 | 0.683 |
| HAPT accelerometer, 1,500 | Rust pco 1.1.0 | 1.6010 / 1.0209 / 1.0371 / 1.3511 (5.01) | 0.0147 | 21.3 | 0.231 |
| HAPT accelerometer, 1,500 | pco-jni 1.0.3 | 1.5476 / 0.9929 / 0.9871 / 1.3510 (4.88) | 0.0257 | 37.2 | 0.288 |

- For the replay comparison: decoding one stored burst costs 7-17 µs at 150 per burst and 21-37 µs at 1,500, so a
  decode-and-compare on every resent burst is a small cost beside the 2-4 ms probe of item 14. Comparing the stored
  bytes needs no decode, but only works if the phone's encoder is deterministic for the same input, which these
  results do not test across versions: a resend encoded by a different pco version will differ in bytes.
- Bytes: on WISDM at 150 per burst pco-jni 1.0.3 writes 8.48 B per reading against 7.59 for pco 1.1.0 (+0.89 B, +12%),
  on HAPT at 1,500 4.88 against 5.01 (-0.13 B). Every byte figure of S4c/S5/S5final above comes from the Python
  binding of pco 1.1.0 (same bytes as the Rust crate, MEASURE-QUEUE item 8); a phone writing with pco-jni 1.0.3 stores
  these pco-jni figures instead.

### Reviews (8 Dec): MEASURE 8 (MEASURE-QUEUE item 85), parallel scans, first run: the timed rounds ran prepared serial plans (`mq8_parallel.py`; `logs/mq8-run.prepared-plans.log`, `logs/mq8_parallel.prepared-plans.json`, smoke `logs/mq8-small.log`; lock `bench-mq8`, 20:45:33-20:46:40)

- No crash, no server restart (`pg_postmaster_start_time` unchanged), no failed statement, 20 of 20 burst-table and
  5 of 5 record-table relations encrypted; `EXPLAIN ANALYZE` launched 2 and 4 workers for every query (seq scan over
  57,600 TOASTed 1,500-reading bursts: 1,170 ms at 0 workers, 400 ms at 2, 254 ms at 4).
- **Not a valid comparison:** psycopg prepares a statement on its fifth execution and PostgreSQL keeps that plan
  across later `SET LOCAL max_parallel_workers_per_gather`, so every timed round at 2 and 4 workers ran the serial plan
  prepared at 0 workers (medians 1,127 / 1,138 / 1,116 ms). "Identical results" therefore compared serial runs. The
  script now sets `prepare_threshold = None`; the rerun is the next section. The export
  reads through a server-side cursor, which PostgreSQL never runs in parallel.

### Reviews (8 Dec): MEASURE 8 (MEASURE-QUEUE item 85), parallel scans, rerun with each execution planned under its own settings (`mq8_parallel.py` with `prepare_threshold = None`; `logs/mq8b-run.log`, `logs/mq8_parallel.json`, smoke `logs/mq8b-small.log`; lock `bench-mq8b`, 21:30:32-21:31:27)

Tables: `mq8_bursts` (5.1's burst row, monthly partitions, 57,600 bursts of 1,500 HAPT readings, 86.4 M readings, nearly
every payload in TOAST; 635 MB) and `mq8_records` (2,000,000 rows, 336 MB). `parallel_setup_cost` and
`parallel_tuple_cost` 0 and the minimum scan sizes 0, so the planner uses workers. 10 rounds per query and setting.

| query | ms median, 0 workers | 2 workers | 4 workers | workers launched | results equal to 0 workers |
|---|---:|---:|---:|---|---|
| sequential scan over every burst, detoasting each payload | 1,132 | 411 | 261 | 2, 4 | 10/10, 10/10 |
| index scan over 5 streams' bursts | 268 | 104 | 68 | 2, 4 | 10/10, 10/10 |
| sequential scan over the record table | 88 | 41 | 28 | 2, 4 | 10/10, 10/10 |
| index scan over 50 streams' records | 33 | 21 | 19 | 2, 4 | 10/10, 10/10 |
| export (3 streams x 10 days, ordered, every row hashed in the client) | 107 | 98 | 100 | in EXPLAIN only (see below) | 10/10, 10/10 |

- **Pass:** no crash, no server restart, no failed statement, every round equal to the serial result, 20 of 20 and 5 of
  5 relations encrypted. The parallel-scan crash that made today's Compose set
  `max_parallel_workers_per_gather = 0` does not occur on 19.0.1 + pg_tde 2.3.0 in these scans.
- The export reads through a server-side cursor, which PostgreSQL does not run in parallel, so its times are serial
  at every setting; its plain-statement plan launched 2 and 4 workers in EXPLAIN.

### Reviews (8 Dec): MEASURE 17 (MEASURE-QUEUE item 94), major-version path: cannot run yet (`refs/mq17/tags.json`, Docker Hub tag list fetched 20:38)

- `percona/percona-distribution-postgresql` has no release after 19.0.1-3: `latest`, `19`, `19.0` and `19.0.1-3` all
  point to the digest this image is built from (sha256:2af146d9..., pushed 2026-12-07); earlier 19 builds are
  19.0.1-1 and 19.0.1-2. There is no 19.x minor or 20 to upgrade to.
- The image has `pg_tde_upgrade` ("wraps pg_upgrade to support upgrade with pg_tde", 19.0.1); its run waits for the
  next release.

### Reviews (8 Dec): MEASURE 2 (MEASURE-QUEUE item 79), the retry identity `(stream_id, capture_seq)` (`mq2_retry.py`, `run_item14_cap.py` with `PROBES`; `logs/mq2-run.log`, `logs/mq2_retry.json`, smoke `logs/mq2-small.log`; lock `bench-mq2`, 20:50:35-21:24:07)

Run 1's table (5.1's columns, PK `(stream_id, burst_start, capture_seq, received_at)`, partitioned by `received_at`)
with item 14's fixture and harness (10,368,000 bursts at 150 per burst; 1,000 rounds at 2, 4 and 8 sessions; the
upload model of "item 14 with 5.1's four-column key" above). Three probe variants, run in this order on one table per
partitioning:
- `bs_seq`: `NOT EXISTS` and the stored-row lookup on `(stream_id, burst_start, capture_seq)` (5.1's text);
- `seq_pk`: on `(stream_id, capture_seq)`, served by the PK's `stream_id` range in each partition;
- `seq_idx`: the same with an added per-partition index `(stream_id, capture_seq)`.

Index bytes per reading:

| index | at 150 per burst (10.37 M rows, monthly) | at 1,500 per burst (key-only table, 1.04 M rows, 29 bursts per stream-day) | per row |
|---|---:|---:|---:|
| PK `(stream_id, burst_start, capture_seq, received_at)` | 0.580 | 0.0540 | 81-87 B |
| added `(stream_id, capture_seq)` | 0.219 | 0.0212 | 31.8-32.9 B |

Probe cost (insert probe: the `INSERT ... WHERE NOT EXISTS` of one upload, item 14's harness; single probe: one
prepared `SELECT 1` for 2,000 stored and 2,000 absent keys from one session, client round trip included; buffers: one
stored-key probe's `EXPLAIN (ANALYZE, BUFFERS)`):

| partitions | variant | insert probe ms p50 / p95 at 2, 4, 8 sessions | upload ms p50 at 2, 4, 8 | single probe µs p50 stored / absent | buffers per probe |
|---|---|---|---|---|---:|
| 15 (monthly) | `bs_seq` | 2.4/2.9, 2.2/2.7, 2.1/2.6 | 8.8, 14.4, 24.5 | 269 / 160 | 37 |
| 15 (monthly) | `seq_pk` | 8.1/12.0, 7.7/10.9, 7.5/10.8 | 23.5, 40.1, 73.1 | 553 / 513 | 130 |
| 15 (monthly) | `seq_idx` | 2.5/3.0, 2.1/2.7, 2.0/2.7 | 8.3, 13.4, 24.3 | 345 / 303 | 38 |
| 56 (weekly) | `bs_seq` | 4.4/5.1, 4.0/4.8, 3.9/4.8 | 14.7, 23.4, 42.1 | 526 / 363 | 156 |
| 56 (weekly) | `seq_pk` | 11.2/15.8, 10.6/15.5, 10.3/14.5 | 31.9, 53.2, 100.4 | 1,207 / 1,214 | 247 |
| 56 (weekly) | `seq_idx` | 4.1/4.9, 3.8/4.7, 3.8/4.7 | 14.0, 22.9, 42.4 | 1,068 / 817 | 159 |

- Concurrency: 0 wrong outcomes and 0 errors in all 18 runs; 0 duplicate `(stream_id, burst_start, capture_seq)`.
  The 200 duplicate `(stream_id, capture_seq)` rows shown under `seq_pk` and `seq_idx` are the rows `bs_seq`'s own
  resend cases (below) stored earlier in the same table; the two `(stream_id, capture_seq)` probes added none.
- `seq_idx` costs what `bs_seq` costs in the upload path (insert probe within 0.3 ms, same buffers per probe) for
  0.219 B per reading at 150 per burst (0.021 at 1,500). `seq_pk` reads the stream's whole PK range in every
  partition: 3-4x the buffers and about 3x the insert-probe time. The single-probe µs figures include the client round
  trip and ran in this order on a growing table; the buffer counts are the like-for-like comparison.

Resends (M1), 100 stored bursts per case and variant, resent after the fixture:

| case | `bs_seq` | `seq_pk` | `seq_idx` | sheet's outcome (parity items 41, 44; PROPOSAL.md 5.1 step 6) |
|---|---|---|---|---|
| `changed_start`: same `(stream_id, capture_seq)`, `burst_start` + 7 s, same payload | **STORED again: 2 rows per key (wrong)** | **DUPLICATE, 1 row (wrong: the harness compared the payload only)**; with the corrected comparison the same probe gives CONTENT_DIFFERS (rerun under `seq_idx_projected` below) | **DUPLICATE, 1 row (wrong: same)**; corrected: CONTENT_DIFFERS, as below | CONTENT_DIFFERS, 1 row |
| `trim_rekey`: stored copy trimmed by 5.1's text (re-encoded under the cutoff time, offsets rebased); the phone resends the original; no projection | **STORED again: 2 rows per key (wrong)** | **CONTENT_DIFFERS, 1 row (wrong)** | **CONTENT_DIFFERS, 1 row (wrong)** | DUPLICATE with its trimmed count, 1 row |
| `trim_keep_start`: M1's fix (offsets kept, `quality_flags` bit 2, start kept); the server applies the cutoff to the resend before the comparison | DUPLICATE, 1 row | DUPLICATE, 1 row | DUPLICATE, 1 row | DUPLICATE, 1 row |

- **Correction (coordinator, 8 Dec):** a resend under the same `capture_seq` with `burst_start` moved is not a
  duplicate. Moving the start moves every reading's time, and parity item 44's test (two times 300 ns apart) is
  `CONTENT_DIFFERS`; PROPOSAL.md 5.1 step 6 and its gate test say so. The harness's comparison (`run_item14_cap.upload`)
  compared the stored payload only and left `burst_start` out, so `changed_start` came back DUPLICATE under `seq_pk`
  and `seq_idx`. It now compares `burst_start` and the payload (every reading's time, start + offset, and value). The
  item 14 concurrency results are unaffected: their resends never changed the start.

- **Wrong outcomes against the sheet (coordinator, 8 Dec):** under parity item 41 (CONSOLIDATED.md) and Astra's/Neon's
  fix the server applies the same cutoff projection to a resend and compares the surviving readings, so a resend of a
  trimmed burst settles as a duplicate and the phone deletes it. Without that projection, `trim_rekey` comes back
  `CONTENT_DIFFERS` under both `(stream_id, capture_seq)` probes (`seq_pk`, `seq_idx`): the phone would hold a burst
  it can never settle. Under 5.1's probe (`bs_seq`) the same resend, and a resend with a changed start, are stored a
  second time (the readings export twice).

Fourth variant, `seq_idx_projected` (coordinator, 8 Dec; `mq2b_proj.py`; `logs/mq2b-proj.log`, `logs/mq2b_proj.json`,
smoke `logs/mq2b-proj.small.log`; lock `bench-mq2b`, 21:27:11-21:30:21; `changed_start` rerun with `burst_start` compared:
`mq2b_proj.py --tag startcmp`, `logs/mq2c-proj.log`, `logs/mq2b_proj.startcmp.json`, smoke `logs/mq2c-proj.small.log`,
lock `bench-mq2c`, 22:26:40-22:30:36): the `(stream_id, capture_seq)` probe with
the per-partition index, and before the comparison the server applies the participant's cutoff to the resend exactly
as it was applied to the stored copy (drop the readings before the cutoff, re-encode as the stored copy was
re-encoded: rebased under 5.1's text, offsets kept under M1's fix), then compares the surviving readings. A smaller
fixture than above (40 devices x 6 streams x 30 days at 150 per burst, 2,073,600 bursts, starts over 335 days, so 14
monthly and 50 weekly partitions); the projection runs in Python with pco 1.1.0 on the received payload.

| partitions | `changed_start` | `trim_rekey` | `trim_keep_start` | single probe µs p50 stored / absent (buffers) | projection µs per burst p50 / p95 |
|---:|---|---|---|---|---|
| 14 (monthly) | **CONTENT_DIFFERS, 1 row** (rerun with the start compared; the first run's DUPLICATE was the payload-only comparison) | **DUPLICATE, 1 row (settled with 100 readings)** | DUPLICATE, 1 row (100) | 151 / 125 (33) | 127 / 178 |
| 50 (weekly) | **CONTENT_DIFFERS, 1 row** (rerun, as above) | **DUPLICATE, 1 row (100)** | DUPLICATE, 1 row (100) | 281 / 251 (109) | 186 / 412 |

- **All three cases now match the sheet under `seq_idx_projected`:** a changed-start resend is CONTENT_DIFFERS (100 of
  100 at both partition counts, stored once; parity item 44, PROPOSAL.md 5.1 step 6), and both trimmed resends settle
  as duplicates, stored once, with their trimmed count (100 readings), under either trim rule; the phone can delete
  them. The rerun repeated the trimmed outcomes. Its timings: probe p50 stored / absent 157 / 124 µs at 14 partitions
  (33 buffers) and 289 / 240 µs at 50 (109 buffers); projection p50 / p95 141 / 205 µs and 122 / 181 µs. The first
  run's `changed_start` DUPLICATE came from the payload-only comparison (kept as `logs/mq2b-proj.payload-only.log`,
  `logs/mq2b_proj.payload-only.json`).
- The database probe is `seq_idx`'s query (same index, same plan shape); its buffers per probe track the partition
  count (33 at 14, 109 at 50; `seq_idx` read 38 and 159 at 15 and 56 on the 200-device table). The projection adds a
  decode and an encode only for a burst whose stream has a cutoff after its start: about 0.13-0.19 ms in Python,
  against an insert probe of 2-4 ms.

### Reviews (8 Dec): MEASURE 3 and 13 (MEASURE-QUEUE items 80 and 90), the corrected 5.2 rows and N2 on item 18's fixture (`run_eventbytes.py --s52c`, `mq3_ack.py`; `logs/mq3-s52c.log`, `logs/eventbytes_s52c_results.jsonl`, `logs/mq3-ack.log`, `logs/mq3_ack.json`, smokes `logs/mq3-s52c.small.log`, `logs/mq3-ack.small.log`; locks `bench-mq3`, `bench-mq3ack`, 21:24:12-21:26:46)

Item 18's fixture (`run_eventbytes.py`'s synthetic families at the dedicated server's rates, the same rows as the
5.2 DDL run "Items 18, 21: record tables built from PROPOSAL.md 5.2's DDL"). Corrected rows, each in R15 order:
usage with `event_type integer` and `device_user_id integer` in the 4-byte group and `zone_provenance smallint` in the
2-byte group (M9, M12); upload diagnostics with `occurrence_count integer` beside `diagnostic_day` in the 4-byte group
and `first_occurred_at` as the id time (the CHECK and the record id's time; the frame's `recorded_at` kept, as network
keeps its read time beside its window start) (M4, M11). Screen Time's corrected row is "Screen Time with
`capture_sequence` set" above (260.5 / 260.7 B).

| table | rows | heap | PK | **total B/row** | with lookups | WAL B/row | `-Fc` B/row | R15 | encrypted | 5.2 DDL run (8 Dec 18:03) |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| usage, corrected | 321,000 | 117.0 | 71.7 | **188.8** | 220.4 | 247.9 | 46.5 | yes | 2 of 2 | 181.0, 212.6 with lookups |
| usage N2 (text inline, same rows, PK only) | 321,000 | 193.3 | 71.7 | **265.1** | (none) | 288.5 | 50.4 | yes | 4 of 4 | |
| upload diagnostics, corrected | 240,000 | 117.0 | 71.4 | **188.6** | 189.0 | 215.0 | 46.7 | yes | 2 of 2 | 188.65, 189.1 |

- Usage: +7.8 B per row against the 5.2 DDL run. PROPOSAL.md 5.2 computed 0 B for `zone_provenance` and
  `device_user_id integer` and "may add 8 B" for `event_type integer`; measured, the heap tuple moves up one 8-byte
  step (109.2 -> 117.0).
- Diagnostics: 0 B. `occurrence_count integer` fills the 4 bytes after `diagnostic_day`.
- **MEASURE 13, section 14's 25% rule on item 18's fixture:** L with its lookups (220.4 B) is **16.9% smaller** than
  N2 (265.1 B) on the same rows (the hash of the shared columns matched). That is under 25%, so the rule as written
  **picks N2** on this fixture, where Step 3's fixture gave L 26.3%. Fable's computed figure was about 16%.
- The WAL figures are one load each after a CHECKPOINT; the usage WAL rose 203.1 -> 247.9 B per row against the 5.2
  run for a 7.8 B larger row, so part of that difference is run-to-run (full-page images), not the row.

`collection_acknowledgments` (PROPOSAL.md 5.3 and the rename sheet's rows 61-79, 811-814) against today's
`participant_collection_acknowledgment` (column order of `ChroniclePostgresTables.kt`, PK `audit_entry_id`, index
`(study_id, recorded_at)`, V1's two partial unique indexes and four CHECKs), the same 50,000 synthetic decisions in
both (2,000 participants x 25; modules from the app's module names; triggers ENROLLMENT, PARTICIPANT_TOGGLE,
SETTINGS_CHANGE, WITHDRAWAL; `decision_seq` per enrollment key). The proposed row adds `acknowledged_ns smallint`,
`acknowledged_offset_seconds integer`, `receipt_provenance smallint` and `signing_key_id uuid`, makes
`source_random_device_id` a `uuid`, renames `recorded_at` to `received_at` and keeps `build text` with a CHECK.

| layout | heap | indexes | **total B/row** | WAL B/row | `-Fc` B/row | R15 | encrypted |
|---|---:|---:|---:|---:|---:|---|---|
| today | 408.0 | 157.9 (PK 45.7, study+time 55.4, key+seq 53.6, enrollment 3.3) | **566.7** | 700.2 | 71.1 | no | 7 of 7 |
| proposed | 401.2 | 157.9 (same) | **560.0** | 683.5 | 78.1 | yes | 7 of 7 |

- The four added columns cost less than `source_random_device_id` as text saved (37 -> 16 B): -6.7 B per row. The
  dump grows 7 B per row (the new uuid and numbers as text). No lookups on this table.

### Reviews (8 Dec): MEASURE 5 (MEASURE-QUEUE item 82), option A (pg_dump per set into age) and A + B (the same stream into restic), 30 days, with a concurrent erasure on day 22 (`run_optA.py`; `logs/mq5-optA.log`, `logs/optA_results.jsonl`, `logs/optA-fullfp-snapshot-d22.txt`, `logs/optA-fullfp-age.txt`, `logs/optA-fullfp-restic.txt`; smoke `logs/mq5-optA.small.log`, `logs/optA_results.small.jsonl`; locks `bench-mq5-small` 21:31:27-21:32:13, `bench-mq5` 21:32:13-21:40:32)

Set-up: run_backup30.py's fixture and days in database `bk30a` (main container). Each day one set inside one exported snapshot: a closed sensor partition is dumped when first closed or changed by an erasure, and the daily file holds everything else. Each `pg_dump -Fc --snapshot` stream is read once and piped into `age -r` (A) and `restic backup --stdin` (A + B). A keeps the run_backup30 retention (`RB.retained`); restic runs `forget --keep-daily 15 --keep-weekly 5 --keep-monthly 4 --prune` daily. Manifests `a/manifests/set-DD.json` hold each component's plaintext SHA-256.

| day | db_bytes | A retained bytes | A all files bytes | restic repo bytes | set s | components dumped |
|---|---|---|---|---|---|---|
| 1 | 37,181,983 | 21,725,000 | 21,725,466 | 21,706,778 | 1.5 | daily |
| 7 | 222,689,823 | 659,165,688 | 659,168,950 | 488,746,269 | 8.8 | daily |
| 14 | 438,426,143 | 2,497,573,768 | 2,497,580,313 | 1,703,637,265 | 17.2 | daily |
| 21 | 639,154,719 | 3,652,690,404 | 4,402,714,145 | 2,352,626,404 | 7.7 | daily |
| 22 | 669,719,071 | 3,651,536,231 | 4,885,013,337 | 2,371,156,628 | 29.2 | bk_s5_2026_09_01, daily |
| 30 | 889,430,543 | 4,071,139,045 (4.58x db) | 7,222,415,557 (8.12x) | 3,995,618,697 (4.49x) | 17.6 | daily |

| measure | value |
|---|---|
| set time, median over 30 days | 12.5 s (day 30: 17.6 s) |
| restic forget + prune, median | 0.7 s |
| restic snapshots on day 30 | 42; `stats --mode raw` compression ratio 1.00007 (the `-Fc` dumps are already compressed); raw stored size 3,883,717,410 B in 2,527 blobs |
| age overhead per file (age bytes - plaintext bytes), 34 files | median 53,200 B, max 93,464 B |
| partition dumps | days 17, 20, 22, 23 (bk_s5_2026_09_01 each time) |
| erasures | day 20: device 3, 63,360 rows; day 22: device 6 erased concurrently, 69,755 rows, committed after the partition dump and before the daily dump |

Restore of set 22 (the concurrent-erasure set) into fresh databases:

| source | restore s | daily stream bytes, SHA-256 = manifest | bk_s5_2026_09_01 stream bytes, SHA-256 = manifest | full fingerprint = snapshot's (10 tables) | device 6 rows in bk_s5_2026_09_01 / _10_01 / _11_01 / _12_01 | device 6 records |
|---|---|---|---|---|---|---|
| age | 8.7 | 165,416,905, yes | 316,763,238, yes | yes | 25,820 / 12,088 / 0 / 0 | 2,359 |
| restic | 10.5 | 165,416,905, yes | 316,763,238, yes | yes | 25,820 / 12,088 / 0 / 0 | 2,359 |

- The set is consistent at its snapshot: the erasure committed in the middle of the set does not appear in either file, and partition and daily agree (device 6 present in both, as in the snapshot). The source now has 13,826 bk_s5 rows for device 6's streams (rows loaded after the erasure), so the erasure itself took effect at the source.
- Item 51: 0 needle hits and 0 PLAINMARK hits in the age files (64 files) and in the restic repository (281 files).
- Compared with option C at 30 days (section above, same fixture): A retained 4.07 GB and restic 4.00 GB against repo2 (block incremental) 1.96 GB and repo1 4.24 GB. A without retention (all files) is 7.22 GB.

### Reviews (8 Dec): option C at 30 days with one full on day 1 and incrementals every day after (coordinator, for D7; `run_backup30.py --percona` with `C30_FULLS=once`, `c30-server.sh`, `emergency-kit.sh` with `KIT_LOGD=logs/backup-percona30-chain`; logs `logs/c30c-run.log`, `logs/c30c-kit.log`, `logs/backup30_percona_chain_results.jsonl`, `logs/backup-percona30-chain/`; the weekly-fulls run's kit pointer kept as `logs/backup30_percona_last.c30-zstd-weekly-fulls.json`; locks `bench-c30c-start`, `bench-c30c-run`, `bench-c30c-kit`, 21:40:32-22:06:21)

Same as the 30-day option C section above (bk30 alone in its cluster, Percona's WAL set-up, zstd, aes-256-cbc, repo1 block incremental off, repo2 on), except `kind = "full"` on day 1 only: each repository holds 1 full and 29 incrementals, and the day-30 incremental references all 29 earlier backups (`pgbackrest info`: reference list of 29). Retention never expires anything, so the WAL archive keeps every segment from day 1. Per-day incremental is the day's change in backup bytes, WAL archive excluded; growth is the day's change in `db_bytes`.

| day | db growth bytes | repo1 incr bytes (block n) | repo2 incr bytes (block y) | repo2 incr / growth | WAL archived bytes |
|---|---|---|---|---|---|
| 2 | 31,301,632 | 60,340,309 | 59,601,199 | 1.90 | 15,457,178 |
| 3 | 30,795,760 | 91,011,674 | 37,525,352 | 1.22 | 12,314,342 |
| 5 | 32,694,272 | 153,181,226 | 37,741,098 | 1.15 | 11,311,494 |
| 6 | 28,901,376 | 183,004,862 | 127,685,418 | 4.42 | 29,648,440 |
| 10 | 32,536,592 | 307,239,710 | 66,073,274 | 2.03 | 20,704,420 |
| 15 | 31,236,096 | 461,661,312 | 41,475,534 | 1.33 | 13,013,190 |
| 16 | 29,835,264 | 73,078,204 | 32,223,814 | 1.08 | 10,104,118 |
| 20 (erasure of device 3) | 31,473,664 | 615,546,710 | 399,695,986 | 12.70 | 164,421,706 |
| 21 | 15,114,240 | 212,701,344 | 110,879,790 | 7.34 | 43,150,696 |
| 25 | 30,621,696 | 333,401,174 | 42,243,210 | 1.38 | 13,178,560 |
| 30 | 30,801,920 | 485,780,776 | 41,055,310 | 1.33 | 12,849,574 |
| median, 29 incrementals | 30,779,376 | 275,256,478 | 39,010,630 | 1.32 | |
| median, weekly-fulls run (its incremental days) | 30,359,552 | 275,686,639 | 47,288,735 | 1.57 | |

Every day's row is in the jsonl (`c_backup_bytes`, `c_backup_bytes_repo2`, `c_archive_bytes*`, cumulative).

- Incremental size does not grow with chain length. Repo2, excluding days 6, 20 and 21 (the spikes): least-squares slope -0.33 MB per day on a mean of 43.6 MB, and the ratio to growth runs 1.22, 1.18, 1.15, 1.16 on the first days and 1.32, 1.22, 1.37, 1.32, 1.33 on the last five. Repo2's block map is the only part that grows with the chain: `size-map` 55 KB at the full, 496 KB on day 30.
- Repo1 grows each day with the size of the open sensor partition, not the chain: without block incremental a changed file is copied whole, so the daily copy is 60, 91, ... 461 MB on days 2-15, falls to 73 MB on day 16 when writes move to the next partition, and climbs again (485 MB on day 30). The weekly-fulls run shows the same median (275.7 MB).
- The day-20 erasure rewrites pages across the closed partition: repo2 400 MB, repo1 616 MB, WAL 164 MB that day.

Day 30 (db_bytes 913,111,583):

| repository | backup bytes | WAL archive bytes | total bytes | x db | weekly-fulls run total (x db) |
|---|---|---|---|---|---|
| repo1, block n | 8,262,425,305 | 587,986,150 | 8,850,411,455 | 9.69 | 4,235,447,485 (4.64) |
| repo2, block y | 1,805,149,165 | 587,988,314 | 2,393,137,479 | 2.62 | 1,964,936,469 (2.15) |

- Repo2's backups alone are smaller than the weekly-fulls run's (1.81 GB against 1.86 GB); the total is larger because the single full keeps every WAL segment since day 1 (588 MB against about 102 MB). Repo1 doubles: 29 whole-file copies of the growing partition.
- `pgbackrest verify`: exit 0 on both repositories, no errors (`logs/backup30-percona-chain-verify-repo{1,2}.log`). Item 42: `bk_s5_2026_09_01`'s dump identical on days 18, 19 and 21-30, changed on day 20 only. Item 51: no PLAINMARK and no encrypted-row marker in any file of either repository.

Kit drill from day 30, from the kit only (`logs/c30c-kit.log`; restore assembles the files from the full and all 29 incrementals):

| restore | result | weekly-fulls run |
|---|---|---|
| C from repo1 | `pgbackrest restore` 7.7 s (901.3 MB, 1,644 files); ready 1.3 s after start; 4 WAL segments through `restore_command`; md5 and full fingerprint equal (10 tables, 888,136 rows); 27 of 27 relations encrypted; same system identifier; one altered `duration_seconds` row makes the full fingerprint differ (`rec_screen_time`) | 6.9 s |
| C from repo2 | restore 7.0 s; 3 segments; both fingerprints equal; 27 of 27 encrypted | 5.7 s |
| C with an empty keyring | server exits: `FATAL: key "bench_server_key" not found in key provider "bench_global"` | same |
| A + B | restic 1.9 s, `pg_restore` 18.4 s; both fingerprints equal | 1.6 s, 14.9 s |
| restic with a wrong password | exit 12 | same |
| 71: restore to this Mac's disk, replay, pause, promote | restored and paused 5.1 s; both fingerprints equal at the pause point; promoted; 15.7 s in all | 14.7 s |

- Answer for D7: option C with one full and daily block incrementals (repo2) stays small. Each incremental is about 1.3x the day's data growth, flat over 29 days, and the day-30 restore through the whole chain takes 7.0 s with an equal full fingerprint. What grows is the retained WAL (588 MB by day 30), which only a later full (or a retention setting that lets it expire) removes. Without block incremental (repo1), infrequent fulls do not stay small: 9.7x the database by day 30.

### Reviews (8 Dec): MEASURE 18 (MEASURE-QUEUE item 95), WAL archive outage, first run: archive-push-queue-max breaks every push under Percona's wrapper (`mq18_outage.py`; `logs/mq18-outage.log`, `logs/mq18_outage.json`, smoke `logs/mq18-outage.small.log`; c30 container after the chain run; lock `bench-mq18-small` 22:14:57-22:15:41, `bench-mq18` 22:15:41-22:18:30)

Set-up: the c30 cluster (Percona's set-up, archive-async=n, two repositories). Both repository directories chmod 000, then 200 MiB batches of incompressible rows, each followed by a CHECKPOINT. Phases: outage, 8 batches; queue-max (`archive-push-queue-max=1GiB` added), 6 batches; restored (directories readable again, queue-max still set), 2 batches.

| phase | end of phase: pg_wal bytes | .ready files | archived (pg_stat_archiver) | failed |
|---|---|---|---|---|
| baseline | 301,990,262 | 0 | 332 | 24 |
| outage (8 batches) | 2,097,152,374 | 124 | 332 | 75 |
| queue-max (6 more) | 3,523,215,734 | 209 | 332 | 114 |
| restored (2 more), end of run | 4,395,630,966 | 261 | 332 | 151 |

- Without queue-max, pg_wal grows by the whole upload volume. The archiver retries the first failed segment (`000000010000000100000012`) and nothing later; uploads are not slowed (each batch 0.5-1.5 s).
- With `archive-push-queue-max` set, every `archive-push` aborts before reaching the repository:
  `ASSERT: [025]: absolute path '/dev/shm/pg_tde_archiveLjbemc/archive_status' is not in base path '/data/db'` (`command/archive/push/push.c:archivePushReadyList`). `pg_tde_archive_decrypt` hands pgBackRest a decrypted copy under /dev/shm, and the queue check looks for `archive_status` beside the file it was given.
  - So queue-max never drops WAL, and pg_wal kept growing past 1 GiB.
  - It also blocks archiving after the repositories come back: archived stayed at 332 through the restored phase.
  - pgBackRest's documented purpose for the option ("Better to lose the backup than have PostgreSQL go down", `refs/mq18/configuration.html`) does not hold in this set-up.
- After the config was restored, `pgbackrest check` exited 82 (archive timeout). The archiver was in its retry back-off with 261 segments queued, so the check's own segment did not arrive within 60 s. This run does not show whether or how fast archiving recovers. The container was removed by the queue right after.
- `pgbackrest verify` exit 0 on both repositories (WAL ranges end at `...0100000017` in repo1 and `...0100000022` in repo2).
- The second run (`mq18b_outage.py`, next section) and the third and fourth runs (the section after it) separate the questions:
  - recovery without queue-max;
  - queue-max with healthy repositories, with archive-async=n and =y;
  - queue-max with async during an outage.

### Reviews (8 Dec): MEASURE 16 (MEASURE-QUEUE item 93), upkeep as `chronicle_maintenance`: partition creator, invalid-index cleaner, pg_repack under uploads and an export (`mq16_repack.py`; `logs/mq16-repack.log`, `logs/mq16_repack.json`, smoke `logs/mq16-repack.small.log`; lock `bench-mq16r-small` 22:18:35-22:19:42, `bench-mq16r` 22:19:42-22:26:33. First run, invalid in trial b: `logs/mq16-repack.key-collision.log`, `logs/mq16_repack.key-collision.json`, lock `bench-mq16` 22:08:41-22:14:57)

Set-up: database mq16 in the main container with its own key. 5.1's burst row (`Table5p`, month partitions) holds 3,110,400 bursts (150 per burst, 60 devices × 6 streams × 30 days). `chronicle_maintenance` (LOGIN, not superuser) owns the tables; `chronicle_app` has INSERT and SELECT. The superuser runs only `CREATE EXTENSION pg_repack` and five grants: USAGE, CREATE on schema repack; EXECUTE on its functions; DML on its tables; CREATE on public; USAGE on public for the app. 310,137 rows (10%) were deleted from the fullest partition, `mq16_bursts_2026_09_01`. pg_repack runs with `--no-superuser-check --no-kill-backend --wait-timeout=60 -t <partition>`. An upload session inserts a burst into that partition every 0.2 s throughout, and an export COPY of the partition starts 2 s in.

| step, as chronicle_maintenance | result |
|---|---|
| partition creator | `CREATE TABLE ... (LIKE ... INCLUDING ALL)` + `ATTACH PARTITION` for 2027-02: ok, the new partition is encrypted |
| invalid-index cleaner | a failed `CREATE UNIQUE INDEX CONCURRENTLY` left `mq16_dup_idx` invalid; found by `indisvalid = false` on its own tables, `DROP INDEX CONCURRENTLY` ok, none left |

| trial | pg_repack exit, s | uploads ok / failed, longest wait ms | export s | pg_wal peak above start | partition bytes before -> after | rows after - uploads = before | left behind (triggers, repack tables, invalid indexes) | encrypted after (table, PK, TOAST, TOAST index) |
|---|---|---|---|---|---|---|---|---|
| a. export inside wait-timeout | 0, 42.1 | 139 / 0, 1,482 | 17.9 | 251,658,240 | 5,195,472,896 -> 4,501,741,568 | yes | none | all 4 |
| b. export holds its snapshot 150 s | 1, 179.3 (`lock_exclusive() failed ... during cleanup` after two 60 s timeouts) | 319 / 0, 2,481 | 177.3 | 419,430,400 | 4,501,774,336 -> 4,502,233,088 (nothing reclaimed) | yes | none | all 4 |
| c. next run after b, nothing reset | 0, 31.7 | 110 / 0, 2,837 | 12.2 | 150,994,944 | 4,502,233,088 -> 3,997,163,520 | yes | none | all 4 |

- Upkeep runs as a non-superuser once the superuser has done the six steps above. Nothing in the trials needed the superuser.
- An export that outlives `--wait-timeout` makes pg_repack give up, not the export. With `--no-kill-backend` it cancels nobody: the export finished, every upload succeeded (longest wait 2.5 s), and no rows were lost.
- The failed run leaves no trigger, no table in schema repack and no invalid index. The next scheduled run worked unchanged, so the script's reset path (DROP/CREATE EXTENSION) was not needed and did not run.
- Encryption holds through every repack: the rebuilt table, its PK, TOAST table and TOAST index all report `pg_tde_is_encrypted`.
- First run: trial b's 124 failed uploads were the script reusing trial a's upload keys, not a lock effect (UniqueViolation on the PK). Each trial now has its own key range. Its other figures agree with the rerun (a: 43.5 s, 4955 -> 4293 MiB; b: exit 1 after 190 s).

### Reviews (8 Dec): MEASURE 18, second run: recovery after an outage without queue-max, and queue-max with healthy repositories (`mq18b_outage.py`; `logs/mq18b-outage.log`, `logs/mq18b_outage.json`, smoke `logs/mq18b-outage.small.log`; fresh c30 cluster set up by `run_backup30.py --percona --small` with `C30_FULLS=once`, `logs/mq18b-setup.log`; locks `bench-mq18b-*`, 22:32:09-22:39:49)

| phase (config, repositories) | start: pg_wal bytes, .ready | what happened | pgBackRest's error |
|---|---|---|---|
| outage (no queue-max, chmod 000), 4 batches | 301,990,262, 0 | pg_wal +803,733,504 B (4 batches of 205-281 MiB WAL), 65 .ready; archived count unchanged, failed +26 | `ERROR: [103]: unable to find a valid repository` |
| recover (no queue-max, back to 777), 1 batch, then wait | 1,105,723,766, 65 | **caught up in 16.1 s** after the batch: 58 .ready to 0, 73 segments archived; pg_wal 1,325,400,438 -> 721,420,662 after a CHECKPOINT | none |
| qmax-sync (`archive-push-queue-max=1GiB`, archive-async=n, healthy), 1 batch, 30 s | 721,420,662, 0 | nothing archived: 27 .ready, failed +23 | `ASSERT: [025]: absolute path '/dev/shm/pg_tde_archiveSylRyK/archive_status' is not in base path '/data/db'` on every push |
| qmax-async, qmax-async-outage | | void: the config repeated `archive-async` and pgBackRest refused it (`ERROR: [031]: option 'archive-async' cannot be set multiple times`), a harness fault fixed in `set_conf`; see the third run | |
| final (original config, back to 777), wait | 3,405,775,222, 202 | **caught up in 44.2 s**: 203 .ready to 0, 212 segments archived (about 4.8 per second, 2 repositories); pg_wal -> 1,224,737,142 after a CHECKPOINT | none |

- Without queue-max, an outage costs disk and nothing else. pg_wal grows by the WAL written, and uploads keep their speed. When the repositories return, archiving resumes on its own within the archiver's retry interval: 3.3 GB of backlog cleared in 44 s. Afterwards `pgbackrest verify` exit 0 on both repositories (WAL 000000010000000000000002 to 000000010000000100000079, the same range in both), and `pgbackrest check` exit 0.
- `archive-push-queue-max` with `archive-async=n` is confirmed broken under the wrapper with healthy repositories. Setting it stops archiving outright, which is the opposite of its purpose.

### Reviews (8 Dec): MEASURE 10 (MEASURE-QUEUE item 87), the WAL that freezing costs, `vacuum_freeze_min_age` 0 against the default, under PROPOSAL.md 12's server settings (`mq10_freeze.py`; `logs/mq10-freeze.log`, `logs/mq10_freeze.json`, smoke `logs/mq10-freeze.small.log`; container `schema-bench-pg19-mq10`, removed with its volumes; lock `bench-mq10c-*`, 22:52:14-23:02:57. Earlier runs: `logs/mq10-freeze.keyname-fail.log`, set-up failure, 22:07:57; `logs/mq10-freeze.autovac-wait.log`, `logs/mq10_freeze.autovac-wait.json`, lock `bench-mq10r`, 22:40:15-22:49:34)

Set-up:
- **Server:** a dedicated container started with `checkpoint_timeout=15min`, `max_wal_size=4GB`, `wal_compression=zstd` and `pg_tde.wal_encrypt=on`; database mq10 has its own key.
- **Data:** 5.1's burst row, month partitions, 5,184,000 bursts (150 per burst, 100 devices × 6 streams × 30 days, 777.6 M readings), loaded by COPY in day batches. The table is 8,684,257,280 B.
- **Phases, per setting, each from an empty table:**
  1. load;
  2. wait until autovacuum has run on both filled partitions;
  3. CHECKPOINT, then a plain `VACUUM`: the first vacuum service would run, with the load's pages long since checkpointed and the run's `vacuum_freeze_min_age`;
  4. CHECKPOINT, then `VACUUM (FREEZE)`: the later aggressive freeze.
- **What is recorded:** WAL as the insert-LSN distance, and FPI count and bytes from `pg_stat_wal`. `wal_fpi_bytes` exceeds the WAL written in the vacuum phases, so it counts images before zstd.

| run | phase | WAL bytes | FPI count | FPI bytes (before compression) | s | pages all-visible / all-frozen after (of about 812,000) |
|---|---|---|---|---|---|---|
| min_age_0 | load | 9,420,767,040 | 20,147 | 86,599,841 | 121 | |
| min_age_0 | autovacuum (during and after the load) | 268,876,896 | 88,235 | 599,955,626 | | 93,049 / 93,049 |
| min_age_0 | first VACUUM | 5,980,829,848 | 914,460 | 6,403,846,404 | 88.4 | 811,963 / 811,963 |
| min_age_0 | VACUUM (FREEZE) | 9,080 | 0 | 0 | 0.0 | 811,963 / 811,963 |
| min_age_0 | **total** | **15,670,658,736** | 1,022,843 | 7,090,404,904 | | |
| default (50 M) | load | 9,309,138,056 | 19,311 | 83,233,710 | 111 | |
| default | autovacuum | 2,025,931,320 | 149,413 | 1,165,713,610 | | 224,965 / 223,276 |
| default | first VACUUM | 4,408,293,376 | 864,023 | 5,912,053,929 | 73.4 | 811,915 / 802,857 |
| default | VACUUM (FREEZE) | 66,274,600 | 9,403 | 65,413,980 | 1.2 | 811,915 / 811,915 |
| default | **total** | **15,809,703,416** | 1,042,150 | 7,226,415,229 | | |

- **Freezing costs about one full-page image per heap page, once.** It is the first vacuum to touch a page after a checkpoint, under either setting: WAL after the load: 6,249,715,824 B (min_age_0: 0.27 + 5.98 + 0.00 GB) and 6,500,499,296 B (default: 2.03 + 4.41 + 0.07 GB). That is about 0.72-0.75 B per table byte, on top of the load's 9.3-9.4 GB.
- **`vacuum_freeze_min_age = 0` saves 250,783,472 B of the WAL after the load (3.9%; 139,044,680 B, 0.9%, of the run total, whose loads differ by 111 MB)** and leaves nothing for the aggressive freeze. With the default, the first vacuum still froze 802,857 of 811,915 pages: PostgreSQL freezes a page opportunistically when vacuum is writing its full-page image anyway. The later VACUUM (FREEZE) then cost only 66 MB.
- **Checkpoints:** `pg_stat_checkpointer` counted 0 timed and 9 requested per run. 4 of the 9 are the script's explicit CHECKPOINTs; the rest came from `max_wal_size=4GB` during the load and the first vacuum. With the 15-minute timeout and a 4 GB `max_wal_size`, a bulk load or a first vacuum of this size drives checkpoints by WAL volume, not time.
- **The second run was invalid as a comparison.** Its wait counted autovacuums that ran during the load (`autovacuum_count > 0`), so only 108,703 and 299,111 pages were all-visible before VACUUM (FREEZE), which then did the freezing in both settings. Its totals agree with this run's (15,657,622,960 and 15,720,094,104 B).

### Reviews (8 Dec): MEASURE 18, third and fourth runs: pgBackRest's asynchronous archiving under Percona's wrapper (`mq18b_outage.py --tag conffix`, `mq18e_async.py`, `mq18-diag.sh`, `c30-server.sh` with `C_DOCKER_EXTRA=--init`; logs `logs/mq18c-outage.small.log`, `logs/mq18d-outage.small.log`, `logs/mq18d-diag.log`, `logs/mq18e-pid1.small.log`, `logs/mq18e-pid1-diag.log`, `logs/mq18e-init.small.log`, `logs/mq18e-init.log`, `logs/mq18e-init-diag.log`, `logs/mq18e_async[.small].pid1-init.json`; locks `bench-mq18c-*` 22:49:41-22:52:11, `bench-mq18d-*` 23:03:02-23:05:36, `bench-mq18e-*` 23:06:50-23:17:31)

| container (PID 1) | config | archived | server | pgBackRest |
|---|---|---|---|---|
| image as run (postgres is PID 1) | `archive-async=y`, spool path, with or without queue-max, repositories healthy | 0 | **crash restart at the first push**: `untracked child process (PID 921) exited with exit code 25`, then `terminating any other active server processes`, `issuing SIGKILL to recalcitrant children`, crash recovery (`logs/mq18d-diag.log`; again in `logs/mq18e-pid1.small.log`, 2 lost connections) | the async worker `archive-push:async` aborts: `ASSERT: [025]: absolute path '/dev/shm/pg_tde_archiveXXXX/archive_status' is not in base path '/data/db'` |
| `--init` (docker-init is PID 1) | `archive-async=y`, spool path, no queue-max, healthy; 2 batches, then 120 s | 0 (28 -> 51 .ready) | up, no lost connection | the same ASSERT, 39 times |
| `--init` | `archive-async=y` + `archive-push-queue-max=1GiB`, chmod 000; 7 batches | 0, nothing dropped | up | the same ASSERT, 39 times; pg_wal 872,415,606 -> 2,382,365,046 B, past the 1 GiB limit |
| `--init` | original config, repositories back | 169 segments; 142 .ready to 0 in 32.2 s | up | `pgbackrest check` exit 0 |

- **Under `pg_tde_archive_decrypt`, pgBackRest archives only in synchronous mode without `archive-push-queue-max`.**
  - Both the async worker and the synchronous queue check list `archive_status` beside the WAL path they are given. The wrapper gives a decrypted copy in a fresh /dev/shm directory, so every such push asserts.
  - Nothing archives, and nothing is dropped. pg_wal is not bounded by pgBackRest in any configuration measured.
- **Async mode is also dangerous where postgres is PID 1, as in the image run as is.** The forked async worker is reparented to the postmaster, and its non-zero exit is treated as a crashed child: every backend is terminated and the server goes through crash recovery, once per push attempt.
- Recovery from these states works once the config is back to `archive-async=n` without queue-max (third row, and the second run).
- The third run's own smoke (`mq18c`) hit the crash before anything was read, and its container was removed by the queue. `mq18d` repeated it with the container kept. A clean postgres-as-PID-1 run with reconnecting samples (`mq-run12.sh`) was stopped before it started at the coordinator's disk cleanup (21 GiB free); the PID-1 finding rests on `logs/mq18d-diag.log` and `logs/mq18e-pid1-diag.log`.

### Reviews (8 Dec): MEASURE-QUEUE item 98, WAL per reading at the default study's checkpoint rate (coordinator; `mq98_ckpt.py`; `logs/mq98-ckpt.log`, `logs/mq98_ckpt.json`, smoke `logs/mq98-ckpt.small.log`; container `schema-bench-pg19-mq98`, removed with its volumes by hand after the queue's floor check refused its stop step; lock `bench-mq98-*`, 23:17:32-23:32:28)

**Set-up.** MEASURE 10's run 3, with a CHECKPOINT each time the table has grown by 153,484,139 B: the default study's sensor-table growth in 15 minutes. Derivation from calc.py:
- 8,645,979 readings per device-day × 200 devices = 1,729,195,800 a day;
- × 8.521 B per reading (V18: model db279ed1 8.50 + retry index 0.0212) = 14,734,477,412 B a day;
- ÷ 96 = 153,484,139 B per 15 minutes.

The rest matches run 3:
- 5.1's burst row, month partitions, 150 per burst, 5,184,000 bursts (777.6 M readings), loaded in receive order in 20,000-burst COPY chunks;
- `checkpoint_timeout=15min`, `max_wal_size=4GB`, `wal_compression=zstd`, `pg_tde.wal_encrypt=on`, data checksums on;
- phases: wait for autovacuum, CHECKPOINT, plain VACUUM, CHECKPOINT, VACUUM (FREEZE), CHECKPOINT.

New in this run:
- `wal_keep_size=8GB`, so the vacuum phases' WAL stays readable.
- `pg_walinspect` (`pg_get_wal_stats`) gives stored, after-zstd bytes. It reads the encrypted WAL. It is summed per checkpoint interval, read before each CHECKPOINT, and per vacuum phase.
- `pg_stat_wal` gives the FPI count and pre-compression FPI bytes. Its per-phase split lags, because autovacuum workers flush their statistics late (default run: autovacuum phase 8 FPIs in `pg_stat_wal`, 608 MB of stored FPIs in the WAL), so only its per-run totals are used. "Load" includes the autovacuums that ran during the load, as in MEASURE 10.

| run | load: checkpoints (table growth per interval, median) | load WAL B per reading (MEASURE 10 run 3) | load stored FPI bytes (pg_walinspect) | post-load WAL bytes (autovacuum + first VACUUM + FREEZE) | post-load WAL / table bytes | total WAL B per reading (run 3) | FPI count, run total (run 3) | stored FPI bytes, run total | checkpoints timed / requested (script's own) |
|---|---|---|---|---|---|---|---|---|---|
| min_age_0 | 52 (167,321,600 B; WAL 191,090,792 B per interval) | **13.07** (12.12) | 1,373,375,909 | 972,169,496 + 5,079,320,864 + 9,008 = 6,051,499,368 | **0.697** | **20.87** (20.15) | 1,180,033 (1,022,843) | 7,281,305,793 | 0 / 57 (55) |
| default | 52 (167,477,248 B; WAL 191,282,684 B) | **13.38** (11.97) | 1,368,501,716 | 624,164,896 + 5,128,943,544 + 15,130,104 = 5,768,238,544 | **0.664** | **20.81** (20.33) | 1,173,822 (1,042,150) | 6,998,294,054 | 0 / 57 (55) |

Table 8,683,913,216 B in both runs. The 2 requested checkpoints that are not the script's came from `max_wal_size` during the first VACUUM: about 5.1 GB of WAL.

- **Checkpoints at the study's rate add about 1 B of load WAL per reading:** 13.07-13.38 against 11.97-12.12 B with size-driven checkpoints only (+8-12%). They also add about 130,000-160,000 full-page images per run, because each 15-minute interval starts the active heap and index pages again. Over the whole run the difference shrinks to 2.4-3.6% (20.81-20.87 against 20.15-20.33 B per reading), because the first vacuum's one-image-per-page cost is the same either way.
- **The first vacuum is still the large item:** post-load WAL is 0.66-0.70 of the table's bytes, almost all of it full-page images (stored 4.96-5.01 GB of the first VACUUM's 5.08-5.13 GB). The min_age 0 / default split moves with when autovacuum ran: the totals differ by 0.3% (16,226,611,928 against 16,179,046,832 B), so at this checkpoint rate the setting makes no measurable difference.
- **Scaled to the default study (by table bytes, 14,734,477,412 B a day):**
  - total WAL is 1.869 / 1.863 × the table's bytes, so **27.5 GB of WAL a day** in both settings: about 17.2-17.6 GB from arrivals, 9.8-10.3 GB from the first vacuum of each day's pages;
  - with run 3's size-driven checkpoints the same scaling gives 26.6-26.8 GB.
  - Caveat: this fixture is 150 readings per burst; the default study's 1,500-per-burst rows have less row overhead per byte. Scaling by table bytes assumes WAL tracks bytes written. Scaling by readings instead would overstate it: 20.8 B × 1.73 G readings = 36 GB, because a 150-per-burst row carries 11.17 B per reading against 8.52.

### Reviews (9 Dec): archive compression at the default study's checkpoint rate (coordinator; `mq99_archive.py`; `logs/mq99-archive.log`, `logs/mq99_archive.json`, smoke `logs/mq99-archive.small.log`, `logs/mq99_archive.small.json`; container `schema-bench-pg19-mq99` under `docker run --init`, removed with its volumes; lock `bench-mq99`, 02:56:11-03:00:26; smoke `bench-mq99-small`, 02:54:12-02:54:41)

Set-up: item 98's run with `vacuum_freeze_min_age = 0` only: 5.1's burst row at 150 per burst, 5,184,000 bursts (777.6 M readings), one CHECKPOINT per 153,484,139 B of table growth, `checkpoint_timeout` 15 min, `max_wal_size` 4 GB, `wal_compression = zstd`, `pg_tde.wal_encrypt = on`, data checksums on; then the autovacuum wait, a plain VACUUM, and `VACUUM (FREEZE)`. Archiving uses Percona's documented wrapper: `archive_command = pg_tde_archive_decrypt %f %p "pgbackrest ... archive-push %p"`, `archive-async=n`, no `archive-push-queue-max`, `compress-type=zst` (pgBackRest's default level), one repository with `aes-256-cbc`, `archive_timeout = 0`. PID 1 in the container is `docker-init`. Archived files were read by segment name; the archive directory was measured with physdu.

| quantity | value |
|---|---|
| WAL written over the run (insert-LSN distance, segments `…0002` to `…03CA`) | 16,241,046,616 B (20.89 B per reading; item 98's age-0 run: 20.87) |
| segments archived during the run (`pg_stat_archiver`) | 969, 0 failed, 0 `.ready` left 5 s after the final `pg_switch_wal()` |
| archive bytes for those 969 segments (pgBackRest files, zst + aes-256-cbc) | 5,107,524,992 B |
| archive directory, physdu allocated (970 files: the 969 above plus `…0001` from `stanza-create`/`check`) | 5,112,119,296 B |
| **archived / WAL written** | **0.3145** |
| full segments (967): archived size min / median / max | 1.43 / 5.42 / 8.30 MB of 16.78 MB |
| by phase, whole segments inside each phase's LSN range: load (607) / autovacuum (32) / VACUUM (325) | 0.353 / 0.147 / 0.261 |
| padding segments | 1. `archive_timeout = 0`, so no timed switches happened during the run; the 969 names are consecutive. The one padded segment is `…03CA` from the run's final `pg_switch_wal()`, 591,728 B archived; the first, `…0002`, is partly before the run (4,998,944 B) |
| **default study, scaled (27.65 GB of WAL a day × 0.3145)** | **8.70 GB of archive a day** |

- The ratio is 0.31, not the "about a tenth" in PROPOSAL.md 12.1 C (`compress-type=zst` "cut the archived WAL to about a tenth of its segment bytes"). That figure is the 30-day option C run's (section "option C at 30 days in Percona's set-up": 1,705,448 B archived per 16 MiB segment on day 30, 10.2%). There a day wrote about 4 segments of WAL, and each of the two daily backups cut segments short with its WAL switches (7 a day). Here the WAL is the study's load: pcodec-coded payloads, which zstd cannot shrink further, and full-page images already compressed by `wal_compression = zstd`. The archive holds that WAL decrypted (`pg_tde_archive_decrypt`) and then compressed and encrypted by pgBackRest.
- The load's segments compress least (0.353) and the vacuum's FPI-heavy segments more (0.261). The whole-run ratio weights them as the study's day does only if a day's WAL has the same mix of load and vacuum as this run. Item 98's 27.65 GB a day was scaled from this same run shape (load plus vacuum), so multiplying by the run's ratio keeps the mix.
- Not obtained: the per-phase `pg_walinspect` figures and the XLOG/SWITCH count. My query named a column `resource_manager`, but `pg_get_wal_stats` calls it `"resource_manager/record_type"`. The padding count above comes from segment names and `archive_timeout`, not from the WAL records.
- Queue files: the smoke ran from `mq-run14.sh`, which another agent's queue later overwrote; that file is lost. The full run ran from `q18-archive-full.sh` (stop the smoke's container, move its repository to `trash/`, start fresh, run, stop). `secret/pgbackrest-mq99.conf` (the run's pgBackRest config with the repository passphrase) is no longer in `secret/`; its content is the code in `mq99_archive.py` main().
- The smoke (51,840 bursts) gave 0.219; its segments were small and checkpoint-dense (26 checkpoints in 0.13 GiB of WAL).

### Reviews (9 Dec): `pg_tde.cipher` aes_256 against aes_128 (coordinator; `mq100_cipher.py`, `keyring_len.py`; `logs/mq100-cipher.aes_128.log`, `logs/mq100-cipher.aes_256.log`, `logs/mq100_cipher.aes_{128,256}.json`, `logs/mq100-keyring-len.log`; smokes `logs/mq100-cipher.aes_{128,256}.small.log`; container `schema-bench-pg19-mq100`, fresh per cipher, removed with its volumes after each; locks `bench-mq100-aes_128`, 03:07:33-03:16:15, `bench-mq100-aes_256`, 03:16:43-03:25:50)

Set-up per cipher: a fresh container (c30-server.sh) with `-c pg_tde.cipher=<cipher>` on the command line, so the server key, the WAL key, the database key and every table come after the setting; `pg_tde.wal_encrypt = on` (then a restart); data checksums on; `max_wal_size` 4 GB, `checkpoint_timeout` 15 min, `wal_compression = zstd`. The same fixtures and seeds in both:
- b150: 5.1's burst row (Table5p, month partitions), 150 readings per burst, 50 devices × 6 streams × 30 days.
- b1500: the same at 1,500 per burst, 29 bursts per stream-day.
- usage: MEASURE 3's usage-events rows (`--s52c`), 100 devices × 30 days, COPY per upload.

Each fixture was loaded, then VACUUM (ANALYZE) and a CHECKPOINT, then two full scans, then `pg_dump -Fc --table-and-children` to a file in the container. The scans are `count(*)` plus `sum(get_byte(payload, 0))`, which detoasts every payload, so TOAST pages are read and decrypted. CPU is the container cgroup's `usage_usec`. One run per cipher.

| quantity | aes_128 | aes_256 | change |
|---|---:|---:|---:|
| b150 load, wall s (readings/s) | 61.9 (6.28 M) | 77.2 (5.03 M) | +24.8% |
| b150 load, PostgreSQL CPU s | 36.73 | 39.46 | +7.4% |
| b150 table bytes per reading | 11.153 | 11.153 | 0.0% |
| b150 WAL bytes per reading | 10.845 | 10.946 | +0.9% |
| b150 full scan, first / second, s (4.34 GB) | 1.885 / 1.403 | 1.932 / 1.477 | +2.5% / +5.3% |
| b150 second scan, CPU s | 2.429 | 2.694 | +10.9% |
| b150 `pg_dump`, s (CPU s); bytes | 184.2 (188.6); 3,725,132,375 | 185.0 (187.7); 3,725,132,375 | +0.4%; 0 |
| b1500 load, wall s (readings/s) | 29.4 (13.3 M) | 26.2 (15.0 M) | −10.8% |
| b1500 load, PostgreSQL CPU s | 19.21 | 18.91 | −1.6% |
| b1500 table bytes per reading | 7.259 | 7.260 | 0.0% |
| b1500 WAL bytes per reading | 7.332 | 7.182 | −2.0% |
| b1500 full scan, first / second, s (2.84 GB) | 2.288 / 1.937 | 2.376 / 2.046 | +3.9% / +5.6% |
| b1500 second scan, CPU s | 1.972 | 2.095 | +6.2% |
| b1500 `pg_dump`, s (CPU s); bytes | 128.8 (130.1); 2,851,398,422 | 129.7 (131.4); 2,851,398,422 | +0.7%; 0 |
| usage load, wall s (rows/s) | 29.6 (10,845) | 33.6 (9,551) | +13.5% |
| usage load + VACUUM ANALYZE, CPU s | 4.78 | 5.55 | +16.2% |
| usage table / WAL bytes per row | 188.8 / 209.5 | 188.8 / 209.0 | 0.0% / −0.3% |
| usage second scan s; `pg_dump` s; bytes | 0.269; 1.16; 14,941,730 | 0.274; 1.19; 14,941,730 | +1.7%; +2.3%; 0 |

- **256-bit keys, confirmed.**
  - `SHOW pg_tde.cipher` gave aes_256 at start, and the setting was on the command line before any key existed.
  - pg_tde's SQL functions cannot show the key size: `pg_tde_key_info()` and `pg_tde_server_key_info()` return only name, provider and creation time.
  - The file keyrings can. Each record is pg_tde's `KeyRecord`, a 256 B name plus `KeyData { data[32]; unsigned len; }`, 292 B in all; the layout is from `src/keyring/keyring_file.c` and `keyring_api.h`, saved in `refs/mq100/src/`. `keyring_len.py` reads the `len` field and never the key bytes.
  - aes_256 run: the database key `bench_key_mq100_aes_256_1796807807` and the server/WAL key `bench_server_key` both have `len` 32.
  - aes_128 run: both have `len` 16.
  - The file sizes are the same in both runs (292 B per keyring; `$PGDATA/pg_tde/16433_keys` 2,912 B after the load), because the records are fixed-size. So the sizes alone prove nothing.
  - Not checked: the length of the internal relation keys in `16433_keys`, which are stored encrypted under the principal key. Percona's docs say the setting applies to "principal keys, internal keys, and data encrypted by those keys".
- Bytes do not change: table, WAL (within ±2%, run to run) and dump sizes are equal under both ciphers.
- **Time and CPU.**
  - Load wall time moved both ways: +24.8% for b150, −10.8% for b1500, +13.5% for usage. With one run each, run-to-run variation is larger than any cipher effect.
  - Load CPU: +7.4%, −1.6% and +16.2%. The usage figure includes VACUUM ANALYZE and is 0.8 s on 4.8 s.
  - Full scans of the encrypted burst tables are 5–6% slower in wall time and 6–11% in CPU, the one consistent direction. At 1.4–2.0 s for 2.8–4.3 GB, that is about 0.1 s per scan.
  - `pg_dump` is unchanged (±1%). It spends its time compressing `-Fc` output, about 20 MB/s of CPU, not decrypting.
- **First run discarded** (03:01-03:03; `logs/mq100-cipher.aes_128.first.log`, `.json`).
  - Its scan read only the heap: `sum(length(payload))` takes a TOASTed value's length from the TOAST pointer without reading it, and b1500's payloads are in TOAST.
  - Its `pg_dump -t parent` dumped only the partitioned parent's definition (2,255 B).
  - Its load figures were close to the rerun's: b150 66.1 s and 37.3 CPU s; b1500 23.4 s and 18.5 CPU s.

### Item 27 (proxy before build step 3): HOT updates on `stream_status` and `stream_days` (`run_hot.py`; `logs/hot-run.log`; lock `bench-hot`, 16:11:34-16:29:22, post-restart)

100,000 uploads (200 devices x 20 streams, one transaction each, hourly per device, 12 of 20 streams touched per
upload), the dashboard upserts of PROPOSAL.md 11.1 written by this script, not by the server's write path (build
step 3 does not exist yet). Autovacuum at the defaults. Both tables `tde_heap`, encrypted.

| fillfactor | table | rows | updates | HOT share | new-page updates | table / index bytes after | uploads/s |
|---|---|---|---|---|---|---|---|
| 70 | stream_status | 4,000 | 1,196,000 | 99.99% | 137 | 475,136 / 122,880 | 173.7 |
| 70 | stream_days | 86,833 | 1,113,167 | 100.00% | 2 | 11,476,992 / 3,538,944 | |
| 100 | stream_status | 4,000 | 1,196,000 | 99.91% | 1,116 | 385,024 / 122,880 | 204.2 |
| 100 | stream_days | 86,833 | 1,113,167 | 97.89% | 23,489 | 8,814,592 / 3,579,904 | |

- Pass at fillfactor 70 (HOT >= 90% on both). At fillfactor 100 HOT is still 97.9-99.9% here: each row is updated
  about 13 (`stream_days`) to 300 (`stream_status`) times, and page pruning frees the dead versions on the page, so
  most updates still find room on their page; `stream_days` then takes 23% less heap. The 70 setting costs 30% more heap on these small tables for 2.1 points of HOT on `stream_days`.
- The upload rates are this script's, single session, and are not the server's.

### Items 26, 28, 31, 32, 34, 67, 69: not measurable on the Mac before their build step

Each needs code that does not exist yet (the proposed write path, record tables with `participant_alerts`, the
server's partition guard, the new exporter, the gate tests). Nearest measurement this benchmark has, and what it
does not settle:

| item | needs | nearest measurement here | log | not settled by it |
|---|---|---|---|---|
| 26 | build step 3 (proposed write path) | the item 14 model of one burst upload issues 6 statements per upload (BEGIN, stream lock SELECT, INSERT, classify SELECT, UPDATE, COMMIT; `pg_stat_statements` calls 200 each for 200 uploads) | `logs/item14_breakdown.jsonl` | the real path's statement count, and today's count from the tablet |
| 28 | build step 4 | none | | ms and buffers of `participant_alerts` against today's compliance UNION |
| 31 | build step 3, tablet | none (Step 1 Q3 tested partition DDL, not an insert with no partition) | | the HTTP 503 with Retry-After, the phone's retry, lost bursts |
| 32 | build step 4, tablet | coordinator item 1: today's export against the same rows read from the proposed layout, 0 unexplained differences after reclassification | `logs/export_parity.json` | the new exporter's files, field by field, from the tablet's 7 days |
| 34 | build step 4 | dump/restore round trips keep every payload bit-exact (Step 2, every candidate), but the restore keeps `stream_id`s | `logs/sensor_results*.jsonl` | `sample_id` equality after a restore that assigns new `stream_id`s |
| 67 | build step 8 (gate test S11) | none | | |
| 69 | build step 8 (gate test S13) | coordinator item 6: restore from the emergency kit alone, fingerprints equal | `logs/emergency-kit.log` | doctor's detection of a missing or wrong keyring copy by its `.sha256` |
