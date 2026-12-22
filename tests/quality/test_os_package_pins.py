#!/usr/bin/env python3
"""OS packages in release images enter only at pinned versions older than the dependency wait.

- Every release Dockerfile (chronicle_ops.images.SOURCE_IMAGES, all stages) installs, upgrades or
  downloads distribution packages only through selfhost/os-packages/ (no bare `apk upgrade`,
  `apk add`, `apt-get install|download|upgrade`, `dnf|yum|microdnf install|upgrade`), each helper
  bind-mounted from that directory, every --add with a pin.
- scripts/check-dependency-age.py reads those pins and fails a changed one that is younger than its
  wait, counts a new --pin name as a new package name, and an --upgrade as a change of a known one.
- The registry publish-time parsers (APK index `t:`, snapshot.debian.org first_seen, Launchpad
  date_published, UBI primary.xml) and the pin proposer's dependency closure, on fixtures.
- With Docker, apk-install-aged.sh in the pinned Alpine base: a full closure installs; an unpinned
  dependency, a vanished --pin, a wrong branch and a misplaced --pin/--upgrade fail; a vanished
  --upgrade fails unless the base already provides the exact pin.
"""
import contextlib
import datetime as dt
import gzip
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'selfhost'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import itertools

import os_packages
from chronicle_ops.images import SOURCE_IMAGES
from fixture_images import DEBIAN_13_SLIM

spec = importlib.util.spec_from_file_location('check_dependency_age', ROOT / 'scripts/check-dependency-age.py')
gate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gate  # dataclasses look their module up here (3.12/3.13)
spec.loader.exec_module(gate)
pins_spec = importlib.util.spec_from_file_location('os_package_pins', ROOT / 'scripts/os-package-pins.py')
pins_tool = importlib.util.module_from_spec(pins_spec)
sys.modules[pins_spec.name] = pins_tool  # dataclasses look their module up here (3.12/3.13)
pins_spec.loader.exec_module(pins_tool)

RELEASE_DOCKERFILES = sorted({(ROOT / 'selfhost' / image.dockerfile).resolve() for image in SOURCE_IMAGES})
BARE_INSTALL = re.compile(r'\b(apk\s+(add|upgrade|fix)|apt-get\s+(install|upgrade|dist-upgrade|download)|'
                          r'apt\s+(install|upgrade)|(dnf|yum|microdnf)\s+(-y\s+)?(install|upgrade|update|reinstall|downgrade))\b')


def instructions(text: str) -> list[str]:
    """Dockerfile instructions with continuation lines joined and comments dropped."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith('#')]
    return [part.strip() for part in re.sub(r'\\\n', ' ', '\n'.join(lines)).splitlines() if part.strip()]


class ReleaseDockerfileTests(unittest.TestCase):
    def test_the_release_dockerfiles_are_the_seven_images(self):
        self.assertEqual(7, len(RELEASE_DOCKERFILES))

    def test_only_portable_release_compiler_stages_use_the_build_platform(self):
        native = {(dockerfile.name, line.split()[-1]) for dockerfile in RELEASE_DOCKERFILES
                  for line in instructions(dockerfile.read_text()) if line.startswith('FROM --platform=$BUILDPLATFORM ')}
        self.assertEqual({('Dockerfile.backend', 'builder'), ('Dockerfile.frontend', 'builder'),
                          ('Dockerfile.caddy', 'builder'), ('Dockerfile.grafana', 'server')}, native)

    def test_no_release_dockerfile_installs_a_package_outside_the_helpers(self):
        for dockerfile in RELEASE_DOCKERFILES:
            for instruction in instructions(dockerfile.read_text()):
                with self.subTest(dockerfile=dockerfile.name, instruction=instruction[:80]):
                    self.assertNotRegex(instruction, BARE_INSTALL)

    def test_every_helper_call_is_bind_mounted_and_every_add_is_pinned(self):
        calls = 0
        for dockerfile in RELEASE_DOCKERFILES:
            text = dockerfile.read_text()
            for call in os_packages.helper_calls(text):
                calls += 1
                with self.subTest(dockerfile=dockerfile.name, helper=call.helper):
                    self.assertRegex(text, rf'--mount=type=bind,source=(selfhost/)?os-packages/{re.escape(call.helper)},'
                                           rf'target=/usr/local/sbin/{re.escape(call.helper)}')
                    sections = call.sections
                    pinned = {os_packages.split_pin(w)[0] for w in sections['pin'] + sections['upgrade']}
                    self.assertEqual([], [name for name in sections['add'] if name not in pinned])
                    self.assertTrue(all('=' in w for w in sections['pin'] + sections['upgrade']))
                    self.assertTrue(call.stage_from and '@sha256:' in call.stage_from, call.stage_from)
        # Backend (builder and runtime), frontend, Caddy, Grafana, backup (builder apt, runtime dnf), Fluent Bit
        # and Postgres (dnf). The two dnf calls take Red Hat's fixed glibc, which Percona 18.7.1-2 predates.
        self.assertEqual(9, calls)

    def test_each_helper_exists_and_is_posix_sh(self):
        for helper in os_packages.HELPERS:
            text = (ROOT / 'selfhost/os-packages' / helper).read_text()
            self.assertTrue(text.startswith('#!/bin/sh\n'), helper)


SANDBOX_DOCKERFILES = sorted((ROOT / 'scripts/sandbox').glob('Dockerfile.*'))


class SandboxDockerfileTests(unittest.TestCase):
    """The dependency sandbox images (scripts/deps-sandbox.sh) take OS packages through the same helpers.

    Their build context is scripts/sandbox, so the helpers come from the os-packages build context
    deps-sandbox.sh passes (selfhost/os-packages)."""

    def test_the_sandbox_dockerfiles_are_the_three_images(self):
        self.assertEqual(['Dockerfile.deps', 'Dockerfile.gate', 'Dockerfile.jdk'], [p.name for p in SANDBOX_DOCKERFILES])

    def test_no_sandbox_dockerfile_installs_a_package_outside_the_helpers(self):
        for dockerfile in SANDBOX_DOCKERFILES:
            for instruction in instructions(dockerfile.read_text()):
                with self.subTest(dockerfile=dockerfile.name, instruction=instruction[:80]):
                    self.assertNotRegex(instruction, BARE_INSTALL)

    def test_every_sandbox_helper_call_is_mounted_from_the_os_packages_context_and_pinned(self):
        for dockerfile in SANDBOX_DOCKERFILES:
            text = dockerfile.read_text()
            calls = os_packages.helper_calls(text)
            with self.subTest(dockerfile=dockerfile.name):
                self.assertEqual(1, len(calls))
            for call in calls:
                with self.subTest(dockerfile=dockerfile.name, helper=call.helper):
                    self.assertRegex(text, rf'--mount=type=bind,from=os-packages,source={re.escape(call.helper)},'
                                           rf'target=/usr/local/sbin/{re.escape(call.helper)}')
                    sections = call.sections
                    pinned = {os_packages.split_pin(w)[0] for w in sections['pin'] + sections['upgrade']}
                    self.assertTrue(sections['add'])
                    self.assertEqual([], [name for name in sections['add'] if name not in pinned])
                    self.assertTrue(call.stage_from and '@sha256:' in call.stage_from, call.stage_from)

    def test_the_deps_image_fetches_the_gate_images_yq(self):
        """Debian's yq package is another program, so Dockerfile.deps fetches mikefarah's release as
        Dockerfile.gate does: the same version and the same checksum for each architecture."""
        def yq(name):
            text = (ROOT / 'scripts/sandbox' / name).read_text()
            sums = {arch: re.search(r'yq_sum=([0-9a-f]{64})', block).group(1)
                    for arch, block in re.findall(r'\b(arm64|amd64)\)(.*?);;', text, re.DOTALL)}
            return re.findall(r'depName=mikefarah/yq\nARG YQ_TAG=(v[\d.]+)\n', text), sums
        deps, gate = yq('Dockerfile.deps'), yq('Dockerfile.gate')
        self.assertEqual(['v4.54.1'], deps[0])
        self.assertEqual(deps[0], gate[0])
        self.assertEqual({'arm64', 'amd64'}, set(deps[1]))
        self.assertEqual(deps[1], gate[1])

    def test_the_jdk_image_default_is_the_backend_builder(self):
        """os-package-pins.py resolves Dockerfile.jdk's pins against FROM ${JDK_IMAGE}'s default, and
        deps-sandbox.sh builds it from docker/Dockerfile.backend's builder: the two must be one image."""
        builder = os_packages.helper_calls((ROOT / 'docker/Dockerfile.backend').read_text())[0].stage_from
        for name in ('Dockerfile.jdk', 'Dockerfile.gate'):
            with self.subTest(dockerfile=name):
                self.assertIn(f'ARG JDK_IMAGE={builder}\n', (ROOT / 'scripts/sandbox' / name).read_text())


class ParserTests(unittest.TestCase):
    DOCKERFILE = textwrap.dedent('''\
        FROM alpine:3.24@sha256:{a} AS base
        # RUN sh /usr/local/sbin/apk-install-aged.sh v3.24 --pin ignored=1
        RUN --mount=type=bind,source=os-packages/apk-install-aged.sh,target=/usr/local/sbin/apk-install-aged.sh \\
            sh /usr/local/sbin/apk-install-aged.sh v3.24 \\
              --add gettext \\
              --pin gettext=1.0-r0 libintl=1.0-r0 \\
              --upgrade tzdata=2026f-r0 && \\
            addgroup -S app
        FROM debian:13-slim@sha256:{b}
        RUN --mount=type=bind,source=os-packages/apt-install-aged.sh,target=/usr/local/sbin/apt-install-aged.sh \\
            sh /usr/local/sbin/apt-install-aged.sh debian 20261023T000000Z --download \\
              --pin libbrotli1=1.1.0-2+deb13u1
        ''').format(a='a' * 64, b='b' * 64)

    def test_calls_sections_and_stages(self):
        calls = os_packages.helper_calls(self.DOCKERFILE)
        self.assertEqual(['apk-install-aged.sh', 'apt-install-aged.sh'], [c.helper for c in calls])
        apk, apt = calls
        self.assertEqual(['v3.24'], apk.sections['positional'])
        self.assertEqual(['gettext'], apk.sections['add'])
        self.assertEqual(['tzdata=2026f-r0'], apk.sections['upgrade'])
        self.assertTrue(apk.stage_from.startswith('alpine:3.24@'))
        self.assertEqual(['--download'], apt.sections['flags'])
        self.assertTrue(apt.stage_from.startswith('debian:13-slim@'))

    def test_a_stage_from_an_arg_resolves_to_its_default(self):
        text = textwrap.dedent('''\
            ARG BASE=alpine:3.24@sha256:{a}
            FROM ${{BASE}}
            RUN --mount=type=bind,from=os-packages,source=apk-install-aged.sh,target=/usr/local/sbin/apk-install-aged.sh \\
                sh /usr/local/sbin/apk-install-aged.sh v3.24 --add gettext --pin gettext=1.0-r0
            ''').format(a='a' * 64)
        self.assertEqual('alpine:3.24@sha256:' + 'a' * 64, os_packages.helper_calls(text)[0].stage_from)
        self.assertIsNone(os_packages.helper_calls(text.replace('ARG BASE=alpine', 'ARG OTHER=alpine'))[0].stage_from)

    def test_entries_mark_upgrades(self):
        entries, unknown = gate.parse_dockerfile(self.DOCKERFILE, 'Dockerfile')
        self.assertEqual(set(), unknown)
        os_entries = {(e.ecosystem, e.name, e.version, e.path) for e in entries if e.ecosystem != 'oci'}
        self.assertEqual({('apk', 'v3.24/gettext', '1.0-r0', 'Dockerfile'),
                          ('apk', 'v3.24/libintl', '1.0-r0', 'Dockerfile'),
                          ('apk', 'v3.24/tzdata', '2026f-r0', 'Dockerfile (upgrade)'),
                          ('deb', 'debian/libbrotli1', '1.1.0-2+deb13u1', 'Dockerfile')}, os_entries)
        implied = os_packages.implied_base(entries, gate.major, gate.Entry)
        self.assertEqual({('apk', 'v3.24/tzdata', '2026.base-image')}, {(e.ecosystem, e.name, e.version) for e in implied})

    def test_rewrite_replaces_only_the_arguments(self):
        call = os_packages.helper_calls(self.DOCKERFILE)[0]
        text = pins_tool.rewrite(self.DOCKERFILE, call, ['v3.24'],
                                 {'add': ['gettext'], 'pin': ['gettext=1.1-r0', 'libintl=1.1-r0'], 'upgrade': []})
        self.assertIn('sh /usr/local/sbin/apk-install-aged.sh v3.24 \\\n      --add gettext \\\n'
                      '      --pin gettext=1.1-r0 libintl=1.1-r0 && \\\n    addgroup -S app', text)
        self.assertNotIn('tzdata', text)
        self.assertEqual(self.DOCKERFILE.split('FROM debian')[1], text.split('FROM debian')[1])


class AgeGateTests(unittest.TestCase):
    """check-dependency-age.py over a throwaway repository whose Dockerfile pins OS packages."""

    LINE = ('FROM alpine:3.24@sha256:' + 'a' * 64 + '\n'
            'RUN --mount=type=bind,source=os-packages/apk-install-aged.sh,target=/usr/local/sbin/apk-install-aged.sh \\\n'
            '    sh /usr/local/sbin/apk-install-aged.sh v3.24{args}\n')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'repo'
        self.root.mkdir()
        for args in (['init', '-q', '-b', 'main'], ['config', 'user.email', 't@example.invalid'], ['config', 'user.name', 't']):
            subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True)
        self.write(' --upgrade tzdata=2026e-r0')
        subprocess.run(['git', '-C', str(self.root), 'add', '-A'], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.root), 'commit', '-q', '-m', 'base'], check=True, capture_output=True)
        self.fixture = {'times': {}, 'osv': {}}

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, args: str) -> None:
        (self.root / 'Dockerfile').write_text(self.LINE.format(args=args))

    def gate(self) -> tuple[int, str]:
        fixture = Path(self.tmp.name) / 'fixture.json'
        fixture.write_text(json.dumps(self.fixture))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = gate.main(['--root', str(self.root), '--base', 'HEAD', '--today', '2026-11-06',
                              '--lookup-fixture', str(fixture), '--cache', str(Path(self.tmp.name) / 'cache.json')])
        return code, output.getvalue()

    def test_a_young_upgrade_fails_and_an_aged_one_passes(self):
        self.write(' --upgrade tzdata=2026f-r0')
        self.fixture['times']['apk:v3.24/tzdata@2026f-r0'] = '2026-11-05T00:00:00Z Alpine APKINDEX t:'
        code, out = self.gate()
        self.assertEqual(1, code, out)
        self.assertIn('apk:v3.24/tzdata@2026f-r0', out)
        self.assertIn('routine updates wait 7 days', out)
        self.assertNotIn('new package name', out)  # an --upgrade changes a package the base image has
        self.fixture['times']['apk:v3.24/tzdata@2026f-r0'] = '2026-10-20T00:00:00Z Alpine APKINDEX t:'
        code, out = self.gate()
        self.assertEqual(0, code, out)

    def test_a_new_pinned_name_needs_review(self):
        self.write(' --add su-exec --pin su-exec=0.3-r0 --upgrade tzdata=2026e-r0')
        self.fixture['times']['apk:v3.24/su-exec@0.3-r0'] = '2025-10-08T00:00:00Z Alpine APKINDEX t:'
        code, out = self.gate()
        self.assertEqual(1, code, out)
        self.assertIn('apk:v3.24/su-exec@0.3-r0 (Dockerfile): new package name', out)

    def test_an_unanswerable_lookup_is_indeterminate(self):
        self.write(' --upgrade tzdata=2026f-r0')
        code, out = self.gate()
        self.assertEqual(2, code, out)
        self.assertIn('[indeterminate] apk:v3.24/tzdata@2026f-r0', out)


def apkindex(*packages: dict) -> str:
    blocks = []
    for package in packages:
        lines = [f'P:{package["P"]}', f'V:{package["V"]}', f't:{package.get("t", 1700000000)}']
        lines += [f'{key}:{package[key]}' for key in ('D', 'p', 'k') if key in package]
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks) + '\n\n'


class LookupTests(unittest.TestCase):
    def test_apk_time_reads_the_index_build_time(self):
        index = apkindex({'P': 'tzdata', 'V': '2026f-r0', 't': 1793750400})
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w:gz') as tar:
            data = index.encode()
            info = tarfile.TarInfo('APKINDEX')
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        urls = []

        def get(candidates, min_bytes=2, extra=None):
            urls.append(candidates[0])
            return archive.getvalue()

        stamp, source = os_packages.apk_time(gate.Entry('apk', 'v3.24/tzdata', '2026f-r0'), get, {})
        self.assertEqual(dt.datetime(2026, 11, 4, tzinfo=dt.UTC), stamp)
        self.assertIn('APKINDEX t:', source)
        self.assertEqual('https://dl-cdn.alpinelinux.org/alpine/v3.24/main/x86_64/APKINDEX.tar.gz', urls[0])
        with self.assertRaises(LookupError):
            os_packages.apk_time(gate.Entry('apk', 'v3.24/tzdata', '2026e-r0'), get, {})

    def test_deb_time_uses_the_earliest_amd64_first_seen(self):
        debian = {'result': [{'architecture': 'amd64', 'hash': 'h1'}, {'architecture': 'arm64', 'hash': 'h2'}],
                  'fileinfo': {'h1': [{'first_seen': '20261020T090000Z'}, {'first_seen': '20261022T090000Z'}],
                               'h2': [{'first_seen': '20261001T000000Z'}]}}
        stamp, source = os_packages.deb_time(gate.Entry('deb', 'debian/xz-utils', '5.4.1-1+deb12u2'),
                                             lambda urls, **_: debian)
        self.assertEqual(dt.datetime(2026, 10, 20, 9, tzinfo=dt.UTC), stamp)
        self.assertEqual('snapshot.debian.org first_seen', source)
        ubuntu = {'entries': [
            {'binary_package_version': '8.18.0-1ubuntu2.8', 'date_published': '2026-10-21T10:00:00+00:00',
             'distro_arch_series_link': 'https://api.launchpad.net/1.0/ubuntu/resolute/amd64'},
            {'binary_package_version': '8.18.0-1ubuntu2.8', 'date_published': '2026-10-01T10:00:00+00:00',
             'distro_arch_series_link': 'https://api.launchpad.net/1.0/ubuntu/resolute/riscv64'}]}
        stamp, source = os_packages.deb_time(gate.Entry('deb', 'ubuntu/curl', '8.18.0-1ubuntu2.8'),
                                             lambda urls, **_: ubuntu)
        self.assertEqual(dt.datetime(2026, 10, 21, 10, tzinfo=dt.UTC), stamp)
        self.assertEqual('Launchpad date_published', source)

    def test_rpm_time_is_the_later_of_file_and_build_time(self):
        repomd = (b'<repomd xmlns="http://linux.duke.edu/metadata/repo"><data type="primary">'
                  b'<location href="repodata/x-primary.xml.gz"/></data></repomd>')
        primary = gzip.compress(
            b'<metadata xmlns="http://linux.duke.edu/metadata/common"><package type="rpm"><name>expat</name>'
            b'<arch>x86_64</arch><version epoch="0" ver="2.5.0" rel="6.el9_8.7"/>'
            b'<time file="1792540067" build="1792485711"/></package></metadata>')

        def get(urls, min_bytes=2, extra=None):
            return repomd if urls[0].endswith('repomd.xml') else primary

        stamp, source = os_packages.rpm_time(gate.Entry('rpm', 'el9/expat', '2.5.0-6.el9_8.7'), get, {})
        self.assertEqual(dt.datetime.fromtimestamp(1792540067, dt.UTC), stamp)
        self.assertIn('primary.xml', source)


class ProposalTests(unittest.TestCase):
    def test_command_line_help_runs_under_this_interpreter(self):
        result = subprocess.run([sys.executable, pins_tool.__file__, '--help'],
                                capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(0, result.returncode, result.stderr)

    BASE = os_packages.parse_apk_database(apkindex(
        {'P': 'musl', 'V': '1.2.6-r3', 'p': 'so:libc.musl-x86_64.so.1=1'},
        {'P': 'tzdata', 'V': '2026e-r0'}, {'P': 'busybox', 'V': '1.37.0-r31', 'p': '/bin/sh'}))
    INDEX = os_packages.parse_apk_database(apkindex(
        {'P': 'musl', 'V': '1.2.6-r3', 'p': 'so:libc.musl-x86_64.so.1=1'},
        {'P': 'tzdata', 'V': '2026f-r0', 't': 1793750400},
        {'P': 'busybox', 'V': '1.37.0-r32', 't': 1790000000, 'p': '/bin/sh'},
        {'P': 'gettext', 'V': '1.0-r0', 'D': 'so:libc.musl-x86_64.so.1 so:libintl.so.8 /bin/sh', 't': 1776000000},
        {'P': 'libintl', 'V': '1.0-r0', 'p': 'so:libintl.so.8=8.4.0', 't': 1776000000}))

    def test_closure_pins_what_the_base_lacks_and_upgrades_only_aged_versions(self):
        now = dt.datetime(2026, 11, 6, tzinfo=dt.UTC)

        def aged(_name, old, new, built):
            return pins_tool.aged(now, old, new, dt.datetime.fromtimestamp(int(built), dt.UTC))

        pins, upgrades, problems = os_packages.apk_proposal(['gettext'], self.BASE, self.INDEX, aged)
        self.assertEqual(['gettext=1.0-r0', 'libintl=1.0-r0'], pins)
        self.assertEqual(['busybox=1.37.0-r32'], upgrades)  # tzdata 2026f is two days old: the base version stays
        self.assertEqual([], problems)

    def test_refresh_cannot_drop_a_pinned_upgrade_during_the_wait(self):
        call = os_packages.helper_calls(
            'FROM alpine:3.24\nRUN sh /usr/local/sbin/apk-install-aged.sh v3.24 --upgrade busybox=1.37.0-r32\n'
        )[0]
        files = {'/etc/alpine-release': '3.24.4',
                 '/lib/apk/db/installed': apkindex({'P': 'busybox', 'V': '1.37.0-r31'})}
        index = apkindex({'P': 'busybox', 'V': '1.37.0-r35', 't': 1793750400}).encode()
        with mock.patch.object(pins_tool, 'image_files', return_value=files), \
                mock.patch.object(pins_tool, 'fetch', return_value=index):
            _, _, problems = pins_tool.propose_apk(call, dt.datetime(2026, 11, 6, tzinfo=dt.UTC))
            self.assertTrue(any('busybox=1.37.0-r32' in problem for problem in problems), problems)
            _, updated, problems = pins_tool.propose_apk(call, dt.datetime(2026, 11, 13, tzinfo=dt.UTC))
            self.assertEqual([], problems)
            self.assertEqual(['busybox=1.37.0-r35'], updated['upgrade'])

    def test_dnf_reports_missing_and_held_builds_until_an_aged_upgrade_exists(self):
        call = os_packages.helper_calls(
            'FROM percona:19\nRUN sh /usr/local/sbin/dnf-upgrade-aged.sh el9 --upgrade glibc=2.34-290.el9_9.2\n'
        )[0]
        available = {('glibc', '2.34', '290.el9_9.3'): (1793750400, 1793750400)}
        with mock.patch.object(os_packages, 'parse_primary') as lookup:
            for index in ({}, available):
                lookup.return_value = index
                _, held, problems = pins_tool.propose_dnf(call, dt.datetime(2026, 11, 6, tzinfo=dt.UTC))
                self.assertEqual(call.sections['upgrade'], held['upgrade'])
                self.assertTrue(any('glibc=2.34-290.el9_9.2' in problem for problem in problems), problems)
            _, updated, problems = pins_tool.propose_dnf(call, dt.datetime(2026, 11, 13, tzinfo=dt.UTC))
            self.assertEqual([], problems)
            self.assertEqual(['glibc=2.34-290.el9_9.3'], updated['upgrade'])

    def test_a_young_addition_is_a_problem(self):
        now = dt.datetime(2026, 4, 13, tzinfo=dt.UTC)

        def aged(_name, old, new, built):
            return pins_tool.aged(now, old, new, dt.datetime.fromtimestamp(int(built), dt.UTC))

        _, _, problems = os_packages.apk_proposal(['gettext'], self.BASE, self.INDEX, aged)
        self.assertTrue(any('gettext=1.0-r0 has not aged' in p for p in problems), problems)

    def test_debian_versions_compare_as_dpkg_does(self):
        # The fluentbit stage once resolved against a snapshot whose security pocket did not answer and
        # proposed libbrotli1 1.1.0-2+b7, the vulnerable build the deb13u1 pin replaces.
        self.assertEqual(-1, os_packages.debian_compare('1.1.0-2+b7', '1.1.0-2+deb13u1'))
        self.assertEqual(1, os_packages.debian_compare('1:2.53.0-1', '2.60-1'))
        self.assertEqual(-1, os_packages.debian_compare('1.0~rc1-1', '1.0-1'))
        self.assertEqual(0, os_packages.debian_compare('1.0', '1.0-0'))

    def test_a_pin_never_moves_back(self):
        pins, kept = os_packages.never_back(['libbrotli1=1.1.0-2+b7', 'libcurl4t64=8.14.1-2+deb13u8'],
                                            {'libbrotli1': '1.1.0-2+deb13u1', 'libcurl4t64': '8.14.1-2+deb13u7'})
        self.assertEqual(['libbrotli1=1.1.0-2+deb13u1', 'libcurl4t64=8.14.1-2+deb13u8'], pins)
        self.assertEqual(['libbrotli1'], kept)

    def test_snapshots_are_taken_a_full_major_wait_ago(self):
        self.assertEqual('20261023T000000Z', pins_tool.snapshot_now(dt.datetime(2026, 11, 6, 15, tzinfo=dt.UTC)))

    def test_apt_resolution_runs_in_the_sandbox_behind_the_egress_proxy(self):
        """The base image's apt resolves through scripts/deps-sandbox.sh --network registries (the
        allowlisting HTTPS proxy), never on Docker's default network, over HTTPS to the snapshot."""
        call = os_packages.helper_calls(ParserTests.DOCKERFILE)[1]
        image = 'debian@sha256:' + 'c' * 64
        seen = []

        def run(command, **_kwargs):
            seen.append(command)
            return subprocess.CompletedProcess(command, 0, 'pin libbrotli1=1.1.0-2+deb13u1\n', '')

        with mock.patch.object(pins_tool, 'amd64_reference', lambda _reference: image), \
                mock.patch.object(pins_tool.subprocess, 'run', run):
            positional, sections, problems = pins_tool.propose_apt(call, ROOT, dt.datetime(2026, 11, 6, 15, tzinfo=dt.UTC))
        self.assertEqual([], problems)
        self.assertEqual(['libbrotli1=1.1.0-2+deb13u1'], sections['pin'])
        self.assertEqual(['debian', '20261023T000000Z'], positional)
        [command] = seen
        self.assertEqual(['bash', str(ROOT / 'scripts/deps-sandbox.sh')], command[:2])
        options, helper = command[:command.index('--')], command[command.index('--') + 1:]
        pairs = list(itertools.pairwise(options))
        self.assertIn(('--network', 'registries'), pairs)
        self.assertIn(('--base-image', image), pairs)
        self.assertIn(('--platform', 'linux/amd64'), pairs)
        self.assertIn(('--mount', f'{ROOT / "selfhost/os-packages/apt-install-aged.sh"}:/usr/local/sbin/apt-install-aged.sh:ro'),
                      pairs)
        self.assertTrue(any(a == '--mount' and b.endswith(':/etc/ssl/certs/ca-certificates.crt:ro') for a, b in pairs))
        self.assertEqual(['sh', '/usr/local/sbin/apt-install-aged.sh', 'debian', '20261023T000000Z', '--https',
                          '--download', '--resolve', 'libbrotli1'], helper)

    BUILDER = textwrap.dedent('''\
        FROM ubuntu:26.04@sha256:{a} AS builder
        RUN --mount=type=bind,source=os-packages/apt-install-aged.sh,target=/usr/local/sbin/apt-install-aged.sh \\
            sh /usr/local/sbin/apt-install-aged.sh ubuntu 20261109T000000Z \\
              --add git \\
              --pin git=1:2.53.0-1ubuntu1.1 libperl5.40=5.40.1-7ubuntu0.3
        ''').format(a='a' * 64)
    DOWNLOAD = textwrap.dedent('''\
        FROM debian:13-slim@sha256:{b}
        RUN --mount=type=bind,source=os-packages/apt-install-aged.sh,target=/usr/local/sbin/apt-install-aged.sh \\
            sh /usr/local/sbin/apt-install-aged.sh debian SNAPSHOT --download \\
              --pin libpq5=17.12-0+deb13u1 zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1
        ''').format(b='b' * 64)
    ZLIB, ZLIB_NEXT = 'pin zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1', 'pin zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u2'

    def propose_apt(self, dockerfile, now, snapshots):
        """propose_apt with the sandbox replaced by `snapshots`: stamp -> the lines the helper's --resolve
        prints there. Returns (positional, sections, problems, the stamps resolved against in order)."""
        [call] = os_packages.helper_calls(dockerfile)
        asked = []

        def run(command, **_kwargs):
            stamp = command[command.index('--') + 4]  # sh, the helper, the distribution, the snapshot
            asked.append(stamp)
            return subprocess.CompletedProcess(command, 0, ''.join(line + '\n' for line in snapshots[stamp]), '')

        with mock.patch.object(pins_tool, 'amd64_reference', lambda reference: reference), \
                mock.patch.object(pins_tool.subprocess, 'run', run):
            return (*pins_tool.propose_apt(call, ROOT, now), asked)

    def test_the_fallback_is_the_snapshot_resolved_against_when_no_newer_pin_was_kept(self):
        # 2026-11-20, docker/Dockerfile.backend: Ubuntu had replaced libperl5.40 5.40.1-7ubuntu0.3 on
        # 2026-11-10. The snapshot of 14 days before still resolved to the pins, so they stayed, and today's
        # snapshot was written as the place to fetch them from. The build stopped: the pinned build "is in
        # neither the live mirror nor the 20261120T000000Z snapshot".
        pins = ['pin git=1:2.53.0-1ubuntu1.1', 'pin libperl5.40=5.40.1-7ubuntu0.3']
        positional, sections, problems, asked = self.propose_apt(
            self.BUILDER, dt.datetime(2026, 11, 20, 10, tzinfo=dt.UTC),
            {'20261106T000000Z': pins,
             '20261120T000000Z': ['pin git=1:2.53.0-1ubuntu1.1', 'pin libperl5.40=5.40.1-7ubuntu0.4']})
        self.assertEqual([], problems)
        self.assertEqual(['git=1:2.53.0-1ubuntu1.1', 'libperl5.40=5.40.1-7ubuntu0.3'], sections['pin'])
        self.assertEqual(['ubuntu', '20261106T000000Z'], positional)
        self.assertEqual(['20261106T000000Z'], asked)  # lists them by construction: nothing else is asked

    def test_a_kept_newer_pin_keeps_the_calls_own_snapshot_while_that_resolves_to_the_pins(self):
        # libpq5 17.12 is newer than the snapshot of 14 days before, so that snapshot cannot be the source.
        # The call's own still resolves to both pins; today's has a zlib1g build that replaced the pinned one.
        positional, sections, problems, asked = self.propose_apt(
            self.DOWNLOAD.replace('SNAPSHOT', '20261120T000000Z'), dt.datetime(2026, 11, 25, 10, tzinfo=dt.UTC),
            {'20261111T000000Z': ['pin libpq5=17.11-0+deb13u1', self.ZLIB],
             '20261120T000000Z': ['pin libpq5=17.12-0+deb13u1', self.ZLIB],
             '20261125T000000Z': ['pin libpq5=17.12-0+deb13u1', self.ZLIB_NEXT]})
        self.assertEqual([], problems)
        self.assertEqual(['libpq5=17.12-0+deb13u1', self.ZLIB.split(' ')[1]], sections['pin'])
        self.assertEqual(['debian', '20261120T000000Z'], positional)
        self.assertEqual(['20261111T000000Z', '20261120T000000Z'], asked)

    def test_a_pin_newer_than_the_calls_own_snapshot_moves_the_fallback_to_todays(self):
        # The libpq5 pin of 2026-11-20: added by hand to a call whose snapshot (9 November) predates the build.
        positional, sections, problems, asked = self.propose_apt(
            self.DOWNLOAD.replace('SNAPSHOT', '20261109T000000Z'), dt.datetime(2026, 11, 20, 10, tzinfo=dt.UTC),
            {'20261106T000000Z': ['pin libpq5=17.11-0+deb13u1', self.ZLIB],
             '20261109T000000Z': ['pin libpq5=17.11-0+deb13u1', self.ZLIB],
             '20261120T000000Z': ['pin libpq5=17.12-0+deb13u1', self.ZLIB]})
        self.assertEqual([], problems)
        self.assertEqual(['libpq5=17.12-0+deb13u1', self.ZLIB.split(' ')[1]], sections['pin'])
        self.assertEqual(['debian', '20261120T000000Z'], positional)
        self.assertEqual(['20261106T000000Z', '20261109T000000Z', '20261120T000000Z'], asked)

    def test_no_snapshot_that_resolves_to_the_pins_is_a_problem(self):
        # Neither candidate has both: the call's own predates libpq5 17.12, today's has replaced zlib1g.
        _, _, problems, asked = self.propose_apt(
            self.DOWNLOAD.replace('SNAPSHOT', '20261109T000000Z'), dt.datetime(2026, 11, 25, 10, tzinfo=dt.UTC),
            {'20261111T000000Z': ['pin libpq5=17.11-0+deb13u1', self.ZLIB],
             '20261109T000000Z': ['pin libpq5=17.11-0+deb13u1', self.ZLIB],
             '20261125T000000Z': ['pin libpq5=17.12-0+deb13u1', self.ZLIB_NEXT]})
        self.assertEqual(['20261111T000000Z', '20261109T000000Z', '20261125T000000Z'], asked)
        [problem] = problems
        self.assertEqual('no snapshot to fetch the pins from: with libpq5=17.12-0+deb13u1 kept, no debian snapshot '
                         'among 20261109T000000Z, 20261125T000000Z resolves to exactly the pins', problem)


class RequiredUpgradeTests(unittest.TestCase):
    """Exercise both shell helpers offline, including a solver that reports success without upgrading."""

    def run_upgrade(self, helper, mode):
        fixture = r"""
        mktemp() { echo .; }
        rm() { :; }
        rpm() {
          case "$1" in
            -E) echo 9 ;;
            --eval) if [ "$mode" = downgrade ]; then echo 1; else echo -1; fi ;;
            *) echo "example=$current" ;;
          esac
        }
        microdnf() {
          case "$1" in
            repoquery) [ "$mode" != error ] || return 1
                       if [ "$mode" != missing ]; then echo example-2-1.x86_64; fi ;;
            -y) if [ "$mode" = install ]; then current=2-1; fi ;;
          esac
        }
        apk() {
          case "$1" in
            version) if [ "$mode" = downgrade ]; then echo '>'; else echo '<'; fi ;;
            search) [ "$mode" != error ] || return 1
                    if [ "$mode" != missing ]; then echo example-2-1; fi ;;
            add) if [ "$mode" = install ]; then echo 'P:example' > installed; echo 'V:2-1' >> installed; fi ;;
          esac
        }
        current=1-1
        mode=$1
        shift
        """
        body = (ROOT / 'selfhost/os-packages' / helper).read_text()
        body = body.replace('/etc/alpine-release', 'release').replace('/lib/apk/db/installed', 'installed')
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'release').write_text('3.24.4\n')
            Path(folder, 'installed').write_text('P:example\nV:1-1\n')
            release = 'v3.24' if helper.startswith('apk') else 'el9'
            pin = 'ex.mple=2-1' if mode == 'literal' else 'example=2-1'
            return subprocess.run(['sh', '-s', '--', mode, release, '--upgrade', pin],
                                  input=fixture + body, cwd=folder, text=True, capture_output=True, timeout=10)

    def test_downgrade_and_similar_package_name_are_rejected_before_install(self):
        for helper in ('apk-install-aged.sh', 'dnf-upgrade-aged.sh'):
            missing = 'ex.mple=2-1 names a package the base lacks' if helper.startswith('apk') else 'ex.mple is not installed'
            for mode, reason in [('downgrade', 'refusing downgrade'), ('literal', missing)]:
                with self.subTest(helper=helper, mode=mode):
                    result = self.run_upgrade(helper, mode)
                    self.assertEqual(1, result.returncode, result.stderr)
                    self.assertIn(reason, result.stderr)

    def test_missing_noop_query_error_and_success(self):
        for helper in ('apk-install-aged.sh', 'dnf-upgrade-aged.sh'):
            for mode, status in [('missing', 1), ('noop', 1), ('error', 2), ('install', 0)]:
                with self.subTest(helper=helper, mode=mode):
                    result = self.run_upgrade(helper, mode)
                    self.assertEqual(status, result.returncode, result.stderr)
                    if status:
                        self.assertIn('example=2-1', result.stderr)


def docker_ready() -> bool:
    return bool(shutil.which('docker')) and subprocess.run(['docker', 'info'], capture_output=True,
                                                           check=False).returncode == 0


@unittest.skipUnless(docker_ready(), 'needs a running Docker daemon and the UBI repositories')
class DnfHelperTests(unittest.TestCase):
    """dnf-upgrade-aged.sh in the pinned Percona base (linux/amd64)."""

    @classmethod
    def setUpClass(cls):
        base = re.search(r'^FROM (percona/\S+@sha256:[0-9a-f]{64})$', (ROOT / 'selfhost/Dockerfile.postgres').read_text(),
                         re.MULTILINE).group(1)
        cls.image = pins_tool.amd64_reference(base)

    def run_helper(self, *args: str, image: str | None = None, network: str = 'none') -> subprocess.CompletedProcess:
        helper = ROOT / 'selfhost/os-packages/dnf-upgrade-aged.sh'
        # No --platform: self.image names the amd64 manifest itself, and the Debian base is stored here for the
        # machine's own platform under its index digest, which Docker will not overwrite with another one.
        return subprocess.run(['docker', 'run', '--rm', '--network', network, '--user', '0', '-e', 'DNF_METADATA_BACKOFF=0',
                               '--entrypoint', 'sh', '-v', f'{helper}:/h.sh:ro', image or self.image, '/h.sh', *args],
                              capture_output=True, text=True, timeout=900, check=False)

    def test_metadata_that_does_not_load_is_indeterminate_not_a_kept_base_version(self):
        result = self.run_helper('el9', '--upgrade', 'expat=2.5.0-6.el9_8.7')
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn('metadata did not load', result.stderr)
        self.assertNotIn('keeping the base image', result.stderr)
        # 2026-11-16: the helper called dnf, which the 18.7.1-1 base does not have. Three "dnf: not found"
        # attempts read as metadata that did not load, and the three assertions above passed.
        self.assertNotIn('not found', result.stderr)

    def test_a_base_without_the_package_manager_fails_and_is_not_indeterminate(self):
        debian = DEBIAN_13_SLIM
        result = self.run_helper('el9', '--upgrade', 'expat=2.5.0-6.el9_8.7', image=debian)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('microdnf is not in the base image', result.stderr)

    def test_a_missing_build_fails_and_the_installed_build_is_left_alone(self):
        installed = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'rpm', self.image,
                                    '-q', '--qf', '%{VERSION}-%{RELEASE}', 'expat'],
                                   capture_output=True, text=True, timeout=300, check=True).stdout
        result = self.run_helper('el9', '--upgrade', 'expat=0.0.1-1.el9', network='bridge')
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('refusing downgrade', result.stderr)
        result = self.run_helper('el9', '--upgrade', 'expat=999.0-1.el9', network='bridge')
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('expat=999.0-1.el9 is no longer in the repositories', result.stderr)
        result = self.run_helper('el9', '--upgrade', f'expat={installed}', network='bridge')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn('keeping the base image', result.stderr)

    def test_a_name_the_base_lacks_and_pins_for_another_release_fail(self):
        result = self.run_helper('el9', '--upgrade', 'no-such-package-xyz=1-1.el9', network='bridge')
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('is not installed in the base image', result.stderr)
        result = self.run_helper('el8', '--upgrade', 'expat=2.5.0-6.el9_8.7')
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('the pins are for el8', result.stderr)


@unittest.skipUnless(docker_ready(), 'needs a running Docker daemon')
class DatabaseImageLibraryCheckTests(unittest.TestCase):
    """The library check that ends the package removal in the two database images, run in the pinned base."""

    @classmethod
    def setUpClass(cls):
        cls.checks = {}
        for name in ('Dockerfile.postgres', 'Dockerfile.backup'):
            text = (ROOT / 'selfhost' / name).read_text()
            base = re.search(r'^FROM (percona/\S+@sha256:[0-9a-f]{64})$', text, re.MULTILINE).group(1)
            step = next(part for part in instructions(text) if ' ldd ' in part)
            cls.checks[name] = (pins_tool.amd64_reference(base), step[step.index('for f in /usr/pgsql-19/bin/'):])

    def run_check(self, name: str, ldd: str = '') -> int:
        image, check = self.checks[name]
        return subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--user', '0', '--entrypoint', 'sh', image,
                               '-c', f'{ldd} {check}'], capture_output=True, text=True, timeout=900, check=False).returncode

    def test_the_check_passes_on_the_base_and_fails_on_a_missing_library(self):
        missing = ('ldd() { printf "\\tlibfoo.so.1 => not found\\n'
                   '\\tlibpq.so.5 => /usr/pgsql-19/lib/libpq.so.5 (0x0)\\n"; };')
        for name in self.checks:
            with self.subTest(name):
                self.assertEqual(0, self.run_check(name))
                self.assertNotEqual(0, self.run_check(name, missing))

    def test_a_listing_that_did_not_run_fails(self):
        # 2026-11-16: `ldd ... >>file 2>/dev/null || true` left an empty file when ldd was missing or printed
        # nothing, and "no line says not found" passed on it.
        for name in self.checks:
            with self.subTest(name):
                self.assertNotEqual(0, self.run_check(name, 'ldd() { return 127; };'))


@unittest.skipUnless(docker_ready(), 'needs a running Docker daemon and the Alpine index')
class ApkHelperTests(unittest.TestCase):
    """apk-install-aged.sh in the release images' pinned Alpine base (linux/amd64)."""

    @classmethod
    def setUpClass(cls):
        base = re.search(r'^FROM (alpine:3\.24@sha256:[0-9a-f]{64})$', (ROOT / 'selfhost/Dockerfile.frontend').read_text(),
                         re.MULTILINE).group(1)
        cls.image = pins_tool.amd64_reference(base)
        call = os_packages.helper_calls((ROOT / 'docker/Dockerfile.backend').read_text())[1]
        cls.additions = call.sections['add']
        cls.closure = call.sections['pin']

    def run_helper(self, *args: str) -> subprocess.CompletedProcess:
        helper = ROOT / 'selfhost/os-packages/apk-install-aged.sh'
        return subprocess.run(['docker', 'run', '--rm', '-v', f'{helper}:/h.sh:ro', self.image, 'sh', '/h.sh', *args],
                              capture_output=True, text=True, timeout=600, check=False)

    def test_the_backend_closure_installs(self):
        # The additions are the Dockerfile's own: on 2026-11-20 this case named gettext itself and failed with
        # the image's build the moment Alpine replaced one of gettext's dependencies.
        self.assertIn('su-exec', self.additions)
        result = self.run_helper('v3.24', '--add', *self.additions, '--pin', *self.closure)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_an_index_that_does_not_update_is_indeterminate_not_a_policy_failure(self):
        helper = ROOT / 'selfhost/os-packages/apk-install-aged.sh'
        result = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '-e', 'APK_UPDATE_BACKOFF=0',
                                 '-v', f'{helper}:/h.sh:ro', self.image, 'sh', '/h.sh', 'v3.24', '--add', 'su-exec',
                                 '--pin', *self.closure], capture_output=True, text=True, timeout=600, check=False)
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn('index did not update', result.stderr)

    def test_an_unpinned_dependency_fails(self):
        # gettext-envsubst needs libintl, which the base lacks and this call does not pin.
        result = self.run_helper('v3.24', '--add', 'gettext-envsubst', '--pin', 'gettext-envsubst=' + dict(
            os_packages.split_pin(p) for p in self.closure)['gettext-envsubst'])
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('neither the base image', result.stderr)

    def test_a_vanished_addition_upgrade_and_downgrade_fail(self):
        result = self.run_helper('v3.24', '--add', 'su-exec', '--pin', 'su-exec=0.0.1-r0')
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('base lacks su-exec', result.stderr)
        result = self.run_helper('v3.24', '--upgrade', 'busybox=999.0-r0')
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('busybox=999.0-r0 is no longer in the v3.24 index', result.stderr)
        result = self.run_helper('v3.24', '--upgrade', 'busybox=0.0.1-r0')
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('refusing downgrade', result.stderr)

    def test_misplaced_pins_and_a_wrong_branch_fail(self):
        self.assertIn('belongs under --upgrade', self.run_helper('v3.24', '--pin', 'busybox=1-r0').stderr)
        self.assertIn('belongs under --pin', self.run_helper('v3.24', '--upgrade', 'su-exec=0.3-r0').stderr)
        result = self.run_helper('v3.23')
        self.assertEqual(1, result.returncode)
        self.assertIn('pins are for v3.23', result.stderr)


@unittest.skipUnless(docker_ready(), 'needs a running Docker daemon')
class AptHelperTests(unittest.TestCase):
    """apt-install-aged.sh --https: the snapshot over HTTPS, through HTTPS_PROXY (the sandbox's proxy
    admits only CONNECT to port 443), in fluentbit's pinned Debian base, with no network."""

    def test_https_points_every_snapshot_source_at_https_and_apt_at_the_proxy(self):
        base = DEBIAN_13_SLIM
        helper = ROOT / 'selfhost/os-packages/apt-install-aged.sh'
        probe = ('sh /h.sh debian 20261023T000000Z --https --resolve curl >/dev/null 2>&1; '
                 'cat /etc/apt/sources.list.d/snapshot-* /etc/apt/apt.conf.d/90apt-install-aged-proxy')
        result = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '-e', 'HTTPS_PROXY=http://egress-proxy:3128',
                                 '-v', f'{helper}:/h.sh:ro', base, 'sh', '-c', probe],
                                capture_output=True, text=True, timeout=600, check=False)
        self.assertEqual(0, result.returncode, result.stderr)
        uris = re.findall(r'^URIs: (\S+)', result.stdout, re.MULTILINE)
        self.assertTrue(uris, result.stdout)
        self.assertTrue(all(uri.startswith('https://snapshot.debian.org/archive/') for uri in uris), uris)
        self.assertIn('Acquire::https::Proxy "http://egress-proxy:3128";', result.stdout)

    def test_https_names_the_ca_bundle_the_caller_mounts(self):
        # apt verifies TLS with OpenSSL's default store, and debian:13-slim has none (no /usr/lib/ssl): on
        # 2026-11-14 scripts/os-package-pins.py could not resolve this stage ("certificate verify failed" on
        # every snapshot source) although its CA bundle was mounted, until apt was told to read that file.
        base = DEBIAN_13_SLIM
        helper = ROOT / 'selfhost/os-packages/apt-install-aged.sh'
        probe = ('sh /h.sh debian 20261023T000000Z --https --resolve curl >/dev/null 2>&1; '
                 'cat /etc/apt/apt.conf.d/90apt-install-aged-ca')
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder) / 'ca-certificates.crt'
            bundle.write_text('')
            mounted = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '-v', f'{helper}:/h.sh:ro',
                                      '-v', f'{bundle}:/etc/ssl/certs/ca-certificates.crt:ro', base, 'sh', '-c', probe],
                                     capture_output=True, text=True, timeout=600, check=False)
            absent = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '-v', f'{helper}:/h.sh:ro',
                                     base, 'sh', '-c', probe], capture_output=True, text=True, timeout=600, check=False)
        self.assertEqual(0, mounted.returncode, mounted.stderr)
        self.assertEqual('Acquire::https::CAInfo "/etc/ssl/certs/ca-certificates.crt";\n', mounted.stdout)
        # Without a bundle nothing is written: apt must not be pointed at a file that is not there.
        self.assertNotEqual(0, absent.returncode)
        self.assertIn('90apt-install-aged-ca', absent.stderr)


def docker_server_is_arm64() -> bool:
    if not shutil.which('docker'):
        return False
    result = subprocess.run(['docker', 'version', '--format', '{{.Server.Arch}}'],
                            capture_output=True, text=True, timeout=60, check=False)
    return result.returncode == 0 and result.stdout.strip() == 'arm64'


@unittest.skipUnless(docker_server_is_arm64(),
                     'requires an arm64 Docker server (the release host is amd64 and arm64 is not a release item)')
class UbuntuPortsTests(unittest.TestCase):
    def ubuntu_ports(self, script: str, network: str = 'none') -> subprocess.CompletedProcess:
        """A shell line in the backend builder's Ubuntu base as linux/arm64, whose sources are ubuntu-ports."""
        base = os_packages.helper_calls((ROOT / 'docker/Dockerfile.backend').read_text())[0].stage_from
        helper = ROOT / 'selfhost/os-packages/apt-install-aged.sh'
        return subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/arm64', '--network', network,
                               '-v', f'{helper}:/h.sh:ro', base, 'sh', '-c', script],
                              capture_output=True, text=True, timeout=900, check=False)

    def test_ubuntu_ports_sources_get_the_snapshot_archive_beside_the_live_mirror(self):
        """snapshot.ubuntu.com serves the ports architectures under /ubuntu/<timestamp>/: its InRelease
        lists arm64, armhf, ppc64el, riscv64 and s390x beside amd64, and only the /ubuntu-ports/ path
        answers 401 (measured 2026-11-11). So a source build on an arm64 host (the backend builder,
        deps-sandbox.sh --jdk) has the same two sources as an amd64 one, and a pin the live ports mirror
        has replaced installs from the snapshot. Leaving the snapshot out there failed the arm64 backend
        build on 2026-11-11, once ports had replaced libperl5.40=5.40.1-7ubuntu0.3."""
        sources = 'echo "exit=$?"; grep -h "^URIs:" /etc/apt/sources.list.d/*.sources'
        snapshot = 'http://snapshot.ubuntu.com/ubuntu/20261023T000000Z/'

        installing = self.ubuntu_ports('sh /h.sh ubuntu 20261023T000000Z --add git --pin git=1:2.53.0-1ubuntu1.1; ' + sources)
        self.assertEqual(0, installing.returncode, installing.stderr)
        self.assertEqual({'http://ports.ubuntu.com/ubuntu-ports/', snapshot},
                         set(re.findall(r'^URIs: (\S+)', installing.stdout, re.MULTILINE)), installing.stderr)
        self.assertNotIn('has no snapshot', installing.stderr)
        # No network here, so neither source has the pin and the exact-version check fails closed.
        self.assertIn('exit=1', installing.stdout)
        self.assertIn('git=1:2.53.0-1ubuntu1.1 is in neither the live mirror nor the 20261023T000000Z snapshot',
                      installing.stderr)

        resolving = self.ubuntu_ports('sh /h.sh ubuntu 20261023T000000Z --resolve git; ' + sources)
        self.assertEqual(0, resolving.returncode, resolving.stderr)
        # Resolving sets the live source aside, so nothing newer than the snapshot can be resolved.
        self.assertEqual({snapshot}, set(re.findall(r'^URIs: (\S+)', resolving.stdout, re.MULTILINE)), resolving.stderr)
        self.assertIn('exit=1', resolving.stdout)
        self.assertIn('a snapshot source did not update; not resolving from a partial index', resolving.stderr)

    def test_the_backend_builder_pins_are_the_arm64_snapshot_closure_too(self):
        """With the network: the arm64 index of the Dockerfile's snapshot resolves the backend builder's
        --add to exactly the pins the Dockerfile carries. The pins are resolved for the linux/amd64
        release image; this is what lets the same Dockerfile build from source on an arm64 host."""
        call = os_packages.helper_calls((ROOT / 'docker/Dockerfile.backend').read_text())[0]
        self.assertEqual('apt-install-aged.sh', call.helper)
        distro, snapshot = call.sections['positional']
        resolving = self.ubuntu_ports(f'sh /h.sh {distro} {snapshot} --resolve ' + ' '.join(call.sections['add']),
                                      network='bridge')
        # An unreachable snapshot fails here (the helper refuses a partial index): not checked is not passed.
        self.assertEqual(0, resolving.returncode, resolving.stderr)
        for section in ('pin', 'upgrade'):
            resolved = sorted(line.split(' ', 1)[1] for line in resolving.stdout.splitlines()
                              if line.startswith(section + ' '))
            self.assertEqual(sorted(call.sections[section]), resolved, section)


if __name__ == '__main__':
    unittest.main()
