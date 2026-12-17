# PG19 Screen Time validation at 80 devices

This third holdout used 11,320,200 synthetic captures over 30 days.
The comparison checked original IDs and export values. Both recovery
passwords passed on the encrypted backup. The tolerance was 15% per
measure. Positive errors indicate overestimation.

| Measure | Predicted bytes | Observed bytes | Error | Result |
|---|---:|---:|---:|---|
| Original ID insert WAL | 9,911,367,384 | 9,898,305,840 | +0.13% | Pass |
| Capture insert WAL | 4,800,495,213 | 4,967,187,288 | -3.36% | Pass |
| Combined insert WAL | 14,711,862,597 | 14,865,493,128 | -1.03% | Pass |
| Captures and IDs on disk | 5,951,046,839 | 5,985,034,240 | -0.57% | Pass |
| Database growth | 5,969,798,413 | 6,000,582,656 | -0.51% | Pass |
| Encrypted repository | 687,407,018 | 682,323,968 | +0.74% | Pass |
| Sampled restore peak | 5,064,017,187 | 4,978,801,183 | +1.71% | Pass |
| Backup and verification WAL | 9,709,957,461 | 9,794,251,712 | -0.86% | Pass |

The main forecast combined 12/19 of the [10-device](ios-10x30-backup.md) rate
and 7/19 of the [200-device](ios-200x30-backup.md) rate per row.
After the [100-device miss](ios-100x30-backup.md), the backup verification WAL
estimate alone used the nearer [50-device](ios-50x30-backup.md) and
200-device rates with weights of 4/5 and 1/5. This checks a new size
without reclassifying the earlier result. These
are fixture-specific estimates. Insert WAL counts the two statements
only. A sampled restore peak can miss shorter spikes.

The frozen 241 build ran under AMD64 emulation. The export comparison
disabled nested loops and reset the planner before backup. The
[measurements](ios-80x30-backup.json) include daily WAL deltas and the
forecast frozen before execution. The original evidence is under
`.work/pg19-release/ios-scale278/`.
