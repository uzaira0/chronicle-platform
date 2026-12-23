import os
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = ('DASHBOARD_BASE_URL', 'INTERNAL_BIND', 'INTERNAL_PORT', 'INTERNAL_HEALTH_URL', 'DOMAIN')


def probe(script, *args, **settings):
    """Source probe.sh (functions and settings only) and run script the way collect() does."""
    environment = {key: value for key, value in os.environ.items() if key not in SETTINGS}
    environment.update(settings, POSTGRES_PASSWORD='fixture', PYTHONPATH=str(ROOT / 'selfhost'),
                       PROBE_SCRIPT=str(ROOT / 'selfhost/monitoring/probe.sh'))
    return subprocess.run(['bash', '-c', 'source "$PROBE_SCRIPT"\n' + script, 'probe', *args],
                          env=environment, capture_output=True, text=True, check=True, timeout=120).stdout


class ProbeTests(unittest.TestCase):
    def test_metrics_cache_owner_matches_the_read_only_probe_after_restart(self):
        import yaml

        services = yaml.safe_load((ROOT / 'selfhost/overlays/monitoring.yml').read_text())['services']
        probe_service = services['operational-probe']
        metrics = services['victoriametrics']
        # VictoriaMetrics restores private cache directories with mode 0700. A group grant
        # alone cannot let the probe count those bytes, including after an in-place upgrade.
        self.assertEqual(probe_service['user'].split(':')[0], metrics['user'].split(':')[0])
        self.assertIn('vm_data:/observability-data/metrics:ro', probe_service['volumes'])
        self.assertFalse(probe_service.get('cap_add'))
        self.assertFalse(metrics.get('cap_add'))
        self.assertNotIn('monitoring_secrets', ' '.join(map(str, probe_service['volumes'])))
        renderer = (ROOT / 'selfhost/monitoring/render-config.sh').read_text()
        self.assertIn(f'chown -R "{metrics["user"]}" /vmdata', renderer)
        self.assertIn(f'chown "{metrics["user"]}" /monitoring-secrets /monitoring-secrets/metrics-password', renderer)

    def test_partial_storage_totals_are_not_reported_as_usage(self):
        stub = """
du() { printf '1234\\t%s\\n' "$2"; return "$DU_STATUS"; }
dir_bytes /observability-data/metrics
"""
        self.assertEqual(probe(stub, DU_STATUS='0'), '1234')
        self.assertEqual(probe(stub, DU_STATUS='1'), '')

    def test_database_probe_queries_flyway_only_when_present(self):
        stubs = '''
pg_isready() { return 0; }
psql() {
  case "$*" in
    *pg_database_size*to_regclass*public.flyway_schema_history*) printf '100|2|100|5|3|2|%s' "$HAS_FLYWAY" ;;
    *pg_database_size*) printf '100|2|100|5|3|2' ;;
    *"FROM "*flyway_schema_history*) printf 17 ;;
    *) printf unexpected ;;
  esac
}
# Stop after database collection, before any network or metrics file access.
python3() { :; }
share_public_trust() { printf '%s|%s|%s|%s' "$db_up" "$rollbacks" "$deadlocks" "$flyway"; exit 0; }
collect
'''
        for present, expected in (('f', ''), ('t', '17')):
            with self.subTest(present=present):
                self.assertEqual(probe(stubs, HAS_FLYWAY=present, ENABLE_ENCRYPTION='false'), '1|3|2|' + expected)

    def test_kernel_clock_samples(self):
        stubs = '''
fixture=("$@")
python3() {
  local code
  code="$(cat)"
  command python3 - "${fixture[@]}" <<PY_TEST
import ctypes
import sys
from types import SimpleNamespace

def adjtimex(pointer):
    sample = pointer._obj
    assert sample.modes == 0
    sample.offset, sample.maxerror, sample.status = map(int, sys.argv[2:])
    return int(sys.argv[1])

ctypes.CDLL = lambda *_: SimpleNamespace(adjtimex=adjtimex)
$code
PY_TEST
}
host_clock
'''
        for sample, expected in (
            (('0', '-50000', '125000', '8192'), '-5e-05 0.125'),
            (('5', '1000000', '16000000', '0'), '1.0 16.0'),
            (('-1', '0', '0', '0'), ''),
        ):
            with self.subTest(state=sample[0]):
                status = {'0': '1', '5': '0', '-1': '-1'}[sample[0]]
                self.assertEqual(probe(stubs, *sample).strip(), ' '.join(filter(None, (status, expected))))

    def test_served_certificates_require_trust_identity_and_convert_expiry(self):
        stubs = '''
DOMAIN=configured
timeout() { shift; "$@"; }
openssl() {
  if [[ "$1" == s_client ]]; then
    shift
    [[ "$*" == "$EXPECTED_CONNECT" ]] || return 1
    printf 'served\\n'
  else
    read -r certificate
    [[ "$certificate" == served ]] || return 1
    printf 'notAfter=PUBLIC_EXPIRY\\n'
  fi
}
date() {
  case "$2" in
    PUBLIC_EXPIRY) printf 1900000000 ;;
    *) return 1 ;;
  esac
}
'''
        for url, connect in (
            ("https://host.test/path?q=1#fragment", "host.test:443 -servername host.test"),
            ("https://host.test:8443/study", "host.test:8443 -servername host.test"),
            ("https://192.168.0.1", "192.168.0.1:443 -noservername"),
            ("https://[fd00::1]", "[fd00::1]:443 -noservername"),
            ("https://[fd00::1]:8443", "[fd00::1]:8443 -noservername"),
        ):
            with self.subTest(url=url):
                script = stubs + 'EXPECTED_CONNECT="$2"; printf %s "$(public_tls_expiry "$1")"'
                self.assertEqual(probe(script, url, "-verify_return_error -connect " + connect + (" -verify_ip " if " -noservername" in connect else " -verify_hostname ") + ("fd00::1" if "fd00" in url else "192.168.0.1" if "192.168" in url else "host.test")),
                                 "1900000000")
        # No certificate measured prints nothing, so the sample is dropped rather than read as expiry 0.
        for command, expected in (("certificate_expiry </dev/null", ""),
                                  ("public_tls_expiry http://host.test", ""),
                                  ("DOMAIN=unknown; public_tls_expiry https://host.test", "")):
            with self.subTest(command=command):
                self.assertEqual(probe(stubs + f'printf %s "$({command})"'), expected)
        expected = '-verify_return_error -connect web:8081 -servername management.example.org -verify_hostname management.example.org -partial_chain -CAfile retained.crt'
        script = stubs + 'EXPECTED_CONNECT="$1"; printf %s "$(public_tls_expiry https://management.example.org:8443 retained.crt web:8081)"'
        self.assertEqual(probe(script, expected), '1900000000')

    def test_the_public_certificate_is_read_through_the_egress_proxy(self):
        """public-probe has no route out: openssl goes through egress-proxy like curl (CI-N2)."""
        stubs = '''
DOMAIN=configured
timeout() { shift; "$@"; }
openssl() { [[ "$1" == s_client ]] && { printf '%s\\n' "$*" >>"$ARGUMENTS_FILE"; return 1; }; }
'''
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        arguments = Path(folder.name) / 'arguments'
        for settings, expected in (({'PUBLIC_TLS_PROXY': 'egress-proxy:3128'},
                                    '-connect host.test:443 -proxy egress-proxy:3128 -servername host.test'),
                                   ({}, '-connect host.test:443 -servername host.test')):
            with self.subTest(settings=settings):
                environment = {key: value for key, value in os.environ.items() if key not in SETTINGS}
                environment.update(settings, POSTGRES_PASSWORD='fixture', PYTHONPATH=str(ROOT / 'selfhost'),
                                   PROBE_SCRIPT=str(ROOT / 'selfhost/monitoring/probe.sh'), ARGUMENTS_FILE=str(arguments))
                arguments.write_text('')
                subprocess.run(['bash', '-c', 'source "$PROBE_SCRIPT"\n' + stubs + 'public_tls_expiry https://host.test'],
                               env=environment, capture_output=True, text=True, check=True, timeout=60)
                self.assertIn(expected, arguments.read_text())
        # The internal check names its own target and never uses the proxy.
        environment = {key: value for key, value in os.environ.items() if key not in SETTINGS}
        environment.update(POSTGRES_PASSWORD='fixture', PUBLIC_TLS_PROXY='egress-proxy:3128', PYTHONPATH=str(ROOT / 'selfhost'),
                           PROBE_SCRIPT=str(ROOT / 'selfhost/monitoring/probe.sh'), ARGUMENTS_FILE=str(arguments))
        arguments.write_text('')
        subprocess.run(['bash', '-c', 'source "$PROBE_SCRIPT"\n' + stubs + 'public_tls_expiry https://m.test:8443 ca.crt web:8081'],
                       env=environment, capture_output=True, text=True, check=True, timeout=60)
        self.assertIn('-connect web:8081', arguments.read_text())
        self.assertNotIn('-proxy', arguments.read_text())

    def test_management_probe_keeps_configured_identity_and_maps_container_port(self):
        script = 'printf "%s\\n%s" "$INTERNAL_HEALTH_URL" "$INTERNAL_CONNECT"'
        for settings, expected in (({'DASHBOARD_BASE_URL': 'https://management.example.org:8443'},
                                    'https://management.example.org:8443/health\nmanagement.example.org:8443:web:8081'),
                                   ({'INTERNAL_BIND': 'fd42::1', 'INTERNAL_PORT': '8443'},
                                    'https://[fd42::1]:8443/health\n[fd42::1]:8443:web:8081')):
            self.assertEqual(probe(script, **settings), expected)
