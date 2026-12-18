#!/usr/bin/env python3
"""Runs one server + one loadgen and keeps the evidence for that run.

Per run (results/<exp>/<config>/s<seed>_*):
  loadgen.csv   per-request log from loadgen
  metrics.csv   server counters, latency percentiles, fds, RSS, CPU (1 s)
  netstat.txt   TcpExt / Tcp counter deltas over the run (same as nstat)
  tcp.csv       every 0.5 s: ESTAB, SYN_RECV, TIME_WAIT split by server/client side
  ss.txt        ss -s and ss -ti sample at the middle of the run
"""
import csv, os, signal, subprocess, sys, threading, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATES = {"01": "ESTAB", "03": "SYN_RECV", "06": "TIME_WAIT", "08": "CLOSE_WAIT", "02": "SYN_SENT"}


def counters():
    out = {}
    for path in ("/proc/net/netstat", "/proc/net/snmp"):
        lines = open(path).read().splitlines()
        for head, vals in zip(lines[::2], lines[1::2]):
            pre, names = head.split(":", 1)
            for n, v in zip(names.split(), vals.split(":", 1)[1].split()):
                try:
                    out[pre + n] = int(v)
                except ValueError:
                    pass
    return out


def tcp_states(port):
    hexport = "%04X" % port
    c = {}
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = open(path).read().splitlines()[1:]
        except OSError:
            continue
        for ln in lines:
            f = ln.split()
            local, remote, st = f[1], f[2], f[3]
            if not (local.endswith(":" + hexport) or remote.endswith(":" + hexport)):
                continue
            name = STATES.get(st)
            if not name:
                continue
            side = "srv" if local.endswith(":" + hexport) else "cli"
            c[name + "_" + side] = c.get(name + "_" + side, 0) + 1
    return c


def wait_port(port, timeout=20):
    import socket
    t = time.time()
    while time.time() - t < timeout:
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("server did not start")


def run(exp, config, seed, server, server_args, lg_args, port=9000,
        kill_at=None, down_for=2.0, tail=0, attack=None):
    out = os.path.join(ROOT, "results", exp, config)
    os.makedirs(out, exist_ok=True)
    pre = os.path.join(out, f"s{seed}_")
    db = pre + "exam.db"
    for suf in ("", "-wal", "-shm"):
        if os.path.exists(db + suf):
            os.remove(db + suf)
    for f in ("metrics.csv",):
        if os.path.exists(pre + f):
            os.remove(pre + f)
    cmd = [sys.executable, "-m", server, "--port", str(port), "--db", db,
           "--metrics", pre + "metrics.csv", *server_args]
    srv = subprocess.Popen(cmd, cwd=ROOT, stderr=subprocess.DEVNULL)
    wait_port(port)
    time.sleep(0.5)
    c0 = counters()
    stop = threading.Event()
    rows = []

    def sample():
        t0 = time.time()
        while not stop.is_set():
            rows.append({"t": round(time.time() - t0, 2), **tcp_states(port)})
            stop.wait(0.5)
    th = threading.Thread(target=sample, daemon=True)
    th.start()
    atk = None
    if attack:   # a second loadgen of slow clients that starts first (E7 flood)
        atk = subprocess.Popen([sys.executable, "loadgen/loadgen.py", "--port", str(port),
                                "--seed", str(seed + 1000), "--group", "attack",
                                "--out", pre + "attack.csv", *attack],
                               cwd=ROOT, stdout=subprocess.DEVNULL)
        time.sleep(3)
    lg = subprocess.Popen([sys.executable, "loadgen/loadgen.py", "--port", str(port),
                           "--seed", str(seed), "--out", pre + "loadgen.csv", *lg_args],
                          cwd=ROOT, stdout=subprocess.PIPE, text=True)
    dur = float(lg_args[lg_args.index("--duration") + 1]) if "--duration" in lg_args else 120
    start = time.time()
    mid = start + dur / 2
    killed = False
    while lg.poll() is None:
        now = time.time()
        if kill_at is not None and not killed and now >= start + kill_at:
            srv.send_signal(signal.SIGKILL)
            srv.wait()
            time.sleep(down_for)
            srv = subprocess.Popen(cmd, cwd=ROOT, stderr=subprocess.DEVNULL)
            killed = True
        if mid and now >= mid:
            with open(pre + "ss.txt", "w") as f:
                f.write(subprocess.run(["ss", "-s"], capture_output=True, text=True).stdout)
                f.write("\n# ss -tin sport = :%d (first 40 lines)\n" % port)
                f.write("\n".join(subprocess.run(["ss", "-tin", "sport", "=", ":%d" % port],
                                                 capture_output=True, text=True).stdout.splitlines()[:40]))
            mid = None
        time.sleep(0.1)
    summary = lg.stdout.read().strip()
    if atk:
        atk.kill()
    time.sleep(tail)
    stop.set()
    th.join()
    c1 = counters()
    srv.send_signal(signal.SIGTERM)
    try:
        srv.wait(5)
    except subprocess.TimeoutExpired:
        srv.kill()
    keys = sorted({k for r in rows for k in r} - {"t"})
    with open(pre + "tcp.csv", "w", newline="") as f:
        w = csv.DictWriter(f, ["t"] + keys, restval=0)
        w.writeheader()
        w.writerows(rows)
    with open(pre + "netstat.txt", "w") as f:
        for k in sorted(c1):
            d = c1[k] - c0.get(k, 0)
            if d:
                f.write(f"{k} {d}\n")
    print(f"[{exp}/{config} seed {seed}] {summary}", flush=True)
    for suf in ("", "-wal", "-shm"):   # keep evidence small; the db is checked by loadgen
        if os.path.exists(db + suf):
            os.remove(db + suf)
