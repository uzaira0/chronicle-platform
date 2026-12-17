"""Add events[].app_components to runs recorded before the field existed (serde would read 0): the interned app
rows the driver wrote per device and family (capdrive.APP_REFS; pass 1 wrote the same 1,000 per device in one
family-less set). python -I backfill_apps.py RUN_DIR [RUN_DIR ..]
"""
import json
import os
import sys

APP_REFS = {"android_usage_events": 600, "android_network_usage_buckets": 200, "android_notification_events": 200}

for d in sys.argv[1:]:
    path = os.path.join(d, "result.json")
    res = json.load(open(path))
    changed = False
    for e in res["config"]["events"]:
        if "app_components" not in e:
            e["app_components"] = float(APP_REFS.get(e["layout"], 0))
            changed = True
    if not changed:
        continue
    res.setdefault("backfilled", []).append("config.events[].app_components")
    tmp = path + ".part"
    with open(tmp, "w") as f:
        json.dump(res, f, indent=1)
    os.replace(tmp, path)
    print(d, "app_components added")
