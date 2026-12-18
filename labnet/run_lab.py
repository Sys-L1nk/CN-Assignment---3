#!/usr/bin/env python3
"""Runs E6, E7 (SYN flood half) and E8 inside the isolated Mininet lab.

sudo python3 labnet/run_lab.py E6|E7|E8 [--seeds 5]

Same topology as topo.py (no NAT to the outside world, no default route), so
nothing leaves the emulated network. Results go to results/<exp>/<config>/,
in the same layout as experiments/runner.py, so summarize.py works on them.
Needs: mininet, hping3 (E7 only), Python 3.10+ on the host.

NOTE: written against the Mininet 2.3 API but not run by the author of this
file (no Mininet/netem in the environment it was written in). Check it on
your VM before the demo.
"""
import argparse, os, time
from mininet.net import Mininet
from mininet.link import TCLink
from mininet.node import OVSBridge

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GROUPS = (("lab", 2, dict(bw=100, delay="2ms"), 1000),
          ("hostel", 3, dict(bw=10, delay="15ms", loss=0.1), 600),
          ("mobile", 4, dict(bw=2, delay="60ms", jitter="20ms", loss=2), 400))


def build():
    net = Mininet(switch=OVSBridge, controller=None, link=TCLink)
    s1, s2 = net.addSwitch("s1"), net.addSwitch("s2")
    server = net.addHost("server", ip="10.0.0.1/24")
    net.addLink(server, s2)
    net.addLink(s1, s2, bw=100, delay="1ms")
    for name, n, opts, _ in GROUPS:
        net.addLink(net.addHost(name, ip=f"10.0.0.{n}/24"), s1, **opts)
    net.addLink(net.addHost("attacker", ip="10.0.0.9/24"), s1, bw=100, delay="2ms")
    net.start()
    for h in net.hosts:
        h.cmd("ulimit -n 65535")
    return net


def start_server(net, out, seed, extra=""):
    srv = net.get("server")
    db = f"{out}/s{seed}_exam.db"
    srv.cmd(f"rm -f {db}*")
    srv.cmd(f"cd {ROOT} && python3 -m server.server_async --host 10.0.0.1 --port 9000 "
            f"--db {db} --metrics {out}/s{seed}_metrics.csv {extra} > /dev/null 2>&1 & echo $! > /tmp/srv.pid")
    time.sleep(1.5)


def stop_server(net):
    net.get("server").cmd("kill $(cat /tmp/srv.pid)")
    time.sleep(1)


def loadgens(net, out, seed, lg, groups=GROUPS, mobile_login_timeout=None):
    procs = []
    for name, _, _, n in groups:
        h = net.get(name)
        procs.append(h.popen(
            f"cd {ROOT} && python3 loadgen/loadgen.py --host 10.0.0.1 --clients {n} --group {name} "
            f"--seed {seed} --out {out}/s{seed}_{name}.csv {lg}", shell=True))
    for p in procs:
        p.wait()
    # one file per repetition, as analyze.py/summarize.py expect
    with open(f"{out}/s{seed}_loadgen.csv", "w") as f:
        for i, (name, *_ ) in enumerate(groups):
            lines = open(f"{out}/s{seed}_{name}.csv").read().splitlines()
            f.write("\n".join(lines if i == 0 else lines[1:]) + "\n")


def snapshot(net, out, seed, tag):
    srv = net.get("server")
    with open(f"{out}/s{seed}_{tag}.txt", "w") as f:
        f.write(srv.cmd("ss -s; nstat -az TcpExtListenOverflows TcpExtListenDrops "
                        "TcpExtTCPSynRetrans TcpRetransSegs TcpExtSyncookiesSent TcpExtTCPTimeouts"))
        f.write(srv.cmd("ss -tin '( sport = :9000 )' | head -60"))


def e6(net, seeds):
    lg = "--duration 120 --arrival 60 --spike 5 --disconnect 0.05"
    for seed in seeds:
        out = f"{ROOT}/results/E6/mixed"; os.makedirs(out, exist_ok=True)
        start_server(net, out, seed)
        net.get("server").cmd("nstat -n")
        loadgens(net, out, seed, lg)
        snapshot(net, out, seed, "ss_nstat")
        stop_server(net)


def e7(net, seeds):
    """Legit clients during a SYN flood from the attacker host, cookies off/on."""
    lg = "--duration 60 --arrival 20 --spike 5 --disconnect 0"
    lab = (GROUPS[0][:3] + (500,),)
    for cookies in (0, 1):
        for seed in seeds:
            out = f"{ROOT}/results/E7lab/syncookies{cookies}"; os.makedirs(out, exist_ok=True)
            srv = net.get("server")
            srv.cmd(f"sysctl -w net.ipv4.tcp_syncookies={cookies} net.ipv4.tcp_max_syn_backlog=1024")
            start_server(net, out, seed)
            srv.cmd("nstat -n")
            att = net.get("attacker")
            # spoofed-source SYN flood, ONLY inside this isolated Mininet network
            att.cmd("timeout 70 hping3 -S -p 9000 --flood --rand-source 10.0.0.1 > /dev/null 2>&1 &")
            loadgens(net, out, seed, lg, groups=lab)
            snapshot(net, out, seed, "ss_nstat")
            att.cmd("pkill hping3")
            stop_server(net)


def e8(net, seeds):
    """Paper download to slow clients: socket buffers and congestion control."""
    lg = "--duration 40 --arrival 10 --spike 3 --disconnect 0"
    for cc in ("cubic", "bbr"):
        for buf in (0, 16384, 4194304):
            for seed in seeds:
                cfg = f"{cc}_sndbuf{buf or 'default'}"
                out = f"{ROOT}/results/E8/{cfg}"; os.makedirs(out, exist_ok=True)
                for h in net.hosts:
                    h.cmd(f"sysctl -w net.ipv4.tcp_congestion_control={cc}")
                start_server(net, out, seed, f"--paper-kb 200 --sndbuf {buf}")
                net.get("server").cmd("nstat -n")
                loadgens(net, out, seed, lg)
                snapshot(net, out, seed, "ss_nstat")
                stop_server(net)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("exp", choices=("E6", "E7", "E8"))
    p.add_argument("--seeds", type=int, default=5)
    a = p.parse_args()
    net = build()
    try:
        {"E6": e6, "E7": e7, "E8": e8}[a.exp](net, range(1, a.seeds + 1))
    finally:
        net.stop()
