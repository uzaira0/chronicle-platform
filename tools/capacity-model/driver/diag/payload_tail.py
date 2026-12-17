"""Burst payload sizes of a run from its deterministic plan: share above a byte limit and upper quantiles.

    python -I payload_tail.py RUN_DIR LIMIT_BYTES
"""
import os
import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import capdrive as C  # noqa: E402

def main():
    run, limit = sys.argv[1], float(sys.argv[2])
    cfg = json.load(open(f"{run}/result.json"))["config"]
    st = cfg["study"]
    plan = C.sensor_plan(cfg)
    days = max(1, int(math.ceil(st["collection_days"])))
    start = (datetime(2026, 12, 1, tzinfo=timezone.utc) - timedelta(days=days / 2)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_us = (start - C.EPOCH) // timedelta(microseconds=1)
    jobs = [(cfg, plan, d, start_us, days, 1000 + d) for d in range(st["android_devices"])]
    with ProcessPoolExecutor(max_workers=12) as ex:
        bbd = dict(ex.map(C.gen_device, jobs))
    for p in plan:
        sz = np.array([len(b[4]) for bl in bbd.values() for b in bl if b[0] == p["source"]], dtype=float)
        q = np.quantile(sz, [0.5, 0.9, 0.99, 0.995, 0.999, 1.0]) / sz.mean()
        print(p["name"], p["hz"], p["n"], "bursts", len(sz), "mean", round(sz.mean(), 1), "cv", round(sz.std() / sz.mean(), 4), "share >", limit, round((sz > limit).mean() * 100, 3), "%", "q/mean", np.round(q, 3))


if __name__ == "__main__":
    main()
