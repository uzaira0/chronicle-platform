#!/usr/bin/env python3
"""Replay the native iOS collector on an existing test simulator and verify researcher exports."""

import argparse
import base64
import ipaddress
import json
import os
import re
import runpy
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = json.loads((ROOT / "generated/domain-contracts/chronicle-domain-contracts.json").read_text())["contracts"]
CLIENT = runpy.run_path(str(ROOT / "tests/deployment/selfhost-client.py"))
ROLES = {"research": "chronicle-research", "wire": "chronicle-research", "app_store": "chronicle",
         "settings_change": "chronicle"}
CAPTURE_TEST = "chronicleTests/LiveServerEnrollmentTests/testEnrollRecordAndUpload"
SETTINGS_TEST = "chronicleTests/LiveServerEnrollmentTests/testShortcutReportsUnavailableSourcesAfterStudySettingsChange"
EXPORTS = {projection["sources"][0]: (name, projection["fields"] + projection["typedOnlyFields"])
           for name, projection in CONTRACTS["researchExports"].items() if name.startswith("Ios")}
DIAGNOSTICS = "ios_chronicle_diagnostics"


def output(*args, cwd=ROOT):
    return subprocess.check_output(args, cwd=cwd, timeout=60, text=True).strip()


def wait_for(process, check, seconds):
    deadline = time.monotonic() + seconds
    while process.poll() is None and time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.25)
    raise RuntimeError(f"fixture did not become ready, process exit={process.poll()}")


def make_tls(work):
    (work / "san.cnf").write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                                  "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n")
    output("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
           "-days", "1", "-subj", "/CN=Chronicle iOS replay root", "-addext", "basicConstraints=critical,CA:TRUE",
           "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", "root.key", "-out", "root.pem", cwd=work)
    output("openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
           "-subj", "/CN=localhost", "-keyout", "leaf.key", "-out", "leaf.csr", cwd=work)
    output("openssl", "x509", "-req", "-days", "1", "-in", "leaf.csr", "-CA", "root.pem", "-CAkey", "root.key",
           "-CAcreateserial", "-extfile", "san.cnf", "-out", "leaf.pem", cwd=work)
    der = subprocess.check_output(["openssl", "x509", "-in", str(work / "root.pem"), "-outform", "DER"], timeout=20)
    return base64.urlsafe_b64encode(der).decode().rstrip("=")


def open_backend(stack, work, log, port, origin):
    secret = secrets.token_urlsafe(32)
    done = work / "backend.done"
    environment = dict(os.environ, CHRONICLE_TEST_IOS_REPLAY="true",
                       CHRONICLE_TEST_HTTP_PORT=str(port), CHRONICLE_INTERNAL_WEB_SECRET=secret,
                       CHRONICLE_TEST_PUBLIC_BASE_URL=origin)
    process = subprocess.Popen(["./gradlew", "--no-daemon", "-PdevelopmentMode=true", ":test",
                                "--tests", "*PlaywrightBackendServer", "-Dchronicle.playwright.backend=true",
                                f"-Dchronicle.playwright.backend.doneFile={done}",
                                "-Dchronicle.playwright.backend.maxWaitSeconds=1800"],
                               cwd=ROOT / "chronicle-server", env=environment, stdout=log, stderr=subprocess.STDOUT,
                               start_new_session=True)

    def stop():
        done.touch()
        try:
            process.wait(timeout=50)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=15)
        if process.returncode != 0:
            raise RuntimeError(f"backend exited {process.returncode}; see {log.name}")

    stack.callback(stop)
    base = f"http://127.0.0.1:{port}"
    browser = CLIENT["client"]()

    def ready():
        try:
            with browser.open(base + "/chronicle/internal/health/ready", timeout=2) as response:
                return response.status == 204
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            return False

    wait_for(process, ready, 300)
    api = base + "/chronicle/v3"
    response: dict[str, str] = {}
    token = CLIENT["request"](browser, api + "/auth/testing-login", "POST", {"userId": "test_user1"},
                              {"X-Chronicle-Internal-Web": secret}, response_headers=response)["authToken"]
    assert response["x-chronicle-server-release"] == "development"
    return api, browser, {"Authorization": "Bearer " + token}


def settings(enabled):
    return {"@class": "com.openlattice.chronicle.collection.CollectionSettings", "version": 3,
            "settingsVersion": 1, "ios": {"sources": {
                source: {"enabled": source in enabled, "required": source == "ios_screen_time"}
                for source in CONTRACTS["activeIosCollectionSources"]}}, "android": {"sources": {}}}


def invite(browser, api, headers, role, server, ca, work, *, sources):
    request = CLIENT["request"]
    enabled = sources if role != "settings_change" else ("ios_screen_time", "ios_battery")
    fields = ("responsibleInstitution", "serverOperator", "researchContact", "purpose", "expectedDuration", "procedures",
              "foreseeableRisks", "expectedBenefits", "dataUseAndSharing", "retentionAndDeletion")
    policy = dict.fromkeys(fields, "Local synthetic collection replay")
    policy.update({"@class": "com.openlattice.chronicle.study.StudyParticipantPolicy", "version": "ios-replay-1",
                   "effectiveAt": datetime.now(UTC).isoformat(),
                   "privacyPolicyUrl": server + "/privacy", "withdrawalUrl": server + "/withdraw"})
    study = request(browser, api + "/study", "POST", {"title": f"Native iOS replay ({role})",
                    "contact": "ios-replay@example.org", "modules": {"CHRONICLE_DATA_COLLECTION": {}},
                    "settings": {"DataCollection": settings(enabled), "ParticipantPolicy": policy}}, headers)
    participant = "synthetic-ios-" + role
    base = f"{api}/study/{study}"
    CLIENT["add_participant"](browser, headers, base, participant)
    code = request(browser, f"{base}/participant/{participant}/form-access-codes", "POST",
                   {"formKind": "ENROLLMENT"}, headers)["accessCode"]
    query = urlencode({"studyId": study, "participantId": participant, "serverUrl": server, "serverCa": ca})
    (work / f"invitation-{role}.url").write_text(f"chronicle://enroll?{query}#accessCode={code}\n")
    return base, study, participant


def acknowledgments(browser, url, headers, participant):
    return [row for row in CLIENT["request"](browser, url + "/settings/acknowledgments", headers=headers)
            if row["participantId"] == participant and row["platform"] == "ios"]


def publish_revision(browser, url, headers, sources):
    revision: dict[str, str] = {}
    request = CLIENT["request"]
    request(browser, url, headers=headers, response_headers=revision)
    request(browser, url + "/settings/type/DataCollection", "PATCH", settings(sources),
            {**headers, "If-Match": revision["etag"]})


def publish_pause(browser, url, headers, participant):
    request = CLIENT["request"]
    participants = request(browser, url + "/participants", headers=headers)
    revision, = (row["statusRevision"] for row in participants if row["participantId"] == participant)
    request(browser, f"{url}/participant/{participant}/status?participationStatus=PAUSED", "PATCH", None,
            {**headers, "If-Match": f'"{revision}"'}, expected=(204,))


def as_instant(value):
    return datetime.fromisoformat(value) if value is not None else None


def same_instant(actual, sent):
    actual, sent = as_instant(actual), as_instant(sent)
    if actual is None or sent is None:
        return actual is sent
    # Screen Time sends nanoseconds. PostgreSQL stores the instant at microsecond precision.
    return abs((actual - sent).total_seconds()) <= 0.000001


def verify_diagnostics(result, by_id, fields, role, legacy):
    # The legacy Playwright database has no iOS diagnostics export. Only its study disables this source.
    if legacy:
        assert DIAGNOSTICS not in result["settingsRead"]["enabled"]
        assert not result.get("diagnostics") and not by_id
        return
    assert DIAGNOSTICS in result["plan"]["accepted"]
    if role not in ("app_store", "wire"):
        return
    event = result["diagnostics"]
    assert (event["moduleFamily"], event["issueCode"], event["count"], event["clockShiftSeconds"]) == (
        "APP_RUNTIME", "CLOCK_CHANGED", 1, -3600)
    event_id = event["eventId"].lower()
    assert event_id in by_id, (role, "missing clock change")
    record = by_id[event_id]
    columns = {"day": "diagnostic_day", "count": "occurrence_count"}
    expected = {columns.get(key, re.sub(r"([A-Z])", r"_\1", key).lower()): value for key, value in event.items()}
    for field in fields:
        name = field["name"]
        if name in ("study_id", "participant_id", "random_device_id", "event_id", "uploaded_at"):
            continue
        actual, sent = record[name], expected.get(name)
        assert sent is not None or field.get("nullable"), (role, name)
        if field["type"] == "instant":
            assert same_instant(actual, sent), (role, name)
        else:
            assert actual == sent and type(actual) is type(sent), (role, name)


def verify_exports(browser, base, headers, role, study, participant, receipt_path, *, legacy=False):
    result = json.loads(receipt_path.read_text())
    assert (result["studyId"].lower(), result["participantId"], result["pendingAcks"]) == (study, participant, 0)
    assert all(count == 0 for count in result.get("remaining", {}).values())
    ack, = acknowledgments(browser, base, headers, participant)
    assert ack["build"] == result["build"] and ack["sourceRandomDeviceId"].lower() == result["deviceId"].lower()
    # Stored rows use the study-scoped enrollment ID. The acknowledgment retains the phone's source ID.
    device, = CLIENT["request"](browser, base + "/devices", headers=headers)[participant]
    registered_device_id = device["randomDeviceId"]
    for server, phone in (("acknowledgedSources", "accepted"), ("declinedSources", "declined"),
                          ("unavailableSources", "unavailable")):
        assert sorted(ack[server]) == sorted(result["plan"][phone]), (role, server)
    queued = result.get("queued", {})
    if role == "wire":
        assert all(queued.get(source) for source in EXPORTS if source not in ("ios_screen_time", DIAGNOSTICS))
    if role == "research":
        assert any(queued.values()), "the research collector recorded no rows"
    downloads = {}
    for data_type, _ in EXPORTS.values():
        query = urlencode({"dataType": data_type, "participantId": participant,
                           "responseType": "json", "schemaVersion": 2})
        downloads[data_type] = CLIENT["request"](browser, f"{base}/participants/data?{query}", headers=headers)
    receipt_path.with_name(f"exports-{role}.json").write_text(json.dumps(downloads, indent=2) + "\n")
    for source, (data_type, fields) in EXPORTS.items():
        records = downloads[data_type]
        types = {field["name"]: field["type"] for field in fields}
        id_field = "event_id" if source == DIAGNOSTICS else "record_id"
        by_id = {record[id_field]: record for record in records}
        assert len(by_id) == len(records), (role, data_type)
        for record in records:
            assert set(record) == set(types) and record["study_id"] == study and record["participant_id"] == participant
            assert record["random_device_id"] == registered_device_id, (role, data_type, record[id_field])
        if source == DIAGNOSTICS:
            verify_diagnostics(result, by_id, fields, role, legacy)
            print(f"{role}: {data_type}, {len(records)} typed export rows verified", flush=True)
            continue
        if source == "ios_screen_time" and role in ("wire", "app_store"):
            provenance = "unknown" if legacy else "reported_at_read"
            assert all(row["timezone_provenance"] == provenance for row in records), (role, "timezone_provenance")
            receipt = result["screenTime"]
            expected = set(receipt["ids"])
            if role == "wire":
                pause = result["pausedScreenTime"]
                expected.add(pause["accepted"])
                assert not set(pause["held"]) & set(by_id)
                assert by_id[pause["accepted"]]["bundle_identifier"] == "org.example.live-server-test.before-pause"
            assert receipt["uploaded"] == 2 and set(by_id) == expected
            initial = [by_id[record_id] for record_id in receipt["ids"]]
            assert {r["bundle_identifier"] for r in initial} == {"org.example.live-server-test", "org.example.live-server-test.bare"}
            for row in initial:
                assert same_instant(row["observation_start"], receipt["observationStart"]), (role, row["observation_start"], receipt)
                assert same_instant(row["observation_end"], receipt["observationEnd"]), (role, row["observation_end"], receipt)
            assert all(row["duration_seconds"] == 1 and row["row_kind"] == "application" for row in initial)
            sparse = next(row for row in initial if row["bundle_identifier"].endswith(".bare"))
            assert sparse["device_model"] is None and sparse["notification_count"] is None and sparse["pickup_count"] is None
        if role == "app_store" and source != "ios_screen_time":
            assert not records, data_type
        if role == "wire" and source != "ios_screen_time":
            assert set(by_id) == {row["recordId"] for row in queued[source]}, data_type
            assert not set(result["pausedResearchIds"]) & set(by_id), data_type
            if source == "ios_battery":
                # Double(Float(0.79)) as captured by the phone.
                assert {None, 0, 0.7900000214576721} <= {record["level"] for record in records}
        for row in queued.get(source, ()):
            columns = {"zone": "timezone", "trigger": "prompt_trigger"}
            sent = {columns.get(field, re.sub(r"([A-Z])", r"_\1", field).lower()): value
                    for field, value in json.loads(row["json"]).items()}
            received = by_id[row["recordId"].lower()]
            for name, value in sent.items():
                if source == "ios_battery" and name == "recorded_at":
                    captured = datetime.fromtimestamp(int(row["captureSeconds"]), UTC).replace(
                        microsecond=int(row["captureNanos"]) // 1000)
                    assert as_instant(received[name]) == captured, (source, name, captured, received[name])
                elif types[name] == "instant":
                    assert same_instant(received[name], value), (source, name, value, received[name])
                elif name == "record_id":
                    assert received[name] == value.lower(), (source, name)
                elif types[name] == "number" and value is not None:
                    assert received[name] == value and type(received[name]) in (int, float), (source, name, value, received[name])
                else:
                    assert received[name] == value and type(received[name]) is type(value), (source, name, value, received[name])
            for field in fields:
                if field.get("nullable") and field["name"] not in sent:
                    assert received[field["name"]] is None, (source, field["name"])
        print(f"{role}: {data_type}, {len(records)} typed export rows verified", flush=True)


def open_pg19(project):
    """Use the existing local release-smoke project, including its two public CA files."""
    setup = runpy.run_path(str(ROOT / "tests/smoke/selfhost_release_setup.py"))
    if not setup["ISOLATED_PROJECT"].fullmatch(project):
        raise ValueError("Expected an isolated release-smoke project")
    backend = f"{project}-backend-1"
    labels = ('{{index .Config.Labels "com.docker.compose.project"}}\n'
              '{{index .Config.Labels "com.docker.compose.project.working_dir"}}')
    actual, bundle = output("docker", "inspect", "--format", labels, backend).splitlines()
    if actual != project or not Path(bundle).is_absolute():
        raise ValueError("Wrong release-smoke project")
    version = output("docker", "exec", f"{project}-postgres-1", "postgres", "--version")
    if not version.startswith("postgres (PostgreSQL) 19."):
        raise ValueError("The iOS diagnostics rehearsal requires PostgreSQL 19")
    bind, port, origin = output("docker", "exec", backend, "printenv", "INTERNAL_BIND", "INTERNAL_PORT",
                                "CHRONICLE_PUBLIC_BASE_URL").splitlines()
    public = urlsplit(origin)
    if (bind != "127.0.0.1" or not 1 <= int(port) <= 65535 or public.scheme != "https" or not public.hostname
            or public.username is not None or public.port == 0 or public.netloc.endswith(":")
            or origin != "https://" + public.netloc):
        raise ValueError("Expected a loopback dashboard and a local HTTPS study endpoint")
    if public.hostname != "localhost":
        address = ipaddress.ip_address(public.hostname)
        if not address.is_private or address.is_unspecified or address.is_link_local or address.is_multicast:
            raise ValueError("Expected a local study address")
    tls = Path(bundle) / "tls"
    pem = (tls / "local-ca.crt").read_text()
    if pem.count("-----BEGIN CERTIFICATE-----") != 1 or pem.count("-----END CERTIFICATE-----") != 1:
        raise ValueError("Expected one public CA for the local study endpoint")
    ca = ssl.PEM_cert_to_DER_cert(pem)
    management = f"https://127.0.0.1:{int(port)}"
    password = sys.stdin.readline().rstrip("\r\n")
    if not password:
        raise ValueError("Pass the disposable fixture's dashboard password on standard input")
    browser, headers = CLIENT["dashboard_client"](management, str(tls / "dashboard-ca.crt"), password)
    return management + CLIENT["DASHBOARD_API"], browser, headers, origin, base64.urlsafe_b64encode(ca).decode().rstrip("=")


def replay(args):
    simulator = args.simulator_udid.upper()
    devices = json.loads(output("xcrun", "simctl", "list", "devices", "booted", "--json"))["devices"]
    if not any(device["udid"] == simulator and device["isAvailable"]
               for runtime in devices.values() for device in runtime):
        raise SystemExit(f"Provide a booted iOS test simulator UDID, got {args.simulator_udid!r}")

    fixture = open_pg19(args.pg19_fixture) if args.pg19_fixture is not None else None
    args.output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="chronicle-ios-replay-", dir=args.output) as path, ExitStack() as stack:
        work = Path(path)
        if fixture:
            return replay_studies(args, work, *fixture)
        log = stack.enter_context((args.output / "backend.log").open("w"))
        tls = work / "tls"
        tls.mkdir()
        ca = make_tls(tls)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        (tls / "Caddyfile").write_text("https://localhost:8443 {\n tls /fixture/leaf.pem /fixture/leaf.key\n"
            " @replay path /chronicle/v4/study/* /chronicle/v3/study/*/settings/collection/ios\n"
            f" reverse_proxy @replay host.docker.internal:{port}\n}}\n")
        container = output("docker", "run", "--pull=never", "--rm", "-d", "-p", "127.0.0.1::8443",
                           "--mount", f"type=bind,source={tls},target=/fixture,readonly", "caddy:2.11.9-alpine",
                           "caddy", "run", "--adapter", "caddyfile", "--config", "/fixture/Caddyfile")
        stack.callback(output, "docker", "stop", container)
        tls_port = output("docker", "port", container, "8443/tcp").rsplit(":", 1)[1]
        origin = "https://localhost:" + tls_port
        api, browser, headers = open_backend(stack, work, log, port, origin)

        replay_studies(args, work, api, browser, headers, origin, ca, legacy=True)


def replay_studies(args, work, api, browser, headers, origin, ca, *, legacy=False):
    """Run native tests against a disposable study server and its authenticated dashboard session."""
    simulator = args.simulator_udid.upper()
    derived_data = args.derived_data or work / "derived"
    sources = [source for source in CONTRACTS["activeIosCollectionSources"] if not legacy or source != DIAGNOSTICS]
    for role in (args.roles or ROLES):
        base, study, participant = invite(browser, api, headers, role, origin, ca, work, sources=sources)
        changes = role == "settings_change"
        result_bundle = str(args.output / f"{role}.xcresult")
        with (args.output / f"{role}.log").open("w") as test_log:
            environment = dict(os.environ, TEST_RUNNER_CHRONICLE_E2E_DIR=str(work), TEST_RUNNER_CHRONICLE_E2E_ROLE=role)
            with subprocess.Popen(["xcodebuild", "-project", "chronicle.xcodeproj", "-scheme", ROLES[role],
                                   "-disableAutomaticPackageResolution",
                                   "-configuration", "Release-Research" if ROLES[role] == "chronicle-research" else "Release",
                                   "-destination", f"id={simulator}", "-derivedDataPath", str(derived_data),
                                   "ENABLE_TESTABILITY=YES", "ONLY_ACTIVE_ARCH=YES", "-collect-test-diagnostics", "never",
                                   "-parallel-testing-enabled", "NO", "-resultBundlePath", result_bundle,
                                   f"-only-testing:{SETTINGS_TEST if changes else CAPTURE_TEST}", "test"],
                                  cwd=ROOT / "chronicle-ios", env=environment, stdout=test_log,
                                  stderr=subprocess.STDOUT) as process:
                try:
                    if changes:
                        # The dashboard can list a decision before the phone has the durable receipt.
                        wait_for(process, (work / "settings-await-revision").is_file, 420)
                        initial, = acknowledgments(browser, base, headers, participant)
                        assert initial["settingsVersion"] == 1
                        publish_revision(browser, base, headers, sources)
                    if role == "wire":
                        wait_for(process, (work / "wire-await-pause").is_file, 420)
                        publish_pause(browser, base, headers, participant)
                    if process.wait(timeout=540) != 0:
                        raise RuntimeError(f"{role} failed; see {test_log.name}")
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            process.kill()

        summary = json.loads(output("xcrun", "xcresulttool", "get", "test-results", "summary", "--path", result_bundle))
        if summary["passedTests"] != 1 or summary["failedTests"] or summary["skippedTests"]:
            raise RuntimeError(f"{role} did not run exactly one passing native test")
        if changes:
            trail = acknowledgments(browser, base, headers, participant)
            assert sorted(row["settingsVersion"] for row in trail) == [1, 2]
            print("settings_change: enrollment and Shortcut decisions verified", flush=True)
        else:
            receipt = args.output / f"result-{role}.json"
            shutil.copyfile(work / receipt.name, receipt)
            verify_exports(browser, base, headers, role, study, participant, receipt, legacy=legacy)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simulator-udid", required=True, help="UDID of an existing booted iOS test simulator")
    parser.add_argument("--output", required=True, type=lambda path: Path(path).resolve(), help="new report directory")
    parser.add_argument("--derived-data", type=lambda path: Path(path).resolve(), help="shared Xcode build directory")
    parser.add_argument("--pg19-fixture", metavar="PROJECT",
                        help="running local PG19 release-smoke project, with its disposable dashboard password on stdin")
    # Python 3.11 checks an omitted nargs="*" as if [] were one of the choices.
    parser.add_argument("roles", metavar="ROLE", nargs="*", help="default: " + ", ".join(ROLES))
    args = parser.parse_args(argv)
    if any(role not in ROLES for role in args.roles):
        parser.error("choose roles from " + ", ".join(ROLES))
    if len(set(args.roles)) != len(args.roles):
        parser.error("each role can run only once per output directory")
    return args


if __name__ == "__main__":
    replay(parse_args())
