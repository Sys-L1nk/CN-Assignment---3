#!/usr/bin/env python3
"""Item 4: dead-peer detection, keep-alive vs application heartbeat.

A client logs in and then 'vanishes' (iptables drops everything it sends, as
if the cable was pulled or a NAT entry expired). We poll ss on the server
side until the connection disappears. Timer values are scaled down so the
demo is short; detection time = idle + interval*probes for keep-alive and
idle-timeout for the heartbeat check.
sudo python3 experiments/deadpeer_demo.py   (isolated machine only: uses iptables)
"""
import json, socket, struct, subprocess, sys, time

def frame(m):
    d = json.dumps(m).encode(); return struct.pack("!I", len(d)) + d

def trial(port, server_args, label):
    srv = subprocess.Popen([sys.executable, "-m", "server.server_async", "--port", str(port),
                            "--db", f"/tmp/dp{port}.db", *server_args], stderr=subprocess.DEVNULL)
    time.sleep(1)
    s = socket.create_connection(("127.0.0.1", port))
    s.sendall(frame({"type": "LOGIN", "seq": 1, "student_id": "dp", "password": "exam"}))
    s.recv(4096)
    cport = s.getsockname()[1]
    rule = ["INPUT", "-p", "tcp", "--sport", str(cport), "--dport", str(port), "-j", "DROP"]
    subprocess.run(["iptables", "-A", *rule], check=True)
    t0 = time.time()
    snaps = []
    try:
        while time.time() - t0 < 120:
            out = subprocess.run(["ss", "-tino", "state", "established", f"( sport = :{port} )"],
                                 capture_output=True, text=True).stdout
            if f":{cport}" not in out:
                break
            if len(snaps) < 3 or int(time.time() - t0) % 5 == 0:
                snaps.append(f"+{time.time()-t0:5.1f}s " + " ".join(out.split()[-12:]))
            time.sleep(0.25)
        dt = time.time() - t0
    finally:
        subprocess.run(["iptables", "-D", *rule])
        srv.kill(); srv.wait(); s.close()
        subprocess.run(f"rm -f /tmp/dp{port}.db*", shell=True)
    print(f"{label}: server dropped the dead connection after {dt:.1f} s")
    for x in snaps[:6]:
        print("   ", x)

trial(9301, ["--keepalive", "6,2,3", "--idle-timeout", "1000"], "keep-alive 6,2,3 (expect ~12 s)")
trial(9302, ["--keepalive", "1000,10,3", "--idle-timeout", "10"], "heartbeat idle-timeout 10 s (expect ~10 s)")
