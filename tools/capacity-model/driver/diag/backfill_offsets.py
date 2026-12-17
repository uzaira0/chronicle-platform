"""Record in every run's result.json the offset precision the run stored: microseconds.

The model's schema gained `offsets` ("ns" by default, the proposal) on 8 Dec; the capacity runs encoded
microsecond offsets (capdrive.make_payload) and their configs, resolved before the field existed, lack it, so the
model would read them as "ns". Usage: python3 -I backfill_offsets.py CALIB_DIR
"""
import json
import os
import sys

root = sys.argv[1]
changed = kept = 0
for d, _dirs, files in os.walk(root):
    if "result.json" not in files:
        continue
    p = os.path.join(d, "result.json")
    with open(p) as fh:
        text = fh.read()
    v = json.loads(text)
    sch = v.get("config", {}).get("schema")
    if sch is None:
        continue
    if "offsets" in sch:
        kept += 1
        continue
    sch["offsets"] = "us"
    tmp = p + ".part"
    with open(tmp, "w") as fh:
        json.dump(v, fh, indent=1)
    os.replace(tmp, p)
    changed += 1
print(f"offsets = us added to {changed} result.json files, {kept} already had it")
