#!/usr/bin/env python3
"""summarize.py results/E1 [col ...] : one row per config, mean +/- 95% CI over seeds.
Writes results/<exp>/summary.md and summary.csv."""
import csv, glob, math, os, statistics as st, sys

T = {2: 12.706, 3: 4.303, 4: 3.182, 5: 2.776}

def pct(v, p):
    v = sorted(v); return v[max(0, math.ceil(p * len(v)) - 1)]

def jain(v):
    return sum(v) ** 2 / (len(v) * sum(x * x for x in v))

def one_run(pre):
    m = {}
    rows = list(csv.DictReader(open(pre + "loadgen.csv")))
    m["lost"] = sum(r["op"] == "LOST" for r in rows)
    m["unverified"] = sum(r["op"] == "UNVERIFIED" for r in rows)
    m["slow_cut"] = sum(r["op"] == "SLOW_CUT" for r in rows)
    for op in ("CONNECT", "LOGIN", "GET_PAPER", "SAVE", "HEARTBEAT", "SUBMIT", "RESUME"):
        sel = [r for r in rows if r["op"] == op]
        if not sel:
            continue
        ok = [float(r["seconds"]) for r in sel if r["ok"] == "1"]
        m[op + "_fail%"] = 100 * (1 - len(ok) / len(sel))
        if ok:
            m[op + "_mean_ms"] = 1000 * st.mean(ok)
            m[op + "_p95_ms"] = 1000 * pct(ok, .95)
            m[op + "_p99_ms"] = 1000 * pct(ok, .99)
            m[op + "_max_ms"] = 1000 * max(ok)
    if any(r["op"] == "CONNECT" for r in rows):
        c = [float(r["seconds"]) for r in rows if r["op"] == "CONNECT" and r["ok"] == "1"]
        m["connect_over_0.9s"] = sum(x > 0.9 for x in c)
    per = {}
    for r in rows:
        if r["op"] in ("SAVE", "SUBMIT") and r["ok"] == "1":
            per.setdefault(r["client"], []).append(float(r["seconds"]))
    if len(per) > 1:
        m["jain_resp"] = jain([st.mean(v) for v in per.values()])
    sub = [float(r["time"]) for r in rows if r["op"] == "SUBMIT" and r["ok"] == "1"]
    if sub:
        m["submit_span_s"] = max(sub) - min(sub)
    mt = list(csv.DictReader(open(pre + "metrics.csv"))) if os.path.exists(pre + "metrics.csv") else []
    if mt:
        num = lambda k: [float(r[k]) for r in mt if r.get(k) not in ("", None)]
        m["peak_fds"] = max(num("fds"))
        m["peak_rss_mb"] = max(num("rss_mb"))
        m["peak_threads"] = max(num("threads"))
        m["peak_conns"] = max(num("conns"))
        cpu = num("cpu_s")
        m["cpu_%"] = 100 * (cpu[-1] - cpu[0]) / max(1, len(cpu) - 1)
        busy_rows = [r for r in mt if float(r["conns"]) > 0]
        m["peak_write_queue"] = max(num("write_queue"))
        m["peak_inflight"] = max(num("inflight"))
        for k in ("timeouts", "rejected", "busy", "rate_limited", "takeovers", "commits", "committed_ops"):
            m["srv_" + k] = sum(num(k))
        cm = [float(r["commit_ms_mean"]) for r in mt if r["commit_ms_mean"]]
        if cm:
            m["commit_ms"] = st.mean(cm)
        if m["srv_commits"]:
            m["batch_mean"] = m["srv_committed_ops"] / m["srv_commits"]
    if os.path.exists(pre + "netstat.txt"):
        ns = dict(l.split() for l in open(pre + "netstat.txt"))
        for k in ("TcpExtListenOverflows", "TcpExtListenDrops", "TcpExtTCPSynRetrans", "TcpRetransSegs",
                  "TcpExtSyncookiesSent", "TcpExtTW", "TcpActiveOpens", "TcpAttemptFails",
                  "TcpExtTCPTimeouts", "TcpExtDelayedACKs"):
            m[k.replace("TcpExt", "").replace("Tcp", "")] = int(ns.get(k, 0))
    if os.path.exists(pre + "tcp.csv"):
        tc = list(csv.DictReader(open(pre + "tcp.csv")))
        for k in ("TIME_WAIT_cli", "TIME_WAIT_srv", "SYN_RECV_srv", "ESTAB_srv"):
            m["max_" + k] = max([int(r.get(k) or 0) for r in tc] or [0])
    return m

def fmt(v):
    if len(v) == 1:
        return f"{v[0]:.4g}"
    mean = st.mean(v)
    half = T.get(len(v), 1.96) * st.stdev(v) / math.sqrt(len(v))
    return f"{mean:.4g} ± {half:.2g}"

def main():
    exp = sys.argv[1].rstrip("/")
    cols = sys.argv[2:]
    configs = sorted(d for d in os.listdir(exp) if os.path.isdir(os.path.join(exp, d)))
    table, allkeys = {}, []
    for c in configs:
        runs = [one_run(p[:-len("loadgen.csv")]) for p in sorted(glob.glob(f"{exp}/{c}/s*_loadgen.csv"))]
        agg = {}
        for k in sorted({k for r in runs for k in r}):
            v = [r[k] for r in runs if k in r]
            agg[k] = (fmt(v), st.mean(v), len(v))
            if k not in allkeys:
                allkeys.append(k)
        table[c] = agg
    cols = cols or allkeys
    with open(f"{exp}/summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "metric", "mean", "ci_text", "n"])
        for c in configs:
            for k, (txt, mean, n) in table[c].items():
                w.writerow([c, k, mean, txt, n])
    lines = ["| config | " + " | ".join(cols) + " |", "|---" * (len(cols) + 1) + "|"]
    for c in configs:
        lines.append(f"| {c} | " + " | ".join(table[c].get(k, ("-",))[0] for k in cols) + " |")
    open(f"{exp}/summary.md", "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))

if __name__ == "__main__":
    main()
