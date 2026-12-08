"""Static policy for the keys and TLS settings Chronicle ships (selfhost/docs/POST-QUANTUM-CRYPTO.md).

Every TLS listener Chronicle configures speaks TLS 1.3 only and names the ML-KEM hybrid groups first;
nothing Chronicle generates for deployment is RSA-2048; the Keycloak realm signs with RSA-4096 at the
least; dashboard tokens are HMAC-SHA-512. tests/selfhost-py/test_pq_tls_runtime.py proves the
negotiated groups against the release images; this test keeps a new file or edit from slipping a
classical-only setting past that proof.
"""
from pathlib import Path
import json
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
HYBRID_FIRST = 'X25519MLKEM768:SecP384r1MLKEM1024:SecP256r1MLKEM768'


def tracked(*patterns):
    listed = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--', *patterns],
                            check=True, capture_output=True, text=True).stdout
    return [ROOT / name for name in listed.split('\0') if name]


class PostgresTlsTests(unittest.TestCase):
    def test_every_server_setting_is_tls13_with_hybrid_groups_first(self):
        sources = [path for path in tracked('docker', 'k8s', 'selfhost')
                   if path.suffix in {'.yml', '.yaml', '.conf', '.sh'} and path.is_file()]
        minimums = groups = 0
        for path in sources:
            text = path.read_text(errors='replace')
            for match in re.finditer(r"ssl_min_protocol_version\s*=\s*'?(TLSv1\.\d)", text):
                minimums += 1
                self.assertEqual('TLSv1.3', match.group(1), f'{path.relative_to(ROOT)}: {match.group(0)}')
            for match in re.finditer(r"ssl_groups\s*=\s*'?([A-Za-z0-9:]+)", text):
                groups += 1
                self.assertTrue(match.group(1).startswith(HYBRID_FIRST), f'{path.relative_to(ROOT)}: {match.group(0)}')
            if 'ssl_min_protocol_version' in text:
                self.assertIn('ssl_groups', text, f'{path.relative_to(ROOT)} sets a TLS minimum but no key exchange groups')
        self.assertGreaterEqual(minimums, 9)
        self.assertEqual(minimums, groups)

    def test_selfhost_postgres_offers_no_classical_group(self):
        # Every client of the bundle's database ships in the bundle and offers the hybrid.
        text = (ROOT / 'selfhost/docker-compose.yml').read_text()
        self.assertIn(f'- ssl_groups={HYBRID_FIRST}\n', text)


    def test_libpq_clients_in_the_percona_images_offer_the_hybrids(self):
        # RHEL's DEFAULT crypto policy offers no ML-KEM group; without this the bundle's own psql,
        # pg_dump and probes could not reach its hybrid-only PostgreSQL.
        for name in ('selfhost/Dockerfile.postgres', 'selfhost/Dockerfile.backup'):
            self.assertIn("grep -q '^Groups = \\*X25519MLKEM768:\\*X25519:SecP384r1MLKEM1024:SecP256r1MLKEM768:'",
                          (ROOT / name).read_text(), name)


class CaddyTlsTests(unittest.TestCase):
    def test_every_served_certificate_uses_the_tls_policy(self):
        sources = [*sorted((ROOT / 'selfhost').glob('Caddyfile*')), ROOT / 'selfhost/caddy/snippets.caddy']
        for path in sources:
            lines = path.read_text().splitlines()
            for number, line in enumerate(lines):
                stripped = line.strip()
                if not stripped.startswith('tls ') or stripped.startswith('tls_'):
                    continue
                with self.subTest(file=path.name, line=number + 1):
                    self.assertTrue(stripped.endswith('{'), f'{path.name}:{number + 1}: {stripped}')
                    block = lines[number + 1].strip()
                    self.assertRegex(block, r'^import chronicle_tls_policy ')

    def test_policy_is_tls13_with_hybrids_and_the_backend_hop_is_hybrid_only(self):
        snippets = (ROOT / 'selfhost/caddy/snippets.caddy').read_text()
        policy = re.search(r'\(chronicle_tls_policy\) \{\n(.*?)\n\}', snippets, re.S).group(1)
        self.assertIn('protocols {args[0]} tls1.3', policy)
        self.assertIn('curves x25519mlkem768 secp384r1mlkem1024 secp256r1mlkem768 x25519', policy)
        backend = re.search(r'\(chronicle_backend\) \{\n(.*?)\n\}', snippets, re.S).group(1)
        self.assertIn('tls_curves x25519mlkem768 secp384r1mlkem1024', backend)
        metrics = (ROOT / 'selfhost/monitoring/backend-metrics.caddy').read_text()
        self.assertIn('protocols tls1.3', metrics)
        self.assertIn('tls_curves x25519mlkem768 secp384r1mlkem1024', metrics)

    def test_module_names_the_nist_curve_hybrids_the_caddyfiles_use(self):
        main = (ROOT / 'selfhost/caddy/module/main.go').read_text()
        self.assertIn('caddytls.SupportedCurves["secp384r1mlkem1024"] = tls.SecP384r1MLKEM1024', main)
        self.assertIn('caddytls.SupportedCurves["secp256r1mlkem768"] = tls.SecP256r1MLKEM768', main)


class GrafanaTlsTests(unittest.TestCase):
    def test_grafana_serves_tls13_only(self):
        self.assertIn('GF_SERVER_MIN_TLS_VERSION: TLS1.3\n', (ROOT / 'selfhost/overlays/monitoring.yml').read_text())


class ProxyTlsTests(unittest.TestCase):
    def test_traefik_default_options(self):
        text = (ROOT / 'docker/traefik-tls.yml').read_text()
        self.assertIn('minVersion: VersionTLS13', text)
        self.assertRegex(text, r'curvePreferences:\n\s+- X25519MLKEM768\n\s+- SecP384r1MLKEM1024\n\s+- SecP256r1MLKEM768\n')
        self.assertNotIn('VersionTLS12', text)

    def test_nginx(self):
        text = (ROOT / 'docker/nginx.prod.conf').read_text()
        self.assertRegex(text, r'\n\s+ssl_protocols TLSv1\.3;\n')
        self.assertIn(f'ssl_ecdh_curve {HYBRID_FIRST}', text)


class GeneratedKeyTests(unittest.TestCase):
    RSA_2048 = re.compile(r'rsa:2048|rsa_keygen_bits:2048|genrsa\b[^\n]*\b2048\b|KEY_SIZE=2048')

    def test_no_deployment_script_generates_rsa_2048(self):
        # Test fixtures may model older installs; what deploys may not.
        for path in tracked('selfhost', 'docker', 'k8s', 'deploy', 'scripts'):
            if path.is_file() and path.suffix in {'.sh', '.py', '.yml', '.yaml', ''}:
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertIsNone(self.RSA_2048.search(path.read_text(errors='replace')))

    def test_cert_init_generates_p384(self):
        text = (ROOT / 'selfhost/cert-init.sh').read_text()
        self.assertIn('NEW_KEY=(-newkey ec -pkeyopt ec_paramgen_curve:P-384)', text)
        self.assertEqual(5, text.count('"${NEW_KEY[@]}" -sha384'))
        self.assertNotIn('-newkey rsa', text)


class TokenSigningTests(unittest.TestCase):
    def test_dashboard_tokens_are_hs512(self):
        for name in ('selfhost/config/chronicle-auth.yaml.template', 'docker/chronicle-auth.yaml.template',
                     'k8s/base/config-templates/chronicle-auth.yaml.template'):
            text = (ROOT / name).read_text()
            local = text.split('- name: "local-testing"', 1)[1].split('- name:', 1)[0]
            self.assertIn('signingAlgorithm: "HS512"', local, name)

    def test_keycloak_realm_signs_with_rsa_4096_and_hs512(self):
        for name in ('docker/keycloak/realm-chronicle.json.template', 'k8s/base/keycloak/realm-chronicle.json.template'):
            providers = json.loads((ROOT / name).read_text())['components']['org.keycloak.keys.KeyProvider']
            by_id = {provider['providerId']: provider['config'] for provider in providers}
            self.assertEqual({'rsa-generated', 'hmac-generated', 'aes-generated'}, set(by_id), name)
            self.assertGreaterEqual(int(by_id['rsa-generated']['keySize'][0]), 4096)
            self.assertEqual(['HS512'], by_id['hmac-generated']['algorithm'])
            self.assertEqual(['32'], by_id['aes-generated']['secretSize'])


if __name__ == '__main__':
    unittest.main()
