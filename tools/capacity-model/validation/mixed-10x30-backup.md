# Mixed Android and iOS usage on fresh PG19

All six predictions fell within 15% of the measurements. The largest
error was an overestimate of the sampled restore peak.

| Bytes | Forecast | Observed | Error |
|---|---:|---:|---:|
| Payload and client IDs | 372,740,096 | 385,851,392 | -3.40% |
| Database growth | 396,861,440 | 387,407,872 | +2.44% |
| Insert WAL | 563,464,820 | 606,599,984 | -7.11% |
| Backup filesystem at completion | 45,267,160 | 45,670,400 | -0.88% |
| Restored database peak, sampled | 379,841,702 | 343,955,999 | +10.43% |
| Backup and verification WAL | 483,888,787 | 472,240,544 | +2.47% |

Five Android and five iOS devices shared one synthetic study for 30 days.
The checker compared all 28,800 inline Android events and 707,513
Screen Time captures through the export views. It counted 3,750 uploads
and verified the encrypted backup with each recovery password.

[The measured data and frozen forecast](mixed-10x30-backup.json) include
the per-relation bytes, WAL intervals, image IDs and input hashes.
The harness used the earlier frozen 208 tree on emulated Linux AMD64.
The local raw evidence is in
`.work/pg19-release/mixed210/run.3Ekxgob6`.

For each measurement, estimate fixed overhead as (20 × Android 10-device
measurement − Android 200-device measurement) / 19 for the backup,
restore and verification measures. Use zero overhead for payload, growth
and insert WAL. Add half the variable 10-device Android cost and 37.5
times the variable four-device-day iOS cost to that single overhead.
Round once to the nearest byte. Error is (forecast − observed) / observed.

This measures a fresh database using synthetic SQL inputs. It does not
establish storage savings relative to an older release, sensor costs,
aging, native throughput or end-to-end research download latency.
