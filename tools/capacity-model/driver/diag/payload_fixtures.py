"""Burst payloads in every codec capdrive.py writes, as test fixtures for capacity-probe's decoder:
    bench/.venv/bin/python -I payload_fixtures.py OUT.json
Each fixture: codec name, values (float32 lists), offsets (int64), payload hex from capdrive.make_payload."""
import os
import json
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import capdrive as C  # noqa: E402

rng = np.random.default_rng(7)
out = []
for codec in ("pcodec", "raw", "zstd19_plain", "zstd3_shuffle"):
    for n, k in ((150, 3), (37, 1), (300, 4)):
        vals = [rng.normal(0, 3, n).astype(np.float32) for _ in range(k)]
        off = np.cumsum(np.concatenate(([0], rng.integers(19000, 21000, n - 1)))).astype(np.int64)
        p = C.make_payload(vals, off, codec)
        out.append({"codec": codec, "values": [v.tolist() for v in vals], "offsets": off.tolist(), "payload": p.hex()})
json.dump(out, open(sys.argv[1], "w"))
print(len(out), "fixtures")
