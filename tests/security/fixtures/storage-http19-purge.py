"""Only run inside the isolated synthetic dashboard client, after both exports passed."""
import json
from pathlib import Path
import runpy
import sys
import urllib.error
import uuid

api = runpy.run_path("/fixture/tests/deployment/selfhost-client.py")
origin = "https://127.0.0.1:8081"
study = str(uuid.UUID(json.loads(Path("/tmp/records.json").read_text())["study"]))
base = origin + api["DASHBOARD_API"] + "/study/" + study
browser, headers = api["dashboard_client"](origin, "/tmp/dashboard-ca.crt", sys.stdin.readline().strip())
if len(sys.argv) == 2:
    url = base + "/deletions/" + str(uuid.UUID(sys.argv[1]))
    if api["request"](browser, url, headers=headers)["status"] != "COMPLETED":
        if api["request"](browser, url + "/erase", "POST", headers=headers)["status"] != "COMPLETED":
            raise RuntimeError("owner erasure did not complete")
    sys.exit(0)

preview = api["request"](browser, base + "/participants/fixture/purge/preview", headers=headers)
if (preview["studyId"], preview["participantId"], preview["usageEventsCount"], preview["appUsageSurveyCount"]) != (
        study, "fixture", 1, 1):
    raise RuntimeError("purge preview did not account for the seeded usage and survey rows")
operation, = api["request"](browser, base + "/participants/purge", "POST",
                            {"participantId": "fixture", "confirmationToken": preview["confirmationToken"]}, headers)
for kind in ("AndroidUsageEvents", "AppUsageSurvey"):
    try:
        _, _, rows = api["usage_export"](browser, base, headers, "fixture", kind)
    except urllib.error.HTTPError as error:
        if error.code not in (403, 404, 410):
            raise
    else:
        if rows:
            raise RuntimeError(f"quarantined {kind} still downloadable")
operation = uuid.UUID(operation)
url = f"{base}/deletions/{operation}"
if api["request"](browser, url, headers=headers)["status"] != "QUARANTINED":
    raise RuntimeError("purge did not wait for owner authorization")
try:
    api["request"](browser, url + "/erase", "POST", headers=headers)
except urllib.error.HTTPError as error:
    if error.code != 503 or error.headers.get("Retry-After") != "5":
        raise
    error.close()
else:
    raise RuntimeError("owner erasure completed without durable consent history")
print(operation)
