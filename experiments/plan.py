#!/usr/bin/env python3
"""python3 experiments/plan.py E1 [E2 ...]   (loopback; seeds 1-5)

Each experiment is a list of (config name, server module, server args,
loadgen args, extra runner options). Loopback cannot emulate delay or loss
(no netem here), so E6 and the SYN-flood half of E7 run in Mininet: see
labnet/README_lab.md.
"""
import os, sys
from runner import run
PORT = int(os.environ.get("PORT", 9000))

A, T = "server.server_async", "server.server_threaded"
SEEDS = [1, 2, 3, 4, 5]
STRESS = ["--max-conns", "20000", "--unauth-total", "20000", "--unauth-per-ip", "20000"]

def e1():
    # compressed exam: 40 s, logins over 10 s, save every 10 s, heartbeat every 5 s
    lg = ["--duration", "40", "--arrival", "10", "--spike", "5",
          "--save-every", "10", "--hb-every", "5", "--disconnect", "0"]
    for n in (100, 500, 1000, 2000, 4000):
        src = ["--source-ips", "127.0.0.1", "127.0.0.2"] if n > 2000 else []
        yield f"V3_n{n}", A, STRESS, lg + ["--clients", str(n)] + src, {}
        yield f"V1_n{n}", T, STRESS, lg + ["--clients", str(n)] + src, {}
        if n in (500, 1000, 2000):
            yield f"V2pool1000_n{n}", T, STRESS + ["--pool", "1000"], lg + ["--clients", str(n)], {}

def e2():
    for arrival in (1, 10, 60):
        lg = ["--clients", "2000", "--duration", str(arrival + 20), "--arrival", str(arrival),
              "--spike", "3", "--disconnect", "0"]
        for backlog in (1024, 16):
            yield f"V3_arr{arrival}_bl{backlog}", A, ["--backlog", str(backlog)], lg, {}
            if arrival == 1:
                yield f"V1_arr{arrival}_bl{backlog}", T, ["--backlog", str(backlog)], lg, {}

def e3():
    lg = ["--clients", "2000", "--duration", "25", "--arrival", "8", "--spike", "5",
          "--save-every", "30", "--disconnect", "0"]
    for disk in (0, 5):
        for name, flush in (("each", ["--flush", "each"]), ("group", ["--flush", "group"]),
                            ("group20ms", ["--flush", "group", "--batch-wait", "0.02"])):
            yield f"{name}_disk{disk}ms", A, flush + ["--extra-fsync-ms", str(disk)], lg, {}
    yield "group_disk5ms_nagle", A, ["--extra-fsync-ms", "5", "--nagle"], lg + ["--nagle"], {}

def e4():
    lg = ["--clients", "500", "--duration", "40", "--arrival", "5", "--spike", "3",
          "--save-every", "2", "--hb-every", "1", "--disconnect", "0", "--retries", "4"]
    yield "persistent", A, [], lg, {"tail": 70}
    yield "per_request_client_closes", A, [], lg + ["--per-request"], {"tail": 70}
    yield "per_request_server_closes", A, ["--close-after-reply"], lg + ["--per-request"], {"tail": 70}

def e5():
    lg = ["--clients", "2000", "--duration", "90", "--arrival", "20", "--spike", "5",
          "--save-every", "10", "--hb-every", "5", "--disconnect", "0.05"]
    yield "disconnect5pct", A, [], lg, {}
    yield "disconnect5pct_kill_at45", A, [], lg, {"kill_at": 45, "down_for": 2}
    yield "V1_disconnect5pct_kill_at45", T, [], lg, {"kill_at": 45, "down_for": 2}

def e7():
    lg = ["--clients", "2000", "--duration", "50", "--arrival", "20", "--spike", "5",
          "--save-every", "10", "--disconnect", "0", "--slow", "0.2"]
    yield "defended", A, [], lg, {}
    yield "no_timeouts", A, ["--login-timeout", "600", "--read-timeout", "600"], lg, {}
    yield "V1_no_timeouts", T, ["--login-timeout", "600", "--read-timeout", "600"], lg, {}
    yield "naive_per_ip_50", A, ["--unauth-per-ip", "50"], lg, {}
    # slow-client flood: 1,500 extra connections that never finish a frame, started 3 s
    # before 2,000 normal students; the connection cap (2,500) is the resource under attack
    flood = ["--clients", "1500", "--duration", "60", "--arrival", "2", "--slow", "1"]
    lg2 = [x if x != "0.2" else "0" for x in lg] + ["--source-ips", "127.0.0.2"]
    yield "flood_defended", A, [], lg2, {"attack": flood}
    yield "flood_no_timeouts", A, ["--login-timeout", "600", "--read-timeout", "600"], lg2, {"attack": flood}

PLANS = {"E1": e1, "E2": e2, "E3": e3, "E4": e4, "E5": e5, "E7": e7}

if __name__ == "__main__":
    for exp in sys.argv[1:]:
        only = None
        if ":" in exp:
            exp, only = exp.split(":")
        for config, server, sargs, lg, opts in PLANS[exp]():
            if only and only not in config:
                continue
            for seed in SEEDS:
                run(exp, config, seed, server, sargs, lg, port=PORT, **opts)
