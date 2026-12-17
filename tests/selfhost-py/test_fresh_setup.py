"""Fresh published bundles must pass startup's configuration checks without containers."""

import json
import os
import platform
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

from chronicle_ops.common import run
from test_secret_generation import ROOT, SelfhostSetupFixture
from selfhost_fixture import bundle_fixture_files, run_cert_init



def write_guard_secrets(host, folder):
    """What secrets-init writes for config-guard: each file guard-config.sh loads, from .env."""
    import re
    from chronicle_ops.envfile import read_env, value
    settings = read_env(host / '.env')
    guard = (host / 'guard-config.sh').read_text()
    call = guard[guard.index('load_secret_files "$CHRONICLE_SECRETS_DIR"'):guard.index('\nfi\n', guard.index('load_secret_files "$CHRONICLE_SECRETS_DIR"'))]
    folder.mkdir()
    for variable, name in re.findall(r'([A-Z_][A-Z0-9_]*):([a-z][a-z-]*)', call):
        (folder / name).write_text(value(settings, variable))
    return folder

class FreshBundleSetupTests(SelfhostSetupFixture):
    def test_postgres_health_requires_the_final_tcp_listener(self):
        source = (ROOT / 'selfhost/docker-compose.yml').read_text()
        probe, = [line for line in source.splitlines() if 'pg_isready' in line]
        self.assertIn('pg_isready -h 127.0.0.1 ', probe)

    def install_ip_stub(self, extra=''):
        """An `ip` that reports loopback and one LAN IPv4 address (plus `extra` printf lines) and no policy routes."""
        (self.host.parent / 'bin/ip').write_text('''#!/bin/sh
case "$*" in
  '-o addr show'|'-4 -o addr show') printf '1: lo inet 127.0.0.1/8 scope host lo\n2: lan inet 192.168.50.10/24 scope global lan\n%s' ;;
  *'route show table all') printf '[]\\n' ;;
esac
''' % extra)

    def setup_output(self, mode, public_host='chronicle.study-host.org', monitoring=False, rerun=False):
        driver = runpy.run_path(str(ROOT / 'tests/smoke/selfhost_release_setup.py'))
        if not rerun:
            self.reset_setup_fixture()
        answers = driver['setup_answers'](mode=driver['SetupMode'][mode], public_host=public_host,
                                          password='synthetic-dashboard-password', monitoring=monitoring,
                                          overwrite=rerun, reuse_hash=rerun)
        result = run(['bash', str(self.host / 'chronicle'), 'setup'], input=answers,
                     env=self.environment, capture=True, stderr=subprocess.PIPE, timeout=20)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def stub(self, name, body):
        (self.host.parent / 'bin' / name).write_text('#!/bin/sh\n' + body)
        (self.host.parent / 'bin' / name).chmod(0o755)

    def test_trial_setup_prints_the_dashboard_port_it_chose(self):
        self.install_ip_stub()
        self.stub('ss', "printf 'State Recv-Q Send-Q Local Address:Port Peer Address:Port\\n"
                        "LISTEN 0 128 127.0.0.1:8081 0.0.0.0:*\\n'\n")
        output = self.setup_output('LOCAL_HTTPS', public_host='192.168.50.10')
        self.assertIn('The dashboard will be on this computer only', output)
        self.assertIn('https://127.0.0.1:8082/chronicle', output)
        self.assertNotIn('127.0.0.1:8081', output)

    def test_setup_says_where_alerts_go_from_the_saved_reconciliation_choice(self):
        self.stub('logger', 'exit 0\n')
        for cron in (False, True):
            with self.subTest(cron=cron):
                self.stub('systemctl', f'exit {0 if cron else 1}\n')  # is-enabled/is-active cron
                output = self.setup_output('BEHIND_PROXY', monitoring=True)
                if cron and platform.system() == 'Linux':
                    says, never = "Alerts go to this computer's system log.", 'Alerts would reach nobody.'
                else:
                    says, never = 'Alerts would reach nobody.', "Alerts go to this computer's system log."
                self.assertIn(says, output)
                self.assertNotIn(never, output)
                runbook = 'docs/MONITORING-RUNBOOK.md'
                self.assertIn(f'{runbook}, section', output)
                # Printed for an operator in the selfhost directory, where the bundle ships docs/.
                self.assertTrue((ROOT / 'selfhost' / runbook).is_file(), runbook)

    def test_setup_names_the_tls_directory_inside_the_state_directory(self):
        from chronicle_ops.envfile import read_env, set_env_values, value
        self.environment.update(HTTP_BIND='0.0.0.0', CADDY_TRUSTED_PROXIES='10.20.0.0/24')
        self.run_setup()
        settings = self.host / '.env'
        self.assertEqual('true', value(read_env(settings), 'POOL_LISTENER_TLS'))
        state = self.host.parent / 'relocated state'
        state.mkdir()
        settings.write_text(set_env_values(settings.read_text(), {'CHRONICLE_STATE_DIR': str(state)}, require_existing=True))
        rerun = self.run_setup(rerun=True).stdout
        self.assertIn(f'The load balancer must trust the certificate {state}/tls/internal-ca.crt', rerun)
        self.assertIn(f"The researchers' browsers need to trust the certificate {state}/tls/dashboard-ca.crt",
                      rerun)
        output = self.setup_output('OWN_TLS', rerun=True)
        self.assertIn(f'Put the certificate files cert.pem and key.pem in {state}/tls before you start Chronicle.',
                      output)

    def test_trial_setup_rejects_ipv6_before_publishing_settings(self):
        driver = runpy.run_path(str(ROOT / 'tests/smoke/selfhost_release_setup.py'))
        self.install_ip_stub(r'3: lan inet6 fd12:3456::5/64 scope global lan\n')
        for address, accepted in (('fd12:3456::5', False), ('192.168.50.10', True)):
            with self.subTest(address=address):
                self.reset_setup_fixture()
                answers = driver['setup_answers'](mode=driver['SetupMode'].LOCAL_HTTPS,
                    public_host=address, password='synthetic-dashboard-password', monitoring=False)
                result = run(['bash', str(self.host / 'chronicle'), 'setup'], input=answers,
                    env=self.environment, capture=True, stderr=subprocess.PIPE, timeout=20)
                self.assertEqual(accepted, result.returncode == 0, result.stdout + result.stderr)
                self.assertEqual(accepted, (self.host / '.env').exists())
                if accepted:
                    from chronicle_ops.envfile import read_env, value
                    self.assertEqual('https://' + address,
                                     value(read_env(self.host / '.env'), 'CHRONICLE_PUBLIC_BASE_URL'))
                else:
                    self.assertIn('A trial needs an address of four numbers', result.stderr)

    def test_leaving_the_local_trial_drops_its_private_origin_and_passes_the_production_guard(self):
        from chronicle_ops.envfile import read_env, value
        driver = runpy.run_path(str(ROOT / 'tests/smoke/selfhost_release_setup.py'))
        self.install_ip_stub()
        for mode, public_host, origin, rerun in ((driver['SetupMode'].LOCAL_HTTPS, '192.168.50.10', 'https://192.168.50.10', False),
                                                 (driver['SetupMode'].BEHIND_PROXY, 'chronicle.study-host.org', 'https://chronicle.study-host.org', True)):
            answers = driver['setup_answers'](mode=mode, public_host=public_host, password='synthetic-dashboard-password',
                                              monitoring=False, overwrite=rerun, reuse_hash=rerun)
            result = run(['bash', str(self.host / 'chronicle'), 'setup'], input=answers,
                         env=self.environment, capture=True, stderr=subprocess.PIPE, timeout=20)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertEqual(origin, value(read_env(self.host / '.env'), 'CHRONICLE_PUBLIC_BASE_URL'))
        result = self.guard()
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_every_fresh_setup_mode_initializes_an_internal_certificate_without_an_empty_san(self):
        from chronicle_ops.envfile import read_env, value
        driver = runpy.run_path(str(ROOT / 'tests/smoke/selfhost_release_setup.py'))
        self.install_ip_stub()
        for mode in driver['SetupMode']:
            with self.subTest(mode=mode):
                self.reset_setup_fixture()
                public_host = '192.168.50.10' if mode == driver['SetupMode'].LOCAL_HTTPS else 'chronicle.study-host.org'
                answers = driver['setup_answers'](mode=mode, public_host=public_host,
                                                  password='synthetic-dashboard-password', monitoring=False)
                result = run(['bash', str(self.host / 'chronicle'), 'setup'], input=answers,
                             env=self.environment, capture=True, stderr=subprocess.PIPE, timeout=20)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                settings = read_env(self.host / '.env')
                sans = value(settings, 'INTERNAL_CERT_SANS')
                tls = self.host.parent / f'tls-{mode.value}'
                tls.mkdir()
                initialized = run_cert_init(tls, script=self.host / 'cert-init.sh', base=self.environment,
                                            **{key: value(settings, key) for key in ('DOMAIN', 'INTERNAL_BIND', 'INTERNAL_CERT_SANS',
                                                                                     'HTTP_BIND', 'POOL_LISTENER_TLS', 'DASHBOARD_BASE_URL')})
                self.assertEqual(0, initialized.returncode, initialized.stdout + initialized.stderr)
                for leaf in ('internal-cert.pem', 'dashboard-cert.pem'):
                    names = run(['openssl', 'x509', '-noout', '-ext', 'subjectAltName', '-in', str(tls / leaf)],
                                capture=True, timeout=10).stdout
                    for san in filter(None, sans.split(',')):
                        self.assertIn(san.replace('IP:', 'IP Address:'), names)
                self.assertNotIn('', sans.split(',') if sans else [])

    def test_published_pins_reach_the_image_inventory_without_a_source_checkout(self):
        from chronicle_ops.envfile import set_env_values
        from chronicle_ops.images import SOURCE_IMAGES
        self.run_setup()
        settings = self.host / '.env'
        for optional in (False, True):
            pins = {image.variable: 'fixture/' + image.component + '@sha256:' + 'a' * 64
                    if optional or not image.overlay or image.overlay == "overlays/backups.yml" else image.placeholder for image in SOURCE_IMAGES}
            pins['COMPOSE_FILE'] = ':'.join(dict.fromkeys([
                'docker-compose.yml', 'overlays/mode-behind-proxy-internal.yml',
                'overlays/backups.yml', 'overlays/restic.yml',
                *(image.overlay for image in SOURCE_IMAGES if optional and image.overlay)]))
            settings.write_text(set_env_values(settings.read_text(), pins, require_existing=False))
            result = run(['bash', '-c', 'source "$1"; need_env; ensure_images; printf pinned',
                          'fixture', str(self.host / 'chronicle')], cwd=self.host,
                         env=self.environment, capture=True, stderr=subprocess.PIPE, timeout=10)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertEqual('pinned', result.stdout)

    def test_release_guard_checks_enabled_optional_images(self):
        from chronicle_ops.envfile import read_env, set_env_values, value
        from chronicle_ops.images import SOURCE_IMAGES
        self.run_setup()
        settings = self.host / '.env'
        settings.write_text(set_env_values(settings.read_text(),
            dict(RELEASE_VERSION='1.0.0', **{image.variable: 'fixture/' + image.component + '@sha256:' + 'a' * 64
                                           for image in SOURCE_IMAGES}), require_existing=False))
        environment = dict(self.environment, **{key: value(read_env(settings), key) for key in read_env(settings)})
        environment.update(TLS_MODE='behind-proxy', DASHBOARD_EXPOSURE='internal', BACKUPS_ENABLED='true',
                           MONITORING_ENABLED='false', COMPOSE_FILE_SELECTION=value(read_env(settings), 'COMPOSE_FILE'))
        for image in SOURCE_IMAGES:
            if not image.overlay:
                continue
            selected = ':'.join(dict.fromkeys((environment['COMPOSE_FILE_SELECTION'] + ':' + image.overlay).split(':')))
            for reference, valid in (('mutable:latest', False), ('fixture/' + image.component + '@sha256:' + 'a' * 64, True)):
                with self.subTest(image=image.component, valid=valid):
                    result = run(['bash', str(self.host / 'guard-config.sh')], cwd=self.host,
                        env=dict(environment, COMPOSE_FILE_SELECTION=selected, **{image.variable: reference}),
                        capture=True, stderr=subprocess.PIPE, timeout=10)
                    self.assertEqual(valid, result.returncode == 0, result.stdout + result.stderr)
                    if not valid:
                        self.assertIn(image.variable + ' must be digest-pinned', result.stdout)

    def test_every_first_party_pin_must_match_the_inputs_tree(self):
        from chronicle_ops.images import SOURCE_IMAGES, source_inputs_tree
        builder = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        revision = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True, timeout=60).strip()
        tree = source_inputs_tree(ROOT, revision)
        args = SimpleNamespace(version='2026.10.17', source_revision=revision, public_revision=None,
                               source_date_epoch=1700000000, **{image.component + '_image':
                               f'fixture/{image.component}@sha256:' + 'a' * 64 for image in SOURCE_IMAGES})
        validate = builder['validate_inputs']
        for stale in (None, *SOURCE_IMAGES):
            def inspect(command, **kwargs):
                bad = stale is not None and command[-1] == getattr(args, stale.component + '_image')
                return subprocess.CompletedProcess(command, 0, stdout=('0' * 40 if bad else tree) + ' linux/amd64\n')
            with self.subTest(stale=stale), patch.dict(validate.__globals__, subprocess=SimpleNamespace(run=inspect)):
                if stale is None:
                    self.assertEqual(len(SOURCE_IMAGES), len(validate(args)))
                else:
                    with self.assertRaises(SystemExit):
                        validate(args)

    def test_every_first_party_image_must_be_built_for_the_release_platform(self):
        """2026.11.12 candidates built unpinned on an arm64 Mac were arm64; the manifest declares linux/amd64."""
        from chronicle_ops.images import SOURCE_IMAGES, source_inputs_tree
        builder = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        revision = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True, timeout=60).strip()
        tree = source_inputs_tree(ROOT, revision)
        args = SimpleNamespace(version='2026.10.17', source_revision=revision, public_revision=None,
                               source_date_epoch=1700000000, **{image.component + '_image':
                               f'fixture/{image.component}@sha256:' + 'a' * 64 for image in SOURCE_IMAGES})
        validate = builder['validate_inputs']
        for built_for in ('linux/arm64', 'linux/amd64/v3', ''):
            def inspect(command, **kwargs):
                odd = command[-1] == args.grafana_image
                return subprocess.CompletedProcess(command, 0, stdout=f"{tree} {built_for if odd else 'linux/amd64'}\n")
            with self.subTest(platform=built_for), patch.dict(validate.__globals__, subprocess=SimpleNamespace(run=inspect)), \
                    self.assertRaises(SystemExit) as refused:
                validate(args)
            self.assertIn('grafana image is built for', str(refused.exception.code))

    def test_every_setup_mode_passes_shipped_preflight(self):
        from chronicle_ops.migrations import migration_hashes
        docker = shutil.which('docker')
        if docker is None:
            self.skipTest('Docker Compose CLI unavailable (no daemon needed)')
        builder = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        driver = runpy.run_path(str(ROOT / 'tests/smoke/selfhost_release_setup.py'))
        bundle = self.host.parent / 'bundle'
        tree = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD^{tree}'], text=True,
                                       timeout=60).strip()
        args = SimpleNamespace(backup_image=None, source_revision='a' * 40, inputs_tree=tree,
                               public_revision=None, source_date_epoch=1700000000,
                               migrations=migration_hashes(ROOT))
        builder['copy_bundle_inputs'](bundle, args, builder['tracked_source_paths'](ROOT) |
                                      {'selfhost/' + name for name in bundle_fixture_files(builder)})
        builder['render_bundle'](bundle, args,
                                 {kind: f'fixture/{kind}@sha256:' + 'b' * 64
                                  for kind in builder['PLACEHOLDERS'].values()}, '2026.10.9')
        builder['require_offline_links'](bundle)
        from chronicle_ops.images import IMAGE_INPUTS_KEY, bundle_images
        manifest = json.loads((bundle / 'release-manifest.json').read_text())
        from chronicle_ops.release import ANDROID_COMPATIBILITY
        self.assertEqual(ANDROID_COMPATIBILITY, manifest['android_compatibility'])
        self.assertLessEqual(bundle_images(bundle / 'selfhost'), set(manifest['images'].values()))
        self.assertEqual({kind: tree for kind in builder['PLACEHOLDERS'].values()}, manifest[IMAGE_INPUTS_KEY])
        self.install_ip_stub()
        # Include both monitoring choices; each case starts from an untouched bundle.
        for mode in driver['SetupMode']:
            domain = '192.168.50.10' if mode == driver['SetupMode'].LOCAL_HTTPS else 'chronicle.study-host.org'
            for monitoring in (False, True):
                with self.subTest(mode=mode, monitoring=monitoring):
                    host = self.host.parent / f'mode-{mode.value}-{monitoring}'
                    shutil.copytree(bundle / 'selfhost', host)
                    self.assertFalse((host / '.env').exists())
                    environment = self.environment.copy()
                    result = driver['setup_release'](
                        host, mode=mode, public_host=domain, password='synthetic-dashboard-password',
                        monitoring=monitoring, environment=environment, capture=True)
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    self.assertEqual((host / '.env').stat().st_mode & 0o777, 0o600)
                    if mode == driver['SetupMode'].OWN_TLS:
                        # Operators supply their TLS material before startup in this mode.
                        for name in ('cert.pem', 'key.pem'):
                            (host / 'tls' / name).write_text('synthetic TLS fixture\n')
                    rendered = run([docker, 'compose', 'config', '--format', 'json'], cwd=host,
                                   env=environment, capture=True, stderr=subprocess.PIPE, timeout=20)
                    self.assertEqual(rendered.returncode, 0, rendered.stderr)
                    guard = json.loads(rendered.stdout)['services']['config-guard']['environment']
                    # Compose escapes dollars when serializing a reusable Compose document.
                    guard = {key: text.replace('$$', '$') for key, text in guard.items()}
                    # The guard reads credentials from the files secrets-init writes from .env.
                    guard['CHRONICLE_SECRETS_DIR'] = str(write_guard_secrets(host, host.parent / f'guard-{mode.value}-{monitoring}'))
                    # Setup fakes Docker's bcrypt helper; verification needs the real Compose parser.
                    environment.update(guard, CHRONICLE_GUARD_TLS_DIR=str(host / 'tls'), PATH=os.environ['PATH'])
                    for script in ('verify-config.sh', 'guard-config.sh'):
                        checked = run(['bash', str(host / script)], cwd=host, env=environment,
                                      capture=True, stderr=subprocess.PIPE, timeout=20)
                        self.assertEqual(checked.returncode, 0, checked.stderr + checked.stdout)
                    rejected = run(['bash', str(host / 'guard-config.sh')], cwd=host,
                                   env=dict(environment, TESTING_LOGIN_ENABLED='true'),
                                   capture=True, stderr=subprocess.PIPE, timeout=20)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertIn('TESTING_LOGIN_ENABLED must be false', rejected.stdout)

    def guard(self, **overrides):
        from chronicle_ops.envfile import read_env, value
        settings = read_env(self.host / '.env')
        environment = dict(self.environment, **{key: value(settings, key) for key in settings})
        environment.update({**dict(TLS_MODE='behind-proxy', DASHBOARD_EXPOSURE='internal', BACKUPS_ENABLED='true',
                                   COMPOSE_FILE_SELECTION=value(settings, 'COMPOSE_FILE'),
                                   CHRONICLE_GUARD_TLS_DIR=str(self.host / 'tls')), **overrides})
        return run(['bash', str(self.host / 'guard-config.sh')], cwd=self.host, env=environment,
                   capture=True, stderr=subprocess.PIPE, timeout=20)

    def test_registered_backup_and_moved_database_overlays_reach_the_guard(self):
        from chronicle_ops.envfile import read_env, value
        self.setup_registered_fixture()
        files = value(read_env(self.host / '.env'), 'COMPOSE_FILE')
        result = self.guard(COMPOSE_FILE_SELECTION=files + ':overlays/restic-copy.yml:overlays/restic-consent.yml:overlays/storage.yml:overlays/storage-move.yml')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertNotIn('Backups are stored without encryption', result.stdout)
        for overlay, parent in (('storage-move', 'storage'), ('restic-copy', 'restic'), ('restic-consent', 'restic')):
            selected = files.replace(':overlays/restic.yml', '') + f':overlays/{overlay}.yml'
            result = self.guard(COMPOSE_FILE_SELECTION=selected)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f'needs overlays/{parent}.yml first', result.stdout)
        refused = self.guard(ENABLE_ENCRYPTION='false')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('PostgreSQL 19 requires ENABLE_ENCRYPTION=true', refused.stdout)

    def test_release_smoke_enrolls_independent_consent_before_canary(self):
        from chronicle_ops.env_migration import compose_selection
        from chronicle_ops.envfile import read_env, value
        self.setup_registered_fixture()
        smoke = (ROOT / 'tests/smoke/selfhost-release-smoke.sh').read_text()
        topology = (ROOT / 'tests/deployment/selfhost-topology.sh').read_text()
        self.assertLess(topology.index('register_fixture_backups(Path.cwd()'), topology.index('./chronicle up'))
        for driver, enroll in ((smoke, 'verify_with_dashboard_password'), (topology, 'for phone in phone-a phone-b')):
            rest = driver.split('.chronicle-consent/head.json', 1)[1]
            self.assertIn(enroll, rest)
            self.assertNotIn('/restic_set.py consent-init', driver)
        from chronicle_ops.backup_setup import provision_receipts
        from chronicle_ops.envfile import set_env_values
        path = self.host / '.env'
        env = read_env(path)
        changes = provision_receipts(self.host.resolve(), env, '00000000-0000-4000-8000-000000000001')
        changes['COMPOSE_FILE'] = value(env, 'COMPOSE_FILE') + ':overlays/restic-consent.yml'
        path.write_text(set_env_values(path.read_text(), changes, require_existing=True))
        settings = read_env(self.host / '.env')
        selected, dropped = compose_selection(settings, self.host)
        self.assertFalse(dropped)
        self.assertEqual('overlays/restic-consent.yml', selected[-1])
        self.assertEqual('overlays/restic.yml', selected[-2])
        from chronicle_ops.release import set_current_owner
        set_current_owner(self.host, self.host)
        registration = self.host / '.chronicle-passwords/setup.json'
        registration.parent.mkdir(exist_ok=True)
        saved = {'entries': {'/backups/restic': {'repository_id': 'retained'}},
                 'locations': {'/backups/restic': str(self.host.resolve() / 'backups')}}
        registration.write_text(json.dumps(saved))
        clone = self.host.parent / 'worker'
        shutil.copytree(self.host, clone)
        with patch.object(sys, 'argv', ['snapshot_settings.py', str(clone), 'worker', '8081', '8082', '8083',
                                        '172.28.3.0/24', '172.28.4', '8084']):
            runpy.run_path(str(ROOT / 'tests/smoke/snapshot_settings.py'))
        self.assertEqual(json.loads(registration.read_text()), saved)
        saved['locations']['/backups/restic'] = str(clone.resolve() / 'backups')
        self.assertEqual(json.loads((clone / '.chronicle-passwords/setup.json').read_text()), saved)
        head = value(settings, 'CHRONICLE_CONSENT_AUTHORITY_DIR')
        key = value(settings, 'CHRONICLE_CONSENT_SIGNING_BUNDLE_FILE')
        (clone / head / 'head.json').write_text('worker')
        self.assertFalse((self.host / head / 'head.json').exists())
        self.assertFalse((clone / key).samefile(self.host / key))
        signing = (clone / key).stat()
        self.assertEqual(json.loads((clone / key).read_text())['generation'], 1)
        self.assertEqual(signing.st_mode & 0o077, 0)

    def test_pool_listener_off_loopback_needs_tls_or_a_recorded_waiver(self):
        self.run_setup()
        for overrides, accepted in (
                (dict(HTTP_BIND='127.0.0.1', POOL_LISTENER_TLS='false'), False),
                (dict(HTTP_BIND='127.0.0.1', POOL_LISTENER_TLS='false', POOL_PLAINTEXT_WAIVER='RISK-2026-07 local LB'), True),
                (dict(HTTP_BIND='10.20.0.5', POOL_LISTENER_TLS='true'), True),
                (dict(HTTP_BIND='10.20.0.5', POOL_LISTENER_TLS='false'), False),
                (dict(HTTP_BIND='0.0.0.0', POOL_LISTENER_TLS='false'), False),
                (dict(HTTP_BIND='10.20.0.5', POOL_LISTENER_TLS='false', POOL_PLAINTEXT_WAIVER='CHANGE_ME'), False),
                (dict(HTTP_BIND='10.20.0.5', POOL_LISTENER_TLS='false', POOL_PLAINTEXT_WAIVER='RISK-2026-07 LB VLAN'), True),
                (dict(HTTP_BIND='10.20.0.5', POOL_LISTENER_TLS='yes'), False)):
            with self.subTest(**overrides):
                # A remote load balancer also needs its own source range trusted.
                result = self.guard(CADDY_TRUSTED_PROXIES='10.20.0.0/24', **overrides)
                self.assertEqual(accepted, result.returncode == 0, result.stdout + result.stderr)
                if not accepted:
                    self.assertIn('POOL_', result.stdout)

    def test_own_tls_warns_about_an_ocsp_must_staple_certificate(self):
        """web has no route out, so Caddy staples no OCSP response (docs/NETWORK-EGRESS.md); a
        Must-Staple certificate would then be refused by browsers that enforce it."""
        self.run_setup()
        tls = self.host / 'tls'
        tls.mkdir(exist_ok=True)
        for must_staple in (True, False):
            with self.subTest(must_staple=must_staple):
                extra = ['-addext', 'tlsfeature=status_request'] if must_staple else []
                made = run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                            '-nodes', '-days', '2', '-subj', '/CN=staple.test', '-keyout', str(tls / 'key.pem'),
                            '-out', str(tls / 'cert.pem'), *extra], capture=True, stderr=subprocess.PIPE, timeout=20)
                self.assertEqual(made.returncode, 0, made.stderr)
                # The fixture's openssl only generates secrets; the guard reads the certificate with the real one.
                result = self.guard(TLS_MODE='own-tls', PATH=os.environ['PATH'])
                self.assertEqual(must_staple, 'OCSP Must-Staple' in result.stdout, result.stdout + result.stderr)

    def test_resetup_reaches_the_fresh_setup_pool_tls_answer(self):
        from chronicle_ops.envfile import read_env, set_env_values, value
        self.environment.update(HTTP_BIND='0.0.0.0', CADDY_TRUSTED_PROXIES='10.20.0.0/24')
        self.run_setup()
        settings = self.host / '.env'
        self.assertEqual('true', value(read_env(settings), 'POOL_LISTENER_TLS'))
        for saved, waiver, expected in (('false', '', 'true'), ('', '', 'true'), ('false', 'CHANGE_ME', 'true'),
                                        ('false', 'RISK-2026-07 LB VLAN', 'false'), ('true', 'RISK-2026-07 LB VLAN', 'true')):
            with self.subTest(saved=saved, waiver=waiver):
                settings.write_text(set_env_values(settings.read_text(), dict(POOL_LISTENER_TLS=saved, POOL_PLAINTEXT_WAIVER=waiver),
                                                   require_existing=False))
                self.run_setup(rerun=True)
                self.assertEqual(expected, value(read_env(settings), 'POOL_LISTENER_TLS'))
                result = self.guard(CADDY_TRUSTED_PROXIES='10.20.0.0/24')
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_mfa_with_internal_password_login_is_refused(self):
        self.run_setup()
        for setting in ('false', ''):  # unset defaults to the internal password login's false
            accepted = self.guard(REQUIRE_MFA=setting)
            self.assertEqual(0, accepted.returncode, accepted.stdout + accepted.stderr)
        refused = self.guard(REQUIRE_MFA='true')
        self.assertNotEqual(0, refused.returncode, refused.stdout)
        self.assertIn('REQUIRE_MFA=true', refused.stdout)

    def test_numeric_settings_are_validated_by_name(self):
        self.run_setup()
        for name, invalid, valid in (
                ('MIN_FREE_DISK_GIB', 'lots', '20'), ('BACKUP_KEEP_DAYS', '7d', '7'),
                ('BACKUP_KEEP_WEEKS', '-1', '4'), ('BACKUP_KEEP_MONTHS', 'six', '6'),
                ('BACKEND_XMX', '2 gigs', '-Xmx2g'),
                ('BACKUP_SCHEDULE', '0 3 30 2 *', '0 3 * * 1-5')):
            with self.subTest(name=name):
                result = self.guard(**{name: valid})
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                result = self.guard(**{name: invalid})
                self.assertNotEqual(0, result.returncode, result.stdout)
                self.assertIn(name, result.stdout)


class BackupRetentionSetupTests(SelfhostSetupFixture):
    def answers(self, retention):
        driver = runpy.run_path(str(ROOT / 'tests/smoke/selfhost_release_setup.py'))
        text = driver['setup_answers'](mode=driver['SetupMode'].BEHIND_PROXY, public_host='chronicle.study-host.org',
                                       password='synthetic-dashboard-password', monitoring=False)
        chosen = '\n'.join(driver['BACKUP_RETENTION']) + '\n'
        self.assertTrue(text.endswith(chosen))
        return text[:-len(chosen)] + '\n'.join(retention) + '\n'

    def setup(self, retention):
        return run(['bash', str(self.host / 'chronicle'), 'setup'], input=self.answers(retention), env=self.environment,
                   capture=True, stderr=subprocess.PIPE, timeout=20)

    def test_piped_setup_records_the_chosen_retention_and_never_supplies_one(self):
        from chronicle_ops.envfile import read_env, value
        refused = self.setup(('', '', '', ''))
        self.assertNotEqual(0, refused.returncode, refused.stdout)
        self.assertIn('Setup needs an answer for Daily backups, in days', refused.stderr + refused.stdout)
        self.assertFalse((self.host / '.env').exists())
        refused = self.setup(('7', 'weekly', '6', 'all'))
        self.assertNotEqual(0, refused.returncode)
        self.assertIn('Setup cannot read the answer for Weekly backups, in weeks', refused.stderr + refused.stdout)
        self.assertIn('all, or a whole number', refused.stderr + refused.stdout)
        accepted = self.setup(('3', 'all', '12', 'all'))
        self.assertEqual(0, accepted.returncode, accepted.stderr + accepted.stdout)
        settings = read_env(self.host / '.env')
        self.assertEqual(('3', 'all', '12', 'all'), tuple(value(settings, key) for key in (
            'BACKUP_KEEP_DAYS', 'BACKUP_KEEP_WEEKS', 'BACKUP_KEEP_MONTHS', 'PRE_OP_BACKUP_KEEP_DAYS')))

    def test_retention_prompt_says_what_zero_keeps(self):
        # find -mtime +0 (days) and +1 (weeks/months) leave only the newest dump of a tier.
        accepted = self.setup(('0', '0', '0', 'all'))
        self.assertEqual(0, accepted.returncode, accepted.stderr + accepted.stdout)
        self.assertIn('0 keeps only the newest backup of that kind', accepted.stdout)


class InterruptedSetupTests(SelfhostSetupFixture):
    def test_setup_killed_at_the_storage_check_leaves_nothing_to_delete_by_hand(self):
        bin_dir = self.host.parent / 'bin'
        reached = self.host.parent / 'storage-check-reached'
        storage_probe = bin_dir / ('df' if sys.platform == 'darwin' else 'findmnt')
        encrypted = storage_probe.read_text()
        # The storage-encryption check is the last wait before setup finishes publishing settings.
        storage_probe.write_text(f'#!/usr/bin/env bash\n: >{shlex.quote(str(reached))}\nexec sleep 60\n')
        process = subprocess.Popen(['bash', str(ROOT / 'tests/security/lib/selfhost-fixtures.sh'), 'run-setup',
                                    str(self.host), 'false'], env=self.environment, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.monotonic() + 20
            while not reached.exists():
                self.assertIsNone(process.poll(), 'setup finished before its storage check')
                self.assertLess(time.monotonic(), deadline, 'setup never reached its storage check')
                time.sleep(0.05)
            self.assertTrue((self.host / '.env').exists())
        finally:
            os.killpg(process.pid, signal.SIGKILL)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.fail('setup was still running 30 seconds after SIGKILL to its process group')
        storage_probe.write_text(encrypted)
        from chronicle_ops.database_identity import FRESH, MARKER, recorded
        self.assertEqual(FRESH, recorded(self.host))
        marker = self.host / MARKER
        self.assertEqual([marker], list(marker.parent.iterdir()))
        self.assertEqual([], [path for path in self.host.glob('.chronicle-*')
                              if path not in (self.host / '.chronicle-stopped', marker.parent)])
        self.run_setup(rerun=True)
