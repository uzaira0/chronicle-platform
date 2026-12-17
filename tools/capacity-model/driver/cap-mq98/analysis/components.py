"""Per-checkpoint images of an item 98 run by relation class and record type, intervals 3..n-1 (gen.rs's filter).
    python3 -I components.py LOG.json"""
import json
import sys
from collections import defaultdict

d = json.load(open(sys.argv[1]))
r = d["runs"][0]
mid = r["load_intervals"]["all"][2:-1]
n = len(mid)
agg = defaultdict(lambda: [0, 0])
for iv in mid:
    for b in iv["byrel"]:
        rel = b["rel"]
        cls = "pk" if rel.endswith("_pkey") else "toast" if b["kind"] == "t" else "toast_idx" if rel.startswith("pg_toast") else "heap" if b["kind"] == "r" and rel.startswith("mq98_bursts") else "other"
        a = agg[(cls, b["fork"], b["record"])]
        a[0] += b["images"]; a[1] += b["fpi_stored_bytes"]
print(f"{sys.argv[1].split('/')[-1]}: {n} intervals; ckpt growth median {r['load_intervals']['table_growth_median'] / 1e6:.1f} MB")
tot = defaultdict(lambda: [0, 0])
for (cls, fork, rec), (i, b) in sorted(agg.items(), key=lambda x: -x[1][1]):
    if b / n < 5e3:
        continue
    print(f"  {cls:9s} fork {fork} {rec:26s} {i / n:8.1f}/iv {b / max(i, 1):6.0f} B/img {b / n / 1e6:7.3f} MB/iv")
    if rec != "XLOG/FPI_FOR_HINT":
        t = tot[cls]; t[0] += i; t[1] += b
for cls, (i, b) in tot.items():
    print(f"  without hint images: {cls}: {i / n:.1f}/iv, {b / n / 1e6:.3f} MB/iv")
