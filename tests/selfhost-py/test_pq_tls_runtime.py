"""Runtime proof: every TLS hop the self-host bundle runs negotiates an ML-KEM hybrid key exchange.

Runs the release images built from this checkout (egress_stack.images): web (Caddy) with each mode's
Caddyfile, PostgreSQL with the command the shipped compose file renders, and the backend image's JVM.
OpenSSL 3.5 in the PostgreSQL image is the probing client; it prints the negotiated group.

- Every listener speaks TLS 1.3 only and picks X25519MLKEM768, or the ML-KEM-1024 hybrid
  SecP384r1MLKEM1024 when that is all the client offers. The listeners that phones, browsers and
  load balancers reach keep X25519 for clients without a hybrid (selfhost/docs/POST-QUANTUM-CRYPTO.md).
- The hops whose two ends both ship in the bundle refuse classical key exchange: PostgreSQL refuses
  a client offering only X25519, and web's transport to the backend offers nothing but hybrids.
- The backend's JVM (JDK 25.0.5) negotiates X25519MLKEM768 as a TLS server, Jetty using the JVM's
  default groups, and as a pgjdbc client. It has no other hybrid, and as a server it answers a
  client that also offers an X25519 key share with X25519, which is why web offers it hybrids only.
- Grafana (monitoring overlay), which researchers' browsers reach directly, is TLS 1.3 only with
  Go's default groups, X25519MLKEM768 first.
"""
from pathlib import Path
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
import uuid

import egress_stack
from test_egress_runtime import docker_available

ROOT = Path(__file__).resolve().parents[2]
PROBES = Path(__file__).resolve().parent / 'pq_tls'
# OpenSSL's -brief output names a KEM group ("Negotiated TLS1.3 group: X25519MLKEM768") and an
# ECDHE one by its temporary key ("Peer Temp Key: X25519, 253 bits", "Peer Temp Key: ECDH, prime256v1, 256 bits").
GROUP = re.compile(r'Negotiated TLS1\.3 group: (\S+)|Peer Temp Key: (?:ECDH, )?([A-Za-z0-9-]+),')
CURVE_NAMES = {'prime256v1': 'P-256', 'secp384r1': 'P-384', 'secp521r1': 'P-521'}
HYBRIDS = ('X25519MLKEM768', 'SecP384r1MLKEM1024', 'SecP256r1MLKEM768')
# What current browsers and Android send: key shares for X25519MLKEM768 and X25519, then the NIST curves.
BROWSER_OFFER = '*X25519MLKEM768:*X25519:P-256:P-384'

# P-384 throughout, as cert-init generates; one leaf names every service the probes reach.
CERTIFICATES = r'''set -eu
cd /work
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -sha384 -nodes -subj /CN=fixture-ca -days 2 \
  -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
  -keyout ca.key -out ca.pem 2>/dev/null
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-384 -sha384 -nodes -subj /CN=web -keyout key.pem -out leaf.csr 2>/dev/null
printf '%s\n' 'subjectAltName=DNS:web,DNS:backend,DNS:postgres,DNS:grafana,DNS:localhost,IP:127.0.0.1,IP:10.0.0.9' \
  'extendedKeyUsage=serverAuth' 'keyUsage=critical,digitalSignature' \
  'subjectKeyIdentifier=hash' 'authorityKeyIdentifier=keyid,issuer' > leaf.ext
openssl x509 -req -in leaf.csr -CA ca.pem -CAkey ca.key -CAcreateserial -sha384 -days 2 -extfile leaf.ext -out leaf.pem 2>/dev/null
cat leaf.pem ca.pem > cert.pem
for name in internal dashboard; do cp cert.pem "$name-cert.pem"; cp key.pem "$name-key.pem"; done
openssl pkcs12 -export -in leaf.pem -inkey key.pem -name rhizomessl -passout pass: -out backend.p12
chmod 0644 ./*
'''


def backend_builder_image():
    """The digest-pinned JDK that compiles the backend (docker/Dockerfile.backend)."""
    match = re.search(r'^FROM (?:--platform=\S+ )?(eclipse-temurin:\S+@sha256:[0-9a-f]{64}) AS builder$',
                      (ROOT / 'docker/Dockerfile.backend').read_text(), re.M)
    return match.group(1)


@unittest.skipUnless(docker_available(), 'Docker is not available')
class PostQuantumTlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = egress_stack.images(ROOT, only=('caddy', 'postgres', 'backend', 'grafana'))
        cls.name = 'chronicle-pqtls-' + uuid.uuid4().hex[:10]
        cls.work = ROOT / 'build/operator-test-runs/pq-tls' / cls.name
        cls.work.mkdir(parents=True)
        (cls.work / 'make.sh').write_text(CERTIFICATES)
        for probe in PROBES.glob('*.java'):
            shutil.copy(probe, cls.work)
        subnet = subprocess.run([sys.executable, str(ROOT / 'selfhost/network-subnet.py'), 'select', '10.251.12.0/24', cls.name],
                                check=True, capture_output=True, text=True, timeout=60).stdout.strip()
        cls.docker('network', 'create', '--internal', '--subnet', subnet, cls.name)
        user = f'{os.getuid()}:{os.getgid()}'
        cls.docker('run', '--rm', '--network', 'none', '--user', user, '-v', f'{cls.work}:/work',
                   '--entrypoint', 'bash', cls.images['POSTGRES_IMAGE'], '/work/make.sh')
        cls.docker('run', '--rm', '--network', 'none', '--user', user, '-v', f'{cls.work}:/work', '-w', '/work',
                   backend_builder_image(), 'javac', '--release', '25', 'PgTlsProbe.java', 'JsseServerProbe.java')

    @classmethod
    def tearDownClass(cls):
        names = [cls.name + suffix for suffix in ('-caddy', '-backend', '-postgres', '-grafana')]
        subprocess.run(['docker', 'rm', '-fv', *names], capture_output=True, timeout=60)
        subprocess.run(['docker', 'network', 'rm', cls.name], capture_output=True, timeout=60)
        shutil.rmtree(cls.work, ignore_errors=True)

    @staticmethod
    def docker(*arguments, check=True, timeout=300):
        return subprocess.run(['docker', *arguments], capture_output=True, text=True, timeout=timeout, check=check)

    # SNI the probes send: the own-TLS site matches DOMAIN; the local-HTTPS site is an IP, which
    # clients do not send as SNI (RFC 6066), so that mode probes with none.
    servername = ('-servername', 'chronicle.example.org')

    def handshake(self, host, port, *options, starttls=None):
        """(negotiated group or None, s_client output) for one handshake from the PostgreSQL image's OpenSSL."""
        if '-groups' not in options:
            options = (*options, '-groups', BROWSER_OFFER)
        command = ['openssl', 's_client', '-connect', f'{host}:{port}', *self.servername, '-brief', *options]
        if starttls:
            command += ['-starttls', starttls]
        result = self.docker('run', '--rm', '--network', self.name, '-v', f'{self.work}:/work:ro', '--entrypoint', 'bash',
                             self.images['POSTGRES_IMAGE'], '-c', ' '.join(command) + ' </dev/null 2>&1', check=False)
        match = GROUP.search(result.stdout)
        if not match:
            return None, result.stdout
        return match.group(1) or CURVE_NAMES.get(match.group(2), match.group(2)), result.stdout

    def wait_for(self, host, port, *options, **kwargs):
        for _ in range(60):
            group, output = self.handshake(host, port, '-tls1_3', *options, **kwargs)
            if group:
                return
            time.sleep(1)
        logs = self.docker('logs', f'{self.name}-{host}', check=False)
        self.fail(f'{host}:{port} never completed a TLS 1.3 handshake:\n{output[-2000:]}\n'
                  f'{host} log:\n{(logs.stdout + logs.stderr)[-2000:]}')

    def assert_edge_policy(self, port, host='web'):
        """A listener phones, browsers or a load balancer reach: hybrids first, X25519 as fallback, TLS 1.3 only."""
        self.wait_for(host, port)
        self.assertEqual('X25519MLKEM768', self.handshake(host, port, '-tls1_3')[0])
        for group in HYBRIDS:
            with self.subTest(host=host, port=port, group=group):
                self.assertEqual(group, self.handshake(host, port, '-tls1_3', '-groups', group)[0])
        self.assertEqual('X25519', self.handshake(host, port, '-tls1_3', '-groups', 'X25519')[0])
        group, output = self.handshake(host, port, '-tls1_2')
        self.assertIsNone(group)
        self.assertNotRegex(output, r'Protocol version: TLSv1\.2')

    def start_caddy(self, mode, caddyfile, **settings):
        import test_egress
        environment = test_egress.render(mode)['services']['web']['environment']
        environment.update(settings)
        self.docker('rm', '-fv', self.name + '-caddy', check=False)
        self.docker('run', '-d', '--name', self.name + '-caddy', '--network', self.name, '--network-alias', 'web',
                    '--read-only', '--tmpfs', '/data:mode=1777', '--tmpfs', '/config:mode=1777', '--tmpfs', '/tmp:mode=1777',
                    *[part for key, value in environment.items() for part in ('-e', f'{key}={value}')],
                    '-v', f'{ROOT / "selfhost" / caddyfile}:/etc/caddy/Caddyfile:ro',
                    '-v', f'{ROOT / "selfhost/caddy/snippets.caddy"}:/etc/caddy/snippets.caddy:ro',
                    '-v', f'{self.work}:/etc/caddy/certs:ro',
                    '-v', f'{self.work / "ca.pem"}:/etc/caddy/backend-tls/backend.crt:ro', self.images['CADDY_IMAGE'])

    def test_web_listeners_in_every_mode(self):
        for mode, caddyfile, ports, servername, settings in (
                ('overlays/mode-behind-proxy-internal.yml', 'Caddyfile.split', (8080, 8081), self.servername,
                 {'POOL_LISTENER_TLS': 'true'}),
                ('overlays/mode-own-tls-internal.yml', 'Caddyfile.split.tls', (443, 8081), self.servername, {}),
                ('overlays/mode-local-https.yml', 'Caddyfile.split.local', (443, 8081), ('-noservername',),
                 {'DOMAIN': '10.0.0.9'})):
            with self.subTest(mode=mode):
                self.servername = servername
                self.start_caddy(mode, caddyfile, **settings)
                for port in ports:
                    self.assert_edge_policy(port)

    def test_pool_listener_accepts_tls12_only_when_the_operator_sets_it(self):
        self.start_caddy('overlays/mode-behind-proxy-internal.yml', 'Caddyfile.split',
                         POOL_LISTENER_TLS='true', POOL_LISTENER_MIN_TLS='tls1.2')
        self.wait_for('web', 8080)
        self.assertEqual('X25519MLKEM768', self.handshake('web', 8080, '-tls1_3')[0])
        self.assertRegex(self.handshake('web', 8080, '-tls1_2')[1], r'Protocol version: TLSv1\.2')
        # The dashboard listener stays TLS 1.3 only.
        self.assertNotRegex(self.handshake('web', 8081, '-tls1_2')[1], r'Protocol version: TLSv1\.2')

    def backend_impostor(self, groups):
        """An OpenSSL server as `backend:8443` with web's backend certificate, accepting only these groups."""
        self.docker('rm', '-fv', self.name + '-backend', check=False)
        self.docker('run', '-d', '--name', self.name + '-backend', '--network', self.name, '--network-alias', 'backend',
                    '-v', f'{self.work}:/work:ro', '--entrypoint', 'openssl', self.images['POSTGRES_IMAGE'],
                    's_server', '-accept', '8443', '-cert', '/work/leaf.pem', '-key', '/work/key.pem', '-tls1_3',
                    '-groups', groups, '-www')
        self.wait_for('backend', 8443, '-groups', groups)

    def proxied_status(self):
        """HTTP status of a mobile API request that web forwards to the backend."""
        return self.docker('run', '--rm', '--network', self.name, '--entrypoint', 'curl', self.images['POSTGRES_IMAGE'],
                           '-sk', '-o', '/dev/null', '-w', '%{http_code}', 'https://web:8080/chronicle/v3/health-probe',
                           check=False).stdout.strip()

    def test_web_reaches_the_backend_only_over_a_hybrid(self):
        self.start_caddy('overlays/mode-behind-proxy-internal.yml', 'Caddyfile.split', POOL_LISTENER_TLS='true')
        self.wait_for('web', 8080)
        self.backend_impostor('X25519MLKEM768')
        self.assertEqual('200', self.proxied_status())
        self.backend_impostor('SecP384r1MLKEM1024')
        self.assertEqual('200', self.proxied_status())
        self.backend_impostor('X25519:P-256:P-384')
        self.assertEqual('502', self.proxied_status())

    def test_backend_jvm_negotiates_the_hybrid_as_server(self):
        self.docker('rm', '-fv', self.name + '-backend', check=False)
        self.docker('run', '-d', '--name', self.name + '-backend', '--network', self.name, '--network-alias', 'backend',
                    '-v', f'{self.work}:/work:ro', '--entrypoint', 'java', self.images['BACKEND_IMAGE'],
                    '-cp', '/work', 'JsseServerProbe', '/work/backend.p12', '8443')
        self.wait_for('backend', 8443)
        # What web's transport offers (snippets.caddy chronicle_backend), and the hybrid alone.
        for offered in ('X25519MLKEM768:SecP384r1MLKEM1024', 'X25519MLKEM768'):
            with self.subTest(offered=offered):
                self.assertEqual('X25519MLKEM768', self.handshake('backend', 8443, '-tls1_3', '-groups', offered)[0])

    def test_grafana_serves_tls13_with_the_hybrid_first(self):
        import test_egress
        environment = test_egress.render('overlays/mode-behind-proxy-internal.yml', 'overlays/monitoring.yml')['services']['grafana']['environment']
        server = {key: value for key, value in environment.items() if key.startswith('GF_SERVER_')}
        self.assertEqual('TLS1.3', server.get('GF_SERVER_MIN_TLS_VERSION'))
        self.docker('rm', '-fv', self.name + '-grafana', check=False)
        self.docker('run', '-d', '--name', self.name + '-grafana', '--network', self.name, '--network-alias', 'grafana',
                    *[part for key, value in server.items() for part in ('-e', f'{key}={value}')],
                    '-v', f'{self.work / "cert.pem"}:/etc/grafana/tls/monitoring.crt:ro',
                    '-v', f'{self.work / "key.pem"}:/etc/grafana/tls/monitoring.key:ro', self.images['GRAFANA_IMAGE'])
        self.servername = ('-servername', 'grafana')
        self.assert_edge_policy(3000, host='grafana')

    def test_postgres_refuses_classical_key_exchange(self):
        import test_egress
        command = test_egress.render('overlays/mode-behind-proxy-internal.yml')['services']['postgres']['command']
        settings = [value for flag, value in zip(command, command[1:])
                    if flag == '-c' and value.startswith(('ssl', 'shared_preload_libraries=', 'pg_tde.cipher='))
                    and not value.startswith(('ssl_cert_file', 'ssl_key_file'))]
        # The image initializes encrypted WAL before it opens the TLS listener.
        self.assertIn('shared_preload_libraries=pg_tde,pg_stat_statements', settings)
        self.assertIn('ssl_min_protocol_version=TLSv1.3', settings)
        self.docker('rm', '-fv', self.name + '-postgres', check=False)
        start = ('install -m 600 /work/key.pem /tmp/server.key && exec /entrypoint.sh postgres '
                 '-c ssl_cert_file=/work/cert.pem -c ssl_key_file=/tmp/server.key ' +
                 ' '.join(f'-c {setting}' for setting in settings))
        self.docker('run', '-d', '--name', self.name + '-postgres', '--network', self.name, '--network-alias', 'postgres',
                    '-e', 'POSTGRES_PASSWORD=pq-tls-fixture', '-v', f'{self.work}:/work:ro', '--entrypoint', 'bash',
                    self.images['POSTGRES_IMAGE'], '-c', start)
        self.wait_for('postgres', 5432, starttls='postgres')
        self.assertEqual('X25519MLKEM768', self.handshake('postgres', 5432, '-tls1_3', starttls='postgres')[0])
        self.assertEqual('SecP384r1MLKEM1024',
                         self.handshake('postgres', 5432, '-tls1_3', '-groups', 'SecP384r1MLKEM1024', starttls='postgres')[0])
        for refused in (('-tls1_3', '-groups', 'X25519:P-256:P-384'), ('-tls1_2',)):
            with self.subTest(refused=refused):
                self.assertIsNone(self.handshake('postgres', 5432, *refused, starttls='postgres')[0])
        # libpq (backup, restore, db-init) and pgjdbc (backend, migrate) both connect.
        libpq = self.docker('run', '--rm', '--network', self.name, '-v', f'{self.work}:/work:ro', '-e', 'PGPASSWORD=pq-tls-fixture',
                            '--entrypoint', 'psql', self.images['POSTGRES_IMAGE'],
                            'host=postgres user=postgres dbname=postgres sslmode=verify-full sslrootcert=/work/ca.pem',
                            '-Atc', 'SELECT version FROM pg_stat_ssl WHERE pid = pg_backend_pid()', check=False)
        self.assertEqual('TLSv1.3', libpq.stdout.strip(), libpq.stderr)
        jdbc = self.docker('run', '--rm', '--network', self.name, '-v', f'{self.work}:/work:ro', '-e', 'PGPASSWORD=pq-tls-fixture',
                           '--entrypoint', 'java', self.images['BACKEND_IMAGE'], '-cp', '/work:/server/lib/*', 'PgTlsProbe',
                           'jdbc:postgresql://postgres:5432/postgres', 'postgres', '/work/ca.pem', check=False)
        self.assertRegex(jdbc.stdout, r'^jdbc \S+ TLSv1\.3 TLS_', jdbc.stdout + jdbc.stderr)


if __name__ == '__main__':
    unittest.main()
