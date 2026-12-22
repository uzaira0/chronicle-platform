#!/usr/bin/env python3
"""Real dashboard session, Android enrollment, uploads and PostgreSQL receipts."""
import argparse
import base64
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import http.cookiejar
import io
import json
import os
import http.client
import secrets
import re
import shlex
from pathlib import Path
import ssl
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit
import uuid
import zlib

REQUEST_TIMEOUT_SECONDS = 300
UPLOAD_LIMITS_OWNER = Path(__file__).resolve().parents[2] / 'generated/upload-limits.json'
UPLOAD_LIMITS = json.loads(UPLOAD_LIMITS_OWNER.read_text())
MAX_REQUEST_SIZE_BYTES = UPLOAD_LIMITS['MAX_REQUEST_SIZE_BYTES']
NEAR_LIMIT_BYTES = MAX_REQUEST_SIZE_BYTES - UPLOAD_LIMITS['REQUEST_HEADER_HEADROOM_BYTES']
LARGE_EXPORT_BYTES = 6 * 1024 * 1024
# The server discards usage events whose index-key text exceeds 2048 bytes, so the large export is
# many rows of a label that fits beside the fixture's other key fields.
LARGE_EXPORT_LABEL_BYTES = 1800
LARGE_EXPORT_ROWS = LARGE_EXPORT_BYTES // LARGE_EXPORT_LABEL_BYTES + 1
TRANSFER_CHUNK_BYTES = 64 * 1024
SLOW_TRANSFER_INTERVAL_SECONDS = 0.1
IDLE_GAP_SECONDS = 3
IDLE_FAILURE_DEADLINE_SECONDS = 10
BODY_PROBE_CONTROL_TIMEOUT_SECONDS = 5
BODY_DEADLINE_MIN_ELAPSED_FRACTION = 0.8
BROWSER_BURST_REQUESTS = 12
# Allow the legacy upload buffer time to drain on a predecessor installation.
PERSIST_WAIT_SECONDS = 420
EXPORT_RETRY_SECONDS = 30
UPLOAD_RETRY_INTERVAL_SECONDS = 0.12
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'selfhost'))
from chronicle_ops.mobile_canary import API_KEY_HEADER, CANARY_ROUTES, accepts_every_row
DEVICE_HEADER = 'X-Chronicle-Random-Device-Id'
# Caddy serves the researcher API (/chronicle/v3) at this prefix on the management origin.
DASHBOARD_API = '/chronicle/api/web'
ENROLLMENT_CODE_HEADER = 'X-Chronicle-Enrollment-Code'
MANIFEST_HEADER = 'X-Chronicle-Manifest-Digest'
# Android 95 sends the rows a server refused by name once more for each new release it reads here.
SERVER_RELEASE_HEADER = 'X-Chronicle-Server-Release'
TABLES = {'usage': 'chronicle_usage_events', 'sensors': 'android_sensor_data',
          'battery': 'battery_telemetry', 'connectivity-state': 'connectivity_state_events',
          'app-network-usage': 'app_network_usage', 'device-settings': 'device_settings',
          'upload-diagnostics': 'upload_diagnostics', 'availability': 'android_device_sensor_availability',
          'interaction': 'interaction_events', 'audio-activity': 'app_audio_activity',
          'audio-content': 'app_audio_content', 'notification-activity': 'notification_activity',
          'sleep': 'sleep_events', 'activity-recognition': 'activity_recognition_events', 'health-connect': 'health_metrics'}
# Every active Android source that is on by default must be listed: enrollment acknowledges
# exactly the effective enabled set, and unlisted defaults (android_device_lifecycle, android_questionnaire) count.
# Sensor sources cover every sensor tests/load/mobile-client.js generates; the server refuses a batch naming an
# unconsented sensor. The synthetic phone reports the research flavour, which collects every source listed here.
SOURCES = ('android_usage_events', 'android_device_lifecycle', 'android_questionnaire', 'android_sensor_accelerometer',
           'android_sensor_gyroscope', 'android_sensor_light', 'android_sensor_proximity', 'android_battery',
           'android_connectivity', 'android_app_network_usage', 'android_device_settings', 'android_upload_diagnostics',
           'android_accessibility_interaction', 'android_audio_activity',
           'android_audio_content', 'android_notification_activity', 'android_sleep_segments',
           'android_activity_recognition', 'android_health_connect')
DEVICE_FLAVOUR = 'research'
# One request record per iOS source, from the shared payload fixtures chronicle-models tests deserialize.
PAYLOAD_FIXTURES = Path(__file__).resolve().parents[2] / 'chronicle-models/fixtures/payloads'


def tls_context(ca):
    context = ssl.create_default_context(cafile=ca)
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    return context


def client(ca=None):
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar),
                                      urllib.request.HTTPSHandler(context=tls_context(ca)))


def configure_fixture_address(public, resolve_public):
    endpoint, origin = urlsplit('//' + resolve_public), urlsplit(public)
    if not endpoint.hostname or not endpoint.port:
        raise ValueError('fixture endpoint requires host:port')
    resolve = socket.getaddrinfo
    def fixture_address(host, port, *arguments, **keywords):
        if host == origin.hostname and int(port) == (origin.port or 443):
            host, port = endpoint.hostname, endpoint.port
        return resolve(host, port, *arguments, **keywords)
    socket.getaddrinfo = fixture_address


def request(opener, url, method='GET', body=None, headers=None, expected=(200, 201, 204), padding_bytes=0, body_interval=0,
            upload_progress=None, response_headers=None):
    """Every client call goes through here: POST carries a fresh Idempotency-Key (researcher creates answer 428
    without one) and PATCH must carry the If-Match ETag of the read it is based on (conditional edits answer 428)."""
    headers = dict(headers or {})
    if method == 'POST':
        headers.setdefault('Idempotency-Key', str(uuid.uuid4()))
    if method == 'PATCH' and 'If-Match' not in headers:
        raise ValueError(f'PATCH {url.split("?")[0]} needs If-Match with the ETag of the read it is based on')
    if body is not None:
        headers['Content-Type'] = 'application/json'
    data = json.dumps(body).encode() if body is not None else None
    if padding_bytes or body_interval:  # Two near-limit buffers exhaust the 128 MiB phone.
        length = max(len(data), padding_bytes)
        headers['Content-Length'] = str(length)
        def chunks(payload):
            for offset in range(0, length, TRANSFER_CHUNK_BYTES):
                size = min(TRANSFER_CHUNK_BYTES, length - offset)
                yield payload[offset:offset + size].ljust(size)
                if upload_progress is not None:
                    upload_progress['bytes_sent'] += size
                if body_interval:
                    time.sleep(body_interval)
        data = chunks(data)
    try:
        response = opener.open(urllib.request.Request(url, data, headers, method=method), timeout=REQUEST_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as error:
        if error.code not in expected:
            # Name the route and the server's reason; the body is an ApiError envelope, never a credential.
            error.msg = f'{error.msg} from {method} {url.split("?")[0]}: {error.read(2048).decode("utf-8", "replace")}'
            raise
        response = error
    with response:
        if response.status not in expected:
            raise RuntimeError(f'{method} {url.split("?")[0]} returned {response.status}')
        if response_headers is not None:
            response_headers.update((name.lower(), value) for name, value in response.headers.items())
        raw = response.read()
        if not raw:
            return None
        if 'application/json' not in response.headers.get('Content-Type', ''):
            raise RuntimeError('API success did not contain JSON')
        if response.headers.get('Content-Encoding') == 'gzip':
            raw = gzip.decompress(raw)
        return json.loads(raw)


def enroll(opener, url, body, headers):
    # Enrollment and its collection acknowledgment each retry with one payload and key.
    headers = {**headers, 'Idempotency-Key': str(uuid.uuid4())}
    for attempt in range(13):
        try:
            return request(opener, url, 'POST', body, headers)
        except urllib.error.HTTPError as error:
            if error.code != 503 or error.headers.get('Retry-After') != '5' or attempt == 12:
                raise
            error.close()
            time.sleep(5)


def probe_body_deadline(origin, ca, deadline_seconds):
    """Trickle an incomplete body with an invalid key: the body is read before key authentication."""
    endpoint = urlsplit(origin)
    connection = socket.create_connection((endpoint.hostname, endpoint.port or (443 if endpoint.scheme == 'https' else 80)), timeout=BODY_PROBE_CONTROL_TIMEOUT_SECONDS)
    if endpoint.scheme == 'https':
        connection = tls_context(ca).wrap_socket(connection, server_hostname=endpoint.hostname)
    connection.settimeout(SLOW_TRANSFER_INTERVAL_SECONDS)
    started = time.monotonic()
    with connection:
        path = '/chronicle/v4/study/00000000-0000-0000-0000-000000000001/participant/deadline-probe/android'
        connection.sendall((f'POST {path} HTTP/1.1\r\nHost: {endpoint.netloc}\r\nContent-Type: application/json\r\n'
                            f'{API_KEY_HEADER}: invalid-deadline-fixture\r\nContent-Length: {NEAR_LIMIT_BYTES}\r\n\r\n[').encode())
        checked_health = False
        while time.monotonic() - started < deadline_seconds + IDLE_FAILURE_DEADLINE_SECONDS:
            try:
                connection.sendall(b' ')
                response = connection.recv(4096)
            except socket.timeout:
                if not checked_health:
                    with client(ca).open(origin.rstrip('/') + '/health', timeout=BODY_PROBE_CONTROL_TIMEOUT_SECONDS) as health:
                        if health.status not in (200, 204):
                            raise RuntimeError('health failed during the partial upload')
                    checked_health = True
                continue
            except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                response = b''
            elapsed = time.monotonic() - started
            if elapsed < deadline_seconds * BODY_DEADLINE_MIN_ELAPSED_FRACTION:
                raise RuntimeError('upload was rejected before the body deadline; probe did not exercise the body reader')
            if response.startswith(b'HTTP/') and response.split(b' ', 2)[1] == b'401':
                raise RuntimeError('incomplete body reached key authentication')
            print('PASS incomplete trickled body ended at the read deadline; health remained responsive')
            return
    raise RuntimeError('incomplete trickled body exceeded the listener read deadline')


def batches(now):
    sample = {'id': str(uuid.uuid4()), 'timestamp': now, 'timezone': 'America/Santiago'}
    return {
        'usage': [{'@class': 'com.openlattice.chronicle.android.ChronicleUsageEvent', 'clientEventId': sample['id'],
                   'usageIdentityVersion': 2, 'uncertainReread': False,
                   'appPackageName': 'org.chronicle.smoke', 'interactionType': 'Activity Resumed', 'eventType': 1,
                   'timestamp': now, 'timezone': sample['timezone'], 'applicationLabel': 'Smoke'}],
        'sensors': [dict(sample, sensor='accelerometer', x=1.0, y=2.0, z=3.0, accuracy=3)],
        'battery': [dict(sample, levelPercent=80, chargingState='DISCHARGING', plugType='UNPLUGGED',
                         temperatureDeciC=250, voltageMillivolts=4000, health='GOOD')],
        'connectivity-state': [dict(sample, eventType='SNAPSHOT', transport='WIFI', connected=True, metered=False, validated=True)],
        'app-network-usage': [dict(sample, packageName='org.chronicle.smoke', networkType='WIFI', rxBytes=100, txBytes=50,
                                   bucketStartMillis=1, bucketEndMillis=2)],
        'device-settings': [dict(sample, fontScale=1.0, batterySaver=False)],
        'interaction': [dict(sample, eventType='CLICK', gridRows=1, gridCols=1, gridRow=0, gridCol=0,
                             elementRole='android.widget.Button', foregroundPackage='org.chronicle.smoke')],
        'audio-activity': [dict(sample, eventType='SNAPSHOT', audioActive=False)],
        'audio-content': [dict(sample, audioPackage='org.chronicle.smoke', title='Synthetic fixture')],
        'notification-activity': [dict(sample, eventType='POSTED', packageName='org.chronicle.smoke')],
        'sleep': [dict(sample, eventType='CLASSIFY', confidence=80)],
        'activity-recognition': [dict(sample, activityType='STILL', confidence=80)],
        'health-connect': [dict(sample, metricType='STEPS', value=1.0, unit='count', startMillis=1, endMillis=2)],
        'upload-diagnostics': [{'id': sample['id'], 'day': now[:10], 'moduleFamily': 'CONNECTIVITY', 'issueCode': 'TIMEOUT',
                                'count': 1, 'firstOccurredAt': now, 'lastOccurredAt': now}],
    }


def dashboard_client(management, ca, password):
    browser = client(ca)
    browser_headers = {'Origin': management}
    login_url = management + '/chronicle/v3/auth/dashboard-login'
    try:
        login = request(browser, login_url, 'POST', {'password': password}, browser_headers)
    except urllib.error.HTTPError as error:
        # The release drill also seeds a supported predecessor that still has Caddy Basic.
        if error.code != 401 or not error.headers.get('WWW-Authenticate', '').lower().startswith('basic '):
            raise
        error.close()
        basic = base64.b64encode(('researcher:' + password).encode()).decode()
        browser_headers['Authorization'] = 'Basic ' + basic
        login = request(browser, login_url, 'POST', {'password': password}, browser_headers)
    if not login.get('authenticated') or not login.get('csrfToken'):
        raise RuntimeError('dashboard login did not issue an authenticated CSRF session')
    session = request(browser, management + '/chronicle/v3/auth/session', headers=browser_headers)
    if not session.get('authenticated') or not session.get('csrfToken'):
        raise RuntimeError('cookie-backed authenticated follow-up failed')
    # Session bootstrap reissues the CSRF cookie; like the dashboard, send the current token.
    browser_headers['X-CSRF-Token'] = session['csrfToken']
    return browser, browser_headers


def assert_study(records, management, ca, password):
    browser, headers = dashboard_client(management, ca, password)
    study = str(uuid.UUID(records['study']))
    response = request(browser, management + DASHBOARD_API + '/study/' + study, headers=headers)
    if response.get('id') != study:
        raise RuntimeError('persisted study was not readable with its researcher permissions')


def save_session(management, ca, password, destination):
    """Keep one dashboard session's cookies and CSRF header so a later probe can replay it after a rotation."""
    browser, headers = dashboard_client(management, ca, password)
    jar = next(handler.cookiejar for handler in browser.handlers if isinstance(handler, urllib.request.HTTPCookieProcessor))
    cookies = [dict(name=cookie.name, value=cookie.value, domain=cookie.domain, path=cookie.path, secure=cookie.secure)
               for cookie in jar]
    with open(destination, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
        json.dump({'cookies': cookies, 'headers': headers}, output)


def session_state(management, ca, saved, records):
    """'valid' when the saved session still reads the persisted study through the live backend, else 'refused'."""
    state = json.loads(Path(saved).read_text())
    browser = client(ca)
    jar = next(handler.cookiejar for handler in browser.handlers if isinstance(handler, urllib.request.HTTPCookieProcessor))
    for cookie in state['cookies']:
        jar.set_cookie(http.cookiejar.Cookie(0, cookie['name'], cookie['value'], None, False, cookie['domain'], True,
                                             cookie['domain'].startswith('.'), cookie['path'], True, cookie['secure'],
                                             None, False, None, None, {}))
    study = str(uuid.UUID(records['study']))
    try:
        response = request(browser, management + DASHBOARD_API + '/study/' + study, headers=state['headers'])
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            error.close()
            return 'refused'
        raise
    if response.get('id') != study:
        raise RuntimeError('saved session read a different study')
    return 'valid'


def login_refused(management, ca, password):
    try:
        dashboard_client(management, ca, password)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            error.close()
            return True
        raise
    return False


def create_study(browser, browser_headers, api, now, organization_ids=()):
    study = request(browser, api + '/study', 'POST',
                    {'title': 'Topology synthetic study', 'contact': 'synthetic@example.org',
                     # Keep the synthetic response above Caddy's 512-byte gzip threshold.
                     'description': 'Synthetic study for release qualification. ' * 14,
                     'organizationIds': list(organization_ids),
                     'modules': {'CHRONICLE_DATA_COLLECTION': {}}, 'startedAt': (now - timedelta(days=1)).isoformat(), 'endedAt': (now + timedelta(days=2)).isoformat()}, browser_headers)
    return str(uuid.UUID(study))


def configure_study(browser, browser_headers, api, study, public, now, *, verify_gzip=False, sources=SOURCES):
    """Enable every listed source and publish the participant policy, each edit conditional on the last revision."""
    base = api + '/study/' + study
    revision = {}
    request(browser, base, headers=browser_headers, response_headers=revision)
    required = {'android_usage_events', 'android_device_lifecycle'}
    setting = {'@class': 'com.openlattice.chronicle.collection.CollectionSettings', 'version': 3,
               'android': {'sources': {source: {'enabled': True, 'required': source in required} for source in sources}},
               'ios': {'sources': {}}}
    if 'android_health_connect' in setting['android']['sources']:
        setting['android']['sources']['android_health_connect']['healthConnectRecordTypes'] = ['steps']
    request(browser, base + '/settings/type/DataCollection', 'PATCH', setting,
            {**browser_headers, 'If-Match': revision['etag']}, response_headers=revision)
    if verify_gzip:
        plain, compressed = {}, {}
        for encoding, received in (('identity', plain), ('gzip', compressed)):
            request(browser, base, headers={**browser_headers, 'Accept-Encoding': encoding}, response_headers=received)
        tag = plain.get('etag', '')
        gzip_tag = tag[:-1] + '-gzip"'
        if (plain.get('content-encoding', 'identity') != 'identity' or not re.fullmatch(r'"[0-9]+"', tag)
                or compressed.get('content-encoding') != 'gzip' or compressed.get('etag') != gzip_tag):
            raise RuntimeError('Dashboard proxy did not issue the expected strong gzip variant for the same revision '
                               f'(plain={plain.get("content-encoding", "identity")}, '
                               f'length={plain.get("content-length", "unknown")}, '
                               f'variant={compressed.get("content-encoding", "identity")}, '
                               f'same_tag={compressed.get("etag") == tag}, '
                               f'gzip_tag={compressed.get("etag") == gzip_tag})')
        revision = compressed
    fields = ('responsibleInstitution', 'serverOperator', 'researchContact', 'purpose', 'expectedDuration', 'procedures',
              'foreseeableRisks', 'expectedBenefits', 'dataUseAndSharing', 'retentionAndDeletion')
    policy = dict.fromkeys(fields, 'Synthetic release qualification only')
    policy.update({'@class': 'com.openlattice.chronicle.study.StudyParticipantPolicy', 'version': 'smoke-1',
                   'effectiveAt': now.isoformat(), 'privacyPolicyUrl': public + '/chronicle/privacy',
                   'withdrawalUrl': public + '/chronicle/withdraw'})
    request(browser, base + '/settings/type/ParticipantPolicy', 'PATCH', policy,
            {**browser_headers, 'If-Match': revision['etag']})
    return policy


def add_participant(browser, browser_headers, base, participant):
    request(browser, base + '/participant', 'POST', {'participantId': participant, 'candidate': {},
                                                   'participationStatus': 'ENROLLED'}, browser_headers)


def verify_research_edits(browser, headers, base, participant, policy):
    """Check the fresh study through the authenticated dashboard before issuing its invitation."""
    def check_patch(url, tag, status, problem=None, body=None):
        # Only this negative control can omit If-Match. request() still enforces it on real writes.
        edit = urllib.request.Request(url, headers=headers, method='PATCH')
        if tag is not None:
            edit.add_header('If-Match', tag)
        if body is not None:
            edit.add_header('Content-Type', 'application/json')
            edit.data = json.dumps(body).encode()
        try:
            response = browser.open(edit, timeout=REQUEST_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as error:
            with error:
                if error.code != status:
                    raise RuntimeError(f'Dashboard edit returned {error.code}, expected {status}') from error
                if problem:
                    payload = json.load(error)
                    if (error.headers.get_content_type() != 'application/problem+json'
                            or payload.get('status') != status
                            or payload.get('type') != 'tag:chronicle.internal,2026:' + problem):
                        raise RuntimeError(f'Dashboard edit did not return {problem}')
            return
        with response:
            if status != 204 or response.status != 204 or response.read():
                raise RuntimeError(f'Dashboard edit returned {response.status} with unexpected status or body, expected {status}')

    if request(browser, base + '/lifecycle', headers=headers) != 'ACTIVE':
        raise RuntimeError('Expected the ACTIVE lifecycle string for the fresh study')
    plain = {}
    request(browser, base, headers={**headers, 'Accept-Encoding': 'identity'}, response_headers=plain)
    tag = plain['etag']
    if not re.fullmatch(r'"[1-9][0-9]*"', tag):
        raise RuntimeError('Expected a strong study revision after publishing the policy')
    settings = base + '/settings/type/ParticipantPolicy'
    check_patch(settings, None, 428, body=policy)
    check_patch(settings, '*', 400, 'PRECONDITION_WILDCARD_REFUSED', policy)
    for invalid in ('W/' + tag, f'"{int(tag[1:-1]) - 1}"',
                    *(tag[:-1] + suffix + '"' for suffix in ('-br', '-zstd', '-deflate', '--gzip'))):
        check_patch(settings, invalid, 412, body=policy)

    def current():
        rows = request(browser, base + '/participants', headers=headers)
        row, = (entry for entry in rows if entry['participantId'] == participant)
        return row['participationStatus'], row['statusRevision']

    state, revision = current()
    if state != 'ENROLLED' or type(revision) is not int or revision < 0:
        raise RuntimeError('Expected an enrolled participant with a status revision')
    status = base + '/participant/' + participant + '/status?participationStatus='
    for target in ('ERASED', 'UNKNOWN'):
        check_patch(status + target, f'"{revision}"', 400, 'PARTICIPATION_STATUS_NOT_WRITABLE')
        if current() != (state, revision):
            raise RuntimeError(f'{target} changed the participant or its revision')
    # Preserve capture continuity for this same participant's mobile enrollment and uploads.
    check_patch(status + state, f'"{revision}-gzip"', 412)
    check_patch(status + state, f'"{revision}"', 204)
    if current() != (state, revision):
        raise RuntimeError('Idempotent status edit changed the participant or its revision')
    print('PASS dashboard study revisions, lifecycle, read-only statuses and empty 204 enrollment update')


def seed_probe_alert(opener, api, headers, study, participant, native_headers, device):
    """Exercise the supported compatibility refusal on a synthetic device, without waiting for the hourly job."""
    minimum = '2099.12.31'
    status = api.removesuffix('/v3') + f'/v4/study/{study}/participant/{participant}/status'
    refused = request(opener, status, headers={**native_headers, 'X-Chronicle-App-Build': 'android/106',
                                               'X-Chronicle-Min-Server-Release': minimum}, expected=(400,))
    if refused.get('code') != 'SERVER_UPDATE_REQUIRED':
        raise RuntimeError('Probe device did not receive a server update refusal')
    page = request(opener, api + '/compliance/study/' + study + '/alerts', headers=headers)
    alerts = [alert for row in page['participants'] if row['participantId'] == participant
              for alert in row['alerts'] if alert['kind'] == 'SERVER_UPDATE_REQUIRED' and not alert.get('acknowledgedAt')
              and any(detail.get('device') == device and detail.get('minServerRelease') == minimum
                      for detail in alert['details'])]
    if len(alerts) != 1:
        raise RuntimeError('Expected one open update alert for the enrolled probe device')
    return str(uuid.UUID(alerts[0]['alertId']))


def api_fixture_study(api, token, public, participant):
    """Seed real related resources; the returned context belongs only in a private fixture file."""
    endpoint = urlsplit(api)
    if (endpoint.scheme != 'http' or endpoint.hostname not in {'127.0.0.1', '::1'} or endpoint.username is not None
            or endpoint.path != '/chronicle/v3' or endpoint.query or endpoint.fragment):
        raise ValueError('Authorization seed requires the disposable loopback API')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {'Authorization': 'Bearer ' + token}
    now = datetime.now(timezone.utc)
    principals = request(opener, api + '/admin/principals', headers=headers)
    # The disposable backend seeds these researcher actors with only their USER principal, and this seed
    # creates ownership ACLs, not group grants. The server has authenticated the token for the read above;
    # its subject supplies the independent expected identity, never the returned response itself.
    try:
        encoded_claims = token.split('.')[1]
        user_id = json.loads(base64.urlsafe_b64decode(encoded_claims + '=' * (-len(encoded_claims) % 4)))['sub']
        if not isinstance(user_id, str) or not user_id:
            raise ValueError('Missing subject')
    except (IndexError, KeyError, ValueError) as error:
        raise ValueError('Fixture token needs a valid own principal subject') from error
    expected_principals = [{'type': 'USER', 'id': user_id}]
    if principals != expected_principals:
        raise ValueError('Self-introspection must return exactly the fixture actor own principal')
    organization = str(uuid.UUID(request(opener, api + '/organization', 'POST',
                                        {'title': 'Authorization probe organization', 'description': 'Synthetic fixture'}, headers)))
    study = create_study(opener, headers, api, now, (organization,))
    sources = (*SOURCES, 'android_usage_events_activity_class', 'android_notifications')
    policy = configure_study(opener, headers, api, study, public, now, sources=sources)
    base = api + '/study/' + study
    # Recipient configuration is locked once anyone enrolls. This event is not emitted by the participant seed.
    webhook_body = {'url': 'https://example.org/chronicle-probe', 'secret': secrets.token_urlsafe(32),
                    'eventTypes': ['STUDY_STATUS_CHANGED'], 'description': 'Synthetic authorization probe'}
    webhook = request(opener, base + '/webhooks', 'POST', webhook_body, headers)
    questionnaire_body = {'id': None, 'title': 'Authorization probe questionnaire', 'dateCreated': None,
                          'description': 'Synthetic fixture', 'active': True,
                          'questions': [{'title': 'Synthetic answer', 'choices': ['Yes', 'No']}], 'recurrenceRule': None}
    survey = api + '/survey/' + study
    questionnaire = str(uuid.UUID(request(opener, survey + '/questionnaire', 'POST', questionnaire_body, headers)))
    key_body = {'name': 'Authorization probe key', 'scope': 'READ_ONLY', 'expiresInDays': 1}
    key = request(opener, base + '/api-keys', 'POST', key_body, headers)
    add_participant(opener, headers, base, participant)
    invitation = issue_invitation(opener, headers, api, study, participant)
    native_headers, device, acknowledgment = enroll_probe_device(opener, invitation, api, study, participant, policy,
                                                                 now, sources=sources)
    alert_id = seed_probe_alert(opener, api, headers, study, participant, native_headers, device)
    notes = base + '/participant/' + participant + '/notes'
    note_body = {'note': 'Synthetic authorization probe', 'refersTo': now.date().isoformat()}
    note_id = str(uuid.UUID(request(opener, notes, 'POST', note_body, headers)['noteId']))
    if not any(row['noteId'] == note_id and row['participantId'] == participant
               and all(row[key] == value for key, value in note_body.items())
               for row in request(opener, notes, headers=headers)):
        raise RuntimeError('Missing persisted note for the probe participant')
    # A separate participant supplies a real deletion-ledger ID without quarantining the target's enrolled device.
    deletion_participant = 'probe-deletion-' + uuid.uuid4().hex
    add_participant(opener, headers, base, deletion_participant)
    deletion_preview = request(opener, base + '/participants/' + deletion_participant + '/purge/preview', headers=headers)
    operation = request(opener, base + '/participants/purge', 'POST',
                        {'participantId': deletion_participant, 'confirmationToken': deletion_preview['confirmationToken']}, headers)[0]
    preview = request(opener, base + '/participants/' + participant + '/purge/preview', headers=headers)
    study_headers, annotation_headers, questionnaire_headers = {}, {}, {}
    snapshot = request(opener, base, headers=headers, response_headers=study_headers)
    collection = request(opener, base + '/settings/type/DataCollection', headers=headers)
    request(opener, base + '/participant/' + participant + '/annotations', headers=headers, response_headers=annotation_headers)
    request(opener, survey + '/questionnaire/' + questionnaire, headers=headers, response_headers=questionnaire_headers)
    participants = request(opener, base + '/participants', headers=headers)
    status_revision = next(row['statusRevision'] for row in participants if row['participantId'] == participant)
    # The owner's export succeeds, so a probe refused on this route is refused by authorization.
    usage_export(opener, base, headers, participant)
    if request(opener, api + '/admin/principals', headers=headers) != expected_principals:
        raise ValueError('Resource creation changed the fixture actor own principal set')
    if request(opener, base + '/webhooks/' + webhook['webhookId'] + '/deliveries', headers=headers):
        raise RuntimeError('Registration-only seed unexpectedly created a webhook delivery')
    context = {'study': study, 'participant': participant, 'studyId': study, 'participantId': participant,
               'id': user_id, 'userId': user_id, 'name': 'STUDIES', 'settingType': 'DataCollection',
               'noteId': note_id, 'alertId': alert_id,
               'organizationId': organization, 'questionnaireId': questionnaire, 'webhookId': webhook['webhookId'],
               'keyId': key['keyId'], 'operationId': str(uuid.UUID(operation)), 'randomDeviceId': device,
               # The caller reads actor A's separate record; target B's key must never change the probe's actor.
               'nativeHeaders': native_headers, 'principals': expected_principals, 'operations': {}}
    payloads = batches(now.isoformat())
    usage = payloads['usage'][0]
    section = {key: usage[key] for key in ('clientEventId', 'appPackageName', 'eventType', 'timestamp', 'timezone')}
    notification = {key: usage[key] for key in ('appPackageName', 'applicationLabel', 'timestamp', 'timezone',
                                                'usageIdentityVersion', 'uncertainReread')}
    body_by_operation = {
        'StudyController.createStudyTeamNote': note_body,
        'StudyController.updateStudyTeamNote': dict(note_body, note='Edited synthetic note'),
        'StudyV4Controller.uploadAndroidInAppSections': [dict(section, activityClass='org.chronicle.smoke.MainActivity')],
        'StudyV4Controller.uploadAndroidNotifications': [
            dict(notification, clientEventId=str(uuid.uuid4()), eventType=10, interactionType='Notification Seen')],
        'StudyController.updateStudy': {'title': snapshot['title']},
        'StudyController.registerParticipant': {'participantId': participant, 'candidate': {'id': str(uuid.uuid4())}, 'participationStatus': 'ENROLLED'},
        'StudyController.updateStudySettings': collection,
        'StudyController.updateParticipantAnnotations': {'participantTags': ['probe']},
        'StudyController.deleteStudyParticipants': [participant],
        'SurveyController.createQuestionnaire': questionnaire_body,
        'SurveyController.updateQuestionnaire': {'title': questionnaire_body['title'], 'description': 'Synthetic fixture',
                                               'active': True, 'questions': questionnaire_body['questions']},
        'SurveyController.setAppsFilteredForStudyAppUsageSurvey': ['org.chronicle.probe'],
        'SurveyController.filterAppForStudyAppUsageSurvey': ['org.chronicle.probe'],
        'SurveyController.allowAppForStudyAppUsageSurvey': ['org.chronicle.probe'],
        'ParticipantPurgeController.executeParticipantPurge': {'participantId': participant, 'confirmationToken': preview['confirmationToken']},
        'ParticipantFormAccessController.createAccessCode': {'formKind': 'QUESTIONNAIRE', 'resourceId': questionnaire},
        'WebhookController.createWebhook': webhook_body,
        'ApiKeyController.createApiKey': key_body,
        'StudyV4Controller.uploadAndroidUsageEventDataV4': payloads['usage'],
        'StudyV4Controller.uploadBatteryTelemetryV4': payloads['battery'],
        'StudyV4Controller.uploadConnectivityStateEventsV4': payloads['connectivity-state'],
        'StudyV4Controller.uploadAppNetworkUsageV4': payloads['app-network-usage'],
        'StudyV4Controller.uploadDeviceSettingsV4': payloads['device-settings'],
        'StudyV4Controller.uploadInteractionEventsV4': payloads['interaction'],
        'StudyV4Controller.uploadAudioActivityV4': payloads['audio-activity'],
        'StudyV4Controller.uploadAudioContentV4': payloads['audio-content'],
        'StudyV4Controller.uploadNotificationActivityV4': payloads['notification-activity'],
        'StudyV4Controller.uploadSleepEventsV4': payloads['sleep'],
        'StudyV4Controller.uploadActivityRecognitionEventsV4': payloads['activity-recognition'],
        'StudyV4Controller.uploadHealthMetricsV4': payloads['health-connect'],
        **{f'StudyV4Controller.uploadIos{name}V4': json.loads((PAYLOAD_FIXTURES / family / 'valid.json').read_text())
           for name, family in (('ScreenState', 'ios-screen-state'), ('MotionActivity', 'ios-motion-activity'),
                                ('Pedometer', 'ios-pedometer'), ('Battery', 'ios-battery'),
                                ('NetworkPath', 'ios-network-path'), ('SoundClassification', 'ios-sound-classification'),
                                ('UserIdentification', 'ios-user-identification'),
                                ('Diagnostics', 'ios-upload-diagnostics'))},
        'StudyV4Controller.uploadAndroidReleaseDiagnosticsV4': json.loads(
            (PAYLOAD_FIXTURES / 'android-release-diagnostics/valid.json').read_text()),
        'StudyV4Controller.reportAndroidSensorAvailabilityV4': {'availableSensors': ['accelerometer']},
        'StudyV4Controller.uploadAndroidSensorDataReceiptV4': payloads['sensors'],
        'StudyV4Controller.uploadDiagnosticsV4': payloads['upload-diagnostics'],
        'StudyV4Controller.reportCollectionAcknowledgmentV4': acknowledgment,
        'StudyV4Controller.reportCollectionAcknowledgmentIosV4': {
            'build': 'research', 'acknowledgedSources': ['ios_screen_time'], 'acknowledgedAt': now.isoformat()},
        'StudyV4Controller.uploadScreenTimeDataV4': {
            'schemaVersion': 1,
            'generatedAt': now.isoformat(), 'records': [{'id': str(uuid.uuid4()), 'rowKind': 'application',
                'capturedAt': now.isoformat(), 'observationStart': (now - timedelta(minutes=1)).isoformat(),
                'observationEnd': now.isoformat(), 'timezoneIdentifier': 'UTC',
                'bundleIdentifier': 'org.chronicle.probe', 'durationSeconds': 30}]},
    }
    inventory = json.loads((Path(__file__).resolve().parents[2] / 'chronicle-server/src/test/resources/route-inventory.json').read_text())
    for route in inventory:
        operation_name, method, path = (route[name] for name in ('operation', 'method', 'path'))
        entry = {'headers': {}}
        if method == 'POST':
            entry['headers']['Idempotency-Key'] = str(uuid.uuid4())
        if method in {'PATCH', 'PUT', 'POST', 'DELETE'}:
            revision = (annotation_headers['etag'] if operation_name == 'StudyController.updateParticipantAnnotations'
                        else questionnaire_headers['etag'] if operation_name == 'SurveyController.updateQuestionnaire'
                        else f'"{status_revision}"' if operation_name == 'StudyController.updateParticipationStatus'
                        or operation_name.startswith('ParticipantProcessingController.')
                        else study_headers['etag'])
            entry['headers']['If-Match'] = revision
        if operation_name in body_by_operation:
            entry['body'] = body_by_operation[operation_name]
        if operation_name == 'StudyController.getParticipantsData':
            entry['query'] = {'dataType': 'AndroidAppUsage', 'participantId': [participant]}
        if operation_name == 'StudyController.postParticipantsData':
            entry['body'] = {'dataType': 'AndroidAppUsage', 'participantId': [participant], 'responseType': 'csv'}
        # The schema describes the JSON report. Alternate wire formats share its path.
        key = method + ' ' + path
        if key not in context['operations'] or 'body' in entry:
            context['operations'][key] = entry
    return context


def issue_invitation(opener, researcher_headers, api, study, participant):
    return request(opener, api + '/study/' + study + '/participant/' + participant + '/form-access-codes',
                   'POST', {'formKind': 'ENROLLMENT'}, researcher_headers)


def enroll_probe_device(device_opener, invitation, api, study, participant, policy, now, *, sources=SOURCES):
    # The seed uses the disposable API transport; --public is the policy's canonical HTTPS origin.
    endpoint = urlsplit(api)
    enrollment = f'{endpoint.scheme}://{endpoint.netloc}/chronicle/v4/study/{study}/participant/{participant}'
    source_device = str(uuid.uuid4())
    headers = {DEVICE_HEADER: source_device, ENROLLMENT_CODE_HEADER: invitation['accessCode']}
    preview = request(device_opener, enrollment + '/enrollment-preview?platform=android', headers=headers)
    proposed = uuid.uuid4().hex
    headers.update({'X-Chronicle-App-Build': 'android/106', MANIFEST_HEADER: preview['manifestDigest'],
                    'X-Chronicle-Enrollment-Attempt-Id': str(uuid.uuid4()),
                    'X-Chronicle-Proposed-Api-Key': 'ck_' + proposed[:8] + '_' + proposed})
    android = {'@class': 'com.openlattice.chronicle.sources.AndroidDevice',
               'sdkVersion': '36', 'osVersion': '16', **dict.fromkeys(('device', 'model', 'codename', 'brand', 'product'), 'synthetic')}
    enrolled = enroll(device_opener, enrollment + '/enroll', android, headers)
    replay = enroll(device_opener, enrollment + '/enroll', android, headers)
    if enrolled != replay or not enrolled.get('apiKey'):
        raise RuntimeError('fixture enrollment did not replay the same device credential')
    native_headers = {DEVICE_HEADER: source_device, API_KEY_HEADER: enrolled['apiKey']}
    acknowledgment = {'flavour': DEVICE_FLAVOUR, 'acknowledgedSources': list(sources), 'acknowledgedAt': now.isoformat(),
                      'settingsVersion': preview['manifest']['settingsVersion'], 'disclosureVersion': policy['version'],
                      'manifestDigest': preview['manifestDigest']}
    enroll(device_opener, enrollment + '/android/collection-ack', acknowledgment, native_headers)
    return native_headers, str(uuid.UUID(enrolled['chronicleId'])), acknowledgment


def write_private_fixture(path, records):
    """Create the private probe context with its permissions in force before any bytes are written."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as output:
        json.dump(records, output)


def benchmark_device_inventory(public, management, ca, password, count, destination):
    """Enroll each benchmark VU through the existing researcher/invitation/consent flow."""
    if count <= 0:
        raise ValueError('benchmark device count must be positive')
    if Path(destination).exists():
        raise FileExistsError(destination)
    browser, headers = dashboard_client(management, ca, password)
    now = datetime.now(timezone.utc)
    api = management + DASHBOARD_API
    study = create_study(browser, headers, api, now)
    policy = configure_study(browser, headers, api, study, public, now)
    # Only the researcher issues invitations. Independent phones share consent publication cycles.
    pending = []
    with ThreadPoolExecutor(max_workers=6) as phones:
        for _ in range(count):
            participant = 'benchmark-' + uuid.uuid4().hex
            add_participant(browser, headers, api + '/study/' + study, participant)
            invitation = issue_invitation(browser, headers, api, study, participant)
            future = phones.submit(enroll_probe_device, client(ca), invitation, api, study, participant, policy, now)
            pending.append((participant, future))
        records = []
        for participant, future in pending:
            native, _, _ = future.result()
            records.append({'participant_id': participant, 'random_device_id': native[DEVICE_HEADER],
                            'api_key': native[API_KEY_HEADER]})
    if len({record['api_key'] for record in records}) != count:
        raise RuntimeError('benchmark enrollment returned duplicate device credentials')
    write_private_fixture(destination, records)
    first = records[0]
    return {'API_KEY': first['api_key'], 'TEST_STUDY_ID': study,
            'TEST_PARTICIPANT_ID': first['participant_id'], 'TEST_RANDOM_DEVICE_ID': first['random_device_id']}


def decision_headers(proof, version):
    receipt = proof.get('receipt') if isinstance(proof, dict) else None
    # DecisionReply carries an opaque encrypted token. Only the server opens it.
    if (not isinstance(receipt, str) or not 41 <= len(receipt) <= 8 * 1024 * 1024 - 1024 or
            not re.fullmatch(r'v1\.[A-Za-z0-9_-]+', receipt) or
            proof.get('settingsVersion') != version or type(proof.get('decisionSeq')) is not int or proof['decisionSeq'] < 1):
        raise RuntimeError('missing signed collection acknowledgment for the enrollment revision')
    return {'X-Chronicle-Collection-Version': str(version), 'X-Chronicle-Collection-Decision': str(proof['decisionSeq'])}


def require_release(response_headers, expected, route):
    """The release the server names on the phone's replies, as the bundle's manifest names it."""
    named = response_headers.get(SERVER_RELEASE_HEADER.lower())
    if named != expected:
        raise RuntimeError(f'{route} named server release {named!r}, expected {expected!r}')


def exercise(public, management, ca, password, *, transport_recipe=None, enrollment_credentials=None, seed_only=False,
             mobile_canary=None, server_release=None):
    browser, browser_headers = dashboard_client(management, ca, password)
    phone = client(ca)
    now = datetime.now(timezone.utc)
    api = management + DASHBOARD_API
    study = create_study(browser, browser_headers, api, now)
    base = api + '/study/' + study
    policy = configure_study(browser, browser_headers, api, study, public, now, verify_gzip=server_release is not None)
    participant = 'smoke-' + uuid.uuid4().hex
    add_participant(browser, browser_headers, base, participant)
    if server_release is not None:
        verify_research_edits(browser, browser_headers, base, participant, policy)
    invitation = request(browser, base + '/participant/' + participant + '/form-access-codes', 'POST',
                         {'formKind': 'ENROLLMENT'}, browser_headers)
    device = str(uuid.uuid4())
    enrollment = public + '/chronicle/v4/study/' + study + '/participant/' + participant
    headers = {DEVICE_HEADER: device, ENROLLMENT_CODE_HEADER: invitation['accessCode']}
    preview = request(phone, enrollment + '/enrollment-preview?platform=android', headers=headers)
    if preview['manifest']['serverOrigin'].rstrip('/') != public:
        raise RuntimeError('manifest used the wrong canonical origin')
    proposed = uuid.uuid4().hex
    headers.update({'X-Chronicle-App-Build': 'android/106', MANIFEST_HEADER: preview['manifestDigest'],
                    'X-Chronicle-Enrollment-Attempt-Id': str(uuid.uuid4()),
                    'X-Chronicle-Proposed-Api-Key': 'ck_' + proposed[:8] + '_' + proposed})
    android = {'@class': 'com.openlattice.chronicle.sources.AndroidDevice', 'sdkVersion': '36', 'osVersion': '16'}
    android.update(dict.fromkeys(('device', 'model', 'codename', 'brand', 'product'), 'synthetic'))
    enrollment_recipe = {'url': enrollment + CANARY_ROUTES['enrollment'], 'body': android, 'headers': dict(headers)}
    enrolled = enroll(phone, enrollment_recipe['url'], android, headers)
    replay = enroll(phone, enrollment_recipe['url'], android, headers)
    if enrolled != replay or not enrolled.get('apiKey'):
        raise RuntimeError('lost enrollment acknowledgement did not replay the same device credential')
    headers = {DEVICE_HEADER: device, API_KEY_HEADER: enrolled['apiKey']}
    if enrollment_credentials:
        credentials_path = Path(enrollment_credentials)
        with credentials_path.open('x') as output:
            credentials_path.chmod(0o600)
            json.dump({'API_KEY': enrolled['apiKey'], 'TEST_STUDY_ID': study,
                       'TEST_PARTICIPANT_ID': participant, 'TEST_RANDOM_DEVICE_ID': device}, output)
    manifest = preview['manifest']
    acknowledgment = {'flavour': DEVICE_FLAVOUR, 'acknowledgedSources': list(SOURCES), 'acknowledgedAt': now.isoformat(),
                      'settingsVersion': manifest['settingsVersion'], 'disclosureVersion': policy['version'],
                      'manifestDigest': preview['manifestDigest']}
    acknowledgment_recipe = {'url': enrollment + CANARY_ROUTES['collection_ack'], 'body': acknowledgment, 'headers': dict(headers)}
    if server_release is None:
        enroll(phone, acknowledgment_recipe['url'], acknowledgment, headers)
    else:
        proof = enroll(phone, acknowledgment_recipe['url'], acknowledgment,
                       {**headers, 'X-Chronicle-Decision-Receipt': 'v1'})
        headers.update(decision_headers(proof, manifest['settingsVersion']))
        named = {}
        request(phone, enrollment + '/status', headers=headers, response_headers=named)
        require_release(named, server_release, 'status poll')
        assert_decoded_limit(phone, enrollment + '/android/sensors/receipt', headers)
    assert_oversize_rejected(enrollment + "/android/sensors/receipt", headers, ca)
    sensor_batch, usage = upload_batches(phone, enrollment, headers, now.isoformat(), bool(transport_recipe),
                                  server_release=server_release)
    if mobile_canary:
        path = Path(mobile_canary)
        with path.open('x') as output:
            path.chmod(0o600)
            json.dump({'enrollment': enrollment_recipe, 'collection_ack': acknowledgment_recipe,
                       'upload': {'url': enrollment + CANARY_ROUTES['upload'], 'body': sensor_batch,
                                  'headers': headers}}, output)
    if not seed_only:
        download = export_download(browser, base, browser_headers, study, participant, usage)
        if transport_recipe:
            Path(transport_recipe).write_text(json.dumps({'enrollment': enrollment_recipe, 'collection_ack': acknowledgment_recipe,
                                                         'upload': {'url': enrollment + CANARY_ROUTES['upload'], 'body': sensor_batch,
                                                                   'headers': headers}, 'download': download,
                                                         'browser': {'url': base + '/settings/type/DataCollection', 'headers': download['headers']}}))
            Path(transport_recipe).chmod(0o600)
    records = {'study': study, 'participant': participant, 'tables': list(TABLES.values()), 'counts': dict(TABLE_ROWS)}
    if seed_only:
        records['usage'], = usage
    if transport_recipe:
        records['counts'][TABLES['usage']] = LARGE_EXPORT_ROWS
    return records


def assert_decoded_limit(phone, url, headers):
    # Fit through the edge and exercise the backend's decoded request limit.
    data = zlib.compress(b'[]'.ljust(MAX_REQUEST_SIZE_BYTES + 1))
    request_headers = {**headers, 'Content-Type': 'application/json', 'Content-Encoding': 'deflate',
                       'Idempotency-Key': str(uuid.uuid4())}
    try:
        with phone.open(urllib.request.Request(url, data, request_headers), timeout=REQUEST_TIMEOUT_SECONDS):
            raise RuntimeError('The backend accepted an oversized decoded upload')
    except urllib.error.HTTPError as error:
        with error:
            if error.code != 413:
                raise
            problem = json.loads(error.read(4096))
    expected = json.loads((UPLOAD_LIMITS_OWNER.parent.parent / 'ontology/problem-types.json').read_text())
    if problem.get('status') != 413 or problem.get('type') != expected['REQUEST_TOO_LARGE']:
        raise RuntimeError('The decoded upload limit did not return the Chronicle size problem')


def assert_oversize_rejected(url, headers, ca=None):
    origin = urlsplit(url)
    connection = http.client.HTTPSConnection(origin.hostname, origin.port, timeout=REQUEST_TIMEOUT_SECONDS,
                                              context=tls_context(ca)) if origin.scheme == 'https' else http.client.HTTPConnection(origin.hostname, origin.port, timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        connection.putrequest('POST', origin.path)
        for key, value in dict(headers, **{'Content-Type': 'application/json',
                                          'Content-Length': str(MAX_REQUEST_SIZE_BYTES + 1)}).items():
            connection.putheader(key, value)
        connection.endheaders()
        # A declared oversize must be rejected before the edge waits for an upload body.
        if connection.getresponse().status != 413:
            raise RuntimeError('ceiling+1 upload was not rejected with 413')
    finally:
        connection.close()


UPLOAD_PATHS = {'availability': '/sensors/availability', 'sensors-receipt': '/sensors/receipt'}
# The receipt route sends one reading twice. Only one reading should persist.
TABLE_ROWS = dict.fromkeys(TABLES.values(), 1)


def receipt_sensor_sample(sample):
    """A flat phone's reading: -0.0 on two axes. PostgreSQL JSONB keeps -0.0 as 0, and the exact receipt refused the
    sample as conflicting with itself through 2026.12.3; the release must accept it and its identical retry."""
    return dict(sample, id=str(uuid.uuid4()), x=-0.0, y=9.81, z=-0.0, values=[-0.0, 9.81, -0.0])


def upload_batches(phone, enrollment, headers, now, large_export=False, server_release=None):
    payloads = batches(now)
    if large_export:
        # Random-looking printable text avoids turning the streaming test into a tiny gzip.
        payloads['usage'] = [dict(payloads['usage'][0], clientEventId=str(uuid.uuid4()),
                                  applicationLabel=secrets.token_hex(LARGE_EXPORT_LABEL_BYTES // 2))
                             for _ in range(LARGE_EXPORT_ROWS)]
    # Hardware sensor consent permits this operational report. It has no separate collection setting.
    payloads['availability'] = {'availableSensors': ['accelerometer']}
    payloads['sensors-receipt'] = [receipt_sensor_sample(payloads.pop('sensors')[0])]
    version = headers.get('X-Chronicle-Collection-Version')
    for kind, batch in payloads.items():
        path = '/android' + ('' if kind == 'usage' else UPLOAD_PATHS.get(kind, '/' + kind))
        named, renamed = {}, {}
        # Dedicated streams negotiate row IDs after the phone receives its collection decision.
        dedicated = kind not in ('usage', 'battery', 'sensors-receipt', 'upload-diagnostics', 'availability')
        exact = dedicated and version is not None and 'X-Chronicle-Collection-Decision' in headers
        upload_headers = {**headers, 'X-Chronicle-Row-Receipt': '1'} if exact else headers
        first_headers = {**upload_headers, 'Idempotency-Key': str(uuid.uuid4())}
        for attempt in range(2):
            try:
                first = request(phone, enrollment + path, 'POST', batch, first_headers,
                                padding_bytes=NEAR_LIMIT_BYTES if kind == 'sensors-receipt' else 0, response_headers=named)
                break
            except urllib.error.HTTPError as error:
                delay = error.headers.get('Retry-After')
                if attempt or kind != 'sensors-receipt' or error.code != 503 or delay not in ('5', '60'):
                    raise
                error.close()
                print(f'Sensor receipt returned 503. Replaying the same batch once after {delay}s.', flush=True)
                time.sleep(int(delay))
        retry = request(phone, enrollment + path, 'POST', batch, upload_headers, response_headers=renamed)
        if server_release is not None:
            for reply in (named, renamed):
                require_release(reply, server_release, f'{kind} upload')
        if kind in ('upload-diagnostics', 'battery', 'sensors-receipt'):
            # The exact receipts (battery, sensors) confirm the identical retry too: it is the same stored row.
            for receipt in (first, retry) if kind != 'upload-diagnostics' else (first,):
                if receipt.get('acceptedIds') != [batch[0]['id']] or receipt.get('discardedIds') or receipt.get('heldIds'):
                    raise RuntimeError(f'{kind} upload receipt mismatch')
        elif kind == 'usage':
            if sorted(first.get('acceptedIds') or []) != sorted(event['clientEventId'] for event in batch):
                raise RuntimeError(f"usage upload receipt accepted {len(first.get('acceptedIds') or [])} of {len(batch)} rows")
        elif exact:
            for receipt in (first, retry):
                if (not isinstance(receipt, dict) or receipt.get('acceptedIds') != [row['id'] for row in batch]
                        or type(receipt.get('settingsVersion')) is not int or receipt['settingsVersion'] != int(version)):
                    raise RuntimeError(f'{kind} upload receipt mismatch')
        elif first != 1:
            raise RuntimeError(f'{kind} upload did not acknowledge one row')
        time.sleep(UPLOAD_RETRY_INTERVAL_SECONDS)
    return payloads['sensors-receipt'], payloads['usage']


def usage_export(opener, base, headers, participant, data_type='AndroidAppUsage'):
    """The synchronous streamed CSV export of one participant's usage or survey data: (request, body, data rows)."""
    download = urllib.request.Request(base + '/participants/data?' + urlencode(
        {'dataType': data_type, 'participantId': participant, 'responseType': 'csv'}), headers=headers)
    with opener.open(download, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        if response.status != 200 or not response.headers.get('Content-Type', '').startswith('text/csv'):
            raise RuntimeError('participant export did not answer a CSV download')
        body = response.read()
    return download, body, list(csv.DictReader(io.StringIO(body.decode(), newline=""), strict=True))


def export_download(browser, base, browser_headers, study, participant, usage):
    deadline = time.monotonic() + PERSIST_WAIT_SECONDS
    while True:
        download, _, rows = usage_export(browser, base, browser_headers, participant)
        if len(rows) == len(usage):
            break
        # Zero rows until the upload buffer drains; any other count is wrong outright.
        if rows or time.monotonic() >= deadline:
            raise RuntimeError('export omitted the uploaded usage row')
        time.sleep(min(EXPORT_RETRY_SECONDS, deadline - time.monotonic()))
    assert_usage_rows(rows, study, participant, usage)
    return {'url': download.full_url, 'headers': dict(download.header_items())}


def assert_usage_rows(rows, study, participant, usage):
    expected = sorted((study, event['clientEventId'], participant, event['appPackageName'],
                       event['applicationLabel']) for event in usage)
    actual = sorted((row['study_id'], row['client_event_id'], row['participant_id'], row['app_package_name'],
                     row['application_label']) for row in rows)
    if actual != expected:
        raise RuntimeError('authenticated usage export differs from the uploaded events')


def transport_replay(recipe, ca, idle_failure=False):
    opener = client(ca)
    # The canary upload is the exact-receipt sensor route: it answers an UploadReceipt, not a row count.
    upload = recipe['upload']
    if idle_failure and not accepts_every_row(request(opener, upload['url'], 'POST', upload['body'], upload['headers']),
                                              upload['body']):
        raise RuntimeError('short-idle control upload was not acknowledged')
    progress = {'bytes_sent': 0}
    started = time.monotonic()
    try:
        acknowledged = request(opener, upload['url'], 'POST', upload['body'], upload['headers'],
                               padding_bytes=NEAR_LIMIT_BYTES,
                               body_interval=IDLE_GAP_SECONDS if idle_failure else SLOW_TRANSFER_INTERVAL_SECONDS,
                               upload_progress=progress)
    except (urllib.error.URLError, OSError) as error:
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        timeout_or_reset = (isinstance(error, urllib.error.HTTPError) and error.code in (408, 504)
                            or isinstance(reason, (TimeoutError, ConnectionResetError, BrokenPipeError, ssl.SSLEOFError))
                            # OpenSSL 3 reports a peer reset during a TLS write as a SYS-library error.
                            or isinstance(reason, ssl.SSLError) and getattr(reason, 'library', None) == 'SYS')
        if not idle_failure or not progress['bytes_sent'] or not timeout_or_reset:
            raise
        elapsed = time.monotonic() - started
        if elapsed > IDLE_FAILURE_DEADLINE_SECONDS:
            raise RuntimeError(f'short upstream idle failure was not bounded ({elapsed:.1f}s)') from error
        return
    if idle_failure:
        raise RuntimeError('short upstream idle timeout accepted a stalled upload')
    if not accepts_every_row(acknowledged, upload['body']):
        raise RuntimeError('slow replay did not acknowledge the uploaded row')
    download = recipe['download']
    exports = []
    for interval in (0, SLOW_TRANSFER_INTERVAL_SECONDS):
        chunks = []
        with opener.open(urllib.request.Request(download['url'], headers=download['headers']), timeout=REQUEST_TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise RuntimeError('streamed export failed')
            while chunk := response.read(TRANSFER_CHUNK_BYTES):
                chunks.append(chunk)
                if interval:
                    time.sleep(interval)
        body = b''.join(chunks)
        if len(body) < LARGE_EXPORT_BYTES:
            raise RuntimeError('export was too small to qualify streaming')
        # Rows sharing a timestamp have no fixed order, so compare the rows, not the byte stream.
        exports.append(sorted(body.splitlines()))
    if exports[0] != exports[1]:
        raise RuntimeError('slow export was truncated or changed')

def upload_row_counts(records, query):
    study = str(uuid.UUID(records['study']))
    participant = records['participant']
    if not participant.startswith('smoke-') or not participant[6:].isalnum():
        raise ValueError('receipt is not a synthetic participant')
    tables = records['tables']
    if not tables or len(tables) != len(set(tables)) or not set(tables) <= set(TABLES.values()):
        raise ValueError('invalid upload table list')
    modern = query("SELECT to_regclass('public.chronicle_storage_history') IS NOT NULL").strip()
    if modern not in ('t', 'f'):
        raise RuntimeError('unknown upload storage layout')
    # Keep V17 receipt names across upgrades and count all sources in one database snapshot.
    fields = []
    for table in tables:
        source, aggregate = 'public.' + table, 'count(*)'
        if modern == 't':
            if table == TABLES['sensors']:
                source = 'public.android_sensor_bursts JOIN public.streams USING (stream_id, study_key)'
                aggregate = 'coalesce(sum(reading_count), 0)'
            elif table == TABLES['availability']:
                source = 'public.android_device_capabilities'
            else:
                source = 'public.export_' + table
        fields.append(f"'{table}', (SELECT {aggregate} FROM {source} "
                      f"WHERE study_id='{study}' AND participant_id='{participant}')")
    return json.loads(query("SET max_parallel_workers_per_gather=0; SELECT json_build_object(" + ', '.join(fields) + ")"))


def assert_persisted(records, query):
    # A receipt without counts comes from an upload that wrote one row per table; this client always records counts.
    expected = records.get('counts', dict.fromkeys(records['tables'], 1))
    if upload_row_counts(records, query) != expected:
        raise RuntimeError('persisted upload table counts differ from the recorded receipt')


def write_upload_security_environment(public, management, password, credentials, ca, resolve_public, destination):
    browser, _ = dashboard_client(management, ca, password)
    token = next((cookie.value for handler in browser.handlers if isinstance(handler, urllib.request.HTTPCookieProcessor)
                  for cookie in handler.cookiejar if cookie.name == 'chronicle_auth'), None)
    if not token:
        raise RuntimeError('dashboard session did not issue an authentication cookie')
    environment = dict(json.loads(Path(credentials).read_text()), BASE_URL=public, NO_PROXY='*',
                       MANAGEMENT_URL=management, AUTH_TOKEN=token)
    if ca:
        environment.update(CURL_CA_BUNDLE=ca, CA_CERT=ca, SSL_CERT_FILE=ca)
    if resolve_public:
        origin, endpoint = urlsplit(public), urlsplit('//' + resolve_public)
        environment['UPLOAD_CONNECT_TO'] = f'{origin.hostname}:{origin.port or 443}:{endpoint.hostname}:{endpoint.port}'
    with open(destination, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
        output.writelines(f'export {key}={shlex.quote(value)}\n' for key, value in environment.items())


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument('--public')
    parser.add_argument('--management')
    parser.add_argument('--ca')
    parser.add_argument('--records', required=True)
    parser.add_argument('--seed-only', action='store_true', help='Seed enrollment and uploads without export or security checks')
    parser.add_argument('--assert-db', action='store_true')
    parser.add_argument('--assert-study', action='store_true')
    parser.add_argument('--assert-usage', action='store_true', help='Download and verify the original --seed-only usage event')
    parser.add_argument('--create-study', action='store_true')
    parser.add_argument('--api-study', help='Researcher API root (.../chronicle/v3): create a fixture study with the '
                                            'bearer token on stdin; --public names its policy origin')
    parser.add_argument('--participant', help='Participant id for --api-study')
    parser.add_argument('--enrollment-credentials', help='Private fixture credentials; never upload as an artifact')
    parser.add_argument('--upload-security-environment', help='Write a private shell environment for the upload layer')
    parser.add_argument('--benchmark-device-fixtures', help='Write a private real enrolled-device inventory for k6')
    parser.add_argument('--benchmark-device-count', type=int, help='One real device per configured peak VU')
    parser.add_argument('--project')
    parser.add_argument('--resolve-public', help='Fixture transport endpoint; TLS still validates the public hostname')
    parser.add_argument('--ipv4', action='store_true')
    parser.add_argument('--transport-recipe', help='Private synthetic transfer recipe; never upload as an artifact')
    parser.add_argument('--mobile-canary', help='Private verification recipe for this synthetic participant')
    parser.add_argument('--server-release', help='Require this release in X-Chronicle-Server-Release on the status '
                                                 'poll and every upload reply')
    parser.add_argument('--transport-replay', action='store_true')
    parser.add_argument('--idle-failure', action='store_true')
    parser.add_argument('--browser-burst', action='store_true')
    parser.add_argument('--body-deadline-test-seconds', type=float)
    parser.add_argument('--session-save', help='Private file for one dashboard session; never upload as an artifact')
    parser.add_argument('--session-check', help='Print whether a saved dashboard session still reads --records study')
    parser.add_argument('--expect-login-refused', action='store_true', help='Fail unless the stdin password is refused')
    args = parser.parse_args()
    if args.seed_only and (args.upload_security_environment is not None or args.transport_recipe is not None):
        parser.error('--seed-only cannot be combined with --upload-security-environment or --transport-recipe')
    return args


def main():
    args = parse_args()
    if args.resolve_public:
        configure_fixture_address(args.public, args.resolve_public)
    if args.ipv4:
        resolve_ipv4 = socket.getaddrinfo
        socket.getaddrinfo = lambda host, port, *arguments, **keywords: [
            address for address in resolve_ipv4(host, port, *arguments, **keywords) if address[0] == socket.AF_INET]
    if args.body_deadline_test_seconds is not None:
        for origin in (args.public, args.management):
            probe_body_deadline(origin, args.ca, args.body_deadline_test_seconds)
        return
    if args.transport_replay:
        recipe = json.loads(Path(args.transport_recipe).read_text())
        if args.browser_burst:
            browser = client(args.ca)
            for _ in range(BROWSER_BURST_REQUESTS):
                request(browser, recipe['browser']['url'], headers=recipe['browser']['headers'])
            print('PASS browser session burst through shared VPN NAT')
            return
        transport_replay(recipe, args.ca, args.idle_failure)
        print('PASS bounded short-idle failure' if args.idle_failure else 'PASS slow near-limit replay and complete large export')
        return
    if args.upload_security_environment:
        # Its probes add rows for the enrolled participant, so it runs after the receipt counts are asserted.
        if not args.enrollment_credentials:
            raise ValueError('upload security requires --enrollment-credentials')
        write_upload_security_environment(args.public, args.management, sys.stdin.readline().rstrip('\n'), args.enrollment_credentials,
                                          args.ca, args.resolve_public, args.upload_security_environment)
        return
    if args.benchmark_device_fixtures:
        if args.benchmark_device_count is None or not args.enrollment_credentials:
            raise ValueError('benchmark inventory requires --benchmark-device-count and --enrollment-credentials')
        credentials = benchmark_device_inventory(args.public, args.management, args.ca,
                                                 sys.stdin.readline().rstrip('\n'), args.benchmark_device_count,
                                                 args.benchmark_device_fixtures)
        write_private_fixture(args.enrollment_credentials, credentials)
        print(f'PASS enrolled {args.benchmark_device_count} distinct acknowledged benchmark devices')
        return
    if args.api_study:
        records = api_fixture_study(args.api_study, sys.stdin.readline().rstrip('\n'), args.public, args.participant)
        write_private_fixture(args.records, records)
        print('PASS API created a configured fixture study with conditional edits')
        return
    if args.create_study:
        browser, headers = dashboard_client(args.management, args.ca, sys.stdin.readline().rstrip('\n'))
        study = create_study(browser, headers, args.management + DASHBOARD_API, datetime.now(timezone.utc))
        Path(args.records).write_text(json.dumps({'study': study}))
        print('PASS API created a study with researcher permissions')
        return
    if args.session_save:
        save_session(args.management, args.ca, sys.stdin.readline().rstrip('\n'), args.session_save)
        return
    if args.session_check:
        print(session_state(args.management, args.ca, args.session_check, json.loads(Path(args.records).read_text())))
        return
    if args.expect_login_refused:
        if not login_refused(args.management, args.ca, sys.stdin.readline().rstrip('\n')):
            raise SystemExit('the dashboard accepted a retired password')
        print('PASS retired dashboard password refused')
        return
    if args.assert_usage:
        records = json.loads(Path(args.records).read_text())
        base = args.management + DASHBOARD_API + '/study/' + str(uuid.UUID(records['study']))
        browser, headers = dashboard_client(args.management, args.ca, sys.stdin.readline().rstrip('\n'))
        _, _, rows = usage_export(browser, base, headers, records['participant'])
        event = records['usage']
        assert_usage_rows(rows, records['study'], records['participant'], [event])
        typed = request(browser, base + '/participants/data?' + urlencode({
            'dataType': 'AndroidAppUsage', 'participantId': records['participant'],
            'responseType': 'json', 'schemaVersion': 2,
        }), headers=headers, expected=(200,))
        if not isinstance(typed, list) or len(typed) != 1 or not isinstance(typed[0], dict):
            raise RuntimeError('restored typed usage export differs in shape or row count')
        assert_usage_rows(typed, records['study'], records['participant'], [event])
        row = typed[0]
        if (row.get('timezone') != event['timezone'] or row.get('timezone_provenance') != 'reported_at_read'
                or row.get('uncertain_reread') is not event['uncertainReread'] or type(row.get('event_type')) is not int):
            raise RuntimeError('restored typed usage export differs in zone or field types')
        if records.get('survey'):
            _, _, answers = usage_export(browser, base, headers, records['participant'], 'AppUsageSurvey')
            expected = dict(study_id=records['study'], participant_id=records['participant'],
                            application_label=event['applicationLabel'], app_package_name=event['appPackageName'],
                            users='{fixture}', timezone='Etc/UTC')
            if len(answers) != 1 or any(answers[0].get(k) != v for k, v in expected.items()):
                raise RuntimeError('survey CSV differs from seeded answer')
            for kind in ('AndroidAppUsage', 'AppUsageSurvey'):
                try:
                    usage_export(client(args.ca), base, {}, records['participant'], kind)
                except urllib.error.HTTPError as error:
                    if error.code not in (401, 403):
                        raise
                else:
                    raise RuntimeError('anonymous participant export succeeded')
            print('PASS survey CSV and anonymous refusals')
        print('PASS authenticated CSV and typed JSON matched the seeded usage event and inline label')
        return
    if args.assert_study:
        assert_study(json.loads(Path(args.records).read_text()), args.management, args.ca, sys.stdin.readline().rstrip('\n'))
        print('PASS study and researcher permissions survived backend restart')
        return
    if args.assert_db:
        records = json.loads(Path(args.records).read_text())
        def query(sql):
            result = subprocess.run(['docker', 'compose', '-p', args.project, 'exec', '-T', 'postgres', '/bin/bash', '-ceu',
                                     'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -X -qAt -v ON_ERROR_STOP=1 -h 127.0.0.1 '
                                     '-U "${POSTGRES_USER:-chronicle}" -d "${POSTGRES_DB:-chronicle}" -f -'],
                                    input=sql, capture_output=True, text=True, timeout=REQUEST_TIMEOUT_SECONDS, check=True)
            return result.stdout
        deadline = time.monotonic() + PERSIST_WAIT_SECONDS
        while True:
            try:
                assert_persisted(records, query)
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)
    else:
        records = exercise(args.public, args.management, args.ca, sys.stdin.readline().rstrip('\n'),
                           transport_recipe=args.transport_recipe, enrollment_credentials=args.enrollment_credentials,
                           seed_only=args.seed_only, mobile_canary=args.mobile_canary,
                           server_release=args.server_release)
        Path(args.records).write_text(json.dumps(records))
    print('PASS real enrollment, upload contracts and receipts' if args.assert_db else 'PASS dashboard session, enrollment and uploads')


if __name__ == '__main__':
    main()
