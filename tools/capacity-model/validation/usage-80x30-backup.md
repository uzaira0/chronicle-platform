# Fresh PG19 backup holdout, 80 Android devices over 30 days

All five [forecasts frozen at `32d895cd`](usage-80x30-forecast.md) met the 15% absolute error target on this [independent capture](../inputs/bench/logs/usage-80x30-backup.json). Backup and verification generated 346,967,752 B of WAL. The fitted forecast exceeded the measurement by 144,992 B. The original proportional forecast was 41.64% high.

| Metric | Forecast B | Measured B | Error | Within 15% |
|---|---:|---:|---:|---|
| Database growth | 259,850,240 | 258,834,432 | +0.39% | Yes |
| Event and ID insert WAL | 343,764,992 | 345,727,224 | -0.57% | Yes |
| Backup filesystem peak, sampled | 32,309,248 | 30,441,472 | +6.14% | Yes |
| Temporary restored database peak, sampled | 241,990,175 | 241,031,711 | +0.40% | Yes |
| Backup and verification WAL, fitted | 347,112,744 | 346,967,752 | +0.04% | Yes |
| Same WAL measurement, original linear comparison | 491,434,880 | 346,967,752 | +41.64% | No |

Error equals (forecast − measured) / measured. The last row compares the previous formula with the same observation. It adds no independent measurement. The [40-device miss of +33.64%](usage-40x30-backup.md) stands. That run and the [10-device run](usage-10x30-backup.md) supplied the fitted intercept and per-event rate.

## What the measurement covers

On 15 December 2026 UTC the [driver](../driver/usage_backup_80x30.sh) exited successfully on the frozen159 arm64 installation. All 184 server files were checked before launch and the migration image was checked before and after. The export matched all 460,800 synthetic events. The database grew from 19,364,383 to 278,198,815 B. Inline events, original IDs and their indexes accounted for 258,129,920 B.

The first encrypted restic backup verified with both passwords. The driver collected 493 samples over 57.126 seconds during setup, backup and verification. The backup filesystem ended at 30,437,376 B. The WAL directory started at 369,098,752 B and never exceeded that amount in the samples. Generated WAL is measured by insert position changes. Sampled peaks may miss short allocations.

**Use the fitted WAL result only for this workload family.** The sole independent check used the same encrypted PG19 distribution, fresh SQL load, 30 days, 192 events per device-day, synthetic text pattern, empty repository and both password checks. The intercept is a fit. No separate setup cost was measured. Recheck on independent captures before applying the formula to changed text, aged data, retained backups, other verification procedures, sensors or mixed studies. The 200-device backup forecast remains unverified.

## Offline verification

From `tools/capacity-model`, run `python3 -B validation/usage_backup_holdout.py`. The [checker](usage_backup_holdout.py) requires matching workload and image identities across all three captures, checks local source digests, recomputes the fitted WAL forecast from the two smaller runs and prints the six comparisons above. The capture records the command, fixture hashes and digest of `holdout190.log`.
