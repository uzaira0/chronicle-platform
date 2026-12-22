"""Real HTTP controls for the generated upload ceiling and public mobile canary."""
import csv
import gzip
import http.server
import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import Mock, patch
import uuid
import zlib

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('selfhost_client', Path(__file__).with_name('selfhost-client.py'))
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
from chronicle_ops.mobile_canary import CANARY_ROUTES, verify_canary
from chronicle_ops.route_surface import ProbeKind, RouteProbe
from chronicle_ops.verify import send_canary


class MobileEdge(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        size = int(self.headers['Content-Length'])
        status = 413 if size > client.MAX_REQUEST_SIZE_BYTES else 403 if self.server.block_posts else 200
        if status == 200:
            body = self.rfile.read(size)
            self.server.body_sizes.append(len(body))
            rows = json.loads(body)
            response = ({'apiKey': self.server.credential} if self.path.endswith(CANARY_ROUTES['enrollment'])
                        else {'acceptedIds': [row['id'] for row in rows], 'discardedIds': [], 'settingsVersion': 1}
                        if self.path.endswith(CANARY_ROUTES['upload']) else len(rows))
        else:
            response = None
        data = json.dumps(response).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def log_message(self, *args):
        pass


class ResearcherApi(http.server.BaseHTTPRequestHandler):
    """Answers like CreateReceiptFilter and the settings preconditions: 428 without the key or revision."""
    def reply(self, status, body=None, etag=None):
        data = json.dumps(body).encode() if body is not None else b''
        self.send_response(status)
        if etag is not None:
            self.send_header('Etag', f'"{etag}"')
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        self.server.keys.append(self.headers.get('Idempotency-Key'))
        if self.path == '/api/study' and not self.headers.get('Idempotency-Key'):
            return self.reply(428)
        self.reply(200, str(uuid.uuid4()))

    def do_GET(self):
        self.reply(200, {}, self.server.revision)

    def do_PATCH(self):
        self.rfile.read(int(self.headers['Content-Length']))
        precondition = self.headers.get('If-Match')
        if precondition is None:
            return self.reply(428)
        if precondition != f'"{self.server.revision}"':
            return self.reply(412)
        self.server.revision += 1
        self.reply(200, {}, self.server.revision)

    def log_message(self, *args):
        pass


class FreshResearchEditTests(unittest.TestCase):
    def exercise(self, defect=None):
        base = 'https://dashboard.example.org/chronicle/api/web/study/test'
        status = base + '/participant/fixture/status?participationStatus='
        policy = {'version': 'smoke-1'}
        tags = {None: 428, '*': 400, 'W/"8"': 412, '"7"': 412, '"8-br"': 412,
                '"8-zstd"': 412, '"8-deflate"': 412, '"8--gzip"': 412}
        participant = {'participantId': 'fixture', 'participationStatus': 'ENROLLED', 'statusRevision': 3}
        edits = []

        def reply(code, body=None):
            payload = io.BytesIO(b'' if body is None else json.dumps(body).encode())
            payload.status = code
            payload.headers = {'Content-Type': 'application/json', 'ETag': '"8"'}
            return payload

        def respond(req, timeout):
            self.assertEqual(req.get_header('X-csrf-token'), 'fixture')
            path, tag = req.full_url, req.get_header('If-match')
            if req.get_method() == 'GET':
                if path == base + '/lifecycle':
                    return reply(200, {'status': 'ACTIVE'} if defect == 'envelope' else 'ACTIVE')
                if path == base + '/participants':
                    return reply(200, [participant])
                self.assertEqual(path, base)
                return reply(200, {})
            self.assertEqual(req.get_method(), 'PATCH')
            edits.append((path, tag))
            problem = 'PRECONDITION_WILDCARD_REFUSED'
            if path == base + '/settings/type/ParticipantPolicy':
                self.assertEqual(json.loads(req.data), policy)
                code = tags.pop(tag)
                if defect == 'weak accepted' and tag == 'W/"8"':
                    return reply(204)
            elif path in (status + 'ERASED', status + 'UNKNOWN'):
                self.assertEqual(tag, '"3"')
                code = 400
                problem = 'PARTICIPATION_STATUS_NOT_WRITABLE'
                if defect == 'changed revision':
                    participant['statusRevision'] += 1
                if defect == 'wrong problem':
                    problem = 'BAD_REQUEST'
            else:
                self.assertEqual(path, status + 'ENROLLED')
                if tag == '"3"':
                    return reply(200 if defect == 'old 200' else 204, {} if defect == 'body' else None)
                self.assertEqual(tag, '"3-gzip"')
                code = 412
            headers = client.http.client.HTTPMessage()
            headers['Content-Type'] = 'application/problem+json'
            payload = json.dumps({'status': code, 'type': 'tag:chronicle.internal,2026:' + problem}).encode()
            raise urllib.error.HTTPError(path, code, 'fixture', headers, io.BytesIO(payload))

        browser = Mock()
        browser.open.side_effect = respond
        client.verify_research_edits(browser, {'X-CSRF-Token': 'fixture'}, base, 'fixture', policy)
        self.assertFalse(tags)
        self.assertEqual(edits[8:], [(status + value, '"3"') for value in ('ERASED', 'UNKNOWN')]
                         + [(status + 'ENROLLED', '"3-gzip"'), (status + 'ENROLLED', '"3"')])

    def test_fresh_dashboard_revisions_and_participant_status(self):
        self.exercise()

    def test_rejects_drift_and_mutation_on_a_refused_edit(self):
        for defect in ('envelope', 'weak accepted', 'wrong problem', 'changed revision', 'old 200', 'body'):
            with self.subTest(defect=defect), self.assertRaises(RuntimeError):
                self.exercise(defect)


class ResearcherClientTests(unittest.TestCase):
    def test_android_study_enables_hardware_without_a_separate_availability_source(self):
        def record(*_args, response_headers=None, **_kwargs):
            if response_headers is not None:
                response_headers['etag'] = '"7"'

        with patch.object(client, 'request', side_effect=record) as send:
            client.configure_study(None, {}, '/api', 'study', 'https://example.org', client.datetime.now(client.timezone.utc))
        sources = send.call_args_list[1].args[3]['android']['sources']
        self.assertEqual(set(client.SOURCES), sources.keys())
        self.assertNotIn('android_sensor_availability', sources)
        self.assertTrue(sources['android_sensor_accelerometer']['enabled'])
        self.assertTrue(sources['android_usage_events']['required'])
        self.assertTrue(sources['android_device_lifecycle']['required'])
        self.assertEqual(['steps'], sources['android_health_connect']['healthConnectRecordTypes'])
        selected = ('android_usage_events', 'android_device_lifecycle')
        with patch.object(client, 'request', side_effect=record) as send:
            client.configure_study(None, {}, '/api', 'study', 'https://example.org',
                                   client.datetime.now(client.timezone.utc), sources=selected)
        self.assertEqual(set(selected), send.call_args_list[1].args[3]['android']['sources'].keys())

    def test_release_replays_the_exact_gzip_revision_and_refuses_another_variant(self):
        class Proxy(ResearcherApi):
            def do_GET(self):
                if self.headers.get('Accept-Encoding') != 'gzip':
                    return super().do_GET()
                raw = gzip.compress(b'{}')
                self.send_response(200)
                self.send_header('Content-Encoding', 'gzip')
                self.send_header('Content-Type', 'application/json')
                self.send_header('ETag', f'"{self.server.revision}{self.server.suffix}"')
                self.end_headers()
                self.wfile.write(raw)

            def do_PATCH(self):
                self.server.seen.append(self.headers.get('If-Match'))
                self.rfile.read(int(self.headers['Content-Length']))
                self.server.revision += 1
                self.reply(200, {}, self.server.revision)

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Proxy)
        server.seen, server.revision, server.suffix = [], 7, '-gzip'
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        args = (client.client(), {}, f'http://127.0.0.1:{server.server_port}/api', 'test',
                'https://public.example.org', client.datetime.now(client.timezone.utc))
        client.configure_study(*args, verify_gzip=True)
        self.assertEqual(['"7"', '"8-gzip"'], server.seen)
        server.suffix = '--gzip'
        with self.assertRaisesRegex(RuntimeError, 'strong gzip variant'):
            client.configure_study(*args, verify_gzip=True)
        self.assertEqual(['"7"', '"8-gzip"', '"9"'], server.seen)

    def test_creates_carry_a_fresh_key_and_settings_edits_chain_the_revision(self):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), ResearcherApi)
        server.keys, server.revision = [], 7
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        api = f'http://127.0.0.1:{server.server_port}/api'
        opener, now = client.client(), client.datetime.now(client.timezone.utc)
        study = client.create_study(opener, {}, api, now)
        client.create_study(opener, {}, api, now)
        client.configure_study(opener, {}, api, study, 'https://public.example.org', now)
        self.assertEqual(9, server.revision)
        self.assertEqual(2, len(set(server.keys)))
        with self.assertRaises(ValueError):
            client.request(opener, api + '/study/' + study + '/settings/type/DataCollection', 'PATCH', {})


class ProbeFixtureApi(ResearcherApi):
    """Disposable HTTP resources with parent ownership and independent entity revisions."""
    def body(self):
        return json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'null')

    def do_POST(self):
        body = self.body()
        if not self.headers.get('Idempotency-Key'):
            return self.reply(428)
        self.server.keys.append(self.headers['Idempotency-Key'])
        path = self.path
        if path == '/chronicle/v3/organization':
            self.server.organization = str(uuid.uuid4())
            return self.reply(200, self.server.organization)
        if path == '/chronicle/v3/study':
            self.server.study = str(uuid.uuid4())
            self.server.study_body = {**body, 'id': self.server.study}
            return self.reply(200, self.server.study)
        study = self.server.study
        if path == f'/chronicle/v3/study/{study}/webhooks':
            if self.server.enrolled:
                return self.reply(409)
            self.server.webhook = str(uuid.uuid4())
            self.server.webhook_body = body
            return self.reply(200, {'webhookId': self.server.webhook, 'studyId': study, **body})
        if path == f'/chronicle/v3/survey/{study}/questionnaire':
            self.server.questionnaire = str(uuid.uuid4())
            self.server.questionnaire_body = {**body, 'id': self.server.questionnaire}
            return self.reply(200, self.server.questionnaire)
        if path == f'/chronicle/v3/study/{study}/api-keys':
            self.server.key = str(uuid.uuid4())
            return self.reply(200, {'keyId': self.server.key, 'rawKey': self.server.credential,
                                    'info': {'keyId': self.server.key, 'studyId': study, **body}})
        if path == f'/chronicle/v3/study/{study}/participant':
            self.server.participants.add(body['participantId'])
            return self.reply(200, {})
        if path.endswith('/form-access-codes'):
            participant = path.split('/')[-2]
            if participant not in self.server.participants:
                return self.reply(404)
            return self.reply(200, {'accessCode': self.server.enrollment_code})
        if path.endswith('/enroll'):
            if (self.headers.get('X-Chronicle-App-Build') != 'android/106'
                    or self.headers.get(client.ENROLLMENT_CODE_HEADER) != self.server.enrollment_code
                    or self.headers.get(client.MANIFEST_HEADER) != self.server.digest):
                return self.reply(403)
            device = self.headers[client.DEVICE_HEADER]
            self.server.source_device = device
            credential = self.server.device_keys.setdefault(device, self.server.credential)
            self.server.enrolled = True
            return self.reply(200, {'chronicleId': self.server.device, 'apiKey': credential})
        if path.endswith('/collection-ack'):
            credential = self.server.device_keys.get(self.headers[client.DEVICE_HEADER])
            if not credential or self.headers.get(client.API_KEY_HEADER) != credential:
                return self.reply(403)
            return self.reply(200, {})
        if path.endswith('/notes'):
            participant = path.split('/')[-2]
            if path != f'/chronicle/v3/study/{study}/participant/{participant}/notes' or participant not in self.server.participants:
                return self.reply(404)
            self.server.note = {**body, 'participantId': participant, 'noteId': str(uuid.uuid4())}
            return self.reply(200, self.server.note)
        if path.endswith('/participants/purge'):
            participant = body['participantId']
            if participant not in self.server.participants or body['confirmationToken'] != 'confirm-' + participant:
                return self.reply(400)
            self.server.quarantined.add(participant)
            self.server.operation = str(uuid.uuid4())
            return self.reply(200, [self.server.operation])
        self.reply(404)

    def do_GET(self):
        path, study = self.path, self.server.study
        if path == '/chronicle/v3/admin/principals':
            return self.reply(200, [{'type': 'USER', 'id': 'test_user2'}] + getattr(self.server, 'extra_principals', []))
        if path == f'/chronicle/v3/study/{study}':
            return self.reply(200, self.server.study_body, self.server.revision)
        if path == f'/chronicle/v3/study/{study}/settings/type/DataCollection':
            return self.reply(200, self.server.collection, self.server.revision)
        if path == f'/chronicle/v3/study/{study}/participants':
            return self.reply(200, [{'participantId': participant, 'statusRevision': 13}
                                    for participant in self.server.participants])
        if path.endswith('/deliveries'):
            return self.reply(200, getattr(self.server, 'deliveries', []))
        if path.endswith('/status'):
            participant = path.split('/')[-2]
            if (path != f'/chronicle/v4/study/{study}/participant/{participant}/status'
                    or participant not in self.server.participants
                    or self.headers.get(client.API_KEY_HEADER) != self.server.credential
                    or self.headers.get(client.DEVICE_HEADER) != self.server.source_device
                    or self.headers.get('Authorization')):
                return self.reply(403)
            minimum = self.headers.get('X-Chronicle-Min-Server-Release')
            # ServerRelease.parse rejects leading zeroes and compares the three components numerically.
            if (not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}', minimum or '')
                    or tuple(map(int, minimum.split('.'))) <= (2026, 12, 20)):
                return self.reply(200, {})
            self.server.alert = {'alertId': str(uuid.uuid4()), 'kind': 'SERVER_UPDATE_REQUIRED',
                                 'details': [{'device': self.server.device, 'minServerRelease': minimum}]}
            self.server.alert_owner = participant
            return self.reply(400, {'code': 'SERVER_UPDATE_REQUIRED'})
        if path == f'/chronicle/v3/compliance/study/{study}/alerts':
            if not self.headers.get('Authorization') or not hasattr(self.server, 'alert'):
                return self.reply(403)
            return self.reply(200, {'participants': [{'participantId': self.server.alert_owner, 'alerts': [self.server.alert]}]})
        if path.endswith('/notes'):
            return self.reply(200, [self.server.note])
        if path.endswith('/annotations'):
            return self.reply(200, {'participantTags': []}, self.server.annotations_revision)
        if '/questionnaire/' in path:
            return self.reply(200, self.server.questionnaire_body, self.server.questionnaire_revision)
        if path.endswith('/purge/preview'):
            participant = path.split('/')[-3]
            if participant not in self.server.participants:
                return self.reply(404)
            return self.reply(200, {'confirmationToken': 'confirm-' + participant})
        if path.endswith('/enrollment-preview?platform=android'):
            # The preview carries one platform's projection; the phone names its platform.
            return self.reply(200, {'manifestDigest': self.server.digest,
                                    'manifest': {'serverOrigin': 'https://probe.example.org', 'settingsVersion': 2}})
        if '/participants/data?' in path:
            data = b'applicationLabel\n'
            self.send_response(200)
            self.send_header('Content-Type', 'text/csv')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers(); self.wfile.write(data)
            return
        self.reply(404)

    def do_PATCH(self):
        body = self.body()
        if self.headers.get('If-Match') != f'"{self.server.revision}"':
            return self.reply(412)
        self.server.revision += 1
        if self.path.endswith('/DataCollection'):
            self.server.collection = body
        self.reply(200, {}, self.server.revision)


class BenchmarkFixtureApi(ProbeFixtureApi):
    def do_POST(self):
        self.path = self.path.replace(client.DASHBOARD_API, '/chronicle/v3', 1)
        if self.path.endswith('/enroll') and not getattr(self.server, 'duplicate_keys', False):
            self.server.device_keys.setdefault(self.headers[client.DEVICE_HEADER], self.headers['X-Chronicle-Proposed-Api-Key'])
        if self.headers[client.API_KEY_HEADER] and self.headers['Cookie']:
            # The server refuses a device key sent with a person credential (mixed credentials).
            self.send_error(400)
            return
        if self.path.endswith('/collection-ack'):
            self.server.acknowledged.add(self.headers[client.API_KEY_HEADER])
        super().do_POST()

    def do_GET(self):
        self.path = self.path.replace(client.DASHBOARD_API, '/chronicle/v3', 1)
        super().do_GET()


class ProbeFixtureTests(unittest.TestCase):
    def fixture_token(self):
        claims = client.base64.urlsafe_b64encode(json.dumps({'sub': 'test_user2'}).encode()).decode().rstrip('=')
        return 'fixture.' + claims + '.signature'

    def fixture_server(self, extra_principals=(), handler=ProbeFixtureApi):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        server.keys, server.revision, server.study = [], 7, None
        server.enrolled, server.participants, server.quarantined = False, set(), set()
        server.acknowledged = set()
        server.device_keys = {}
        server.credential, server.enrollment_code, server.digest = 'private-fixture-key', 'private-code', 'a' * 64
        server.device = str(uuid.uuid4())
        server.annotations_revision = 'b' * 64
        server.questionnaire_revision = 'c' * 64
        server.extra_principals = list(extra_principals)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def test_benchmark_inventory_enrolls_distinct_acknowledged_devices_and_keeps_them_private(self):
        server = self.fixture_server(handler=BenchmarkFixtureApi)
        management = f'http://127.0.0.1:{server.server_port}'
        scratch = ROOT / 'build/operator-test-runs'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='benchmark-records-', dir=scratch) as folder:
            path = Path(folder) / 'devices.json'
            browser = client.client()
            browser.addheaders = [('Cookie', 'chronicle_session=fixture')]  # the dashboard session cookie
            with patch.object(client, 'dashboard_client', return_value=(browser, {})):
                credentials = client.benchmark_device_inventory('https://probe.example.org', management,
                                                                 None, 'fixture-password', 2, path)
            records = json.loads(path.read_text())
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            self.assertEqual(2, len(records))
            self.assertEqual(2, len({record['api_key'] for record in records}))
            self.assertEqual(2, len({record['random_device_id'] for record in records}))
            self.assertEqual(server.acknowledged, {record['api_key'] for record in records})
            self.assertEqual(server.participants, {record['participant_id'] for record in records})
            self.assertEqual(records[0]['api_key'], credentials['API_KEY'])
            self.assertEqual(records[0]['participant_id'], credentials['TEST_PARTICIPANT_ID'])
            self.assertEqual(server.study, credentials['TEST_STUDY_ID'])
            self.assertEqual({r['random_device_id']: r['api_key'] for r in records}, server.device_keys)
        for count in (0, -1):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, 'positive'):
                client.benchmark_device_inventory('https://probe.example.org', management,
                                                  None, 'fixture-password', count, path)

    def test_benchmark_inventory_rejects_duplicate_enrollment_keys_without_writing_inventory(self):
        server = self.fixture_server(handler=BenchmarkFixtureApi)
        server.duplicate_keys = True
        management = f'http://127.0.0.1:{server.server_port}'
        scratch = ROOT / 'build/operator-test-runs'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='benchmark-duplicates-', dir=scratch) as folder:
            path = Path(folder) / 'devices.json'
            with patch.object(client, 'dashboard_client', return_value=(client.client(), {})):
                with self.assertRaisesRegex(RuntimeError, 'duplicate device credentials'):
                    client.benchmark_device_inventory('https://probe.example.org', management,
                                                      None, 'fixture-password', 2, path)
            self.assertFalse(path.exists())

    def test_seed_returns_owned_nested_resources_and_revisions_without_bearer_or_invitation(self):
        server = self.fixture_server()
        api = f'http://127.0.0.1:{server.server_port}/chronicle/v3'
        token = self.fixture_token()
        context = client.api_fixture_study(api, token, 'https://probe.example.org', 'probe-b')
        self.assertIn('questionnaireId', context, 'authorization probes require a persisted nested questionnaire')
        for name, expected in (('study', server.study), ('participant', 'probe-b'), ('id', 'test_user2'),
                               ('organizationId', server.organization), ('questionnaireId', server.questionnaire),
                               ('webhookId', server.webhook), ('keyId', server.key), ('operationId', server.operation),
                               ('randomDeviceId', server.device)):
            self.assertEqual(expected, context[name])
        self.assertIn(server.organization, server.study_body['organizationIds'])
        self.assertNotIn('probe-b', server.quarantined)
        self.assertEqual(1, len(server.quarantined))
        serialized = json.dumps(context)
        for secret in (server.enrollment_code, token):
            self.assertNotIn(secret, serialized)
        self.assertEqual(server.credential, context['nativeHeaders'][client.API_KEY_HEADER])
        self.assertNotIn(client.API_KEY_HEADER, context.get('headers', {}))
        self.assertTrue(all(client.API_KEY_HEADER not in entry.get('headers', {})
                            for entry in context['operations'].values()))
        capability = context['operations'][
            'POST /chronicle/v4/study/{studyId}/participant/{participantId}/form-access-codes']['body']
        self.assertEqual(server.questionnaire, capability.get('resourceId'),
                         'QUESTIONNAIRE capability requests bind the real questionnaire as resourceId')
        revision_headers = [entry['headers']['If-Match'] for entry in context['operations'].values()
                            if 'If-Match' in entry.get('headers', {})]
        self.assertIn(f'"{server.annotations_revision}"', revision_headers)
        self.assertIn(f'"{server.questionnaire_revision}"', revision_headers)
        self.assertEqual(server.alert['alertId'], context['alertId'])
        self.assertEqual(server.note['noteId'], context['noteId'])
        self.assertEqual('probe-b', server.note['participantId'])
        self.assertEqual('probe-b', server.alert_owner)
        prefix = 'POST /chronicle/v4/study/{studyId}/participant/{participantId}/android'
        usage = context['operations'][prefix]['body'][0]
        section = context['operations'][prefix + '/in-app-sections']['body'][0]
        for field in ('clientEventId', 'timestamp', 'timezone', 'eventType', 'appPackageName'):
            self.assertEqual(usage[field], section[field])
        notification = context['operations'][prefix + '/notifications']['body'][0]
        self.assertNotEqual(usage['clientEventId'], notification['clientEventId'])
        self.assertEqual((10, 'Notification Seen'), (notification['eventType'], notification['interactionType']))
        self.assertTrue({'android_usage_events_activity_class', 'android_notifications'} <=
                        server.collection['android']['sources'].keys())
        self.assertIn('"9"', revision_headers)
        self.assertEqual(len(server.keys), len(set(server.keys)))
        # Every actual scoped route must have typed inputs before the authorization sweep can interpret a denial.
        import sys
        import yaml
        sys.path.insert(0, str(ROOT / 'tests/security'))
        from route_probe_inputs import request_inputs
        document = yaml.safe_load((ROOT / 'chronicle-api/chronicle.yaml').read_text())
        inventory = json.loads((ROOT / 'chronicle-server/src/test/resources/route-inventory.json').read_text())
        for route in inventory:
            if route['auth'] != 'AUTHENTICATED' or not ('{studyId}' in route['path'] or '/admin/' in route['path']):
                continue
            with self.subTest(method=route['method'], path=route['path']):
                operation = context['operations'][route['method'] + ' ' + route['path']]
                if route['path'].endswith('/study/{studyId}/participants/data'):
                    location = 'query' if route['method'] == 'GET' else 'body'
                    self.assertEqual('AndroidAppUsage', operation[location]['dataType'])
                inputs = {**context, **operation, 'headers': {**operation['headers'], **context['nativeHeaders']}}
                sampled = request_inputs(document, route['path'], route['method'], inputs)
                if 'json' in sampled:
                    self.assertNotEqual('test_user2', sampled['json'].get('id') if isinstance(sampled['json'], dict) else None)

    def test_probe_seed_rejects_non_loopback_before_any_request(self):
        with patch.object(client, 'request') as request:
            with self.assertRaisesRegex(ValueError, 'loopback'):
                client.api_fixture_study('https://example.org/chronicle/v3', self.fixture_token(),
                                         'https://probe.example.org', 'probe-b')
            request.assert_not_called()

    def test_alert_must_belong_to_the_enrolled_probe_participant(self):
        class ForeignAlert(ProbeFixtureApi):
            def do_GET(self):
                if self.path.endswith('/alerts'):
                    self.server.alert_owner = 'somebody-else'
                super().do_GET()

        server = self.fixture_server(handler=ForeignAlert)
        api = f'http://127.0.0.1:{server.server_port}/chronicle/v3'
        with self.assertRaisesRegex(RuntimeError, 'alert'):
            client.api_fixture_study(api, self.fixture_token(), 'https://probe.example.org', 'probe-b')

    def test_note_readback_must_belong_to_the_enrolled_probe_participant(self):
        class ForeignNote(ProbeFixtureApi):
            def do_GET(self):
                if self.path.endswith('/notes'):
                    self.server.note['participantId'] = 'somebody-else'
                super().do_GET()

        server = self.fixture_server(handler=ForeignNote)
        api = f'http://127.0.0.1:{server.server_port}/chronicle/v3'
        with self.assertRaisesRegex(RuntimeError, 'persisted note'):
            client.api_fixture_study(api, self.fixture_token(), 'https://probe.example.org', 'probe-b')

    def test_foreign_principal_or_role_cannot_be_recorded_as_the_expected_own_response(self):
        for unexpected in ({'type': 'USER', 'id': 'test_user1'}, {'type': 'ROLE', 'id': 'admin'}):
            with self.subTest(unexpected=unexpected):
                server = self.fixture_server((unexpected,))
                api = f'http://127.0.0.1:{server.server_port}/chronicle/v3'
                with self.assertRaisesRegex(ValueError, 'own principal'):
                    client.api_fixture_study(api, self.fixture_token(), 'https://probe.example.org', 'probe-b')

    def test_seed_refuses_to_bless_a_registration_that_created_a_delivery(self):
        server = self.fixture_server()
        server.deliveries = [{'eventType': 'STUDY_STATUS_CHANGED'}]
        api = f'http://127.0.0.1:{server.server_port}/chronicle/v3'
        with self.assertRaisesRegex(RuntimeError, 'webhook delivery'):
            client.api_fixture_study(api, self.fixture_token(), 'https://probe.example.org', 'probe-b')

    def test_private_fixture_writer_creates_mode_0600_without_replacing_existing_path(self):
        scratch = ROOT / 'build/operator-test-runs'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='probe-records-', dir=scratch) as folder:
            path = Path(folder) / 'records.json'
            client.write_private_fixture(path, {'confirmationToken': 'private-fixture-token'})
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            self.assertEqual({'confirmationToken': 'private-fixture-token'}, json.loads(path.read_text()))
            with self.assertRaises(FileExistsError):
                client.write_private_fixture(path, {})
            self.assertEqual({'confirmationToken': 'private-fixture-token'}, json.loads(path.read_text()))


class DashboardSessions(http.server.BaseHTTPRequestHandler):
    """Cookie sessions like the backend's: login mints one, a revoked token reads nothing."""
    def reply(self, status, body=None, cookie=None):
        data = json.dumps(body).encode() if body is not None else b''
        self.send_response(status)
        if cookie:
            self.send_header('Set-Cookie', f'chronicle_session={cookie}; Path=/; HttpOnly')
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def token(self):
        cookies = dict(part.strip().split('=', 1) for part in (self.headers.get('Cookie') or '').split(';') if '=' in part)
        return cookies.get('chronicle_session') if cookies.get('chronicle_session') in self.server.live else None

    def do_POST(self):
        if self.path != '/chronicle/v3/auth/dashboard-login':
            return self.reply(404)
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if body.get('password') != self.server.password:
            return self.reply(401)
        token = uuid.uuid4().hex
        self.server.live.add(token)
        self.reply(200, {'authenticated': True, 'csrfToken': 'csrf-' + token}, token)

    def do_GET(self):
        token = self.token()
        if token is None:
            return self.reply(401)
        if self.path == '/chronicle/v3/auth/session':
            return self.reply(200, {'authenticated': True, 'csrfToken': 'csrf-' + token})
        if not self.path.startswith('/chronicle/api/web/study/'):
            return self.reply(404)
        if (self.headers.get('X-CSRF-Token') != 'csrf-' + token
                or self.headers.get('Origin') != f'http://127.0.0.1:{self.server.server_port}'):
            return self.reply(403)
        self.reply(200, {'id': self.path.rsplit('/', 1)[1]})

    def log_message(self, *args):
        pass


class DashboardSessionTests(unittest.TestCase):
    def test_saved_session_replays_until_the_server_revokes_it(self):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), DashboardSessions)
        server.password, server.live = 'synthetic-password-' + uuid.uuid4().hex, set()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        management, records = f'http://127.0.0.1:{server.server_port}', {'study': str(uuid.uuid4())}
        with tempfile.TemporaryDirectory() as folder:
            saved = Path(folder) / 'session.json'
            client.save_session(management, None, server.password, saved)
            self.assertEqual(0o600, saved.stat().st_mode & 0o777)
            self.assertEqual('valid', client.session_state(management, None, saved, records))
            server.live.clear()
            self.assertEqual('refused', client.session_state(management, None, saved, records))
        self.assertTrue(client.login_refused(management, None, 'retired-' + server.password))
        self.assertFalse(client.login_refused(management, None, server.password))


class MobileEdgeTests(unittest.TestCase):
    @patch.object(client, 'MAX_REQUEST_SIZE_BYTES', 1024)
    def test_decoded_limit_requires_the_typed_backend_reply(self):
        url = 'https://fixture/upload'
        phone = client.client(None)
        for name in ('tag:chronicle.internal,2026:REQUEST_TOO_LARGE', 'REQUEST_TOO_LARGE'):
            response = io.BytesIO(json.dumps({'status': 413, 'type': name}).encode())
            error = urllib.error.HTTPError(url, 413, 'Too Large', {}, response)
            with patch.object(phone, 'open', side_effect=error) as opened:
                if name.startswith('tag:'):
                    client.assert_decoded_limit(phone, url, {})
                else:
                    with self.assertRaisesRegex(RuntimeError, 'Chronicle size problem'):
                        client.assert_decoded_limit(phone, url, {})
                req = opened.call_args.args[0]
                self.assertEqual('deflate', req.get_header('Content-encoding'))
                self.assertLess(len(req.data), 1024)
                self.assertEqual(1025, len(zlib.decompress(req.data)))


    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), MobileEdge)
        self.server.block_posts = False
        self.server.body_sizes = []
        self.server.credential = 'synthetic-' + uuid.uuid4().hex
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.public = 'http://127.0.0.1:' + str(self.server.server_port)

    def test_ceiling_minus_generated_headroom_is_accepted_and_ceiling_plus_one_is_413(self):
        payload = [{'synthetic': True}]
        acknowledged = client.request(client.client(), self.public + '/upload', 'POST', payload,
                                      padding_bytes=client.NEAR_LIMIT_BYTES)
        self.assertEqual(len(payload), acknowledged)
        self.assertEqual(client.MAX_REQUEST_SIZE_BYTES - client.UPLOAD_LIMITS['REQUEST_HEADER_HEADROOM_BYTES'],
                         self.server.body_sizes[-1])
        client.assert_oversize_rejected(self.public + '/upload', {})

    def test_positive_canary_requires_enrollment_and_upload_acknowledgments(self):
        base = self.public + '/chronicle/v4/study/' + str(uuid.uuid4()) + '/participant/smoke-' + uuid.uuid4().hex
        recipe = {name: dict(url=base + suffix, body=[{'id': str(uuid.uuid4()), 'synthetic': True}],
                             headers={client.API_KEY_HEADER: self.server.credential}) for name, suffix in CANARY_ROUTES.items()}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'canary'; path.write_text(json.dumps(recipe)); path.chmod(0o600)
            with patch.object(Path, 'cwd', return_value=Path(folder)):
                verify_canary(path, self.public, send_canary)
                self.assertEqual(len(CANARY_ROUTES), len(self.server.body_sizes))
                self.server.block_posts = True
                with self.assertRaises(ValueError):
                    verify_canary(path, self.public, send_canary)

    def test_reachable_probe_cannot_count_any_refusal_as_success(self):
        for status in ('401', '403', '404', '429', '500'):
            with self.subTest(status=status), self.assertRaises(ValueError):
                RouteProbe('/fixture', (status,), 'reachable')
            RouteProbe('/fixture', (status,), 'refused', kind=ProbeKind.DENIED)


class UsageDownloadTests(unittest.TestCase):
    def test_restored_download_uses_original_study_participant_and_event(self):
        study, participant = str(uuid.uuid4()), 'smoke-original'
        event = client.batches('2026-12-14T12:00:00Z')['usage'][0]
        event['applicationLabel'] = ' Exact, Ö '
        header = 'study_id,client_event_id,participant_id,app_package_name,application_label\n'
        row = f'{study},{event["clientEventId"]},{participant},org.chronicle.smoke," Exact, Ö "\n'
        browser = client.urllib.request.build_opener()
        origin = 'https://example.org'
        with tempfile.TemporaryDirectory() as folder, patch.object(client, 'dashboard_client') as login, \
                patch.object(browser, 'open') as opened, patch('sys.stdin', io.StringIO()), patch('sys.stdout', io.StringIO()):
            records = Path(folder) / 'seed.json'
            records.write_text(json.dumps({'study': study, 'participant': participant, 'usage': event}))
            login.return_value = browser, {'Origin': origin}
            response = opened.return_value.__enter__.return_value
            response.status = 200
            response.headers = {'Content-Type': 'text/csv'}
            response.read.return_value = (header + row).encode()
            with patch('sys.argv', ['client', '--management', origin, '--assert-usage', '--records', str(records)]):
                typed = dict(next(csv.DictReader(io.StringIO(header + row))), timezone='America/Santiago',
                             timezone_provenance='reported_at_read', uncertain_reread=False, event_type=1)
                with patch.object(client, 'request', return_value=[typed]) as fetch:
                    client.main()
                    fetch.assert_called_once_with(browser, f'{origin}/chronicle/api/web/study/{study}/participants/data?'
                                                  f'dataType=AndroidAppUsage&participantId={participant}'
                                                  '&responseType=json&schemaVersion=2', headers={'Origin': origin}, expected=(200,))
                    for bad in ([], [typed, typed], [dict(typed, timezone_provenance='unknown')],
                                [dict(typed, timezone='UTC')], [dict(typed, uncertain_reread=0)],
                                [dict(typed, event_type=True)], [dict(typed, client_event_id='other')]):
                        with self.subTest(json=bad), self.assertRaisesRegex(RuntimeError, 'differs'):
                            fetch.return_value = bad
                            client.main()
                request = opened.call_args.args[0]
                self.assertEqual(origin, request.get_header('Origin'))
                self.assertEqual(f'{origin}/chronicle/api/web/study/{study}/participants/data?'
                                 f'dataType=AndroidAppUsage&participantId={participant}&responseType=csv', request.full_url)
                for bad in ('', row * 2, row.replace(study, 'other'), row.replace(event['clientEventId'], 'other'),
                            row.replace(' Exact, Ö ', 'Exact, Ö')):
                    with self.subTest(row=bad), self.assertRaisesRegex(RuntimeError, 'differs'):
                        response.read.return_value = (header + bad).encode()
                        client.main()

    def test_authenticated_export_matches_each_inline_label_and_identity(self):
        event = client.batches('2026-12-14T12:00:00Z')['usage'][0]
        usage = [dict(event, clientEventId='a', applicationLabel=' App, uno '), dict(event, clientEventId='b')]
        header = 'study_id,client_event_id,participant_id,app_package_name,application_label\n'
        first = 'study,a,person,org.chronicle.smoke," App, uno "\n'
        second = 'study,b,person,org.chronicle.smoke,Smoke\n'
        with patch('urllib.request.OpenerDirector.open') as opened:
            response = opened.return_value.__enter__.return_value
            response.status = 200
            response.headers = {'Content-Type': 'text/csv'}
            browser = client.urllib.request.build_opener()
            response.read.return_value = (header + second + first).encode()
            client.export_download(browser, 'https://example.org', {}, 'study', 'person', usage)
            for bad in (second, first.replace('person', 'other'), first.replace(' App, uno ', 'App, uno'),
                        first.replace('org.chronicle.smoke', 'other')):
                with self.subTest(row=bad), self.assertRaisesRegex(RuntimeError, 'differs'):
                    response.read.return_value = (header + second + bad).encode()
                    client.export_download(browser, 'https://example.org', {}, 'study', 'person', usage)


class UploadBatchTests(unittest.TestCase):
    """The release smoke's uploads: one sensor sample with -0.0 goes through the exact-receipt route, twice."""
    def uploads(self, refuse_receipt_retry=False, server_release=None, named=None, unnamed_route=None,
                decision=False, bad_retry=False):
        sent = []

        def answer(opener, url, method='GET', body=None, headers=None, response_headers=None, **_):
            sent.append((url, json.dumps(body)))
            if response_headers is not None and named is not None and not url.endswith(unnamed_route or '\0'):
                response_headers['x-chronicle-server-release'] = named
            if url.endswith('/android'):
                return {'acceptedIds': [event['clientEventId'] for event in body]}
            if url.endswith(('/battery', '/upload-diagnostics', '/sensors/receipt')):
                refused = refuse_receipt_retry and url.endswith('/receipt') and len([u for u, _ in sent if u == url]) == 2
                return {'acceptedIds': [] if refused else [body[0]['id']], 'discardedIds': [], 'heldIds': []}
            if decision and not url.endswith('/sensors/availability'):
                self.assertEqual('1', headers.get('X-Chronicle-Row-Receipt'))
                if bad_retry and len([u for u, _ in sent if u == url]) == 2:
                    return bad_retry
                return {'acceptedIds': [body[0]['id']], 'settingsVersion': 7}
            self.assertNotIn('X-Chronicle-Row-Receipt', headers)
            return 1

        headers = {'X-Chronicle-Collection-Version': '7', 'X-Chronicle-Collection-Decision': '1'} if decision else {}
        with patch.object(client, 'request', answer), patch.object(client, 'UPLOAD_RETRY_INTERVAL_SECONDS', 0):
            client.upload_batches(None, 'https://public/enrollment', headers, '2026-12-02T12:00:00+00:00',
                                  server_release=server_release)
        return sent

    def test_dedicated_rows_require_the_same_id_on_retry_after_a_collection_decision(self):
        self.uploads(decision=True)
        for reply in (1, {'acceptedIds': ['other'], 'settingsVersion': 7}):
            with self.subTest(reply=reply), self.assertRaisesRegex(RuntimeError, 'connectivity-state upload receipt mismatch'):
                self.uploads(decision=True, bad_retry=reply)

    def test_usage_retries_do_not_repeat_route_identity(self):
        batches = [body for url, body in self.uploads() if url.endswith('/android')]
        self.assertEqual(2, len(batches))
        self.assertEqual(*batches)
        event, = json.loads(batches[0])
        self.assertFalse({"studyId", "participantId", "randomDeviceId", "user"} & event.keys())
        self.assertEqual(1, event["eventType"])
        self.assertEqual("Smoke", event["applicationLabel"])

    def test_a_negative_zero_sample_goes_through_the_receipt_route_and_its_retry(self):
        receipts = [body for url, body in self.uploads() if url == 'https://public/enrollment/android/sensors/receipt']
        self.assertEqual(2, len(receipts))
        sample = json.loads(receipts[0])[0]
        self.assertEqual('-0.0', json.dumps(sample['x']))
        self.assertEqual(['-0.0', '9.81', '-0.0'], [json.dumps(value) for value in sample['values']])
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(1, client.TABLE_ROWS['android_sensor_data'])
        self.assertFalse([url for url, _ in self.uploads() if url.endswith('/android/sensors')],
                         'sensor samples go only through the exact-receipt route')

    def test_a_refused_receipt_retry_fails_the_smoke(self):
        with self.assertRaisesRegex(RuntimeError, 'sensors-receipt upload receipt mismatch'):
            self.uploads(refuse_receipt_retry=True)

    def test_every_upload_reply_must_name_the_bundles_release(self):
        """Android 95 sends refused rows once more per new X-Chronicle-Server-Release; the smoke requires it."""
        self.assertEqual(len(self.uploads()), len(self.uploads(server_release='2026.12.4', named='2026.12.4')))
        with self.assertRaisesRegex(RuntimeError, "upload named server release None, expected '2026.12.4'"):
            self.uploads(server_release='2026.12.4')
        with self.assertRaisesRegex(RuntimeError, "upload named server release '2026.12.3', expected '2026.12.4'"):
            self.uploads(server_release='2026.12.4', named='2026.12.3')
        with self.assertRaisesRegex(RuntimeError, "battery upload named server release None"):
            self.uploads(server_release='2026.12.4', named='2026.12.4', unnamed_route='/battery')


class TransportReplayTests(unittest.TestCase):
    """The topology replays the canary upload (the exact-receipt sensor route) slowly and across a short idle cut."""
    sample = str(uuid.uuid4())

    def replay(self, receipt, idle_failure, stalled=False):
        recipe = {'upload': {'url': 'https://public/enrollment/android/sensors/receipt',
                             'body': [{'id': self.sample}], 'headers': {}}}

        def answer(opener, url, method='GET', body=None, headers=None, upload_progress=None, **_):
            if stalled and upload_progress is not None:
                upload_progress['bytes_sent'] = 1
                raise urllib.error.URLError(TimeoutError('idle'))
            return receipt

        with patch.object(client, 'client', lambda ca: None), patch.object(client, 'request', answer):
            client.transport_replay(dict(recipe, download=None), None, idle_failure)

    def test_the_short_idle_control_upload_and_the_cut_are_judged_by_the_receipt(self):
        self.replay({'acceptedIds': [self.sample], 'discardedIds': [], 'heldIds': []}, True, stalled=True)
        with self.assertRaisesRegex(RuntimeError, 'short-idle control upload was not acknowledged'):
            self.replay({'acceptedIds': [], 'discardedIds': [self.sample], 'heldIds': []}, True, stalled=True)
        with self.assertRaisesRegex(RuntimeError, 'short-idle control upload was not acknowledged'):
            self.replay(1, True, stalled=True)

    def test_the_slow_replay_must_accept_the_canary_sample(self):
        with self.assertRaisesRegex(RuntimeError, 'slow replay did not acknowledge the uploaded row'):
            self.replay({'acceptedIds': [], 'discardedIds': [self.sample], 'heldIds': []}, False)
