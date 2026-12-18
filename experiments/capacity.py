#!/usr/bin/env python3
"""Analytical capacity model (Section 7 of the report).

Measured inputs (this VM, see REPORT.md section 5):
  FSYNC_DISK  commit time of one small SQLite transaction, from metrics.csv
              commit_ms_mean in E1 V3_n2000 (0.43-0.45 ms, mean 0.44)
  CPU         server CPU per message, E1 V3_n2000: CPU seconds / messages
              (9.3-9.7 s / ~26,000 messages = 0.36 ms)
  SLOW_DISK   +5 ms per commit, the emulated SSD used in E3
  SYN times   measured client SYN send times, results/transport/syn_retrans.txt
"""
N = 2000
FSYNC_DISK = 0.00044
SLOW_DISK = 0.005
CPU = 0.00036
BATCH = 100
PORTS = 60999 - 32768 + 1
TW = 60

print("== Arrival and queue sizing")
for T in (60, 10, 1):
    lam = N / T
    print(f"  {N} logins over {T:>2} s: lambda = {lam:6.0f}/s")
    # SYN queue: a request sits there for one RTT (SYN-ACK out, ACK back)
    for rtt in (0.0002, 0.03, 0.12, 0.3):
        print(f"     SYN queue at RTT {rtt*1000:5.1f} ms: {lam * rtt:7.1f} entries (max_syn_backlog 1024)")
    # accept queue: a connection waits there until accept(); our accept loop
    # takes ~CPU per connection, so occupancy ~ lam * CPU unless the loop stalls
    for stall in (CPU, 0.1, 1.0):
        print(f"     accept queue if accept() is delayed {stall*1000:6.1f} ms: {lam * stall:7.1f}")

print("\n== Steady state (real exam: save every 30 s, heartbeat every 15 s)")
lam = N / 30 + N / 15
mu = 1 / CPU
rho = lam / mu
print(f"  lambda = {lam:.0f} msg/s, mu(CPU) = {mu:.0f}/s, rho = {rho:.3f}")
print(f"  M/M/1: W = {1000 / (mu - lam):.2f} ms, L = {rho / (1 - rho):.3f}")
print("  E1 compressed load (save 10 s, hb 5 s): per client 0.3 msg/s")
for n in (100, 500, 1000, 2000, 4000):
    l = 0.3 * n
    r = l / mu
    print(f"    n={n:5d}: lambda={l:5.0f}/s rho={r:.2f} W={1000 / (mu - l):.2f} ms L={r / (1 - r):.2f}"
          f"  CPU {100 * r:.0f}%")

print("\n== Deadline spike: 2,000 submits in 5 s (lambda = 400/s)")
lam = N / 5
for disk_name, disk in (("VM disk", FSYNC_DISK), ("VM disk + 5 ms", FSYNC_DISK + SLOW_DISK)):
    for name, mu in (("per-save commit", 1 / disk),
                     ("group commit", min(BATCH / (disk + BATCH * 0.00001), 1 / CPU))):
        line = f"  {disk_name:15s} {name:15s}: mu = {mu:7.0f}/s"
        if lam < mu:
            rho = lam / mu
            line += f"  M/M/1 W = {1000 / (mu - lam):7.2f} ms  L = {rho / (1 - rho):6.2f}"
        else:
            # fluid model: a submit sent at time t is done at lam*t/mu, so it waits t*(lam/mu - 1)
            line += (f"  overloaded: backlog after 5 s = {(lam - mu) * 5:.0f},"
                     f" last ACK at ~{N / mu:.1f} s, mean wait {2.5 * (lam / mu - 1):.1f} s,"
                     f" max wait {5 * (lam / mu - 1):.1f} s")
        print(line)

print("\n== TIME_WAIT")
for rate in (50, 200, 470, 1000):
    print(f"  {rate:5d} conn/s x {TW} s = {rate * TW:6d} TIME_WAIT sockets")
print(f"  ephemeral ports {PORTS}: max sustained new connections from one client IP"
      f" to one server ip:port = {PORTS / TW:.0f}/s")

print("\n== Connection setup with SYN loss probability p")
def syn_delay(p, times):
    probs = [(1 - p) * p ** k for k in range(len(times))]
    return sum(q * t for q, t in zip(probs, times)) / sum(probs), p ** len(times)

for label, t in (("classic exponential", [0, 1, 3, 7, 15, 31, 63]),
                 ("measured on 6.18 (linear x4)", [0, 1, 2, 3, 4, 5, 7, 11, 19, 35])):
    print(f"  {label}: " + ", ".join(
        f"p={p}: {1000 * syn_delay(p, t)[0]:.0f} ms (fail {syn_delay(p, t)[1]:.1e})"
        for p in (.001, .02, .2)))

print("\n== Dead-peer detection, worst case")
print("  keep-alive 60 s idle + 3 x 10 s probes      = 90 s")
print("  heartbeat 15 s, dead after 45 s of silence  = 45 s (+ up to 15 s since the last heartbeat)")
print("  measured with scaled timers: keep-alive 6,2,3 -> 12.2 s (model 12); idle 10 s -> 10.2 s (model 10)")

print("\n== Paper download")
for kb in (20, 200):
    print(f"  paper {kb} KB x {N} in 60 s: {kb * 1e3 * 8 * N / 60 / 1e6:.1f} Mbit/s;"
          f" at 2 Mbit/s one mobile client needs {kb * 8 / 2000:.2f} s + slow start")
