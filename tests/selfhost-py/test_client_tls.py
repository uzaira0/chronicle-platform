"""Fresh dashboard certificates work with the deployment client's strict TLS validation."""
import datetime
import http.server
import importlib.util
import os
from pathlib import Path
import shutil
import socket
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
                    self.assertEqual(warning, "Check this computer's clock and the certificate dates" in result.stderr,
                                     result.stderr)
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
            dashboard = {path: path.read_bytes() for path in (*tls.glob('internal-*'), *tls.glob('dashboard-*'))}
            certificates = {path: path.read_bytes() for path in root.glob('*/*.crt') if path.suffix == ".crt" and path not in dashboard}
            self.assertEqual(4, len(certificates))
            wrapper = self.verify_before_issuance(tls, '*.crt|internal-cert.pem|dashboard-cert.pem')
            result = run_cert_init(tls, **services)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("Check this computer's clock", result.stderr)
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
            (tls / 'dashboard-ca.key').rename(Path(folder) / 'offline-key')
            dashboard = {path: path.read_bytes() for path in (*tls.glob('internal-*'), *tls.glob('dashboard-*'))}
            self.verify_before_issuance(tls, 'dashboard-cert.pem')
            result = run_cert_init(tls)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn('▲ Chronicle kept the current dashboard certificate.', result.stderr)
            self.assertIn('the signing key before trying to renew the certificate', result.stderr)
            self.assertTrue(all(path.read_bytes() == value for path, value in dashboard.items()))

    def test_bad_dashboard_ca_without_matching_leaf_leaves_service_pairs_in_place(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tls = root / 'tls'
            tls.mkdir()
            backend = root / 'backend'
            self.assertEqual(0, run_cert_init(tls, BACKEND_TLS_DIR=backend).returncode)
            before = {path: path.read_bytes() for path in (*tls.glob('internal-*'), *tls.glob('dashboard-*'), *backend.glob('backend.*'))}
            self.verify_before_issuance(tls, '*.crt|internal-cert.pem|dashboard-cert.pem')
            result = run_cert_init(tls, BACKEND_TLS_DIR=backend, INTERNAL_BIND='192.0.2.8')
            self.assertNotEqual(0, result.returncode)
            self.assertIn("Check this computer's clock, the certificate authority dates, and the signing key.",
                          result.stderr)
            self.assertTrue(all(path.read_bytes() == value for path, value in before.items()))

    def test_fresh_dashboard_chain_passes_strict_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            tls = Path(folder) / 'tls'
            tls.mkdir()
            result = run_cert_init(tls, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)
            older_default = ssl.create_default_context(cafile=tls / 'dashboard-ca.crt')
            older_default.verify_flags &= ~ssl.VERIFY_X509_STRICT
            with patch.object(client.ssl, 'create_default_context', return_value=older_default):
                context = client.tls_context(tls / 'dashboard-ca.crt')
            self.assertTrue(context.verify_flags & ssl.VERIFY_X509_STRICT)
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), http.server.BaseHTTPRequestHandler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(tls / 'dashboard-cert.pem', tls / 'dashboard-key.pem')
            server.socket = server_context.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with socket.create_connection(server.server_address) as connection:
                with context.wrap_socket(connection, server_hostname='localhost') as secured:
                    self.assertIsNotNone(secured.getpeercert())
                    secured.sendall(b'HEAD / HTTP/1.0\r\nHost: localhost\r\n\r\n')
                    self.assertIn(b'501', secured.recv(4096))


def openssl(*args):
    return subprocess.run(['openssl', *args], capture_output=True, text=True, check=True, timeout=60)


def sign_leaf(ca, ca_key, san, out):
    """A leaf for `san` signed with `ca_key`, as anyone holding that key could make; returns (certificate, key)."""
    key, request, extensions, certificate = (out.with_name(out.name + suffix) for suffix in ('.key', '.csr', '.ext', '.pem'))
    openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-keyout', key, '-subj', '/CN=chronicle-dashboard', '-out', request)
    extensions.write_text(f'subjectAltName={san}\nbasicConstraints=critical,CA:FALSE\n'
                          'keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n'
                          'subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n')
    openssl('x509', '-req', '-in', request, '-CA', ca, '-CAkey', ca_key, '-set_serial', '0x' + os.urandom(8).hex(),
            '-days', '90', '-sha256', '-extfile', extensions, '-out', certificate)
    return certificate, key


def layout_through_2026_12_3(tls):
    """One unconstrained CA and one leaf that served both the dashboard and the pool listener."""
    openssl('req', '-x509', '-newkey', 'rsa:2048', '-sha256', '-days', '3650', '-nodes',
            '-keyout', tls / 'internal-ca.key', '-out', tls / 'internal-ca.crt', '-subj', '/CN=Chronicle dashboard CA',
            '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'subjectKeyIdentifier=hash',
            '-addext', 'keyUsage=critical,keyCertSign,cRLSign')
    certificate, key = sign_leaf(tls / 'internal-ca.crt', tls / 'internal-ca.key',
                                 'DNS:localhost,DNS:web,IP:127.0.0.1,IP:::1', tls.parent / 'legacy-leaf')
    shutil.copy(certificate, tls / 'internal-cert.pem')
    shutil.copy(key, tls / 'internal-key.pem')


class DashboardCaNameConstraintTests(unittest.TestCase):
    """Researchers trust tls/dashboard-ca.crt in a browser; it must not be able to vouch for any other site,
    and the load balancer's tls/internal-ca.crt must not change under it."""

    def handshake(self, ca, certificate, key, hostname):
        """Serve the pair on loopback and connect with the deployment client's strict context for `hostname`."""
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(certificate, key)
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)

        def accept():
            connection, _ = listener.accept()
            with connection:
                try:
                    with server_context.wrap_socket(connection, server_side=True):
                        pass
                except (ssl.SSLError, OSError):
                    pass
        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        try:
            with socket.create_connection(listener.getsockname(), timeout=10) as connection:
                with client.tls_context(ca).wrap_socket(connection, server_hostname=hostname) as secured:
                    return secured.getpeercert()
        finally:
            thread.join(timeout=10)

    def test_dashboard_ca_permits_only_the_dashboard_names(self):
        with tempfile.TemporaryDirectory() as folder:
            tls = Path(folder) / 'tls'
            tls.mkdir()
            result = run_cert_init(tls)
            self.assertEqual(0, result.returncode, result.stderr)
            ca = tls / 'dashboard-ca.crt'
            text = openssl('x509', '-noout', '-text', '-in', ca).stdout
            self.assertIn('X509v3 Name Constraints: critical', text)
            self.assertIn('CA:TRUE, pathlen:0', text)
            pair = (tls / 'dashboard-cert.pem', tls / 'dashboard-key.pem')
            self.assertIsNotNone(self.handshake(ca, *pair, 'localhost'))
            self.assertIsNotNone(self.handshake(ca, *pair, '127.0.0.1'))
            for name, san in (('example.com', 'DNS:example.com'), ('web', 'DNS:web'), ('192.0.2.1', 'IP:192.0.2.1')):
                with self.subTest(name=name):
                    outside = sign_leaf(ca, tls / 'dashboard-ca.key', san, Path(folder) / 'outside')
                    with self.assertRaises(ssl.SSLCertVerificationError) as refused:
                        self.handshake(ca, *outside, name)
                    self.assertIn('subtree', refused.exception.verify_message)

    def test_behind_proxy_upgrade_keeps_the_load_balancer_ca_and_adds_a_dashboard_ca(self):
        with tempfile.TemporaryDirectory() as folder:
            tls = Path(folder) / 'tls'
            tls.mkdir()
            layout_through_2026_12_3(tls)
            balancer = ('internal-ca.crt', 'internal-ca.key')
            before = {name: (tls / name).read_bytes() for name in balancer}
            leaf = (tls / 'internal-cert.pem').read_bytes()
            result = run_cert_init(tls, TLS_MODE='behind-proxy', POOL_LISTENER_TLS='true')
            self.assertEqual(0, result.returncode, result.stderr)
            # The CA the load balancer trusts is kept, and warned about for its RSA-2048 key; the RSA-2048
            # leaf it signed is reissued as P-384 under it, so the load balancer needs no change.
            self.assertEqual(before, {name: (tls / name).read_bytes() for name in balancer})
            self.assertIn('internal-ca.crt uses a key below RSA-3072/P-384', result.stderr)
            self.assertNotEqual(leaf, (tls / 'internal-cert.pem').read_bytes())
            self.assertIn('ASN1 OID: secp384r1', openssl('x509', '-noout', '-text', '-in', tls / 'internal-cert.pem').stdout)
            self.assertIn('X509v3 Name Constraints: critical',
                          openssl('x509', '-noout', '-text', '-in', tls / 'dashboard-ca.crt').stdout)
            dashboard = (tls / 'dashboard-cert.pem', tls / 'dashboard-key.pem')
            self.assertIsNotNone(self.handshake(tls / 'dashboard-ca.crt', *dashboard, 'localhost'))
            with self.assertRaises(ssl.SSLCertVerificationError):
                self.handshake(tls / 'internal-ca.crt', *dashboard, 'localhost')
            # The load balancer's check (topology HAProxy: verify required ca-file internal-ca.crt verifyhost localhost).
            pool = (tls / 'internal-cert.pem', tls / 'internal-key.pem')
            self.assertIsNotNone(self.handshake(tls / 'internal-ca.crt', *pool, 'localhost'))

    def test_dashboard_name_change_replaces_only_the_dashboard_ca(self):
        for settings in (dict(TLS_MODE='behind-proxy', POOL_LISTENER_TLS='true'), dict(TLS_MODE='local-https')):
            with self.subTest(**settings), tempfile.TemporaryDirectory() as folder:
                tls = Path(folder) / 'tls'
                tls.mkdir()
                self.assertEqual(0, run_cert_init(tls, **settings).returncode)
                pool_ca, dashboard_ca = (tls / 'internal-ca.crt').read_bytes(), (tls / 'dashboard-ca.crt').read_bytes()
                result = run_cert_init(tls, INTERNAL_CERT_SANS='DNS:dashboard.mgmt.example.org', **settings)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(pool_ca, (tls / 'internal-ca.crt').read_bytes())
                self.assertNotEqual(dashboard_ca, (tls / 'dashboard-ca.crt').read_bytes())
                self.assertEqual(dashboard_ca, (tls / 'dashboard-ca.crt.replaced').read_bytes())
                pair = (tls / 'dashboard-cert.pem', tls / 'dashboard-key.pem')
                self.assertIsNotNone(self.handshake(tls / 'dashboard-ca.crt', *pair, 'dashboard.mgmt.example.org'))
                with self.assertRaises(ssl.SSLCertVerificationError):
                    self.handshake(tls / 'dashboard-ca.crt.replaced', *pair, 'localhost')
