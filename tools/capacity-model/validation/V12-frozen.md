# V12: strict holdout of the model at commit fa905549, as first read

V12 (`driver/configs/V12.toml`) was written and run after every change of the night of 8 Dec, Sol's re-audit included
(commit fa905549, pushed before the run). Nothing is fitted on it. This is its first reading, with fa905549's binary and
`data/coefficients.toml`, kept as read; later changes are listed in VALIDATION.md, where V12 is a replay.

Run: 10 Android devices x 2 days, 3 h/day; accelerometer, gyroscope, magnetometer and linear acceleration from the
tablet's recordings at 50 Hz in 30 s bursts, light on change, the event tables; wal_compression lz4; a CHECKPOINT every
40 of the first session's uploads; 3 sessions; pgBackRest full backup. 43.3 M readings, 34,560 bursts, 10,170 uploads,
load 13 at the start. (A first attempt named the five-value rotation vector, which the driver has no recording of; it
stopped before loading and the configuration was changed to the tablet accelerometer and gyroscope before any data.)

34 comparisons: 23 within 15%, 8 outside, 3 under the floor (not compared).

| Run | Load | Output | Predicted (range) | Measured | Error |
|---|---:|---|---|---|---:|
| V12 | 13 | `backup.full_copy` | 294.0 MB (277.6 MB .. 310.6 MB) | 313.7 MB | -6.3% |
| V12 | 13 | `cpu.insert_core_s_total` | 6.3605 (4.4286 .. 7.9591) | 14.1066 | **-54.9%** |
| V12 | 13 | `disk.database` | 284.9 MB (281.8 MB .. 288.0 MB) | 303.8 MB | -6.2% |
| V12 | 13 | `disk.records.android_battery_readings` | 131.1 kB (131.1 kB .. 131.1 kB) | 139.3 kB | -5.9% |
| V12 | 13 | `disk.records.android_network_usage_buckets` | 1.3 MB (1.3 MB .. 1.3 MB) | 1.1 MB | +9.3% |
| V12 | 13 | `disk.records.android_notification_events` | 311.3 kB (311.3 kB .. 311.3 kB) | 327.7 kB | -5.0% |
| V12 | 13 | `disk.records.android_settings_snapshots` | 147.5 kB (147.5 kB .. 147.5 kB) | 163.8 kB | -10.0% |
| V12 | 13 | `disk.records.android_usage_events` | 385.0 kB (385.0 kB .. 385.0 kB) | 368.6 kB | +4.4% |
| V12 | 13 | `disk.records.ios_screen_time_captures` | 16.4 kB (16.4 kB .. 16.4 kB) | 8.2 kB | under the floor, not compared |
| V12 | 13 | `disk.records.total` | 2.6 MB (2.6 MB .. 2.6 MB) | 2.4 MB | +5.7% |
| V12 | 13 | `disk.records.upload_diagnostics` | 319.5 kB (319.5 kB .. 319.5 kB) | 270.3 kB | **+18.2%** |
| V12 | 13 | `disk.sensor.heap` | 5.0 MB (5.0 MB .. 5.0 MB) | 5.2 MB | -2.2% |
| V12 | 13 | `disk.sensor.indexes` | 2.6 MB (2.6 MB .. 2.6 MB) | 2.7 MB | -0.6% |
| V12 | 13 | `disk.sensor.toast` | 260.7 MB (257.8 MB .. 263.5 MB) | 279.4 MB | -6.7% |
| V12 | 13 | `disk.sensor.total` | 268.3 MB (265.4 MB .. 271.2 MB) | 287.4 MB | -6.6% |
| V12 | 13 | `disk.small` | 12.0 MB (11.7 MB .. 12.1 MB) | 12.2 MB | -2.2% |
| V12 | 13 | `disk.uploads` | 1.6 MB (1.6 MB .. 1.6 MB) | 1.6 MB | +0.0% |
| V12 | 13 | `lat.dashboard` | 0.4 ms (0.2 ms .. 0.6 ms) | 0.4 ms | under the floor, not compared |
| V12 | 13 | `lat.download_week_all` | 1.14 s (1.08 s .. 1.20 s) | 1.13 s | +1.0% |
| V12 | 13 | `lat.download_week_stream` | 24.9 ms (22.1 ms .. 27.3 ms) | 23.9 ms | +4.0% |
| V12 | 13 | `lat.export_participant` | 1.14 s (1.08 s .. 1.20 s) | 1.14 s | +0.5% |
| V12 | 13 | `lat.export_study_bytes` | 3.9 GB (3.7 GB .. 3.9 GB) | 4.0 GB | -2.4% |
| V12 | 13 | `maint.repack_free_needed` | 133.6 MB (132.0 MB .. 133.8 MB) | 255.3 MB | **-47.7%** |
| V12 | 13 | `maint.storage_move_downtime` | 6.45 s (5.56 s .. 8.83 s) | 8.19 s | **-21.2%** |
| V12 | 13 | `maint.vacuum_after_erasure` | 8.1 ms (4.3 ms .. 10.2 ms) | 8.1 ms | under the floor, not compared |
| V12 | 13 | `net.sensor_upload_per_device_day` | 15.4 MB (15.1 MB .. 15.7 MB) | 15.1 MB | +2.0% |
| V12 | 13 | `ram.pg.idle_backends` | 60.8 MB (59.8 MB .. 64.4 MB) | 61.1 MB | -0.5% |
| V12 | 13 | `ram.pg.shm_touched` | 331.5 MB (327.2 MB .. 337.7 MB) | 366.8 MB | -9.6% |
| V12 | 13 | `ram.pg.typical` | 410.7 MB (404.6 MB .. 421.8 MB) | 451.4 MB | -9.0% |
| V12 | 13 | `tput.load_readings_s` | 4.901e6 (3.849e6 .. 5.529e6) | 1.381e6 | **+255.0%** |
| V12 | 13 | `tput.load_wall_s` | 8.84 s (7.84 s .. 11.25 s) | 31.38 s | **-71.8%** |
| V12 | 13 | `wal.fpi_total` | 45.4 MB (39.6 MB .. 63.5 MB) | 121.4 MB | **-62.6%** |
| V12 | 13 | `wal.records_total` | 298.0 MB (292.2 MB .. 304.6 MB) | 287.1 MB | +3.8% |
| V12 | 13 | `wal.total` | 343.4 MB (331.7 MB .. 368.2 MB) | 408.5 MB | **-15.9%** |
