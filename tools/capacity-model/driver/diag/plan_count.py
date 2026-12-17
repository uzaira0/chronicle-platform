"""Count bursts the upload plan carries for a config, per device: python -I plan_count.py CONFIG.toml"""
import os
import json, math, sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import capdrive as C

def main():
    cfg = json.loads(C.sh([C.CLI, "resolve", sys.argv[1]]).stdout)
    st = cfg["study"]
    plan = C.sensor_plan(cfg)
    n_android, n_ios = st["android_devices"], st["ios_devices"]
    days = max(1, int(math.ceil(st["collection_days"])))
    boundary = datetime(2026, 12, 1, tzinfo=timezone.utc)
    start = (boundary - timedelta(days=days / 2)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_us = (start - C.EPOCH) // timedelta(microseconds=1)
    jobs = [(cfg, plan, d, start_us, days, 1000 + d) for d in range(n_android)]
    with ProcessPoolExecutor(max_workers=6) as ex:
        bbd = dict(ex.map(C.gen_device, jobs))
    ups = C.plan_uploads(cfg, plan, bbd, n_android, n_ios, start_us, days)
    for d in range(n_android):
        carried = sum(len(u[2]) for u in ups if u[1] == d)
        uniq = len({i for u in ups if u[1] == d for i in u[2]})
        print(f"device {d}: generated {len(bbd[d])}, carried {carried}, distinct {uniq}")

if __name__ == "__main__":
    main()
