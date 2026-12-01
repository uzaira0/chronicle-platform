"""Fresh dashboard certificates work with the deployment client's strict TLS validation."""
import datetime
import http.server
import importlib.util
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from selfhost_fixture import run_cert_init

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('selfhost_client', ROOT / 'tests/deployment/selfhost-client.py')
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


class ClientTlsTests(unittest.TestCase):
    def test_own_certificate_outside_validity_reports_host_clock_and_preserves_pair(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tls = root / 'tls'
            tls.mkdir()
            def openssl(*args):
                subprocess.run(['openssl', *args], cwd=root, capture_output=True, check=True, timeout=30)
            openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=localhost',
                    '-keyout', 'tls/key.pem', '-out', 'request.pem')
            config = root / 'ca.conf'
            config.write_text('[ca]\ndefault_ca=issuer\n[issuer]\ndatabase=index\nserial=serial\n'
                              'new_certs_dir=.\ndefault_md=sha256\npolicy=policy\n[policy]\ncommonName=supplied\n')
            (root / 'index').touch()
            (root / 'serial').write_text('01\n')
            today = datetime.datetime.now(datetime.timezone.utc)
            for start, end, warning in ((3, 30, True), (-30, -3, True), (-3, 30, False)):
                with self.subTest(start=start, end=end):
                    (root / 'index').write_text('')
                    dates = [(today + datetime.timedelta(days=d)).strftime('%Y%m%d%H%M%SZ') for d in (start, end)]
                    openssl('ca', '-batch', '-selfsign', '-config', str(config), '-keyfile', 'tls/key.pem',
                            '-startdate', dates[0], '-enddate', dates[1], '-in', 'request.pem',
                            '-notext', '-out', 'tls/cert.pem')
                    cert = (tls / 'cert.pem').read_bytes()
                    result = run_cert_init(tls, TLS_MODE='own-tls', DASHBOARD_EXPOSURE='public')
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual(warning, 'check the host clock' in result.stderr.lower())
                    self.assertEqual(cert, (tls / 'cert.pem').read_bytes())

    def verify_before_issuance(self, tls, pattern):
        wrapper = tls.with_name(tls.name + '-commands') / 'openssl'
        binary = shutil.which('openssl')
        wrapper.write_text(f'''#!/bin/sh
if [ "$1" = verify ]; then
    case "${{4##*/}}" in
        {pattern}) shift; exec "{binary}" verify -attime 86400 "$@";;
    esac
fi
exec "{binary}" "$@"
''')
        wrapper.chmod(0o755)
        return wrapper

    def test_clock_rewind_renews_service_pairs_and_preserves_dashboard_trust(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tls = root / 'tls'
            tls.mkdir()
            commands = root / 'tls-commands'
            commands.mkdir()
            postgres_id = commands / 'id'
            postgres_id.write_text('#!/bin/sh\n[ "$2" != postgres ] || { echo 26; exit; }; exec /usr/bin/id "$@"\n')
            postgres_id.chmod(0o755)
            services = dict(POSTGRES_TLS_DIR=root / 'postgres', BACKEND_TLS_DIR=root / 'backend',
                            MONITORING_TLS_DIR=root / 'monitoring', MONITORING_ENABLED='true')
            result = run_cert_init(tls, **services)
            self.assertEqual(0, result.returncode, result.stderr)
            dashboard = {path: path.read_bytes() for path in tls.glob('internal-*')}
            certificates = {path: path.read_bytes() for path in root.glob('*/*.crt') if path.suffix == ".crt" and path not in dashboard}
            self.assertEqual(4, len(certificates))
            wrapper = self.verify_before_issuance(tls, '*.crt|internal-cert.pem')
            result = run_cert_init(tls, **services)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn('check the host clock', result.stderr)
            self.assertTrue(all(path.read_bytes() == value for path, value in dashboard.items()))
            for certificate, original in certificates.items():
                self.assertNotEqual(original, certificate.read_bytes(), certificate)
                subprocess.run(['openssl', 'verify', '-CAfile', certificate, certificate],
                               capture_output=True, check=True, timeout=30)
            wrapper.unlink()
            self.assertEqual(0, run_cert_init(tls, **services).returncode)
            self.assertTrue(all(path.read_bytes() == value for path, value in dashboard.items()))

    def test_dashboard_ca_with_offline_key_preserves_its_incumbent_leaf(self):
        with tempfile.TemporaryDirectory() as folder:
            tls = Path(folder) / 'tls'
            tls.mkdir()
            self.assertEqual(0, run_cert_init(tls).returncode)
            (tls / 'internal-ca.key').rename(Path(folder) / 'offline-key')
            dashboard = {path: path.read_bytes() for path in tls.glob('internal-*')}
            self.verify_before_issuance(tls, 'internal-cert.pem')
            result = run_cert_init(tls)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn('signing is unavailable', result.stderr)
            self.assertTrue(all(path.read_bytes() == value for path, value in dashboard.items()))

    def test_bad_dashboard_ca_without_matching_leaf_leaves_service_pairs_in_place(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tls = root / 'tls'
            tls.mkdir()
            backend = root / 'backend'
            self.assertEqual(0, run_cert_init(tls, BACKEND_TLS_DIR=backend).returncode)
            before = {path: path.read_bytes() for path in (*tls.glob('internal-*'), *backend.glob('backend.*'))}
            self.verify_before_issuance(tls, '*.crt|internal-cert.pem')
            result = run_cert_init(tls, BACKEND_TLS_DIR=backend, INTERNAL_BIND='192.0.2.8')
            self.assertNotEqual(0, result.returncode)
            self.assertIn('dashboard CA validity', result.stderr)
            self.assertTrue(all(path.read_bytes() == value for path, value in before.items()))

    def test_fresh_dashboard_chain_passes_strict_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            tls = Path(folder) / 'tls'
            tls.mkdir()
            result = run_cert_init(tls, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)
            older_default = ssl.create_default_context(cafile=tls / 'internal-ca.crt')
            older_default.verify_flags &= ~ssl.VERIFY_X509_STRICT
            with patch.object(client.ssl, 'create_default_context', return_value=older_default):
                context = client.tls_context(tls / 'internal-ca.crt')
            self.assertTrue(context.verify_flags & ssl.VERIFY_X509_STRICT)
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), http.server.BaseHTTPRequestHandler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(tls / 'internal-cert.pem', tls / 'internal-key.pem')
            server.socket = server_context.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            import socket
            with socket.create_connection(server.server_address) as connection:
                with context.wrap_socket(connection, server_hostname='localhost') as secured:
                    self.assertIsNotNone(secured.getpeercert())
                    secured.sendall(b'HEAD / HTTP/1.0\r\nHost: localhost\r\n\r\n')
                    self.assertIn(b'501', secured.recv(4096))
