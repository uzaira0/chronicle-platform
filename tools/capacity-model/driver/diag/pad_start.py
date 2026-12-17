"""Pad partition_rows and partition_start_h of a run to its recorded partition count (S5): partitions that hold no
sensor rows (record-only uploads past the sensor data) were dropped by backfill_run.py's derivation.

    python -I pad_start.py RUN_DIR [RUN_DIR ..]
"""
import json
import os
import sys

for d in sys.argv[1:]:
    path = os.path.join(d, "result.json")
    res = json.load(open(path))
    run = res["config"].get("run") or {}
    rows, start = run.get("partition_rows") or [], run.get("partition_start_h") or []
    n = int(run.get("partitions") or 0)
    if not rows or len(rows) >= n:
        continue
    # an empty partition after the data: its start lies past the last data hour
    last = start[-1] if start else 0.0
    while len(rows) < n:
        rows.append(0)
        last += 24.0 * 7
        start.append(last)
    run["partition_rows"], run["partition_start_h"] = rows, start
    res.setdefault("backfilled", []).append("config.run.partition_rows (padded to partitions)")
    tmp = path + ".part"
    with open(tmp, "w") as f:
        json.dump(res, f, indent=1)
    os.replace(tmp, path)
    print(d, rows, start)
