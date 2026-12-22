"""Exercise both private PG19 backends from storage-http19.sh's isolated client."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from http.client import HTTPSConnection
import json
import os
import runpy
import select
import subprocess
import time
import urllib.error
import urllib.request
import sys
import uuid

import restic_set as backup

database = backup.postgres()
api = runpy.run_path("/fixture/tests/deployment/selfhost-client.py")
ca = "/tmp/dashboard-ca.crt"
origin = "https://127.0.0.1:8081"
dashboard = origin + api["DASHBOARD_API"]
browser, auth = api["dashboard_client"](origin, ca, sys.stdin.readline().strip())
study = api["create_study"](browser, auth, dashboard, datetime.now(timezone.utc))
participant = "replay"
base = f"/chronicle/v4/study/{study}/participant/{participant}/android"

policy = api["configure_study"](browser, auth, dashboard, study, origin, datetime.now(timezone.utc))
api["add_participant"](browser, auth, dashboard + "/study/" + study, participant)
phone = api["client"](ca)
invitation = api["issue_invitation"](browser, auth, dashboard, study, participant)
headers, _, decision = api["enroll_probe_device"](
    phone, invitation, dashboard, study, participant, policy, datetime.now(timezone.utc))
proof = api["request"](phone, origin + base + "/collection-ack", "POST", decision,
                       {**headers, "X-Chronicle-Decision-Receipt": "v1"})
if not proof.get("receipt") or proof.get("settingsVersion") != decision["settingsVersion"] or proof["decisionSeq"] < 1:
    raise RuntimeError("signed collection acknowledgment did not confirm the enrollment revision")
device_headers = headers.copy()
restore_headers = {**headers, "X-Chronicle-Decision-Receipt": "restore-v1"}
headers["X-Chronicle-Collection-Version"] = str(proof["settingsVersion"])
headers["X-Chronicle-Collection-Decision"] = str(proof["decisionSeq"])
batch = api["batches"](datetime.now(timezone.utc).isoformat())["battery"]
path = base + "/battery"


def check(receipt, replica, expected):
    if replica != str(expected):
        raise RuntimeError(f"wrong backend for replica {expected}")
    if (receipt.get("acceptedIds") != [batch[0]["id"]] or receipt.get("discardedIds")
            or receipt.get("heldIds") or receipt.get("settingsVersion") != proof["settingsVersion"]):
        raise RuntimeError(f"replica {expected} did not acknowledge exactly the submitted reading")


response = {}
check(api["request"](phone, origin + path, "POST", batch, headers, response_headers=response),
      response.get("x-fixture-replica"), 1)
if response.get("x-fixture-batch") != "yes":
    raise RuntimeError("battery did not use the upload queue")
# Pressure releases use the original acceptance mark and only the device credentials.
now = datetime.now(timezone.utc)
stamp = f"{int(now.timestamp() * 1000):012x}"
release_id = f"{stamp[:8]}-{stamp[8:]}-7000-8123-123456789abc"
report = {
    "lossCounts": [{"day": now.date().isoformat(), "source": "android_battery",
                    "reason": "released_unconfirmed", "lossCount": 7, "counterSequence": 3}],
    "releaseSpans": [{"id": release_id, "releasedAt": now.isoformat(),
                      "firstCapturedAt": now.isoformat(), "lastCapturedAt": now.isoformat(),
                      "source": "android_battery", "rowCount": 7,
                      "acceptMark": response["x-chronicle-accepted-lsn"],
                      "acceptSystemIdentifier": response["x-chronicle-system-id"],
                      "acceptTimeline": int(response["x-chronicle-timeline"])}],
}
for replica in (1, 2):
    received = {}
    endpoint = f"https://127.0.0.1:808{replica}{base}/release-diagnostics"
    receipt = api["request"](phone, endpoint, "POST", report, device_headers, response_headers=received)
    if (received.get("x-fixture-replica") != str(replica) or receipt.get("acceptedIds") != [release_id]
            or receipt.get("discardedIds") or receipt.get("heldIds") or receipt.get("settingsVersion") != 0
            or received.get("x-chronicle-phone-hold") != "covered" or not received.get("x-chronicle-accepted-lsn")
            or any(received.get(key) != response[key] for key in ("x-chronicle-system-id", "x-chronicle-timeline"))):
        raise RuntimeError(f"replica {replica} did not acknowledge the pressure release on the original timeline")

samples = [api["receipt_sensor_sample"](api["batches"](now.isoformat())["sensors"][0]) for _ in range(2)]


def upload_sensor(replica, sample):
    received = {}
    url = f"https://127.0.0.1:808{replica}{base}/sensors/receipt"
    ack = api["request"](api["client"](ca), url, "POST", [sample], headers, response_headers=received)
    if (received.get("x-fixture-replica") != str(replica) or ack.get("acceptedIds") != [sample["id"]]
            or ack.get("discardedIds") or ack.get("heldIds") or ack.get("settingsVersion") != proof["settingsVersion"]):
        raise RuntimeError(f"replica {replica} did not acknowledge the sensor retry")


def lock_query(db, sql):
    db.stdin.write(sql + ";\n")
    db.stdin.flush()
    if not select.select([db.stdout], [], [], 10)[0]:
        raise RuntimeError("timed out checking the partition lock")
    return db.stdout.readline().strip()


@contextmanager
def hold_week():
    with subprocess.Popen(
        backup.psql_command(database) + ["-w", "-v", f"study={study}"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as db:
        if lock_query(db, "BEGIN; SELECT 'locked' FROM studies, LATERAL pg_advisory_xact_lock(83411, study_key) "
                          "WHERE study_id=:'study'") != "locked":
            raise RuntimeError("could not reserve the sensor partition lock")
        yield db
        db.communicate("ROLLBACK;\n", timeout=10)
        if db.returncode:
            raise RuntimeError("sensor partition lock release failed")


# Overlap the retry delay with battery traffic.
with hold_week():
    try:
        upload_sensor(1, samples[0])
    except urllib.error.HTTPError as error:
        error.close()
        if error.code != 503 or error.headers.get("Retry-After") != "60":
            raise RuntimeError(f"sensor setup returned {error.code}, Retry-After {error.headers.get('Retry-After')}")
        retry_at = time.monotonic() + 60
    else:
        raise RuntimeError("sensor upload succeeded with partition setup blocked")

body = json.dumps(batch).encode()
tls = api["tls_context"](ca)


def send(connection):
    connection.request("POST", path, body[:-1], {
        **headers, "Content-Length": str(len(body)), "Content-Type": "application/json",
        "Idempotency-Key": str(uuid.uuid4()),
    })


# All 1,000 requests must overlap on the proxy before any body can finish.
def wait_for_uploads():
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with urllib.request.urlopen("http://127.0.0.1:8083/metrics", timeout=3) as response:
            gauges = [float(line.split()[-1]) for line in response.read().decode().splitlines()
                      if line.startswith('caddy_http_requests_in_flight{handler="subroute",')]
        if gauges.count(500) == 2:
            return
        time.sleep(.1)
    raise RuntimeError(f"expected 500 in-flight requests per listener, found {gauges}")


api["add_participant"](browser, auth, dashboard + "/study/" + study, "preview")
invite = api["request"](browser, dashboard + f"/study/{study}/participant/preview/form-access-codes",
                        "POST", {"formKind": "ENROLLMENT"}, auth)
preview_headers = {api["DEVICE_HEADER"]: str(uuid.uuid4()), api["ENROLLMENT_CODE_HEADER"]: invite["accessCode"]}

with ExitStack() as cleanup, ThreadPoolExecutor(max_workers=32) as pool:
    connections = [HTTPSConnection("127.0.0.1", 8081 + i % 2, context=tls, timeout=api["REQUEST_TIMEOUT_SECONDS"])
                   for i in range(1000)]
    for connection in connections:
        cleanup.callback(connection.close)
    list(pool.map(HTTPSConnection.connect, connections))
    list(pool.map(send, connections))
    wait_for_uploads()
    started = time.monotonic()
    preview = api["request"](phone, origin + f"/chronicle/v4/study/{study}/participant/preview/enrollment-preview?platform=android",
                             headers=preview_headers)
    if not preview.get("manifestDigest") or time.monotonic() - started >= 30:
        raise RuntimeError("enrollment preview blocked behind uploads")
    wait_for_uploads()
    print("PASS 500 active uploads per listener during enrollment preview", file=sys.stderr)
    list(pool.map(lambda connection: connection.send(body[-1:]), connections))
    for i, connection in enumerate(connections):
        with connection.getresponse() as reply:
            if reply.status != 200:
                raise RuntimeError(f"retry {i + 1} on replica {1 + i % 2} returned HTTP {reply.status}")
            check(json.load(reply), reply.getheader("X-Fixture-Replica"), 1 + i % 2)
time.sleep(max(0, retry_at - time.monotonic()))
# The archive comparison needs all three writes in one receipt week, starting Sunday UTC.
clock = datetime.now(timezone.utc)
if clock.weekday() == 5 and clock.hour == 23 and clock.minute >= 57:
    time.sleep((60 - clock.minute) * 60 - clock.second + 1)

with ThreadPoolExecutor(max_workers=2) as workers:
    with hold_week() as db:
        requests = [workers.submit(upload_sensor, i, sample) for i, sample in enumerate(samples, 1)]
        # Wait for both database sessions before releasing the lock. Concurrent HTTP alone can serialize.
        deadline = time.monotonic() + 5
        while lock_query(db, "SELECT count(DISTINCT pid) FROM pg_locks WHERE locktype='advisory' "
                             "AND classid=83411 AND objsubid=2 AND NOT granted "
                             "AND objid=(SELECT study_key FROM studies WHERE study_id=:'study') "
                             "AND database=(SELECT oid FROM pg_database WHERE datname=current_database())") != "2":
            if time.monotonic() >= deadline or any(request.done() for request in requests):
                raise RuntimeError("both replicas did not reach the same study lock")
            time.sleep(0.02)
    for request in requests:
        request.result()
    print("PASS two sensor partition creators waited on the same study lock", file=sys.stderr)
# Advance only the backup cutoff. The HTTP server and database keep their real clocks.
repo = backup.Repository(os.environ["RESTIC_REPOSITORY"])
cutoff = min(end for _, end in backup.leaves(database, "").values())
closed, pair = backup.closed_partitions(repo, database, cutoff, {})
if len(closed) != 1:
    raise RuntimeError("expected one study week at the first cutoff")
table, original = next(iter(closed.items()))
if not original["fingerprint"]["bytes"]:
    raise RuntimeError("closed the wrong week")
prior = dict(pair, schema_rank=original["schema_rank"], database=database, components=[original])
upload_sensor(2, samples[0])
same, _ = backup.closed_partitions(repo, database, cutoff, prior)
if same[table]["snapshot"] != original["snapshot"]:
    raise RuntimeError("an identical retry prevented reuse of the closed partition")
samples.append(api["receipt_sensor_sample"](api["batches"](now.isoformat())["sensors"][0]))
upload_sensor(1, samples[-1])
updated, _ = backup.closed_partitions(repo, database, cutoff, prior)
if (updated[table]["snapshot"] == original["snapshot"] or updated[table]["node"] != original["node"]
        or updated[table]["fingerprint"] == original["fingerprint"]):
    raise RuntimeError("a later write did not replace the stale partition backup")
for part, expected in ((original, 2), (updated[table], 3)):
    archive = subprocess.check_output(repo.stream(part), timeout=30)
    sql = subprocess.check_output(["pg_restore", "--data-only", "--file=-"], input=archive, timeout=30)
    rows = sql.split(b"\nCOPY " + table.encode() + b" ", 1)[1].split(b" FROM stdin;\n", 1)[1].split(b"\\.\n", 1)[0]
    if rows.count(b"\n") != expected:
        raise RuntimeError("unexpected sensor rows in recovered partition")
print("PASS closed partition reused after duplicate and replaced after new reading", file=sys.stderr)

# Simulate a server clock behind a committed cutoff, without changing the host clock.
backup.close_sensor_weeks(database)
backup.selfcheck.psql(database, backup.guard_sql(backup.check_identity()) +
                      "UPDATE public.sensor_week_closure SET closed_before = closed_before + interval '168 hours';")
# SensorUpload from sensor_upload.proto, accelerometer sequence 7 with one three-axis reading.
burst = bytes.fromhex("0a43080910071a080880d28eb20d100022074574632f555443280032120a"
                      "0872657365617263681201311a033132333a010040034a0c010000000200000003000000520106")
for content, body in (("application/json", json.dumps([dict(samples[0], id=str(uuid.uuid4()))]).encode()),
                      ("application/x-protobuf", burst)):
    request = urllib.request.Request(origin + base + "/sensors/receipt", body,
                                     {**headers, "Content-Type": content, "Idempotency-Key": str(uuid.uuid4())})
    try:
        with phone.open(request, timeout=30):
            raise RuntimeError(f"closed week accepted {content}")
    except urllib.error.HTTPError as error:
        error.close()
        if error.code != 503 or error.headers.get("Retry-After") != "60":
            raise RuntimeError(f"closed week returned {error.code} for {content}") from None
print("PASS closed week refused JSON and protobuf sensor writes with Retry-After", file=sys.stderr)

# Re-present only what the phone retained. The independent consent copy can lag the upload.
restore = {field: proof[field] for field in ("settingsVersion", "decisionSeq", "receipt")}
url = origin + base + "/collection-ack"
restored = api["enroll"](phone, url, restore, restore_headers)
if (restored.get("settingsVersion") != proof["settingsVersion"]
        or restored.get("decisionSeq") != proof["decisionSeq"] or restored.get("receipt") is not None):
    raise RuntimeError("receipt recovery changed the decision or issued another receipt")
try:
    api["enroll"](phone, url, {**restore, "decisionSeq": proof["decisionSeq"] + 1}, restore_headers)
except urllib.error.HTTPError as error:
    error.close()
    if error.code != 400:
        raise RuntimeError(f"mismatched decision returned HTTP {error.code}") from None
else:
    raise RuntimeError("receipt recovery accepted another decision sequence")
print("PASS restore-v1 preserved the decision and refused a mismatched sequence", file=sys.stderr)
print(study, ",".join(sorted(sample["id"] for sample in samples)))
