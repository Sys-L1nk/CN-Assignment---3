#!/usr/bin/env python3
"""E3/E8 item 5: Nagle + delayed ACK on small request/response messages.

A careless client writes the 4-byte header and the JSON body with two send()
calls (write-write-read). With Nagle on, the body waits until the header is
ACKed, and the server delays that ACK, so each SAVE costs one delayed-ACK
timer. With TCP_NODELAY the body leaves at once.
python3 experiments/nagle_demo.py --port 9000 [--split] [--nagle]
"""
import argparse, json, socket, struct, statistics, time

p = argparse.ArgumentParser()
p.add_argument("--port", type=int, default=9000)
p.add_argument("--n", type=int, default=200)
p.add_argument("--split", action="store_true", help="header and body in two send() calls")
p.add_argument("--nagle", action="store_true", help="leave Nagle on")
p.add_argument("--student", default="nagle-demo")
a = p.parse_args()

s = socket.create_connection(("127.0.0.1", a.port))
s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 0 if a.nagle else 1)
f = s.makefile("rb")

def call(msg):
    d = json.dumps(msg).encode()
    if a.split:
        s.send(struct.pack("!I", len(d))); s.send(d)
    else:
        s.sendall(struct.pack("!I", len(d)) + d)
    n = struct.unpack("!I", f.read(4))[0]
    return json.loads(f.read(n))

call({"type": "LOGIN", "seq": 1, "student_id": a.student, "password": "exam"})
lat = []
for i in range(a.n):
    t = time.perf_counter()
    r = call({"type": "SAVE", "seq": 10 + i, "qid": str(i % 30), "answer": "A"})
    lat.append(time.perf_counter() - t)
    assert r["type"] == "ACK", r
    time.sleep(0.005)
lat.sort()
print(f"split={a.split} nagle={a.nagle}: mean {1000*statistics.mean(lat):.2f} ms, "
      f"p50 {1000*lat[len(lat)//2]:.2f} ms, p99 {1000*lat[int(.99*len(lat))]:.2f} ms")
