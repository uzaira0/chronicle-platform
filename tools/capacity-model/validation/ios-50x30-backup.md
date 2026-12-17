# PG19 Screen Time insert WAL at 50 devices

The 30-day comparison matched all 7,075,125 original IDs and exported
captures. The combined insert WAL estimate came within 2.24% of the
observed log position deltas. All four predictions met the 15% tolerance.

| Measure | Predicted bytes | Observed bytes | Error |
|---|---:|---:|---:|
| Original ID insert WAL | 4,835,810,837 | 4,508,686,616 | +7.26% |
| Capture insert WAL | 2,989,941,891 | 3,145,741,120 | -4.95% |
| Combined insert WAL | 7,825,752,728 | 7,654,427,736 | +2.24% |
| Captures and IDs on disk | 3,713,106,351 | 3,737,231,360 | -0.65% |

The forecast uses 15/19 of the [10-device](ios-10x30-backup.md) rate
and 4/19 of the 200-device rate per row. Multiply by the number of
captures and round once. Error equals (predicted − observed) / observed.
The 50-device measurements were withheld from the calculation.

The [evidence](ios-50x30-backup.json) records the original predictions,
input hashes, daily log deltas and relation sizes. The encrypted backup
occupied 430,907,392 bytes at completion. The sampled
restore peak was 3,119,036,959 bytes. Both
recovery passwords passed. These are measured values for this run only.

The test used synthetic daily batches on the frozen 241 distribution
under AMD64 emulation. The SQL comparison disabled nested loops and
restored the planner setting before backup. WAL includes checkpoint
effects during the two insert statements. It excludes setup, intervening
work and commits. It cannot predict peak disk occupancy or the behavior
of live mobile traffic. The checkpoint sample covers the cluster since
statistics reset. Raw evidence is under `.work/pg19-release/ios-scale256/`.
