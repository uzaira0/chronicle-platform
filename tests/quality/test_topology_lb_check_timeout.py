"""The topology fixture's load balancer allows the readiness route as long as the stack's own healthcheck does.

tests/deployment/selfhost-topology-lb.cfg checks the pool with `check inter 1s fall 2 rise 2`. HAProxy uses
`inter` as the deadline of the whole check when no `timeout check` applies, so the fixture allowed /health
one second. /health is backend readiness: it waits for a database validation, and the stack's own web
healthcheck allows it 10s (selfhost/docker-compose.yml).

On 2026-11-28 the release smoke ran the amd64 images under emulation. While two phones uploaded their
near-limit batches, two checks in a row took longer than a second ("Server pool/chronicle is DOWN, reason:
Layer7 timeout, check duration: 1004ms"), the backend logged no readiness failure, and both uploads got
the load balancer's 503. The smoke's first two topology runs had passed on the same settings.

A load balancer that allows readiness less time than the stack does removes a pool the stack calls ready."""
import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
LB = ROOT / 'tests/deployment/selfhost-topology-lb.cfg'
COMPOSE = ROOT / 'selfhost/docker-compose.yml'
SECTION = re.compile(r'^(global|defaults|frontend|backend|listen)\b\s*(\S*)')
UNITS = {'ms': 0.001, 's': 1.0, 'm': 60.0}


def seconds(text):
    number, unit = re.fullmatch(r'(\d+)(ms|s|m)', text).groups()
    return int(number) * UNITS[unit]


def sections(text):
    """Each section of an HAProxy configuration as (kind, name, lines without comments)."""
    found = []
    for line in text.splitlines():
        line = line.split('#', 1)[0].rstrip()
        header = SECTION.match(line)
        if header:
            found.append((header.group(1), header.group(2), []))
        elif line.strip() and found:
            found[-1][2].append(line.strip())
    return found


def check_deadline(text, backend):
    """Seconds HAProxy waits for the health check's answer in `backend`: its `timeout check`, else the one
    in `defaults`, else the server's `inter`."""
    parts = sections(text)
    lines = next(body for kind, name, body in parts if kind == 'backend' and name == backend)
    inherited = [line for kind, _, body in parts if kind == 'defaults' for line in body]
    for candidates in (lines, inherited):
        for line in candidates:
            match = re.fullmatch(r'timeout check (\S+)', line)
            if match:
                return seconds(match.group(1))
    server = next(line for line in lines if line.startswith('server ') and ' check' in line)
    return seconds(re.search(r' inter (\S+)', server).group(1))


class TopologyLoadBalancerCheckTimeoutTests(unittest.TestCase):
    def test_the_rule_reads_inter_when_no_timeout_check_applies(self):
        old = ('defaults\n    timeout connect 5s\nbackend pool\n    option httpchk\n'
               '    server chronicle 10.0.0.1:443 check inter 1s fall 2 rise 2\n')
        self.assertEqual(1.0, check_deadline(old, 'pool'))
        self.assertEqual(10.0, check_deadline(old.replace('    option httpchk\n', '    timeout check 10s\n'), 'pool'))
        self.assertEqual(4.0, check_deadline(old.replace('timeout connect 5s', 'timeout check 4s'), 'pool'))

    def test_the_pool_check_allows_readiness_as_long_as_the_stack_healthcheck_does(self):
        web = yaml.safe_load(COMPOSE.read_text())['services']['web']['healthcheck']
        self.assertTrue(web['test'][-1].endswith('/health'), web['test'])
        text = LB.read_text()
        self.assertIn('http-check send meth GET uri /health ', text)
        self.assertGreaterEqual(check_deadline(text, 'pool'), seconds(web['timeout']))


if __name__ == '__main__':
    unittest.main()
