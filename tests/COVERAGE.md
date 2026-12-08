# Coverage map

Line coverage is measured for the server and Android JVM sources (JaCoCo in the `jvm-smoke` and
`android-unit` jobs), the web application (lcov in `web`) and selfhost Python (coverage.py in
`selfhost-python`). The areas below
produce no line coverage, so each one is listed with the suite that executes it.

| Blind area | Executed by | Gate |
|---|---|---|
| Flyway migrations (`chronicle-server/src/main/resources/db/migration`) | `FlywayMigrationCorpusTest`, `tests/security/migration-safety.sh`, `scripts/check-migrations-safe.sh` | `jvm-smoke`, `migration-safety` |
| Row-level security policies | `chronicle-server/src/test/resources/pgtap/rls_matrix.sql` via `PgTapSuiteTest`; `tests/security/run-rls-guardrails.sh` | `jvm-smoke`, `security-layers` |
| SQL functions and triggers | `chronicle-server/src/test/resources/pgtap/*.sql` via `PgTapSuiteTest` | `jvm-smoke` |
| `selfhost/restore.sh` | `tests/security/selfhost-restore-failclosed.sh`, `selfhost-restore-orchestration.sh`, `tests/selfhost-py/test_restore.py` | `security-layers` (deploy) |
| `selfhost/restore-*.sql` templates | `tests/selfhost-py/test_restore_schemas.py` | `security-layers` (deploy) |
| `selfhost/Caddyfile.split*` | `tests/security/selfhost-combination-matrix.sh` | `security-layers` (deploy) |

`diff-coverage` (fast group) requires 80% of changed executable lines covered in the four reports
the group produces: `chronicle-server` (JaCoCo from `jvm-smoke`), `chronicle-web`
(lcov from `web`), `chronicle` (Android JaCoCo from `android-unit`) and the root's selfhost Python
(coverage.py from `selfhost-python`). Changed lines in other repositories, Python outside `selfhost/`
and Bash everywhere, are not measured; the suites in the table above execute them.
