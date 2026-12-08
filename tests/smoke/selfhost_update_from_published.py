"""Update a published self-host release to this checkout with the operator's own `./chronicle update`.

The drill installs the published bundle behind a load balancer (behind-proxy mode, pool listener TLS on, the
setup default), updates it to a candidate built from this checkout, and checks what an operator whose load
balancer still speaks TLS 1.2 to the pool depends on:

- The published archive verifies with the release keys this checkout ships (Ed25519 and SLH-DSA).
- Before and after the update, a TLS-1.2-only client (a load balancer's server side, as BIG-IP's server SSL
  profiles ship) reaches the pool listener's /health with the stack's internal CA and gets 2xx (204 from its readiness route). After the
  update a TLS 1.3 client gets X25519MLKEM768 from the same listener.
- The update writes POOL_LISTENER_MIN_TLS=tls1.2 itself; nobody edits .env.
- The JWT_SECRET the published release generated keeps working without `rotate-secret`: a dashboard session
  saved before the update still reads its study afterwards, and the password signs in again.
- With --rs256, JWT_ALGORITHM=RS256 is written into the installed .env first (an operator who copied it from
  the Docker stacks): the update still succeeds and the backend never receives the setting.

Only the two release-key files of the installed bundle are replaced, with drill keys that sign the candidate;
the candidate's images are built from this checkout and served by a loopback registry. Everything runs in one
Compose project (--project) that is removed with its volumes at the end, pass or fail.

    gh release download 2026.12.7 -R uzaira0/methodic -p 'chronicle-selfhost-*' -D <dir>
    python3 tests/smoke/selfhost_update_from_published.py <dir> --work <empty directory> [--rs256]
"""

import argparse
import functools
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'selfhost'), str(ROOT / 'tests/selfhost-py'), str(ROOT / 'tests/smoke')]

import egress_stack
from chronicle_ops import release, slh_signature
from chronicle_ops.common import after_compose
from chronicle_ops.env_migration import compose_names
from chronicle_ops.envfile import read_env, set_env_values, value
from chronicle_ops.images import SOURCE_IMAGES
from chronicle_ops.migrations import migration_hashes
from selfhost_fixture import bundle_fixture_files, disposable_project_volumes
from selfhost_release_setup import SetupMode, release_environment, setup_release
from slh_fixture import slh_keygen, slh_sign

PASSWORD = 'published-update-drill-password'  # synthetic, this disposable project only
DOMAIN = 'update-drill.chronicle-selfhost.net'
BACKUP_WAIVER = 'synthetic-update-drill-fixture-no-study-data'
REGISTRY_IMAGE = 'registry:2.8.3'
HEALTH_REQUEST = f'GET /health HTTP/1.1\r\nHost: {DOMAIN}\r\nConnection: close\r\n\r\n'.encode()
GROUP = re.compile(r'Negotiated TLS1\.3 group: (\S+)|Peer Temp Key: (?:ECDH, )?([A-Za-z0-9-]+),')


class QuietHTTP(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def step(message):
    print(f'== {message}', flush=True)


def run(command, *, cwd=None, env=None, timeout=600, stdin=None, check=True, quiet=False):
    result = subprocess.run(command, check=False, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=timeout)
    if not quiet or result.returncode:
        sys.stdout.write(result.stdout + result.stderr)
        sys.stdout.flush()
    if check and result.returncode:
        raise SystemExit(f'failed ({result.returncode}): {" ".join(map(str, command[:3]))} ...')
    return result


class Drill:
    def __init__(self, args):
        self.args = args
        self.work = args.work.resolve()
        self.project = args.project
        self.registry = f'{self.project}-registry'
        self.http_port, self.internal_port, self.grafana_port, self.proxy_port = egress_stack.free_ports(4)
        self.balancer = f'{self.project}-load-balancer'
        self.openssl = shutil.which(args.openssl) or args.openssl
        self.pushed = []
        self.selfhost = None  # the release directory that owns the deployment, once there is one

    # -- published release -------------------------------------------------------------------------------

    def published_archive(self):
        archives = sorted(self.args.published.glob('chronicle-selfhost-*.tar.gz'))
        if len(archives) != 1:
            raise SystemExit(f'expected one chronicle-selfhost-<version>.tar.gz in {self.args.published}')
        archive = archives[0]
        checksum = archive.with_name(archive.name + '.sha256')
        builder = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        builder['require_archive_checksum'](archive, checksum)
        builder['verify_release_signature'](checksum, Path(str(checksum) + '.sig'), ROOT / 'selfhost/release-signing.pub',
                                            Path(str(checksum) + slh_signature.SUFFIX), ROOT / 'selfhost' / slh_signature.PUBLIC_KEY)
        version = archive.name.removeprefix('chronicle-selfhost-').removesuffix('.tar.gz')
        step(f'published {archive.name} verifies with this checkout\'s Ed25519 and SLH-DSA release keys')
        return archive, version

    def install(self, archive, version):
        target = self.work / 'install'
        target.mkdir()
        with tarfile.open(archive) as bundle:
            bundle.extractall(target, filter='data')
        selfhost = target / f'chronicle-selfhost-{version}' / 'selfhost'
        environment = dict(os.environ, COMPOSE_PROJECT_NAME=self.project, HTTP_PORT=str(self.http_port),
                           INTERNAL_PORT=str(self.internal_port), GRAFANA_PORT=str(self.grafana_port), DOMAIN=DOMAIN)
        step(f'./chronicle setup ({version}, behind-proxy, pool listener TLS on)')
        setup_release(selfhost, mode=SetupMode.BEHIND_PROXY, public_host=DOMAIN, password=PASSWORD, monitoring=False,
                      environment=environment, backup_storage_encryption_waiver=BACKUP_WAIVER, capture=True)
        if self.args.rs256:
            env_file = selfhost / '.env'
            env_file.write_text(set_env_values(env_file.read_text(), {'JWT_ALGORITHM': 'RS256'}, require_existing=False))
            step('JWT_ALGORITHM=RS256 added to the installed .env')
        self.load_balancer(selfhost)
        step(f'./chronicle up ({version})')
        self.selfhost = selfhost
        run(['./chronicle', 'up', '--no-reconcile'], cwd=selfhost, env=self.operator_environment(), timeout=2400)
        return selfhost

    def load_balancer(self, selfhost):
        """The operator's load balancer, as BIG-IP with TLS 1.3 disabled in its server SSL profile: HAProxy terminates
        public HTTPS for DOMAIN and reaches the pool listener over TLS 1.2 only. `./chronicle up` and `update` check
        public HTTPS through it; curl reaches it through $CURL_HOME/.curlrc, as in selfhost-release-smoke.sh."""
        fixture = self.work / 'load-balancer'
        fixture.mkdir()
        run(['bash', '-c', 'source "$0" && fixture_ca "$1" update-drill-CA && fixture_leaf "$1" lb "$2"',
             str(ROOT / 'tests/security/lib/fixture-pki.sh'), str(fixture), DOMAIN], quiet=True)
        (fixture / 'lb.pem').write_text((fixture / 'lb.crt').read_text() + (fixture / 'lb.key').read_text())
        # The pool CA does not exist until the first `up`; the drill's own probes verify the pool against it.
        (fixture / 'lb.cfg').write_text(f'''global
    maxconn 128
defaults
    mode http
    timeout connect 5s
    timeout client 300s
    timeout server 300s
frontend public
    bind 127.0.0.1:{self.proxy_port} ssl crt /fixture/lb.pem
    http-request set-header X-Forwarded-For %[src]
    http-request set-header X-Forwarded-Proto https
    default_backend pool
backend pool
    server web 127.0.0.1:{self.http_port} ssl verify none sni str(localhost) ssl-max-ver TLSv1.2
''')
        image = re.search(r'^\s*image: (tecnativa/docker-socket-proxy\S+)$', (selfhost / 'overlays/monitoring.yml').read_text(), re.MULTILINE)[1]
        run(['docker', 'run', '-d', '--name', self.balancer, '--network', 'host', '--read-only', '--cap-drop', 'ALL',
             '--user', f'{os.getuid()}:{os.getgid()}', '-v', f'{fixture}:/fixture:ro', '--entrypoint', 'haproxy', image,
             '-W', '-db', '-f', '/fixture/lb.cfg'], quiet=True)
        home = self.work / 'curl-home'
        home.mkdir(mode=0o700)
        (home / '.curlrc').write_text(f'connect-to = {DOMAIN}:443:127.0.0.1:{self.proxy_port}\ncacert = {fixture / "ca.crt"}\n')
        self.curl_home = home
        step(f'load balancer: public HTTPS {DOMAIN} -> 127.0.0.1:{self.proxy_port} -> pool 127.0.0.1:{self.http_port}, TLS 1.2 only')

    def operator_environment(self, **extra):
        return dict(release_environment(os.environ), CHRONICLE_RECONCILE_ENABLED='false', START_WAIT_TIMEOUT_SECONDS='600',
                    CURL_HOME=str(self.curl_home), **extra)

    # -- candidate -----------------------------------------------------------------------------------------

    def candidate_images(self):
        step('building every first-party image from this checkout')
        tags = egress_stack.images(ROOT)
        run(['docker', 'run', '-d', '--name', self.registry, '--label', f'com.docker.compose.project={self.project}',
             '-p', '127.0.0.1::5000', REGISTRY_IMAGE], quiet=True)
        port = run(['docker', 'port', self.registry, '5000/tcp'], quiet=True).stdout.strip().rsplit(':', 1)[1]
        for _ in range(60):
            if run(['curl', '-fsS', '-o', '/dev/null', f'http://127.0.0.1:{port}/v2/'], check=False, quiet=True).returncode == 0:
                break
            time.sleep(1)
        pins = {}
        for image in SOURCE_IMAGES:
            name = f'127.0.0.1:{port}/chronicle-selfhost-{image.component}:drill'
            run(['docker', 'tag', tags[image.variable], name], quiet=True)
            pushed = run(['docker', 'push', name], quiet=True, timeout=1800).stdout
            digest = re.findall(r'digest: (sha256:[0-9a-f]{64})', pushed)[-1]
            self.pushed.append(name)
            pins[image.component] = f'127.0.0.1:{port}/chronicle-selfhost-{image.component}@{digest}'
        step('candidate images: ' + ', '.join(sorted(pins.values())))
        return pins

    def candidate(self, version, previous):
        http = self.work / 'http'
        http.mkdir()
        keys = self.work / 'keys'
        keys.mkdir(mode=0o700)
        key, slh_key = keys / 'drill-signing-key', keys / 'drill-slh-key'
        run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'update-drill', '-f', str(key)], quiet=True)
        slh_keygen(slh_key, keys / 'drill-slh-key.pub')
        images = self.candidate_images()
        builder = runpy.run_path(str(ROOT / 'scripts/build-selfhost-release.py'))
        revision = run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], quiet=True).stdout.strip()
        args = SimpleNamespace(source_revision=revision, public_revision=None,
                               inputs_tree=builder['source_inputs_tree'](ROOT, revision),
                               source_date_epoch=int(time.time()), release_slh_verify_key=keys / 'drill-slh-key.pub',
                               migrations=migration_hashes(ROOT))
        staging = self.work / 'staging'
        (staging / 'published').mkdir(parents=True)
        name = f'chronicle-selfhost-{version}'
        bundle = staging / name
        tracked = builder['tracked_source_paths'](ROOT) | {'selfhost/' + path for path in bundle_fixture_files(builder)}
        builder['copy_bundle_inputs'](bundle, args, tracked)
        shutil.copy2(str(key) + '.pub', bundle / 'selfhost/release-signing.pub')
        changelog = (ROOT / 'CHANGELOG.md').read_text().replace('## [Unreleased]', f'## [{version}]', 1)
        (bundle / 'CHANGELOG.md').write_text(changelog)
        builder['render_bundle'](bundle, args, images, version)
        builder['require_offline_links'](bundle)
        archive, checksum = http / (name + '.tar.gz'), http / (name + '.tar.gz.sha256')
        builder['publish_bundle'](bundle, args, staging / 'published' / name, archive, checksum)
        run(['ssh-keygen', '-Y', 'sign', '-n', release.RELEASE_SIGNER, '-f', str(key), str(checksum)], quiet=True)
        slh_sign(slh_key, checksum)
        for path in self.args.published.glob('chronicle-selfhost-*.tar.gz*'):
            shutil.copy2(path, http / path.name)
        # The installed release trusts the drill keys instead of the release keys: the drill cannot sign with those.
        shutil.copy2(str(key) + '.pub', previous / 'release-signing.pub')
        shutil.copy2(keys / 'drill-slh-key.pub', previous / slh_signature.PUBLIC_KEY)
        step(f'candidate {name} built from {revision} and signed with the drill keys the installed release now trusts')
        return http

    def serve(self, http, versions):
        server = ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(QuietHTTP, directory=str(http)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        (http / 'catalog.json').write_text(json.dumps([
            {'tag_name': version, 'draft': False, 'prerelease': False,
             'assets': [{'name': path.name, 'browser_download_url': f'{url}/{path.name}'}
                        for path in sorted(http.glob(f'chronicle-selfhost-{version}.tar.gz*'))]}
            for version in versions]))
        return server, url + '/catalog.json'

    # -- checks --------------------------------------------------------------------------------------------

    def state(self, selfhost):
        return (selfhost / value(read_env(selfhost / '.env'), 'CHRONICLE_STATE_DIR', '.')).resolve()

    def pool_probe(self, selfhost, label, *options):
        """openssl s_client to the pool listener's /health, verified against the stack's internal CA."""
        ca = self.state(selfhost) / 'tls/internal-ca.crt'
        result = subprocess.run([self.openssl, 's_client', '-connect', f'127.0.0.1:{self.http_port}', '-servername', DOMAIN,
                                 '-CAfile', str(ca), '-verify_return_error', '-brief', '-ign_eof', *options],
                                input=HEALTH_REQUEST, capture_output=True, timeout=60, check=False)
        output = (result.stdout + result.stderr).decode(errors='replace')
        protocol = re.search(r'Protocol version: (\S+)', output)
        group = GROUP.search(output)
        status = re.search(r'^HTTP/1\.1 (\d{3})', output, re.MULTILINE)
        verified = 'Verification: OK' in output
        print(f'pool listener 127.0.0.1:{self.http_port}, {label}: protocol {protocol and protocol[1]}, key exchange '
              f'{group and (group[1] or group[2])}, certificate verification {"OK" if verified else "FAILED"}, '
              f'GET /health -> {status and status[1]}', flush=True)
        if not (protocol and status and status[1].startswith('2') and verified):
            print(output, flush=True)
            raise SystemExit(f'pool listener refused the {label}')
        return protocol[1], group and (group[1] or group[2])

    def public_probe(self):
        """Public HTTPS /health through the load balancer, which reaches the pool over TLS 1.2 only."""
        code = run(['curl', '-sS', '--connect-timeout', '5', '--max-time', '30', '-o', '/dev/null', '-w', '%{http_code}',
                    f'https://{DOMAIN}/health'], env=dict(os.environ, CURL_HOME=str(self.curl_home)), quiet=True).stdout
        print(f'public https://{DOMAIN}/health through the TLS-1.2-to-pool load balancer -> {code}', flush=True)
        if not code.startswith('2'):
            raise SystemExit('the load balancer does not reach the pool listener')

    def dashboard(self, selfhost, *arguments):
        ca = self.state(selfhost) / 'tls/dashboard-ca.crt'
        return run([sys.executable, str(ROOT / 'tests/deployment/selfhost-client.py'),
                    '--management', f'https://127.0.0.1:{self.internal_port}', '--ca', str(ca),
                    '--records', str(self.work / 'records.json'), *arguments], stdin=PASSWORD + '\n', timeout=180).stdout.strip()

    def jwt_secret_length(self, selfhost):
        return len(value(read_env(selfhost / '.env'), 'JWT_SECRET', ''))

    def backend_environment_names(self):
        container = run(['docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={self.project}',
                         '--filter', 'label=com.docker.compose.service=backend'], quiet=True).stdout.split()
        names = run(['docker', 'inspect', '--format', '{{range .Config.Env}}{{println .}}{{end}}', *container],
                    quiet=True).stdout.splitlines()
        return {line.partition('=')[0] for line in names if line}

    def crontab(self):
        if not shutil.which('crontab'):
            return ''
        result = subprocess.run(['crontab', '-l'], capture_output=True, text=True, timeout=30, check=False)
        return result.stdout if result.returncode == 0 else ''

    # -- the drill -------------------------------------------------------------------------------------------

    def drill(self):
        crontab = self.crontab()
        archive, published = self.published_archive()
        previous = self.install(archive, published)
        step(f'before the update ({published})')
        self.pool_probe(previous, 'TLS-1.2-only client', '-tls1_2')
        self.public_probe()
        length = self.jwt_secret_length(previous)
        print(f'JWT_SECRET from {published} setup: {length} characters ({"HS512" if length >= 64 else "HS256"} length)')
        self.dashboard(previous, '--create-study')
        self.dashboard(previous, '--session-save', str(self.work / 'session.json'))
        print('dashboard: study created, session saved', flush=True)
        candidate = self.args.candidate_version
        http = self.candidate(candidate, previous)
        server, catalog = self.serve(http, [published, candidate])
        try:
            step(f'./chronicle update ({published} -> {candidate}), run from the installed {published} directory')
            run(['./chronicle', 'update'], cwd=previous, timeout=5400,
                env=self.operator_environment(CHRONICLE_RELEASES_URL=catalog))
        finally:
            server.shutdown()
            server.server_close()
        active = Path((self.state(previous) / release.OWNER_FILE).read_text().strip())
        self.selfhost = active
        settings = read_env(active / '.env')
        step(f'after the update: {active} owns the deployment')
        print(f'RELEASE_VERSION={value(settings, "RELEASE_VERSION")}')
        print(f'POOL_LISTENER_MIN_TLS={value(settings, "POOL_LISTENER_MIN_TLS")} (written by the update; .env not edited)')
        if value(settings, 'RELEASE_VERSION') != candidate or value(settings, 'POOL_LISTENER_MIN_TLS') != 'tls1.2':
            raise SystemExit('the update did not reach the candidate with POOL_LISTENER_MIN_TLS=tls1.2')
        self.pool_probe(active, 'TLS-1.2-only client', '-tls1_2')
        self.public_probe()
        _, group = self.pool_probe(active, 'TLS 1.3 client offering X25519MLKEM768 and X25519', '-tls1_3',
                                   '-groups', '*X25519MLKEM768:*X25519')
        if group != 'X25519MLKEM768':
            raise SystemExit(f'TLS 1.3 on the pool listener negotiated {group}, not X25519MLKEM768')
        after = self.jwt_secret_length(active)
        print(f'JWT_SECRET after the update: {after} characters ({"unchanged" if after == length else "CHANGED"})')
        state = self.dashboard(active, '--session-check', str(self.work / 'session.json'))
        print(f'dashboard session saved before the update: {state}')
        if state != 'valid' or after != length:
            raise SystemExit('the dashboard session from before the update no longer works')
        self.dashboard(active, '--assert-study')  # prints its PASS line
        if self.args.rs256:
            names = self.backend_environment_names()
            print(f'JWT_ALGORITHM in the updated .env: {value(settings, "JWT_ALGORITHM")!r}; '
                  f'passed to the backend container: {"JWT_ALGORITHM" in names or "CHRONICLE_SECURITY_JWT_ALGORITHM" in names}')
            if 'JWT_ALGORITHM' in names or 'CHRONICLE_SECURITY_JWT_ALGORITHM' in names:
                raise SystemExit('the backend receives JWT_ALGORITHM')
        if self.crontab() != crontab:
            raise SystemExit('the drill changed the operator crontab')
        step('PASS')

    def cleanup(self):
        step(f'removing Compose project {self.project}, its volumes, the registry and the pushed tags')
        if self.selfhost is not None:
            anonymous = disposable_project_volumes(self.project)
            # The release directory's .env names its Compose files (COMPOSE_FILE), as for the operator.
            command, environment = release.release_command(
                self.selfhost, self.project, compose_names(read_env(self.selfhost / '.env'), self.selfhost))
            subprocess.run([*command, 'down', '--volumes', '--remove-orphans'], cwd=self.selfhost, env=environment,
                           timeout=600, check=False)
            after_compose(self.project, anonymous)
        for container in (self.registry, self.balancer):
            subprocess.run(['docker', 'rm', '-fv', container], capture_output=True, timeout=120, check=False)
        for name in self.pushed:
            subprocess.run(['docker', 'image', 'rm', name], capture_output=True, timeout=120, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('published', type=Path, help='directory with the published archive, .sha256, .sig and .slh-dsa')
    parser.add_argument('--work', type=Path, required=True, help='empty directory for the installation and candidate')
    parser.add_argument('--project', default='chronicle-published-update-drill')
    parser.add_argument('--candidate-version', default=None, help='default: the release after the published one')
    parser.add_argument('--rs256', action='store_true', help='leave JWT_ALGORITHM=RS256 in the installed .env')
    parser.add_argument('--openssl', default='openssl', help='OpenSSL 3.5 or later (it names the ML-KEM group)')
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    if any(args.work.iterdir()):
        parser.error(f'{args.work} is not empty')
    if args.candidate_version is None:
        from test_forward_update import next_version
        published = sorted(args.published.glob('chronicle-selfhost-*.tar.gz'))
        args.candidate_version = next_version(published[0].name.removeprefix('chronicle-selfhost-').removesuffix('.tar.gz'))
    drill = Drill(args)
    try:
        drill.drill()
    finally:
        drill.cleanup()


if __name__ == '__main__':
    main()
