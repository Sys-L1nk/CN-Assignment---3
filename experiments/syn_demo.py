#!/usr/bin/env python3
"""Item 2: client SYN retransmission schedule. iptables drops SYNs to port
9300 and tcpdump records when the client resends them. Isolated VM only."""
import socket, subprocess, time
rule = ["INPUT", "-p", "tcp", "--dport", "9300", "--syn", "-j", "DROP"]
subprocess.run(["iptables", "-A", *rule], check=True)
cap = subprocess.Popen(["tcpdump", "-i", "lo", "-nn", "-tt", "-l", "tcp port 9300"],
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
time.sleep(1)
try:
    s = socket.socket(); s.settimeout(40); t = time.time()
    try:
        s.connect(("127.0.0.1", 9300))
    except OSError as e:
        print(f"connect gave up after {time.time() - t:.1f} s: {e!r}")
finally:
    time.sleep(0.5)
    cap.terminate()
    subprocess.run(["iptables", "-D", *rule])
times = [float(l.split()[0]) for l in cap.stdout if " > 127.0.0.1.9300:" in l and "[S]" in l]
print("SYN sent at:", ", ".join(f"+{x - times[0]:.2f}s" for x in times))
