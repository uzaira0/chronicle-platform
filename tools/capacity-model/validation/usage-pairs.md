# Fresh inline usage on encrypted PG19

Run `python3 -B validation/usage_pairs.py` from `tools/capacity-model`. The [component forecasts](../VALIDATION.md#forward-usage-forecasts) were saved at `032bb9f2` before the three captures at `e56d212b`. Each used 192 events per device-day and the same text widths. Relation bytes include original IDs, indexes and TOAST.

| Devices × days | Events | Frozen forecast B | Measured B | Error | DB growth B | Insert WAL B |
|---|---:|---:|---:|---:|---:|---:|
| [10×30](../inputs/bench/logs/usage-10x30.json) | 57,600 | 32,112,640 | 32,161,792 | -0.15% | 32,448,512 | 42,953,008 |
| [100×90](../inputs/bench/logs/usage-100x90.json) | 1,728,000 | 971,563,008 | 975,101,952 | -0.36% | 976,879,616 | 1,348,159,144 |
| [200×30](../inputs/bench/logs/usage-200x30.json) | 1,152,000 | 645,963,776 | 645,685,248 | +0.04% | 647,233,536 | 866,184,192 |

## Retrospective comparison

Database growth includes control rows. Insert WAL covers the event and ID writes only. Each estimate multiplies the corresponding 10×30 rate by the larger run's event count. Error equals (estimate − measured) / measured. The larger captures were already available when these estimates were made.

| Devices × days | DB B/event | WAL B/event | DB growth error | Insert WAL error |
|---|---:|---:|---:|---:|
| 10×30 | 563.34 | 745.71 | Reference | Reference |
| 100×90 | 565.32 | 780.18 | -0.35% | -4.42% |
| 200×30 | 561.83 | 751.90 | +0.27% | -0.82% |

The [10×30 backup run](usage-10x30-backup.md) changed the server distribution from `c175ac7b7950` to `819b556fc8fd`. Compared with the first run, relation bytes changed by +0 B, database growth by +32,768 B and insert WAL by +17,616 B. One run per distribution cannot establish the cause.

## Prospective backup and verification forecasts

The [40×30 workload](../studies/usage-40x30.json) holds out every metric. At [200×30](../studies/usage-200x30.json), database growth and insert WAL already have observations on the earlier distribution. Only the backup and verification metrics are new at that size. These estimates use the [10×30 backup capture](../inputs/bench/logs/usage-10x30-backup.json) alone.

| Devices × days | Events | DB growth B | Insert WAL B | Backup filesystem peak B | Temporary restored DB peak B | Backup and verification WAL B |
|---|---:|---:|---:|---:|---:|---:|
| 40×30 | 230,400 | 129,925,120 | 171,882,496 | 16,154,624 | 130,677,279 | 245,717,440 |
| 200×30 | 1,152,000 | 649,625,600 | 859,412,480 | 80,773,120 | 575,928,863 | 1,228,587,200 |

Multiply the 10×30 observations by 4 or 20. For the temporary database, keep 19,364,383 B fixed as a proxy for empty database overhead and scale only the excess. Compare each forecast with its matching measurement using the signed error above. Flag absolute errors above 15% separately, with missing values left unverified.

Run `cap -m 3G bash driver/usage_backup_40x30.sh ../../.work/pg19-release/frozen159` from `tools/capacity-model` with the [same installed distribution and images](usage-10x30-backup.md). The [adapter](../driver/usage_backup_40x30.sh) retains the original 1,536 MiB PGDATA and 512 MiB backup limits. Use it only for 40×30. At 200×30 the earlier loaded database plus all generated insert WAL would leave less than 75 MiB in PGDATA before restore space or temporary sorts. Actual WAL retention can differ.

The first restic set may contain fixed metadata and repeated content. Linear scaling can misstate its size and the WAL generated during verification. Sampling can miss short peaks. These are forecasts for one encrypted, synthetic usage workload with both password checks. No bound on retained WAL, host disk allocation, retention, mixed workloads or service throughput follows.
