## How the runs were made, and which ones the timing coefficients came from

Every run's `result.json` is in `inputs/calib/runs/` and `inputs/calib/contended/`, copied from the run folders in `model-work/calib/` that also hold logs and samples (driver: `driver/capdrive.py`; reruns: `driver/run-*.sh`; copy: `model-work/sync_inputs.sh`). The runs listed above are the ones in `calib/runs/`; the results they replaced are kept beside them, each with the reason in its folder name.

**OrbStack restart (8 Dec, 12:2x).** The user restarted OrbStack and every container stopped. C4-8 was mid-run and is invalid (`calib/invalid/C4-8-startup-window`: its rerun at 12:30-12:33 also fell inside the five minutes in which the 72 containers started together). The benchmark agent then found that the pre-restart timings, not the post-restart ones, were the slow ones: the Mac's load was 470-550 for much of the morning. The comparison of the same calibration points before and after the restart (sessions as threads, as both were then; load is the highest 1-minute load average around the timed load, `*` a runaway-guard sample):

| Run | Timing | Before the restart | After | After / before |
|---|---|---:|---:|---:|
| C2 | 1-minute load (highest around the load) | 34 | 879 | |
| C2 | load readings/s | 6.274e+05 | 5.965e+05 | 0.95 |
| C2 | load PG CPU s | 6.964 | 2.385 | 0.34 |
| C2 | week/stream s | 0.01136 | 0.01186 | 1.04 |
| C2 | week/all s | 0.3628 | 0.3433 | 0.95 |
| C2 | participant s | 0.369 | 0.3453 | 0.94 |
| C2 | dashboard s | 0.001252 | 0.0004808 | 0.38 |
| C2 | REPACK s | 0.2939 | 0.4674 | 1.59 |
| C2 | backup CPU s | 2.659 | 2.67 | 1.00 |
| C2 | move total s | 7.39 | 7.95 | 1.08 |
| C3 | 1-minute load (highest around the load) | 34 | 466 | |
| C3 | load readings/s | 2.399e+04 | 4.542e+04 | 1.89 |
| C3 | load PG CPU s | 6.791 | 1.98 | 0.29 |
| C3 | backup CPU s | 1.22 | 0.6747 | 0.55 |
| C3 | move total s | 7.102 | 6.499 | 0.92 |
| C4-1 | 1-minute load (highest around the load) | 112 | 216 | |
| C4-1 | load readings/s | 9.392e+04 | 1.806e+05 | 1.92 |
| C4-1 | load PG CPU s | 103 | 3.407 | 0.03 |
| C4-1 | week/stream s | 0.004276 | 0.003744 | 0.88 |
| C4-1 | week/all s | 0.05325 | 0.05095 | 0.96 |
| C4-1 | participant s | 0.05234 | 0.05059 | 0.97 |
| C4-1 | dashboard s | 0.0004239 | 0.0003873 | 0.91 |
| C4-1 | REPACK s | 0.2792 | 0.1278 | 0.46 |
| C4-1 | backup CPU s | 1.521 | 0.6751 | 0.44 |
| C4-1 | move total s | 7.342 | 7.331 | 1.00 |
| C4-2 | 1-minute load (highest around the load) | 112 | 154 | |
| C4-2 | load readings/s | 1.871e+05 | 1.228e+05 | 0.66 |
| C4-2 | load PG CPU s | 8.206 | 7.542 | 0.92 |
| C4-2 | week/stream s | 0.004529 | 0.008524 | 1.88 |
| C4-2 | week/all s | 0.05547 | 0.05407 | 0.97 |
| C4-2 | participant s | 0.05753 | 0.05296 | 0.92 |
| C4-2 | dashboard s | 0.001571 | 0.00581 | 3.70 |
| C4-2 | REPACK s | 0.1706 | 0.4385 | 2.57 |
| C4-2 | backup CPU s | 1.21 | 1.566 | 1.29 |
| C4-2 | move total s | 7.187 | 8.878 | 1.24 |
| C4-4 | 1-minute load (highest around the load) | 112 | 34 | |
| C4-4 | load readings/s | 2.43e+05 | 3.377e+05 | 1.39 |
| C4-4 | load PG CPU s | 7.472 | 3.778 | 0.51 |
| C4-4 | week/stream s | 0.007766 | 0.003495 | 0.45 |
| C4-4 | week/all s | 0.06023 | 0.05027 | 0.83 |
| C4-4 | participant s | 0.05726 | 0.05137 | 0.90 |
| C4-4 | dashboard s | 0.001553 | 0.0004445 | 0.29 |
| C4-4 | REPACK s | 0.2276 | 0.2224 | 0.98 |
| C4-4 | backup CPU s | 0.7798 | 1.838 | 2.36 |
| C4-4 | move total s | 6.774 | 7.247 | 1.07 |

The load rate was 1.4 to 1.9 times higher after the restart for C3, C4-1 and C4-4 and 0.66 to 0.95 for C2 and C4-2, which ran at a load of 154-879 after it; latencies were equal or lower in most pairs. The pre-restart PostgreSQL CPU also included the wait for the timing lock (below), so it is not comparable. **Decision: every timed calibration point was rerun after the restart, and the timing coefficients are fitted on post-restart runs only.** Byte, WAL and memory figures do not depend on the machine's load, and the reruns reproduced them (they are deterministic for a configuration). C1 was also rerun because its first run overlapped a benchmark run at 10:14 outside the timing lock (`calib/invalid/C1-bench-overlap`).

**Driver defects found during the reruns, fixed, and the affected runs rerun:**

- The driver read PostgreSQL's CPU, WAL and checkpoint counters before waiting for the shared timing lock, so a wait was counted as load (C6 waited 1 h 54 min: 123 s of CPU for a 14.5 s single-session load). The counters now start once the lock is held; C6, C1, V3, V5 and V7 were rerun (`calib/invalid/*-lock-wait-counted`).
- The export probe could not decode zstd payloads and V7 (zstd-19) stopped (`calib/invalid/V7-probe-zstd-panic`); the probe now decodes every codec the driver writes (test `decodes_driver_payloads`).
- Python wrote NaN (pgstatindex of an empty index) into six results, and the coefficient generator skipped any result it could not parse without saying so. NaN is read as null now, the driver writes null, and an unreadable run stops the generator.
- Load sessions were threads of one Python process. With distinct devices per session (session k uploads the devices whose index mod the session count is k, so sessions never share stream rows), the GIL still capped the scaling: the benchmark's item 14 breakdown measured one Python process at 0.94 of a core with 8 threads, the lock step at 3.4 ms in the client against 0.47 ms on the server. The driver now runs each session in its own process, started together at a barrier; C4-1, C4-2, C4-4, C4-8, V1 and V6 were rerun (`calib/invalid/*-threads-gil`).

**Contention.** Other tasks' iOS simulators, their services and OrbStack kept the Mac's 1-minute load at 100-880 for most of the afternoon; none of it was ours to stop, and the load did not gate the work. Each contended run was rerun once (`calib/contended/<run>`, `<run>-mp-contended`); when the user had the simulator render job and 13 containers stopped (18:27-18:34), every second-round run that was still contended was run once more (`calib/contended/<run>-round2`). **Every timed run in `calib/runs/` ran at a load of 9-23** (V9 is untimed). The contended attempts are kept and compared above for their timings only (their bytes repeat the run's). Timing fits leave contended runs out where uncontended runs determine the coefficient and name them where they had to be used; none had to be in the final set.

**Two calibration runs added for the write path's time.** C7 (record tables, uploads every 2 h: eight times C6's records per upload) loaded at 1.7 ms per upload like C6, so for that workload the cost per record row is nil next to the cost per upload. C8 (seven sensor streams, one session; rerun in the evening with light on change) leaves the per-stream cost at 0 for its workload. The validation runs' loads are slower than predicted (Outside 15%; V12 3.5 times the model's wall time); pg_stat_statements puts PostgreSQL's statement time at 3-17% of each load's wall time, so most of the elapsed time is outside statement execution (the Python client, round trips, COMMIT), but the runs do not split it by stage: the driver records each session's client CPU from 9 Dec (updated 9 Dec; this paragraph had said the gap was not the server's).

**Session scaling (USL).** With one process per session and the Mac at a load of 15-16, C4-1, C4-2, C4-4 and C4-8 give 1.93, 3.15 and 7.07 times one session's throughput at 2, 4 and 8 sessions: sigma 0.031, kappa 0 (residuals 0, -18%, +8%). The earlier process-based set, contended at 710-882, fitted sigma 0.019 and kappa 0.0018; the coefficient's range spans both. Cross-check: the benchmark's one-process-per-session measurement (RESULTS.md "Item 14 breakdown", distinct-8-procs 10.1 ms per upload against same-1-procs 7.8 ms) is 6.2 times one session at 8 sessions, sigma 0.04 with kappa 0; ours is 7.07 times (sigma 0.019-0.031). What remains above one session there is server-side (relation extension, WALWrite, shared fsync).

**Full-page images.** In a load without a checkpoint the images are the load's start (catalog pages the DDL left without hint bits, interned apps the FK checks lock): a run artefact of 50-1,500 kB that a study does not have. `wal.fpi_total` is therefore compared on the loads with checkpoints (V9 with a forced checkpoint every 50 uploads, V10 every 60, V12 every 40); its steady-state terms (one image per new page when autovacuum freezes it, images per checkpoint) are what a study's WAL carries. The freeze term is checked on its own against RESULTS.md MEASURE 10 (777.6 M readings under PROPOSAL 12's settings, fitted into nothing): the model's in-service freeze images are +0.9% (vacuum_freeze_min_age 0) and -3.0% (the default) of the WAL that run's vacuums wrote after the load (`tests/results.rs` `mq10_freeze_wal`). In a run, which relations autovacuum reached during the load is read from the run's WAL (visibility-map images) or, from 9 Dec, from raw.autovacuum, which also records when.

MEASURE-QUEUE item 98 replays the benchmark's checkpoint rate and vacuum order in `tests/results.rs` (`mq98_wal_at_the_study_checkpoint_rate`). The benchmark forced a checkpoint every 153.5 MB of table growth. On the original pair of runs, total WAL was 14.79 GB modeled against 16.23 GB (−8.8%) with freeze age 0 and 16.18 GB (−8.6%) with the default. Stored images were 6.60 GB modeled against 7.28 GB (−9.3%) and 7.00 GB (−5.6%). Those captures lack block overlap data, so the comparisons use raw measurements.

The later by-block captures (`inputs/bench/logs/mq98_ckpt.byrel.blk.json` and `mq98_ckpt.byrel.b1500.blk.json`) record whether the same relation, fork and block had an image in an earlier interval or phase. At 150 readings per burst, the explicit `VACUUM (FREEZE)` imaged 2,655 main-fork sensor heap blocks, all previously imaged (0.33% of 811,902 heap pages). At 1,500, it imaged 59 main-fork sensor heap blocks, 22 previously imaged (0.29% of 7,458 pages). The comparison removes only the later image bytes on blocks known to overlap, across all relation classes and forks. That removes 19,116,233 of the phase's 19,116,907 B at 150, and 419,731 of 492,832 B at 1,500. The first-touch bytes remain in both totals. WAL record bytes have their own comparison without a deduction.

| Readings per burst | Raw WAL (B) | Overlap-adjusted WAL (B) | Raw images (B) | Overlap-adjusted images (B) | Model error on adjusted WAL / images and on records |
|---:|---:|---:|---:|---:|---:|
| 150 | 16,175,580,088 | 16,156,463,855 | 6,547,455,484 | 6,528,339,251 | −8.4% / +1.2% / −3.4% |
| 1,500 | 11,105,458,536 | 11,105,038,805 | 4,798,144,783 | 4,797,725,052 | +3.1% / +6.3% / +11.4% |

An earlier by-relation run executed `SELECT count(*)` after the load checkpoint and before autovacuum, with checksums and full-page writes enabled and the default freeze age. The September sensor heap logged 688,474 `XLOG/FPI_FOR_HINT` images during the autovacuum-wait phase. The later explicit freeze's statistics counter reported 540,013 images across relations and forks. The earlier capture records no block overlap, leaving its same-block repeat count unknown. The driver now reads relation sizes and insert statistics.

The primary-key price multiplies a page's modeled used bytes by the stored-over-used image ratio. The 150-reading capture supplied the 0.427 center and the low endpoint. The 1,500-reading capture checks the center on a different load and supplies the 0.477 high endpoint. An independent check of the range requires another capture. Over load intervals 3 through the penultimate interval, excluding vacuum-related records, the model at 150 gives 2,584 primary-key images per checkpoint versus 2,318 (+11.5%) and 5.30 versus 4.73 MB (+12.0%). At 1,500 it gives 729 versus 723 (+0.8%) and 1.74 versus 1.98 MB (−12.3%). The 1,500 replay estimates TOAST bytes at +14.3% and aggregate insert-image bytes at −5.6%.

The weekly service replay (`mq98_ckpt.byrel.b1500.blk.service.json`, `mq98_service_cadence`) uses 1,500-reading bursts and a retry index. The driver checks vacuum thresholds and partition-close eligibility between the two insert pieces of each 100-burst chunk, then checks checkpoint eligibility after the second piece. The model gives 37 checkpoints versus 38, total WAL +10.7%, images +2.1%, vacuum image bytes +3.3%, insert image bytes −1.8%, and record bytes +11.8%. Per checkpoint the primary key gives 490 images versus 438 (+11.8%) and 1.133 versus 1.226 MB (−7.6%). The retry index gives 392 images versus 331 (+18.6%) and 0.631 versus 0.506 MB (+24.6%). The capture informed the insertion ramp and supplied the retry price ratio (0.291). An untouched weekly service capture and measurements at another vacuum cadence are needed to establish forward accuracy or generalize to the default study.

The replay tests pass with bounded exceptions to the 15% component target. At 150 readings the inline heap is −99.0% in bytes (maximum absolute error 99.1%) and aggregate insert-image bytes are −35.7% (maximum 37%). The model gives about five heap images a checkpoint versus 509 in the fixture's correlated payload order and 172 with independent draws from the same pool (`mq98_ckpt.byrel.blk.iid.json`). In the weekly replay the retry-index count and byte error limits are 20% and 26%, and TOAST bytes are −26.1% (maximum 28%). Components below 2% of image bytes are printed outside the component gate. The benchmark scaled by the default study's table growth gives 27.5 GB/day at 150 readings per burst and 28.7 GB/day at 1,500. The modeled default study with weekly partitions and microsecond offsets is a separate estimate.

**Evening runs (8 Dec, after the reviews of 18628b3d; the Mac at a load of 8-10, none contended).** Every run since then writes nanosecond offsets and the proposal's final burst row (`burst_columns = "final"`), and its storage move records the wait for the restarted server (`raw.move.ready_wait`; the driver no longer sleeps 3 s and 1 s inside the downtime).

- **C8** rerun with light on change (the first C8 left it scheduled, a third 50 Hz motion stream: `calib/invalid/C8-light-scheduled`).
- **C9**: sensor uploads only (no event tables), so the write path's cost per sensor upload separates from the cost per upload.
- **C10-zstd, C10-lz4**: full-page images of payload pages, the accelerometer (TOASTed) and the tablet magnetometer, a CHECKPOINT every 40 uploads: the TOAST pages' image ratio is 0.909 (zstd) and 0.913 (lz4), so pcodec payload pages barely compress in WAL (`wal.fpi_ratio.<comp>.payload`).
- **V10, V11**: made as holdouts after the last change of the evening; nothing is fitted on them, but the run-condition fixes and later model changes were made after reading them, so they are replays now (see "V10 and V11" in VALIDATION.md).

Two things the run driver does differently from a study, found from V10 and now part of each run's conditions (`strip_retired` fills them for every run to 8 Dec): its record tables have the driver's frame, not PROPOSAL 5.2's (`run.record_frame = "driver"`), and it makes every burst's offsets as nominal period plus jitter, also for the tablet recordings (`run.synthetic_offsets = true`).

### Weekly WAL holdout and vacuum polling comparison (11 Dec)

This paired synthetic workload had 40 Android devices, six 50 Hz streams per device, 24 collection days and 29
bursts of 1,500 readings per stream-day. Both runs wrote 167,040 bursts and 250,560,000 readings. A new fixture seed,
new timing jitter and independent payload draws produced an insert sequence unused by the model. The payload pool
still used the public HAPT recordings behind earlier work. There were no application record tables. Percona PG
19.0.1 used Sunday receive partitions with the primary and retry indexes, encrypted WAL and zstd page images. The
driver issued a checkpoint after each 48 MiB of table growth and at the end. Both runs issued 37 checkpoints with
zero timer-triggered checkpoints. The three completed weekly leaves closed on the same schedule. The fourth leaf
stayed open, so no terminal forced-close phase was included.

The driver used the same insert pieces, row order, checkpoint trigger and weekly close checks in both runs.
The insert-vacuum threshold was 1,000 plus 0.02 times relation rows, evaluated for each heap and TOAST table
separately. The first schedule checked it at each 100-burst piece. The alternate checked every fourth piece.
The model has no emulated polling input, so both frozen predictions are identical. The checkpoint-period input
was calculated from the model's own predicted table bytes before measurement.

Capture code and dependencies were frozen at `c291ddd0`. The exact model binary, configuration and component
predictions are recorded in [the preregistered plan](inputs/bench/logs/weekly-wal-holdout-plan.json), committed as
`7df0d56f` before either capture. Both [100-burst](inputs/bench/logs/weekly-wal-holdout-poll-1.json) and
[400-burst](inputs/bench/logs/weekly-wal-holdout-poll-4.json) traces are retained. No model coefficient or rule
was fitted on either result.

| Metric | Frozen prediction | Poll every 100 bursts | Poll every 400 bursts |
|---|---:|---:|---:|
| Checkpoints | 36.17 | 37 (−2.24%) | 37 (−2.24%) |
| Total WAL, MB | 2,215.998 | 2,058.613 (+7.65%) | 2,041.872 (+8.53%) |
| WAL records, MB | 2,047.592 | 1,851.996 (+10.56%) | 1,851.444 (+10.59%) |
| Stored full-page images, MB | 168.406 | 198.009 (−14.95%) | 181.895 (−7.42%) |
| Vacuum/hint-class image bytes, MB | 124.779 | 152.199 (−18.02%) | 135.533 (−7.93%) |
| Primary-key images | 6,669 | 5,939 (+12.29%) | 5,939 (+12.29%) |
| Primary-key image bytes, MB | 15.342 | 16.374 (−6.31%) | 16.374 (−6.31%) |
| Retry-index images | 5,298 | 4,431 (+19.58%) | 4,431 (+19.58%) |
| Retry-index image bytes, MB | 8.550 | 6.818 (+25.41%) | 6.818 (+25.41%) |
| Sensor heap insert image bytes, kB | 22.666 | 39.165 (−42.13%) | 39.175 (−42.14%) |
| Sensor TOAST insert image bytes, MB | 18.936 | 22.380 (−15.39%) | 22.930 (−17.42%) |

Errors are prediction minus measurement divided by measurement. Total WAL uses the LSN span. Encoded record and
stored image bytes come from `pg_walinspect` over the insert intervals. The two LSN spans exceed the combined
encoded bytes by 8.608 and 8.533 MB. Stored image totals reconcile exactly with the relation breakdown.
PostgreSQL catalog identity identifies the primary and retry indexes and the sensor heap and TOAST relations.
The table's four insert components count main-fork images outside the vacuum/hint classes used for item 98.
Those classes include explicit vacuum, visibility, freeze and hint images. They do not independently time
individual vacuum commands. The raw trace's empty `close_end` interval reports no valid WAL record, which is
expected because the open week stayed open. All load intervals returned results.

The wider polling interval produced 347 insert VACUUM calls versus 419 and reduced vacuum/hint-class image bytes
by 10.95%. Total image bytes fell 8.14% and total WAL fell 0.81%. The retry-index and TOAST misses persist at
both cadences. The heap miss represents roughly 16.5 kB in each run. These two captures test one paired workload,
so they establish an observed cadence difference and do not estimate repeat-to-repeat variance. The fixture
took 1.74 s to prepare, the isolated lab 4.54 s to initialize, the two captures 45.12 and 42.49 s, and cleanup
1.75 s. These are benchmark stage timings.
