"""PK images per checkpoint interval by record type and page fill, intervals 3..n-1 (gen.rs's filter), from a
--blocks run of cap_mq98_byrel.py.   python3 -I pk_fill.py LOG.json"""
import json
import sys
from collections import defaultdict

d = json.load(open(sys.argv[1]))
r = d["runs"][0]
ivs = r["load_intervals"]["all"]
mid = ivs[2:-1]
agg = defaultdict(lambda: [0, 0, 0])
tot = defaultdict(lambda: [0, 0])
for iv in mid:
    for f in iv.get("fill", []):
        if "error" in f or not f["rel"].endswith("_pkey"):
            continue
        a = agg[(f["record"], f["fill_bin"])]
        a[0] += f["images"]; a[1] += f["fpi_stored_bytes"]; a[2] += f["used_bytes"]
        t = tot[f["record"]]
        t[0] += f["images"]; t[1] += f["fpi_stored_bytes"]
n = len(mid)
print(f"{sys.argv[1].split('/')[-1]}: {n} intervals")
for rec, (i, b) in sorted(tot.items()):
    print(f"  {rec}: {i / n:.1f} images/iv, {b / max(i, 1):.0f} B/img")
for (rec, fb), (i, b, u) in sorted(agg.items()):
    print(f"    {rec} fill bin {fb} ({(fb - 1) * 1024}-{fb * 1024} B): {i / n:.1f}/iv, {b / i:.0f} B/img, used {u / i:.0f} B, ratio {b / u:.3f}")
allb = sum(t[1] for t in tot.values()); alli = sum(t[0] for t in tot.values())
allu = sum(a[2] for a in agg.values())
print(f"  all: {alli / n:.1f}/iv, {allb / alli:.0f} B/img, used {allu / alli:.0f} B, stored/used {allb / allu:.3f}")
