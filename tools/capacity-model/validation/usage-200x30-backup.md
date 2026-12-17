# Fresh PG19 backup holdout, 200 Android devices over 30 days

All five [forecasts](usage-200x30-backup-forecast.md) met the 15% absolute error target in this [capture](../inputs/bench/logs/usage-200x30-backup.json). The frozen WAL formula overestimated backup and verification by 606,288 B. The original proportional forecast was 46.92% high.

| Metric | Forecast B | Measured B | Error | Within 15% |
|---|---:|---:|---:|---|
| Database growth | 649,625,600 | 647,118,848 | +0.39% | Yes |
| Event and ID insert WAL | 859,412,480 | 866,207,272 | -0.78% | Yes |
| Backup filesystem peak, sampled | 80,773,120 | 76,816,384 | +5.15% | Yes |
| Temporary restored database peak, sampled | 575,928,863 | 573,028,895 | +0.51% | Yes |
| Backup and verification WAL, fitted | 836,855,688 | 836,249,400 | +0.07% | Yes |
| Same WAL measurement, original linear comparison | 1,228,587,200 | 836,249,400 | +46.92% | No |

Error equals (forecast − measured) / measured. The last row scores the same observation twice for comparison. Only the three backup and verification measurements were unseen at 200 devices. An [earlier SQL load](../inputs/bench/logs/usage-200x30.json) on a different distribution had already measured growth and insert WAL.

The [formula frozen at `32d895cd`](usage-80x30-forecast.md) uses only the 10- and 40-device runs. The [40-device miss](usage-40x30-backup.md) stands. This is the second independent check of the fitted WAL formula after [80 devices](usage-80x30-backup.md). The 200-device forecast, driver and study were hashed locally at 06:34:38 UTC on 15 December 2026, before the log opened at 06:34:49 UTC. The capture records their digests and the hash of the pre-run manifest. The 200-device forecast itself had no separate Git commit before measurement.

## What the measurement covers

The [driver](../driver/usage_backup_200x30.sh) matched all 1,152,000 synthetic events on export. The database grew from 19,364,383 to 666,483,231 B. Inline events, original IDs and their indexes occupied 645,685,248 B. The first encrypted restic backup verified with both passwords. The backup filesystem ended at 76,812,288 B. The WAL directory started at 956,301,312 B and stayed at or below that size in the samples. Generated WAL measures the change in insert position. Sampled maxima may miss transient allocations and need not coincide.

The complete run took 114.62 seconds, including 598 samples over 71.808 seconds during repository setup, backup and verification. Concurrent AMD64 builds shared the host. The arm64 trial raised PGDATA tmpfs to 4 GiB and the PostgreSQL memory limit to 5 GiB. All 184 frozen server files and three image identities matched before and after the run.

**Apply this check only to the same fresh usage workload.** It covers 30 days, 192 events per device-day, unchanged synthetic text widths, the same encrypted PG19 distribution, an empty repository and verification with both passwords. It cannot establish host disk requirements, throughput, long-term retention costs or accuracy for aged databases, different text distributions, sensor streams or mixed studies.

## Reproduction

Run the first two commands offline from `tools/capacity-model`. The [checker](usage_backup_holdout.py) checks workload and image identities, verifies local source hashes and recomputes forecasts from the two smaller captures. For a new measurement, first confirm the [frozen inputs](usage-10x30-backup.md), including the migration image digest and 184 server files.

```sh
python3 -B validation/usage_backup_holdout.py 80
python3 -B validation/usage_backup_holdout.py 200
df -h ~
cap -m 6G bash driver/usage_backup_200x30.sh ../../.work/pg19-release/frozen159
```
