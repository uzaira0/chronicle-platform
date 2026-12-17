# Fresh PG19 first backup for 100 Android devices over 90 days

**Both 30-day formulas missed the 15% target for backup and verification WAL.** The [capture](../inputs/bench/logs/usage-100x90-backup.json) measured 1,583,942,952 B. Applying the fitted formula after the run understated WAL by 338,968,144 B. The proportional formula overstated it by 258,937,848 B.

## Retrospective comparison

The [relation forecast](usage-100x90-prediction.json) preceded an [earlier SQL-only run](../inputs/bench/logs/usage-100x90.json). Both runs measured the same event and original ID tables and indexes on different server distributions. No backup forecast was recorded before this 90-day measurement. The comparison below leaves all [40](usage-40x30-backup.md), [80](usage-80x30-backup.md) and [200](usage-200x30-backup.md) device scores unchanged.

| Metric | Comparison B | Measured B | Error | Within 15% |
|---|---:|---:|---:|---|
| Inline events and IDs | 971,563,008 | 975,101,952 | -0.36% | Yes |
| Database growth | 974,438,400 | 976,928,768 | -0.25% | Yes |
| Insert WAL | 1,289,118,720 | 1,347,314,576 | -4.32% | Yes |
| Backup filesystem peak | 121,159,680 | 113,016,832 | +7.20% | Yes |
| Temporary database peak | 854,211,103 | 848,706,079 | +0.65% | Yes |
| Verification WAL, fitted | 1,244,974,808 | 1,583,942,952 | -21.40% | No |
| Same WAL, proportional | 1,842,880,800 | 1,583,942,952 | +16.35% | No |

Error equals (comparison − measured) / measured. The last two rows share one observation. The [profile](../studies/usage-100x90.json) contains 30 times the events of the [10×30 run](usage-10x30-backup.md). Scale that run by event count, keeping 19,364,383 B fixed for the empty temporary database. The [fitted WAL formula](usage-80x30-forecast.md) uses 20,617,448 B plus 5,101,489 / 7,200 B per event from the 10×30 and 40×30 runs. Neither formula was refitted. Duration and total event count both changed. This single observation cannot isolate the cause of the miss.

## What ran

The [driver](../driver/usage_backup_100x90.sh) used frozen159 on arm64 on 15 December 2026 UTC. It loaded 1,728,000 synthetic events by SQL, checked the full export and verified the first encrypted restic set with both passwords. The database grew from 19,364,383 to 996,293,151 B. The backup filesystem ended at 113,012,736 B. Across 783 samples over 93.499 seconds during setup, backup and verification, the WAL directory started and peaked at 1,073,741,824 B. Generated WAL uses the change in insert position. Sampled maxima can miss brief allocations and need not coincide.

The run used two PostgreSQL CPUs, a 6 GiB data tmpfs, a 7 GiB PostgreSQL memory limit and a separate 512 MiB backup tmpfs. This fresh load represents 90 days of records on one distribution with one text pattern and an empty repository. It provides no evidence of 90 days of operational aging, host storage peaks, retention, mixed studies, AMD64 performance or release-build behavior. Keep the fitted formula confined to the tested 30-day family. A follow-up should record WAL positions separately around repository initialization, backup and each verification restore.

## Reproduction

Run the [offline replay](usage_backup_100x90.py) from `tools/capacity-model`. The first command checks saved inputs, arithmetic and the table above. The second also verifies the original log, adapter, migration image record and frozen server files when the local evidence is available.

```sh
df -h ~
cap -m 512M python3 -B validation/usage_backup_100x90.py
cap -m 512M python3 -B validation/usage_backup_100x90.py --evidence-root ../../.work/pg19-release
```

For an isolated rerun, use the [frozen prerequisites](usage-10x30-backup.md) and image IDs in the capture. The original command set `D` to the absolute platform `.work/pg19-release` directory and sourced `paired206.sh` with the driver path as Bash's `$0`. The saved driver is byte-identical. The 184 server files passed verification before launch. The migration image ID matched before and after. Timing, WAL and sampled allocation can vary.

```sh
df -h ~
D=$(cd ../../.work/pg19-release && pwd -P)
(cd "$D/frozen159" && shasum -a 256 -c SHA256SUMS)
docker image inspect eclipse-temurin:25-jdk --format '{{.Id}}'
cap -m 3G bash driver/usage_backup_100x90.sh "$D/frozen159"
docker image inspect eclipse-temurin:25-jdk --format '{{.Id}}'
```
