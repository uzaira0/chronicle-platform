"""Add run conditions that later driver versions record (partition_rows, first_request_share) to finished runs.

    python -I backfill_run.py RUN_DIR [RUN_DIR ..]

Both come from the run's upload plan, which capdrive builds deterministically from the configuration (seeded data
and phases), so re-deriving them gives what the run did. Writes result.json in place (atomic rename) and records
`backfilled` in it.
"""
import json
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import capdrive as C  # noqa: E402


def derive(cfg):
    st = cfg["study"]
    plan = C.sensor_plan(cfg)
    n_android, n_ios = st["android_devices"], st["ios_devices"]
    days = max(1, int(math.ceil(st["collection_days"])))
    part = cfg["schema"]["partition"]
    boundary = datetime(2026, 11, 16, tzinfo=timezone.utc) if part == "week" else datetime(2026, 12, 1, tzinfo=timezone.utc)
    start = (boundary - timedelta(days=days / 2)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_us = (start - C.EPOCH) // timedelta(microseconds=1)
    if part == "week":
        bounds = [(boundary + timedelta(days=7 * k), boundary + timedelta(days=7 * (k + 1))) for k in range(-3, 4)]
    else:
        months = [datetime(2026, m, 1, tzinfo=timezone.utc) for m in (9, 10, 11, 12)] + [datetime(2027, m, 1, tzinfo=timezone.utc) for m in (1, 2, 3)]
        bounds = list(zip(months[:-1], months[1:]))
    jobs = [(cfg, plan, d, start_us, days, 1000 + d) for d in range(n_android)]
    with ProcessPoolExecutor(max_workers=min(12, max(1, n_android))) as ex:
        bbd = dict(ex.map(C.gen_device, jobs))
    ups = C.plan_uploads(cfg, plan, bbd, n_android, n_ios, start_us, days)
    bounds = [b for b in bounds if any(b[0] <= C.us_dt(u[0]) < b[1] for u in ups)]
    s5 = part != "none" and cfg["schema"]["sensor_layout"] == "S5"
    part_rows = [sum(len(u[2]) for u in ups if lo <= C.us_dt(u[0]) < hi) for lo, hi in bounds] if s5 else []
    origin_us = start_us + 18 * 3_600_000_000
    part_start = [max(0.0, ((lo - C.EPOCH) // timedelta(microseconds=1) - origin_us) / 3.6e9) for lo, hi in bounds] if s5 else []
    first = []
    for dev in range(n_android):
        sizes = [len(u[2]) for u in ups if u[1] == dev and u[2]]
        first.append(sizes[0] / max(sizes) if sizes else 1.0)
    return part_rows, first, part_start


def main():
    for d in sys.argv[1:]:
        path = os.path.join(d, "result.json")
        res = json.load(open(path))
        run = res["config"].setdefault("run", {})
        if "partition_start_h" in run:
            print(d, "already has them")
            continue
        part_rows, first, part_start = derive(res["config"])
        if run.get("partition_rows") and [round(x) for x in run["partition_rows"] if x] != [x for x in part_rows if x]:
            raise SystemExit(f"{d}: partition rows {run['partition_rows']} recorded, {part_rows} derived")
        run["partition_rows"], run["first_request_share"], run["partition_start_h"] = part_rows, first, part_start
        res["backfilled"] = ["config.run.partition_rows", "config.run.first_request_share", "config.run.partition_start_h"]
        tmp = path + ".part"
        with open(tmp, "w") as f:
            json.dump(res, f, indent=1)
        os.replace(tmp, path)
        print(d, "partition_rows", part_rows, "start_h", part_start, "first", [round(x, 2) for x in first])


if __name__ == "__main__":
    main()
