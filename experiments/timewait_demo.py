#!/usr/bin/env python3
"""Item 3: does tcp_fin_timeout shorten TIME_WAIT? Opens 300 short
connections (client closes first), then counts TIME_WAIT sockets every 5 s.
python3 experiments/timewait_demo.py <fin_timeout>"""
import socket, subprocess, sys, threading, time
fin = sys.argv[1]
old = subprocess.run(["sysctl", "-n", "net.ipv4.tcp_fin_timeout"], capture_output=True, text=True).stdout.strip()
subprocess.run(["sysctl", "-qw", f"net.ipv4.tcp_fin_timeout={fin}"])
ls = socket.socket(); ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
ls.bind(("127.0.0.1", 9400)); ls.listen(512)
def acc():
    while True:
        c, _ = ls.accept()
        c.recv(1); c.close()
threading.Thread(target=acc, daemon=True).start()
for _ in range(300):
    s = socket.create_connection(("127.0.0.1", 9400)); s.close()   # client sends FIN first
t0 = time.time()
try:
    while True:
        out = subprocess.run(["ss", "-tan", "state", "time-wait", "( dport = :9400 )"],
                             capture_output=True, text=True).stdout
        n = len(out.splitlines()) - 1
        print(f"fin_timeout={fin}: t=+{time.time()-t0:4.0f}s TIME_WAIT={n}", flush=True)
        if n == 0:
            break
        time.sleep(5)
finally:
    subprocess.run(["sysctl", "-qw", f"net.ipv4.tcp_fin_timeout={old}"])
