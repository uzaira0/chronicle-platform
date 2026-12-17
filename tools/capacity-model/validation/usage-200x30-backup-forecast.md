# Encrypted PG19 verification forecast for 200 Android devices

Recorded 2026-12-15T06:34:38Z before the first 200-device backup run. The [profile](../studies/usage-200x30.json) differs from the [80-device profile](../studies/usage-80x30.json) only in device count. Both use 30 days, 192 synthetic events per device-day and the same text widths. At 200 devices the load contains 1,152,000 events.

| Metric | Forecast B |
|---|---:|
| Database growth | 649,625,600 |
| Event and ID insert WAL | 859,412,480 |
| Backup filesystem peak, sampled | 80,773,120 |
| Temporary restored database peak, sampled | 575,928,863 |
| Backup and verification WAL | 836,855,688 |

Use the first four [original 200-device forecasts](usage-pairs.md#prospective-backup-and-verification-forecasts) unchanged. The earlier [usage-only capture](../inputs/bench/logs/usage-200x30.json) already measured growth and insert WAL on a different distribution. Only the three backup and verification outputs are independent at this size.

The [80-device forecast](usage-80x30-forecast.md) fixed verification WAL at 20,617,448 + events × 5,101,489 / 7,200 B from the 10- and 40-device runs. The 80-device observation has no role in the calculation. Compare the original linear prediction of 1,228,587,200 B with the same WAL observation. For each metric use (forecast − measured) / measured and flag absolute errors above 15%. Missing measurements remain unverified.

Use frozen159 on arm64 with both recovery passwords and an empty repository. The [driver](../driver/usage_backup_200x30.sh) keeps the same SQL, export check, sampling, two CPUs and 512 MiB backup tmpfs. It raises PGDATA from 1,536 MiB to 4 GiB and the PostgreSQL memory limit from 2 to 5 GiB. The projected source, restored database and both generated WAL amounts together total 2,941,187,014 B if every generated WAL byte is retained. Temporary sorts, segment rounding and cluster files are additional. This calculation is specific to this workload and cannot bound host storage.

Run from `tools/capacity-model` after checking the [frozen inputs](usage-10x30-backup.md).

```sh
df -h ~
cap -m 6G bash driver/usage_backup_200x30.sh ../../.work/pg19-release/frozen159
```
