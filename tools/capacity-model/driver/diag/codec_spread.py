"""Spread of per-burst payload bytes by codec on RESULTS.md Step 2's dataset (bench_lib.Dataset: WISDM, 150 per
burst), encoded exactly as the bench encoded S4c (pcodec), S4d (zstd-19 plain planes) and zstd-3 shuffled.

The model takes the shape of the payload distribution from the pcodec probe; this measures each codec's
coefficient of variation against pcodec's on the same bursts, so the model can scale it.
Usage: BENCH/.venv/bin/python -I codec_spread.py BENCH OUT_JSON
"""
import json
import sys

bench, out = sys.argv[1], sys.argv[2]
sys.path.insert(0, bench)
import numpy as np  # noqa: E402

import bench_lib as L  # noqa: E402

LEVELS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.975, 0.99, 0.995]
ds = L.Dataset()
codecs = {"pcodec": L.Codec(L.C_PCO, "pco"), "zstd19_plain": L.Codec(L.C_ZSTD19_PLAIN, "zstd19p", 19),
          "zstd3_shuffle": L.Codec(L.C_ZSTD3_SHUF, "zstd3s", 3), "raw": L.Codec(L.C_RAW, "raw")}
sizes = {k: [] for k in codecs}
full = 0
for b in ds.bursts:
    off, x, y, z = b.off, b.x, b.y, b.z
    if len(off) != L.BURST:
        continue
    full += 1
    for k, c in codecs.items():
        sizes[k].append(len(c.encode(off, x, y, z)))
res = {"bursts": full, "per_burst": L.BURST}
for k, v in sizes.items():
    a = np.array(v, dtype=float)
    m, sd = a.mean(), a.std(ddof=1)
    # standardized quantiles at the model's SHAPE_LEVELS (src/model.rs), as gen.rs builds payload.shape.*
    z = [float((np.quantile(a, u) / m - 1.0) / (sd / m)) for u in LEVELS]
    res[k] = {"mean": m, "sd": sd, "cv": sd / m, "q999": float(np.quantile(a, 0.999)), "max": a.max(), "z": z}
for k in codecs:
    res[k]["cv_vs_pcodec"] = res[k]["cv"] / res["pcodec"]["cv"]
with open(out + ".part", "w") as fh:
    json.dump(res, fh, indent=1)
import os  # noqa: E402

os.replace(out + ".part", out)
print(json.dumps({k: (v if not isinstance(v, dict) else {a: b for a, b in v.items() if a != "z"}) for k, v in res.items()}))
