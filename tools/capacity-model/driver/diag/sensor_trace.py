"""Exact sensor-table insert order of a run, from its deterministic upload plan: python -I sensor_trace.py RUN_DIR OUT

Lines "partition stream request": partition index (receive time against the month or week bounds; 0 unpartitioned),
the stream's index in key order (device-major, sensors in plan order) and the request's index. Uploads are taken in
receive order as one client would send them (concurrent clients interleave devices differently).
"""
import os
import json
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import capdrive as C  # noqa: E402
import math  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from concurrent.futures import ProcessPoolExecutor  # noqa: E402


def main():
    run, out = sys.argv[1], sys.argv[2]
    cfg = json.load(open(f"{run}/result.json"))["config"]
    st = cfg["study"]
    plan = C.sensor_plan(cfg)
    n_android, n_ios = st["android_devices"], st["ios_devices"]
    days = max(1, int(math.ceil(st["collection_days"])))
    part = cfg["schema"]["partition"]
    boundary = datetime(2026, 11, 16, tzinfo=timezone.utc) if part == "week" else datetime(2026, 12, 1, tzinfo=timezone.utc)
    start = (boundary - timedelta(days=days / 2)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_us = (start - C.EPOCH) // timedelta(microseconds=1)
    jobs = [(cfg, plan, d, start_us, days, 1000 + d) for d in range(n_android)]
    with ProcessPoolExecutor(max_workers=min(12, max(1, n_android))) as ex:
        bbd = dict(ex.map(C.gen_device, jobs))
    ups = C.plan_uploads(cfg, plan, bbd, n_android, n_ios, start_us, days)
    k = len(plan)
    src_index = {p["source"]: i for i, p in enumerate(plan)}
    with open(out, "w") as f:
        for qi, (recv, dev, idxs, _recs) in enumerate(ups):
            if not idxs:
                continue
            p = 0 if part == "none" else (0 if C.us_dt(recv) < boundary else 1)
            for i in idxs:
                b = bbd[dev][i]
                f.write(f"{p} {dev * k + src_index[b[0]]} {qi}\n")


if __name__ == "__main__":
    main()
