# Screen Time at 200 devices over 30 days

All **28,300,500** synthetic captures and their original IDs matched
on encrypted PG19. Both recovery passwords verified the backup.
Four of six estimates from the earlier mixed-study formula met the
15% tolerance. The two misses concern cumulative WAL generation.

| Measure | Original estimate, bytes | Observed bytes | Error |
|---|---:|---:|---:|
| Captures and IDs | 14,266,368,000 | 14,978,383,872 | −4.75% |
| Database growth | 15,224,832,000 | 15,016,591,360 | +1.39% |
| Insert WAL | 21,679,176,000 | 58,686,238,824 | −63.06% |
| Backup filesystem at completion | 1,726,341,551 | 1,696,468,992 | +1.76% |
| Sampled restore peak | 13,873,413,932 | 12,416,236,063 | +11.74% |
| Backup and verification WAL | 17,725,898,175 | 23,923,349,416 | −25.91% |

Original ID insertion accounted for 46,519,118,904 bytes of insert WAL.
The WAL directory peaked at 1,291,845,632 bytes during backup and
verification across 2,186 samples. Neither cumulative WAL total is
a simultaneous disk requirement. Sampling can miss a higher peak.

[Run data and original estimates](ios-200x30-backup.json) come from
the frozen 241 distribution on emulated AMD64. The comparison disabled
nested loops for the export check and restored that setting before backup.
Run 251 reconstructed the earlier [mixed-study formula](mixed-10x30-backup.md)
during the measurement. This is calibration evidence. The new insert
WAL projection uses this result as its upper training point. Reproducing
it at 200 devices does not independently validate the new projection.

Local evidence is in `.work/pg19-release/ios-scale244/full.log` and
`.work/pg19-release/forecast251/`. The score command exits 1 for the
two misses shown above. Error is (estimate − observed) / observed.
