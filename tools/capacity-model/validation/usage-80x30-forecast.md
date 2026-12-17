# Encrypted PG19 usage backup forecast for 80 devices

This forecast precedes the [80-device workload](../studies/usage-80x30.json). Each device contributes 192 events daily for 30 days, giving 460,800 events. Keep the same synthetic text pattern, installed distribution, first restic set, two password checks and sampling procedure as the [10-device run](usage-10x30-backup.md).

| Metric | Forecast B |
|---|---:|
| Database growth | 259,850,240 |
| Event and ID insert WAL | 343,764,992 |
| Backup filesystem peak, sampled | 32,309,248 |
| Temporary restored database peak, sampled | 241,990,175 |
| Backup and verification WAL | 347,112,744 |

Use the [original formulas](usage-pairs.md#prospective-backup-and-verification-forecasts) for the first four rows. Multiply the [10-device observations](../inputs/bench/logs/usage-10x30-backup.json) by eight. For the temporary database, subtract 19,364,383 B before scaling and add it back once.

Only the final row changes. Linear scaling overestimated [40-device verification WAL by 33.64%](usage-40x30-backup.md). Fit a line through 61,429,360 B for 57,600 events and [183,865,096 B for 230,400 events](../inputs/bench/logs/usage-40x30-backup.json). The fitted increment per event is (183,865,096 − 61,429,360) / (230,400 − 57,600), or exactly 5,101,489 / 7,200 B. The intercept is 20,617,448 B. At 460,800 events the revised forecast is 20,617,448 + 460,800 × 5,101,489 / 7,200 B. Keep 491,434,880 B as the original linear comparison. The 40-device result is now a fitting input. Two points cannot establish the actual fixed setup cost.

Score each row independently using (forecast − measured) / measured. Flag absolute errors above 15%. Keep missing observations unverified. Compare the final row against both formulas using the same measurement. Generated WAL measures insert position changes. Directory size measures retained segments. Sampled peaks can miss short allocations.

## Run requirements

From `tools/capacity-model`, check the [frozen159 prerequisites](usage-10x30-backup.md), including the 184 server files and local images. The [adapter](../driver/usage_backup_80x30.sh) requires 35 GiB free and retains the original 1,536 MiB data and 512 MiB backup tmpfs limits.

```sh
df -h ~
cap -m 3G bash driver/usage_backup_80x30.sh ../../.work/pg19-release/frozen159
```

The projected loaded database, temporary restored database and both generated WAL amounts sum to 1,212,082,534 B if all generated WAL remains on disk. This leaves about 380 MiB in the data tmpfs before temporary sorts, cluster files and WAL segment rounding. The backup filesystem is separate. This calculation cannot guarantee completion or predict server-wide disk use.
