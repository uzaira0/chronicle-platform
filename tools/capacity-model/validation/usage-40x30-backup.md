# Fresh PG19 backup holdout, 40 Android devices over 30 days

Four of five [forecasts frozen at `22bd81d2`](usage-pairs.md#prospective-backup-and-verification-forecasts) met the 15% absolute error target. The forecast for WAL generated during backup and verification was **33.64% high**. The [capture](../inputs/bench/logs/usage-40x30-backup.json) preserves the two JSON records from `holdout187.log`, the log digest, source hashes and image identities. Error equals (forecast − measured) / measured.

| Metric | Forecast B | Measured B | Error | Within 15% |
|---|---:|---:|---:|---|
| Database growth | 129,925,120 | 129,548,288 | +0.29% | Yes |
| Event and ID insert WAL | 171,882,496 | 172,758,248 | −0.51% | Yes |
| Backup filesystem peak, sampled | 16,154,624 | 15,712,256 | +2.82% | Yes |
| Temporary restored database peak, sampled | 130,677,279 | 130,316,831 | +0.28% | Yes |
| Backup and verification WAL | 245,717,440 | 183,865,096 | +33.64% | No |

On 15 December 2026 UTC the [40×30 driver](../driver/usage_backup_40x30.sh) exited successfully against the same frozen arm64 installation as the [10×30 run](usage-10x30-backup.md). All 184 server files were verified before launch. The migration image was checked before and after. The full export matched 230,400 synthetic events, with 192 per device-day. The database grew from 19,364,383 to 148,912,671 B. Events and original IDs accounted for 129,081,344 B including indexes.

The first encrypted restic set verified with both passwords. The driver took 417 samples over 54.171 seconds during setup, backup and verification. The backup filesystem ended at 15,708,160 B. The WAL directory began at 184,549,376 B and no sample exceeded that value. Generated WAL measures the change in insert position. Reusing segment files can leave directory size unchanged. Sampled peaks can miss brief allocations and need not coincide.

## Follow-up

With four times as many events, backup and verification generated about three times as much WAL as the 10×30 run. The two observations cannot isolate a fixed setup cost. Record WAL positions separately before and after repository initialization, backup and each verification restore. Test any revised forecast at an unseen size. Retain the original 200×30 forecast for independent comparison. Its verification WAL estimate remains unvalidated.

This run covered one backup location, one synthetic text pattern and a fresh SQL load. It does not establish retention costs, phone coverage, host disk peaks, aged or mixed workloads, sensor traffic or production throughput.

## Reproduction

From `tools/capacity-model`, regenerate the original comparison without starting a database.

```sh
python3 -B validation/usage_pairs.py | cmp - validation/usage-pairs.md
git show 22bd81d2:tools/capacity-model/validation/usage-pairs.md | cmp - validation/usage-pairs.md
```

The measurement used the [same prerequisites and limits](usage-10x30-backup.md) and the following command.

```sh
cap -m 3G bash driver/usage_backup_40x30.sh ../../.work/pg19-release/frozen159
```
