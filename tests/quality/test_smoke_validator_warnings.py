"""The release smoke refuses a backend whose log has a hibernate-validator warning.

The pilot report (18 December 2026, H07) showed HV000271 in the server log at every start: `@Valid` sat
on list parameters instead of on their type arguments. The rows were still checked, but the validator says it will
stop cascading from that form, and nobody reads a start log. The smoke already starts the installed backend and
sends every upload type through it, so it reads that log there."""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SMOKE = ROOT / 'tests/smoke/selfhost-release-smoke.sh'
BANNER = ('{"timestamp":"2026-12-19T01:00:00.000Z","service":"backend","severity":"INFO",'
          '"logger":"org.hibernate.validator.internal.util.Version","message":"HV000001: Hibernate Validator 9.1.4.Final"}')
DEPRECATED = ('{"timestamp":"2026-12-19T01:00:01.000Z","service":"backend","severity":"WARN",'
              '"logger":"org.hibernate.validator.internal.metadata.aggregated.CascadingMetaDataBuilder",'
              '"message":"HV000271: Using `@Valid` on a container (java.util.List) is deprecated. You should apply '
              'the annotation on the type argument(s). Affected element: StudyV4Controller#uploadIosBatteryV4"}')
PLAIN = ('2026-12-19T01:00:01,000 WARN [main] org.hibernate.validator.internal.metadata.aggregated.'
         'CascadingMetaDataBuilder - HV000271: Using `@Valid` on a container (java.util.List) is deprecated.')
STARTED = '{"timestamp":"2026-12-19T01:00:02.000Z","service":"backend","severity":"INFO","message":"Started"}'


class SmokeValidatorWarningTests(unittest.TestCase):
    def check(self, *lines):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as folder:
            log = Path(folder, 'backend.log')
            log.write_text('\n'.join(lines) + '\n')
            calls = Path(folder, 'calls')
            docker = Path(folder, 'docker')
            # `docker inspect` answers the start time; `docker logs` must ask for the log since that time.
            docker.write_text('#!/usr/bin/env bash\n'
                              'echo "$*" >>"$CALLS"\n'
                              'case "$1" in\n'
                              '  inspect) echo 2026-12-19T01:00:00.000000000Z ;;\n'
                              '  logs) [[ "$2 $3 $4" == "--since 2026-12-19T01:00:00.000000000Z backend-1" ]] || exit 9\n'
                              '        cat "$LOG" >&2 ;;\n'
                              '  *) exit 8 ;;\n'
                              'esac\n')
            docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
            env = dict(os.environ, PATH=f'{folder}:{os.environ["PATH"]}', LOG=str(log), CALLS=str(calls))
            result = subprocess.run(
                ['bash', '-c', 'source "$1"; require_no_validator_warnings backend-1; echo checked', '_', str(SMOKE)],
                env=env, capture_output=True, text=True, timeout=60)
            return result, calls.read_text()

    def test_a_deprecated_mapping_in_the_backend_log_fails_the_smoke(self):
        for line in (DEPRECATED, PLAIN):
            with self.subTest(line=line[:40]):
                result, calls = self.check(BANNER, line, STARTED)
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertNotIn('checked', result.stdout)
                self.assertIn('HV000271', result.stderr)
                self.assertNotIn('HV000001', result.stderr)
                self.assertIn('self-host release smoke failed: the backend log has a hibernate-validator warning',
                              result.stderr)
                self.assertIn('logs --since', calls)

    def test_a_start_with_only_the_version_banner_passes(self):
        result, _ = self.check(BANNER, STARTED)
        self.assertEqual((0, 'checked\n', ''), (result.returncode, result.stdout, result.stderr))

    def test_the_smoke_reads_the_log_after_the_start_and_after_the_uploads(self):
        text = SMOKE.read_text()
        call = 'require_no_validator_warnings "$(service_container backend)"\n'
        start = text.index('START_WAIT_TIMEOUT_SECONDS=300 ./chronicle up\n')
        first = text.index(call, start)
        uploads = text.index('assert_upload_rows\n', first)
        second = text.index(call, uploads)
        self.assertLess(first, text.index('wait_encrypted_backup "$(service_container db-backup)"', start))
        self.assertLess(second - uploads, 200)
        self.assertEqual(2, text.count(call))


if __name__ == '__main__':
    unittest.main()
