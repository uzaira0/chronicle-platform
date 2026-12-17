"""Write runs.txt's description into result.json files that were written before their line existed.

Usage: python3 -I backfill_desc.py MW
"""
import json
import os
import sys

mw = sys.argv[1]
desc = {l.split(":", 1)[0].strip(): l.split(":", 1)[1].strip() for l in open(os.path.join(mw, "runs.txt")) if ":" in l and not l.startswith("#")}
root = os.path.join(mw, "calib", "runs")
for name in sorted(os.listdir(root)):
    p = os.path.join(root, name, "result.json")
    if not os.path.exists(p):
        continue
    v = json.load(open(p))
    want = desc.get(name.split("-")[0], "")
    if v.get("description") or not want:
        continue
    v["description"] = want
    with open(p + ".part", "w") as fh:
        json.dump(v, fh, indent=1)
    os.replace(p + ".part", p)
    print("description set:", name)
