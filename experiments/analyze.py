#!/usr/bin/env python3
"""analyze.py run_1.csv ... : mean and 95% CI across repetitions."""
import csv, math, statistics as st, sys

T = {2: 12.706, 3: 4.303, 4: 3.182, 5: 2.776, 6: 2.571, 7: 2.447, 8: 2.365, 9: 2.306, 10: 2.262}

def pct(v, p):
    v = sorted(v)
    return v[max(0, math.ceil(p * len(v)) - 1)]

def jain(v):
    return sum(v) ** 2 / (len(v) * sum(x * x for x in v))

runs = []
for path in sys.argv[1:]:
    rows = list(csv.DictReader(open(path)))
    m = {"lost": sum(r["op"] == "LOST" for r in rows),
         "unverified": sum(r["op"] == "UNVERIFIED" for r in rows)}
    for op in sorted({r["op"] for r in rows} - {"LOST", "UNVERIFIED", "SLOW_CUT"}):
        sel = [r for r in rows if r["op"] == op]
        ok = [float(r["seconds"]) for r in sel if r["ok"] == "1"]
        m[op + " fail%"] = 100 * (1 - len(ok) / len(sel))
        if ok:
            m.update({op + " mean": st.mean(ok), op + " p95": pct(ok, .95), op + " p99": pct(ok, .99)})
    for g in sorted({r["group"] for r in rows}):
        per = {}
        for r in rows:
            if r["group"] == g and r["op"] == "SAVE" and r["ok"] == "1":
                per.setdefault(r["client"], []).append(float(r["seconds"]))
        if per:
            m[g + " Jain(SAVE)"] = jain([st.mean(v) for v in per.values()])
    runs.append(m)

for key in sorted({k for m in runs for k in m}):
    v = [m[key] for m in runs if key in m]
    half = T.get(len(v), 1.96) * st.stdev(v) / math.sqrt(len(v)) if len(v) > 1 else float("nan")
    print(f"{key:28s} {st.mean(v):10.4f} +/- {half:.4f}  (n={len(v)})")
