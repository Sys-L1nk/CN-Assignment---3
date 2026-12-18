#!/usr/bin/env python3
"""Little's Law check: L = lambda * W for the commit pipeline.
lambda = committed ops per second while the system is busy (metrics.csv),
W      = mean time from enqueue to ACK (server-side SAVE/SUBMIT p50 is a proxy;
         we use the client-side mean of SAVE+SUBMIT minus ~1 ms of network/client time),
L      = mean of the 'inflight' gauge sampled once per second.
python3 experiments/littles_law.py results/E3/each_disk5ms ..."""
import csv, glob, statistics as st, sys
for cfg in sys.argv[1:]:
    res = []
    for f in sorted(glob.glob(cfg + "/s*_metrics.csv")):
        m = [r for r in csv.DictReader(open(f)) if int(r["committed_ops"]) > 0]
        lam = st.mean(int(r["committed_ops"]) for r in m)
        L = st.mean(int(r["inflight"]) for r in m)
        lg = list(csv.DictReader(open(f.replace("metrics", "loadgen"))))
        W = st.mean(float(r["seconds"]) for r in lg if r["op"] in ("SAVE", "SUBMIT", "LOGIN") and r["ok"] == "1")
        res.append((lam, W, lam * W, L))
    lam, W, Lp, L = (st.mean(x[i] for x in res) for i in range(4))
    print(f"{cfg:40s} lambda={lam:7.1f}/s  W={W*1000:8.2f} ms  lambda*W={Lp:7.2f}  observed L={L:7.2f}")
