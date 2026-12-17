# PG19 Screen Time validation at 100 devices

This second holdout used 14,150,250 synthetic captures over 30 days.
The comparison checked original IDs and export values. Both recovery
passwords passed on the encrypted backup. The tolerance was 15% per
measure. Positive errors indicate overestimation.

| Measure | Predicted bytes | Observed bytes | Error | Result |
|---|---:|---:|---:|---|
| Original ID insert WAL | 14,200,934,267 | 14,423,014,336 | -1.54% | Pass |
| Capture insert WAL | 6,014,442,507 | 6,209,448,200 | -3.14% | Pass |
| Combined insert WAL | 20,215,376,774 | 20,632,462,536 | -2.02% | Pass |
| Captures and IDs on disk | 7,447,205,780 | 7,487,389,696 | -0.54% | Pass |
| Database growth | 7,469,922,627 | 7,507,066,880 | -0.49% | Pass |
| Encrypted repository | 857,421,393 | 848,723,968 | +1.02% | Pass |
| Sampled restore peak | 6,309,704,241 | 6,218,938,911 | +1.46% | Pass |
| Backup and verification WAL | 10,320,451,556 | 12,199,723,672 | -15.40% | Miss |

The forecast combined 10/19 of the [10-device](ios-10x30-backup.md) rate
and 9/19 of the [200-device](ios-200x30-backup.md) rate per row. These
are fixture-specific estimates. Insert WAL counts the two statements
only. A sampled restore peak can miss shorter spikes.

The frozen 241 build ran under AMD64 emulation. The export comparison
disabled nested loops and reset the planner before backup. The
[measurements](ios-100x30-backup.json) include daily WAL deltas and the
forecast frozen before execution. The original evidence is under
`.work/pg19-release/ios-scale262/`.
