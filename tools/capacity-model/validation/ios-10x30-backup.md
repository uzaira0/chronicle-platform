# Screen Time on fresh PG19

The fresh calculator predicted **748,953,600 bytes** for 1,415,025
captures and their original IDs. The measured total was **740,941,824
bytes**, so the prediction was 1.08% high. The export comparison
matched every row. Both recovery passwords verified the encrypted backup.

| Relation | Low | Forecast | High | Observed bytes | Error |
|---|---:|---:|---:|---:|---:|
| Captures | 363,200,512 | 388,292,608 | 391,282,688 | 383,107,072 | +1.35% |
| Original IDs | 343,130,112 | 360,660,992 | 363,446,272 | 357,834,752 | +0.79% |

The [calculator inputs](../inputs/bench/logs/ios-screen-time.json) use
the 200-device run for the point estimate and the four-device-day run
for sensitivity. The interval is a model range, not a guaranteed bound.

## Earlier mixed-study formula

The [mixed-study calculation](mixed-10x30-backup.md) with zero Android
days and 300 iOS days gave the following results on the same run.
All six errors were within 15%. These six forecasts are separate from
the two calculator estimates above. Error is (forecast − observed) / observed.

| Measure | Forecast | Observed bytes | Error |
|---|---:|---:|---:|
| Captures and IDs | 713,318,400 | 740,941,824 | −3.73% |
| Database growth | 761,241,600 | 743,538,688 | +2.38% |
| Insert WAL | 1,083,958,800 | 1,200,040,840 | −9.67% |
| Backup filesystem at completion | 86,507,951 | 86,568,960 | −0.07% |
| Sampled restore peak | 712,351,532 | 640,113,183 | +11.29% |
| Backup and verification WAL | 906,137,775 | 884,335,072 | +2.47% |

[Measurements and frozen predictions](ios-10x30-backup.json) cover ten
synthetic devices across 30 days on emulated Linux AMD64 using the 241
distribution. The comparison disabled nested loops and restored the
planner setting before backup. Raw logs and checks are under
`.work/pg19-release/ios-scale254/`. This measures SQL storage, not
device upload latency. WAL figures count bytes generated. The small-run
formula substantially underestimates insert WAL at 200 devices, as
[the larger run shows](../../../docs/handoff/storage-resume-2026-12-13.md#251--ios-capacity-comparison-method).
