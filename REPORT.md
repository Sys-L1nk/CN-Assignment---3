# Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server

Computer Networks, Assignment report (D4)

Group members: [names and registration numbers]

---

## 1. Problem analysis and stakeholder requirements

The exam server has to carry 2,000 students through one timed exam over TCP. The hard parts are not the steady state, which is light (about 67 saves and 133 heartbeats per second), but four short events:

- the login burst, when most of the 2,000 students connect within a minute,
- connection failures, when a few percent of students lose their link and come back, possibly many times,
- the deadline spike, when most students press Submit in the last few seconds,
- overload, whether from an attack (SYN flood, slow clients) or from buggy clients.

One rule beats everything else: **an answer the server has acknowledged is never lost**, including after `kill -9` or a power cut. We treat this as a correctness requirement, not a performance target.

### 1.1 Stakeholder matrix

| Priority | Stakeholder | What they need | Conflicts with | How we resolve it | How we measure it |
|---|---|---|---|---|---|
| 1 | Exam cell / invigilators | No lost acknowledged answers, one authoritative clock, reliable submit | Latency: fsync before every ACK is slow | ACK only after commit; group commit to share the fsync cost; exam end time stored on disk | "lost" count after kill -9 (E5); SUBMIT latency in the spike (E3) |
| 2 | Students | Fast login, never lose work, survive flaky links | Strict timeouts and per-IP limits | RESUME with a token; limits per token after login; loose per-IP limit before login; 45 s heartbeat timeout | Login p95 and failure rate (E1, E2); lost = 0 (E5) |
| 3 | IT security | Survive SYN floods, slow clients, abuse | NAT-ed labs share one IP; short timeouts hurt mobile users | SYN cookies; login deadline 10 s; started-frame deadline 15 s; cap on anonymous connections | Legitimate success under attack (E7) |
| 4 | Network administrators | Do not saturate the campus uplink, share fairly | Bigger buffers and more connections | Small messages, persistent connections, default buffers | Bytes per student, Jain's index (E1, E6) |
| 5 | University management | One modest server | Spare capacity costs money | asyncio model: 2,000 idle connections cost little memory | CPU, RSS, fds at 2,000 clients (E1) |
| 6 | Helpdesk | Predictable failures that are easy to explain | Many tuning knobs | Four named error codes, retry hints, one metrics CSV | Error counters in metrics.csv |

The three conflicts that matter most, in the order we resolved them:

1. **Durability vs latency.** An fsync per save is the safe choice but caps throughput at 1/fsync. We kept the fsync and shared it (group commit) rather than drop to `synchronous=NORMAL`.
2. **Security vs NAT.** A computer lab can put 50 to 1,000 students behind one public address. Any per-IP limit after login punishes them. We apply per-IP limits only to anonymous connections (and set them high), and switch to per-token limits after LOGIN.
3. **Security vs availability on bad links.** A 2 s login deadline stops slow-loris clients quickly but also cuts off a mobile student whose SYN was dropped twice. We picked 10 s, which leaves room for the first four SYN retransmissions on our kernel (Section 6.2).

### 1.2 Functional requirements and where they are met

| Req | Where in the code |
|---|---|
| F1 protocol | `server/protocol.py`, `server/app.py` (`handle`) |
| F2 framing | `protocol.frame_length`, `server_threaded.recv_exact`, asyncio `readexactly` |
| F3 sessions and resume | `server/session.py`, RESUME in `app.py` |
| F4 idempotency | seq check in `app.py`, `WHERE excluded.seq > answers.seq` in `store.py`, SUBMIT replay |
| F5 durability | `store.py` (WAL, synchronous=FULL), `committer.py` (ACK after commit) |
| F6 concurrency | V1 and V2 in `server_threaded.py`, V3 in `server_async.py` |
| F7 timeouts | login, read, idle, write timeouts; SO_KEEPALIVE + TCP_KEEPIDLE/INTVL/CNT in `app.tune_socket` |
| F8 overload | `server/limits.py`, bounded write queue, `ERR BUSY` with `retry_after_ms` |
| F9 observability | `server/metrics.py` (CSV per second), `experiments/runner.py` (kernel counters, TCP states, ss) |
| F10 load generator | `loadgen/loadgen.py` |

### 1.3 Targets

We kept the targets from the statement. Because our test machine is a 4-vCPU VM on loopback (no real network), latency targets are easy to meet there; the meaningful results on loopback are the failure points, the queue counters and the correctness checks. Network-dependent targets (fairness across path types, behaviour under loss) are measured in Mininet.

---

## 2. Background

**Connection setup and the two listen queues.** A passive TCP open (RFC 9293) goes through two kernel queues on Linux. A SYN creates a request sock in the SYN queue (half-open, SYN_RECV); its size is bounded by `net.ipv4.tcp_max_syn_backlog`. When the final ACK arrives the connection moves to the accept queue, whose length is `min(backlog passed to listen(), net.core.somaxconn)`. If the accept queue is full the kernel drops the ACK (`ListenOverflows` and `ListenDrops` in `nstat`) and the client has to retransmit. If a SYN or SYN-ACK is lost the client retransmits the SYN on its own timer: classic Linux doubles from 1 s (1, 3, 7, 15 s after the first try), and kernels since 6.x send the first `tcp_syn_linear_timeouts` (default 4) retries at a fixed 1 s spacing first.

**SYN flooding.** An attacker sends SYNs from spoofed addresses and never completes the handshake, filling the SYN queue. SYN cookies (RFC 4987) encode the connection state into the initial sequence number so that the server keeps nothing for a half-open connection once the queue is full.

**TIME_WAIT.** The side that closes first enters TIME_WAIT for 2×MSL so that late segments of the old connection are not taken for a new one (RFC 9293). Linux fixes this at 60 s (`TCP_TIMEWAIT_LEN`). A socket in TIME_WAIT holds its (address, port) 4-tuple, so a client that opens many short connections to the same server can run out of ephemeral ports (28,232 ports with the default range 32768 to 60999).

**Keep-alive.** RFC 1122 section 4.2.3.6 allows keep-alive but says it must default to off and the idle time must default to at least two hours. Linux uses 7,200 s idle, 75 s interval, 9 probes, which is far too slow to find a dead student. Applications can shorten it per socket (`TCP_KEEPIDLE`, `TCP_KEEPINTVL`, `TCP_KEEPCNT`), or send their own heartbeat.

**Nagle and delayed ACK.** Nagle's algorithm (RFC 896, RFC 1122) holds a small segment while earlier data is unacknowledged. The receiver may delay its ACK (up to 40 ms in Linux's quick-ack logic for this case). A client that writes a request in two pieces then waits one delayed-ACK timeout per request. `TCP_NODELAY` turns Nagle off.

**Retransmission timeout and congestion control.** The RTO is computed from smoothed RTT and its variance with a 1 s minimum in RFC 6298 (Linux uses 200 ms) and doubles on each timeout. Congestion control (RFC 5681) halves cwnd on loss; CUBIC is the Linux default, BBR models the bottleneck bandwidth and RTT instead of reacting to loss. Our VM's default was BBR.

**Queueing.** Little's Law, L = λW, holds for any stable system. For an M/M/1 queue with arrival rate λ and service rate μ, W = 1/(μ−λ) and L = ρ/(1−ρ) where ρ = λ/μ.

---

## 3. System and protocol design

### 3.1 Architecture

```mermaid
%%{init: {'theme':'neutral'}}%%
flowchart LR
  C[2,000 clients] -->|length-prefixed JSON over TCP| N[V3 event loop / V1 threads]
  N --> L[limits.py: caps, per-IP before login, per-token after]
  L --> A[app.py: request logic]
  A --> S[session.py: tokens, saved-seq cache, clock]
  A -->|SAVE, SUBMIT, LOGIN| Q[bounded write queue]
  Q --> W[committer thread: group commit]
  W --> D[(SQLite WAL, synchronous=FULL)]
  W -->|after COMMIT: update cache, then ACK| N
  A --> M[metrics.py: CSV per second]
```

Both concurrency models share everything to the right of the network layer. That kept the comparison in E1 fair: only the way sockets are served changes.

### 3.2 Protocol

Frame = 4-byte big-endian length N, then N bytes of UTF-8 JSON. Client frames are at most 16 KiB, server frames at most 1 MiB. Every request carries `type` and `seq` (increasing per student). Every reply echoes `seq`.

| Request | Fields | Reply |
|---|---|---|
| LOGIN | student_id, password | ACK token, remaining_ms |
| RESUME | token | ACK remaining_ms, saved {qid: seq}, submitted |
| GET_PAPER | | PAPER questions, remaining_ms |
| SAVE | qid, answer | ACK remaining_ms |
| HEARTBEAT | | ACK remaining_ms |
| SUBMIT | | ACK remaining_ms, submitted |

Errors: `{"type":"ERR","seq":n,"code":"BUSY|AUTH|LATE|BAD","retry_after_ms":n}`. BUSY means "retry after the given time", which is how the server sheds load without dropping work silently.

### 3.3 Message sequence: save, crash, resume

```mermaid
%%{init: {'theme':'neutral'}}%%
sequenceDiagram
  participant C as Client
  participant S as Server
  participant W as Writer thread
  participant D as Disk
  C->>S: SAVE seq=7 q3=B
  S->>W: enqueue
  W->>D: BEGIN; upsert; COMMIT (fsync)
  D-->>W: done
  W-->>S: applied
  S-->>C: ACK seq=7
  C->>S: SAVE seq=8 q4=C
  S->>W: enqueue
  Note over S: kill -9 before commit
  C->>C: no ACK: backoff 0.5 s x 2^n, full jitter
  C->>S: reconnect, RESUME token
  S-->>C: ACK saved={q3:7}
  C->>S: SAVE seq=8 q4=C (same seq)
  S-->>C: ACK seq=8 (after commit)
```

### 3.4 Session state per connection

```mermaid
%%{init: {'theme':'neutral'}}%%
stateDiagram-v2
  [*] --> Anonymous: accept (counts toward per-IP and anonymous caps)
  Anonymous --> Closed: no LOGIN within 10 s / bad frame / over cap
  Anonymous --> Active: LOGIN ok or RESUME ok
  Active --> Active: SAVE, HEARTBEAT, GET_PAPER (per-token 5/s, burst 20)
  Active --> Closed: idle 45 s / keep-alive fails / same token resumes elsewhere
  Active --> Submitted: SUBMIT committed
  Submitted --> Closed: client closes after ACK
  Closed --> [*]
```

### 3.5 Design decisions

**Idempotency.** The answers table has primary key (student, qid) and stores the highest seq. The upsert only overwrites when `excluded.seq > answers.seq`. A retry with the same seq, or an older message that arrives late, is acknowledged without a write. SUBMIT is a flag that can only go from 0 to 1, and a repeated SUBMIT returns the same ACK.

**What RESUME reports.** The in-memory cache that RESUME reads is only updated by the writer thread after COMMIT returns. So RESUME never lists a save that is not yet on disk, and the client resends anything not listed.

**Flush policy.** `synchronous=FULL` in WAL mode fsyncs the WAL on every commit. The writer thread takes everything that queued while the previous commit ran (up to 100 operations) and commits it as one transaction. At low load each save is its own commit with no added wait; under the spike, batches grow by themselves. E3 compares this with per-save commit and with a fixed 20 ms batching window.

**Who closes.** The client closes after its final ACK, so its single TIME_WAIT socket sits on the student's machine. The server only closes dead, idle, slow or rejected peers, and for timeouts it closes with SO_LINGER 0 (RST) so it collects no TIME_WAIT.

**Timeouts.** Before login: 10 s from accept to a complete LOGIN or RESUME. Inside a frame: 15 s to finish it once the header has arrived. After login: 45 s without any message (heartbeat every 15 s, so three lost heartbeats). Keep-alive 60 s idle, 3 probes every 10 s, as a backstop for when the application is stuck but the socket is open. Write timeout 30 s for slow readers of the paper.

**Limits.** Max 2,500 connections; max 1,500 anonymous connections; max 1,200 anonymous connections per source IP (a lab of 1,000 behind one NAT fits); after login, one live connection per token, 5 messages/s with burst 20; max 4,000 requests in flight to the writer. Over a limit, the server answers ERR BUSY with `retry_after_ms` and the client backs off.

**Reconnection storms.** The client retries with exponential backoff and full jitter: sleep uniform(0, min(8, 0.5 × 2^n)) seconds. After a server restart this spreads 2,000 reconnects over several seconds instead of one instant (E5).

---

## 4. Implementation and testing

The server is about 700 lines of Python 3 with no third-party packages. The modules follow the suggested structure, with two additions: `committer.py` (the writer thread) and `app.py` (request logic shared by V1, V2 and V3).

`tests/test_server.py` starts the real server as a subprocess and talks to it over a socket. The 16 tests pass against both `server.server_async` and `server.server_threaded`:

- framing: a message sent one byte at a time, two messages in one write, an oversize length, invalid JSON;
- idempotency: SAVE with seq 5, 5, 4 keeps seq 5; SUBMIT twice; SAVE after SUBMIT is LATE;
- durability: an acknowledged SAVE is still there after `kill -9` and restart;
- sessions: same student gets the same token; the token and the exam clock survive a restart; RESUME on a new connection lists saves and closes the old connection;
- protection: requests before login get AUTH; wrong password or token gets AUTH; 25 back-to-back messages trip the rate limit; a client that starts a frame and stalls is cut within 20 s.

The load generator checks correctness end to end: after SUBMIT, each simulated student reconnects, sends RESUME and compares the server's `saved` map with every seq it got an ACK for. Any gap is logged as LOST.

---

## 5. Experimental setup and methodology

**Hardware and software.** One VM: 4 vCPU Intel Xeon @ 2.1 GHz, 16 GB RAM, virtio disk, Linux 6.18.44, Python 3.13.18, SQLite 3.53.1. Server and load generator on the same VM, over loopback. Measured fsync time on this disk: median 0.08 ms, p95 0.24 ms (the hypervisor caches writes, so this is much faster than a real SSD; see E3 for the +5 ms emulation).

**Kernel settings (defaults unless stated).** somaxconn 4096, tcp_max_syn_backlog 1024, tcp_syncookies 1, ip_local_port_range 32768 to 60999, tcp_fin_timeout 60, tcp_tw_reuse 2 (loopback only), tcp_syn_retries 6, tcp_syn_linear_timeouts 4, congestion control bbr, file-descriptor limit 20,000.

**Client behaviour model.** Arrival: each client starts at a uniform random time in [0, arrival]. Saves: every `save-every` seconds, first one at a random offset; question uniform in 1 to 30, answer one of A to D (messages of 60 to 80 bytes). Heartbeats every `hb-every` s. Disconnect: with probability p a client aborts its connection (RST) once at a uniform time before its submit, waits 1 to 5 s and reconnects with RESUME. Slow clients (fraction s) open a connection, send a header announcing 1,000 bytes, then one byte every 5 s. Submit: uniform in the last `spike` seconds. Every request is retried up to 8 times with the same seq, timeout 10 s, backoff as above.

To fit 5 repetitions of every configuration into the time we had, some experiments compress the exam: E1 runs 40 s with logins over 10 s, saves every 10 s and heartbeats every 5 s, which is three times the per-student message rate of the real exam. Configurations and exact arguments are in `experiments/plan.py`.

**Repetitions.** Seeds 1 to 5 for every configuration. Tables show mean ± half-width of the 95% confidence interval (Student t, 4 degrees of freedom).

**Evidence kept per run.** Client log (every request), server metrics CSV (per second: fds, RSS, CPU, threads, counters, latency percentiles), kernel counter deltas from /proc/net/netstat and /proc/net/snmp (same counters as `nstat`), a count of TCP states for the server port every 0.5 s, and `ss -s` / `ss -tin` at mid-run. Packet traces for the Nagle and SYN experiments are in `results/transport/`.

**How emulation differs from the real exam day.** Loopback has no propagation delay, no loss, and effectively infinite bandwidth; RTT is about 20 µs. The client and server share four CPUs, so at high load they compete with each other. All 2,000 clients come from one or two IP addresses, which looks like one big NAT. Real student devices, Wi-Fi and mobile networks show bursty loss and middleboxes that we do not model. The Mininet runs (E6, E7 SYN flood, E8) add delay, jitter, loss and rate limits with netem and tbf, which is closer but still idealised.

---

## 6. Results and analysis

All tables: mean ± 95% CI over seeds 1 to 5. Latencies are measured by the load generator (request sent to reply parsed, including retries). Raw files are under `results/<exp>/<config>/`. "lost" is the number of acknowledged saves missing from the server at the final RESUME check; it is 0 in every run of every experiment.

### 6.1 E1: concurrency models (V1, V2, V3)

Compressed load: 40 s exam, logins over 10 s, save every 10 s, heartbeat every 5 s (0.3 messages/s per client), no disconnects. V2 is a pool of 1,000 workers. The 4,000-client runs use two source addresses so the client does not run out of ports.

| config | LOGIN p95 ms | SAVE mean ms | SAVE p99 ms | SUBMIT p99 ms | peak fds | peak RSS MB | threads | server CPU % |
|---|---|---|---|---|---|---|---|---|
| V3, 100 | 3.8 ± 0.7 | 2.19 ± 0.05 | 4.1 ± 0.7 | 3.6 ± 1.4 | 112 | 24.0 | 3 | 2.4 |
| V3, 500 | 2.9 ± 0.3 | 1.40 ± 0.07 | 3.4 ± 0.6 | 4.9 ± 2.4 | 512 | 28.1 | 3 | 7.9 |
| V3, 1,000 | 2.8 ± 0.2 | 1.32 ± 0.07 | 3.4 ± 0.5 | 3.2 ± 0.7 | 1,012 | 33.0 | 3 | 13.6 |
| V3, 2,000 | 3.3 ± 0.4 | 1.32 ± 0.04 | 3.8 ± 0.4 | 3.7 ± 0.3 | 2,012 | 43.0 | 3 | 24.2 |
| V3, 4,000 | 4.9 ± 1.4 | 1.94 ± 0.73 | 14.8 ± 14 | 10.9 ± 15 | 4,012 | 62.2 | 3 | 42.0 |
| V1, 100 | 3.2 ± 0.2 | 1.91 ± 0.23 | 4.0 ± 0.6 | 3.3 ± 0.6 | 109 | 22.3 | 103 | 1.9 |
| V1, 500 | 3.2 ± 0.8 | 1.25 ± 0.03 | 3.5 ± 0.6 | 4.2 ± 2.7 | 509 | 32.1 | 503 | 6.8 |
| V1, 1,000 | 3.0 ± 0.2 | 1.17 ± 0.02 | 3.3 ± 0.1 | 3.7 ± 0.8 | 1,009 | 44.6 | 1,003 | 12.6 |
| V1, 2,000 | 4.4 ± 0.9 | 1.45 ± 0.30 | 6.8 ± 3.6 | 9.8 ± 3.7 | 2,009 | 69.7 | 2,003 | 25.6 |
| V1, 4,000 | 15.6 ± 7.8 | 34.4 ± 17 | 685 ± 340 | 761 ± 360 | 4,009 | 119.2 | 4,003 | 54.7 |
| V2 pool 1,000, 500 | 3.0 ± 0.2 | 1.24 ± 0.02 | 3.4 ± 0.2 | 2.9 ± 1.1 | 509 | 33.7 | 504 | 6.5 |
| V2 pool 1,000, 1,000 | 3.3 ± 0.3 | 1.21 ± 0.07 | 3.5 ± 0.7 | 3.4 ± 0.3 | 1,009 | 47.6 | 1,003 | 12.5 |
| V2 pool 1,000, 2,000 | **30,860 ± 940** | 10.8 ± 3.9 | 328 ± 100 | 472 ± 130 | 4,009 | 54.8 | 1,003 | 22.3 |

Login failure rate after retries was 0% in every E1 configuration.

What the numbers say:

- **Up to 2,000 clients all three models meet every target on loopback.** The per-request work (about 0.36 ms CPU) is small next to the capacity of one core.
- **V2 breaks exactly at the pool size.** With 2,000 clients and 1,000 workers, exactly 1,000 logins in every seed took more than 1 s, and the median login was 27 s: the second half of the students waited in the pool queue until the first half finished the exam and disconnected. A bounded pool is the wrong tool for long-lived connections; it would only work if a worker were released between requests, which is what V3 does.
- **V1 starts to degrade at 2,000 and falls over at 4,000.** At 2,000, the SAVE and SUBMIT p99 already have wide confidence intervals (6.8 ± 3.6 ms and 9.8 ± 3.7 ms against 3.8 and 3.7 ms for V3). At 4,000, SAVE p99 is 685 ms, and in seed 3 the kernel logged 168 listen overflows during the login burst (see 6.2). The server's own metrics show why: the writer thread's queue reached 904 entries and 1,004 requests were in flight, although the disk was idle. With 4,000 Python threads, the writer thread and the accept thread wait for the GIL behind thousands of runnable threads, so work piles up in memory. Memory also grows by about 25 KB per connection (thread stack and Python objects) against about 10 KB per connection for V3.
- **V3 stays flat up to 4,000** apart from a few slow seeds at the tail, uses three threads (event loop, writer, metrics) and half the memory of V1. CPU grows linearly with message rate: 24% at 2,000 and 42% at 4,000, close to the 22% and 43% the capacity model predicts (Section 7).

At 2,000 clients V3 used 2,012 file descriptors, 43 MB RSS and 24% of one core on this load, which is three times the per-student message rate of the real exam.

Fairness. Jain's index over each client's mean SAVE/SUBMIT response time was 0.93 ± 0.01 for V3 at 2,000, 0.71 ± 0.33 for V1 at 2,000 and 0.26 for V2 at 2,000. On loopback, response times are around 1 ms, so a single 20 ms outlier (for example a garbage-collection pause) swings a client's mean a lot, and the index is noisier than it would be on a real network. The V2 result is real unfairness: half the students waited half a minute.

### 6.2 E2: start-of-exam burst, listen backlog and accept queue (item 1 and 2)

2,000 logins spread uniformly over 60, 10 or 1 s, with `listen()` backlog 1024 or 16 (somaxconn is 4096, so the backlog value is what applies).

| config | CONNECT p99 ms | CONNECT max ms | connects > 0.9 s | LOGIN p95 ms | LOGIN max ms | ListenOverflows | TCPSynRetrans |
|---|---|---|---|---|---|---|---|
| V3, 60 s, bl 1024 | 1.8 ± 1.0 | 11.6 ± 2.9 | 0 | 3.1 ± 0.2 | 25 ± 12 | 0 | 0 |
| V3, 60 s, bl 16 | 1.5 ± 0.7 | 12.1 ± 4.0 | 0 | 3.0 ± 0.1 | 23 ± 5 | 0 | 0 |
| V3, 10 s, bl 1024 | 1.3 ± 0.2 | 10.6 ± 2.2 | 0 | 3.0 ± 0.3 | 24 ± 7 | 0 | 0 |
| V3, 10 s, bl 16 | 1.6 ± 0.5 | 10.4 ± 4.0 | 0 | 3.1 ± 0.2 | 27 ± 6 | 0 | 0 |
| V3, 1 s, bl 1024 | 7.2 ± 1.7 | 16.0 ± 4.7 | 0 | 45 ± 21 | 56 ± 20 | 0 | 0 |
| V3, 1 s, bl 16 | 1,020 ± 4 | 1,033 ± 1 | 94 ± 8 | 40 ± 5 | 1,116 ± 130 | 109 ± 17 | 94 ± 8 |
| V1, 1 s, bl 1024 | 824 ± 570 | 835 ± 560 | 143 ± 120 | 1,229 ± 220 | 1,280 ± 210 | 143 ± 120 | 143 ± 120 |
| V1, 1 s, bl 16 | 1,239 ± 560 | 1,651 ± 690 | 1,077 ± 92 | 1,577 ± 450 | 2,863 ± 1,100 | 2,405 ± 670 | 1,108 ± 130 |

Evidence and explanation:

- At 33 and 200 logins/s the accept queue never held more than a handful of connections; even a backlog of 16 did not overflow, because the asyncio loop calls `accept()` within microseconds. This matches the model: occupancy ≈ λ × (time until accept) ≈ 200/s × 0.4 ms < 1.
- At 2,000/s with backlog 16 the kernel counted about 109 `ListenOverflows` per run, and almost exactly the same number of connections (94) took just over 1 s to set up. When the accept queue is full, Linux drops the incoming SYN (or the final ACK), the client hears nothing, and its SYN retransmission timer fires after 1 s. The count of `TCPSynRetrans` (94) equals the count of connections slower than 0.9 s (94), which is the direct link between the counter and the 1 s setup delay.
- V1 overflows even with backlog 1024 at 2,000/s. Its accept loop creates a thread per connection, and while 2,000 new threads start up and compete for the GIL, the accept thread runs too rarely to keep up, so the queue fills in under a second. A big backlog hides this for V3 but not for V1.
- `max SYN_RECV` sampled every 0.5 s was 0 except in V1 with backlog 16 (about 15). On loopback the handshake takes about 20 µs, so the SYN queue holds almost nothing (model: 2,000/s × 20 µs = 0.04). In the Mininet mobile group (RTT 120 ms) the model predicts 240 entries at 2,000/s, still well below `tcp_max_syn_backlog` 1024.

The SYN retransmission schedule itself we measured by dropping SYNs to a port with iptables (`experiments/syn_demo.py`, trace in `results/transport/syn_retrans.txt`). The client sent the SYN at:

```
+0.00  +1.01  +2.03  +3.06  +4.08  +5.10  +7.12  +11.25  +19.44  +35.57 s
```

This kernel (6.18, `tcp_syn_linear_timeouts=4`) does not show the textbook 1, 3, 7, 15 s pattern. It retransmits at a fixed 1 s for the first four retries and only then doubles. For students this is good news: a dropped SYN costs 1 s, and two dropped SYNs cost 2 s, not 3 s.

Recommendation: backlog 1024 (with somaxconn ≥ 1024), V3. The backlog costs almost nothing and covers more than half a second of a 2,000/s burst even if the event loop stalls.

### 6.3 E5: failures, crash and recovery

2,000 clients, 90 s exam, save every 10 s, heartbeat every 5 s, 5% of clients abort their connection once and reconnect after 1 to 5 s. In the kill runs, the runner sends SIGKILL to the server 45 s in, waits 2 s and starts it again on the same database.

| config | SAVE mean ms | SAVE p99 ms | SAVE max ms | RESUME p95 ms | SAVE fail % | SUBMIT fail % | lost | unverified |
|---|---|---|---|---|---|---|---|---|
| V3, 5% disconnect | 1.37 ± 0.04 | 3.9 ± 0.3 | 43 ± 17 | 1.9 ± 0.5 | 0 | 0 | 0 | 0 |
| V3, 5% disconnect + kill -9 | 50.9 ± 3.4 | 2,086 ± 110 | 9,242 ± 330 | 1.6 ± 0.1 | 0 | 0 | 0 | 0 |
| V1, 5% disconnect + kill -9 | 51.5 ± 3.7 | 2,104 ± 160 | 9,052 ± 640 | 3.8 ± 1.4 | 0 | 0 | 0 | 0 |

- **No acknowledged answer was lost and no answer was duplicated in any of the 15 runs**, including 10 runs with `kill -9` while about 2,000 clients were connected and saving. Each run checked every client's acknowledged seq against the RESUME reply.
- Recovery time. The server's metrics show a gap of 3.5 to 3.6 s (2 s down plus about 1.5 s interpreter start and database open), and more than 1,800 clients were connected again 5.5 s after the kill, in all five seeds. The reconnection storm did not cause listen overflows: client backoff with full jitter spread the reconnects over several seconds.
- The cost of the crash shows up only in the tail: saves that were in flight at the kill waited up to 9 s (connection error, then 0.5, 1, 2, 4 s backoff with jitter), which pulls the SAVE p99 to about 2 s. The mean stays at 51 ms because only saves near the kill are affected.
- About 25% of `CONNECT` attempts failed in the kill runs (connection refused while the server was down). These are retried by the client and do not show up as failed requests.

### 6.4 Transport-layer items

**Item 1 and 2 (backlog, SYN queue, SYN retransmission).** See 6.2.

**Item 3 (TIME_WAIT).** In our design the client closes first, so TIME_WAIT lands on the clients. In every E1 to E5 run the per-port TCP state samples show 0 TIME_WAIT sockets on the server side and up to one per client on the client side (from its final verification connection). The server never closes first except for timeouts, where it sends RST (SO_LINGER 0 in V1, `transport.abort()` in V3). E4 (Section 6.6) measures the per-request case.

We also tested the common belief that lowering `tcp_fin_timeout` shortens TIME_WAIT (`experiments/timewait_demo.py`). With `tcp_fin_timeout=10`, 300 client-closed connections stayed in TIME_WAIT for the full time:

```
t=+0s TIME_WAIT=300   t=+10s 300   t=+55s 300   t=+60s 300   t=+65s 0
```

`tcp_fin_timeout` controls how long an orphaned socket stays in FIN_WAIT_2, not TIME_WAIT. On Linux TIME_WAIT is the compile-time constant `TCP_TIMEWAIT_LEN` (60 s). What actually helps a client that opens many connections is `tcp_tw_reuse` (default 2 here: reuse allowed for loopback only) or, better, not opening many connections.

**Item 4 (keep-alive vs application heartbeat).** `experiments/deadpeer_demo.py` logs a client in, then drops everything it sends with iptables (as if the cable were pulled or the NAT entry had expired), and polls `ss` until the server removes the connection. With scaled-down timers:

| detector | setting | predicted | measured |
|---|---|---|---|
| TCP keep-alive | idle 6 s, 3 probes every 2 s | 12 s | 12.2 s |
| application idle timeout | 10 s without a message | 10 s | 10.2 s |

The production values follow the same formulas: keep-alive 60 + 3 × 10 = 90 s, heartbeat timeout 45 s (three missed 15 s heartbeats). The heartbeat is the primary detector because it is end to end: it also notices a client whose app has hung while its kernel still answers keep-alive probes, and its 15 s period keeps NAT mappings alive (home routers commonly expire idle TCP mappings after a few minutes, some mobile carriers sooner). Its cost on a mobile link is one 40-byte request and a 50-byte reply every 15 s, about 50 bit/s per student. Keep-alive probes are cheaper (no payload) but with the Linux default (7,200 s idle) they would find a dead student two hours too late, which is why we set the per-socket values.

**Item 5 (Nagle and delayed ACK).** `experiments/nagle_demo.py` sends 200 SAVEs from one client, 5 ms apart:

| client writes | Nagle | mean | p50 | p99 |
|---|---|---|---|---|
| header + body in one send() | off (TCP_NODELAY) | 1.45 ms | 1.38 ms | 3.10 ms |
| header + body in one send() | on | 1.42 ms | 1.39 ms | 2.98 ms |
| header, then body (two send() calls) | off | 1.57 ms | 1.49 ms | 2.71 ms |
| header, then body (two send() calls) | on | **43.3 ms** | 42.9 ms | 47.4 ms |

The packet trace (`results/transport/split_writes_nagle_on.pcap`, excerpt below) shows why. The 4-byte header leaves at once. The 54-byte body is held by Nagle until the header is acknowledged, and the server holds that ACK for about 42 ms (delayed ACK) because it has nothing to send yet:

```
.859662 client > server  [P.] seq 427:431   length 4     <- header
.903720 server > client  [.]  ack 431       length 0     <- delayed ACK, +44 ms
.903747 client > server  [P.] seq 431:485   length 54    <- body released by the ACK
.905591 server > client  [P.] seq 400:451   length 51    <- server's ACK message
```

With TCP_NODELAY the body follows the header within 30 µs. Nagle only hurts in the write-write-read pattern, so the fix is twofold: build each frame in one buffer (our client and server both do), and set TCP_NODELAY anyway so a future change cannot reintroduce the stall. Our server sets TCP_NODELAY on every accepted socket.

**Item 6 (socket buffers and flow control) and item 7 (congestion control on the mobile group).** These need a slow, lossy path and are part of the Mininet runs (E6, E8). On loopback the paper download (20 KB) fits in the initial window: `ss -tin` during E1 shows the server sockets with `cwnd:16`, `mss:52736`, `rtt:3.7/7.4 ms` (the RTT includes the client's event-loop delay) and `bbr` as the congestion control. [Add the Mininet ss -ti captures for the mobile host here: cwnd, retrans, rto.]

**Item 8 (connection reuse).** See E4 in Section 6.6.

### 6.5 E3: deadline spike, flush policy and Nagle

2,000 students log in over 8 s, save every 30 s, and all press Submit in the last 5 s of a 25 s exam (400 submits/s). Flush policies: `each` (one transaction and fsync per operation), `group` (our default: commit whatever queued during the previous commit, no extra wait), `group20ms` (wait up to 20 ms for a batch to fill). Disk: the VM's own (commit ≈ 0.5 ms) and the same plus 5 ms per commit, which is a realistic fsync on a consumer SSD or a network disk.

| config | SUBMIT mean ms | SUBMIT p95 ms | SUBMIT max ms | first to last submit ACK, s | ops per commit | commit ms | peak write queue | Jain |
|---|---|---|---|---|---|---|---|---|
| each, VM disk | 1.41 ± 0.07 | 2.5 ± 0.2 | 7.9 ± 2.4 | 5.00 | 1.00 | 0.48 | 0 | 0.86 |
| group, VM disk | 1.40 ± 0.06 | 2.3 ± 0.2 | 8.4 ± 3.8 | 5.00 | 1.21 | 0.51 | 0 | 0.89 |
| group 20 ms, VM disk | 14.2 ± 0.3 | 22.6 ± 0.2 | 28.1 ± 3.4 | 5.00 | 5.87 | 0.76 | 0 | 0.89 |
| each, disk +5 ms | **3,747 ± 85** | **6,789 ± 86** | **7,092 ± 83** | **12.4** | 1.00 | 5.73 | 1,163 | 0.77 |
| group, disk +5 ms | 9.8 ± 0.1 | 12.5 ± 0.1 | 23 ± 12 | 5.00 | 1.91 | 5.80 | 4 | 0.97 |
| group 20 ms, disk +5 ms | 21.0 ± 0.5 | 31.9 ± 0.7 | 35.4 ± 1.0 | 5.00 | 6.36 | 5.92 | 3 | 0.93 |
| group, disk +5 ms, Nagle on | 9.9 ± 0.1 | 12.7 ± 0.1 | 20 ± 8 | 5.00 | 1.92 | 5.82 | 4 | 0.97 |

No submission was lost or failed in any run.

- **With a fast disk the policy hardly matters.** At 0.5 ms per commit one writer thread can do about 2,000 commits/s, five times the spike rate.
- **With a realistic disk, per-save commit misses the target.** At 5.7 ms per commit the writer can do about 175 commits/s while 400 submits/s (plus about 67 saves/s) arrive. The queue grew to 1,163, the mean submit waited 3.7 s, the last ACK came 7.1 s after its request, and the spike took 12.4 s to clear instead of 5. That violates the "all acknowledged within 10 s" target.
- **Group commit removes the problem without weakening durability.** Same fsync per commit and same disk, but commits carry about 2 operations each on average and far more at the peak, so the queue never exceeded 4. Mean submit latency was 9.8 ms. The price is one fsync's worth of latency for everyone (10 ms instead of 1.4 ms), which nobody notices.
- **Waiting for a batch to fill is a loss.** The 20 ms window makes batches 3 times larger but adds 10 to 13 ms to every request at both disk speeds. Natural batching already gives large batches exactly when they are needed.
- **Nagle made no difference here** (9.9 vs 9.8 ms), because both our client and server write each frame with one `send()`. Item 5 shows the case where it does matter.

Durability cost under the spike, summarised: per-save fsync costs 3.7 s of mean latency at 5 ms/fsync; group commit costs 8 ms.

### 6.6 E4: TIME_WAIT and connection reuse (item 3 and 8)

500 clients, save every 2 s and heartbeat every 1 s (about 1.5 requests/s each), 40 s, then 70 s of idle sampling so we can watch TIME_WAIT drain. Persistent: one connection per student. Per-request: a new TCP connection for every request (connect, RESUME, request, close).

| config | new connections/s | SAVE mean ms | SAVE p99 ms | HEARTBEAT mean ms | peak TIME_WAIT, client side | peak TIME_WAIT, server side | TIME_WAIT gone at |
|---|---|---|---|---|---|---|---|
| persistent | 25 | 1.27 ± 0.07 | 3.2 ± 0.3 | 0.47 ± 0.03 | 997 ± 19 | 0 | load end + 60 s |
| per request, client closes | 719 | 2.03 ± 0.15 | 5.8 ± 0.8 | 1.12 ± 0.10 | 12,680 ± 36 | 0 | load end + 60 s |
| per request, server closes | 719 | 1.99 ± 0.12 | 5.7 ± 1.0 | 1.07 ± 0.08 | (leftovers only) | 11,090 ± 230 | load end + 60 s |

- **Cost in latency.** A new connection per request adds a handshake plus a RESUME round trip to every request: heartbeat latency went from 0.47 ms to 1.1 ms and SAVE from 1.3 to 2.0 ms on loopback. On the mobile path (RTT about 120 ms) the same pattern would add at least one extra RTT, about 120 to 240 ms, to every save.
- **Cost in TIME_WAIT.** Whoever closes first holds the TIME_WAIT. With the client closing, the server had none; with the server closing, the server held 11,000 TIME_WAIT sockets at the end of the 40 s load, and in every seed they all disappeared 60 s after the load stopped (the per-port samples in `tcp.csv` reach 0 at t ≈ 101 s, load ended at t ≈ 41 s).
- **Port exhaustion.** The model predicts 719/s × 40 s = 28,800 TIME_WAIT sockets on the client, more than the 28,232 ephemeral ports. Measured peak was only 12,700 and no connect failed, because this kernel has `tcp_tw_reuse=2`, which lets new outgoing loopback connections take over TIME_WAIT ports (the kernel's `TWRecycled` counter rose by about 17,000 during these runs). On a real network `tcp_tw_reuse=2` does not apply, so a NAT-ed lab of 1,000 students using per-request connections (1,500 connections/s from one public address) would run out of ports within 20 s. In the server-closes run the server's port is fixed and the clients' ports vary, so the server's TIME_WAIT never blocks a new connection, but each entry still costs kernel memory and `tcp_max_tw_buckets` (65,536 here) caps them.
- **Conclusion:** one persistent connection per student, closed by the client after its final ACK.

### 6.7 E7: slow clients and NAT-aware limits (loopback part)

Slow clients connect, send a header announcing a 1,000-byte frame, then one byte every 5 s. All clients come from 127.0.0.1, which looks like one large NAT to the server.

| config | slow conns | LOGIN p95 ms | LOGIN max ms | LOGIN fail % | SAVE p99 ms | peak conns | server timeouts | rejected at accept |
|---|---|---|---|---|---|---|---|---|
| 20% slow, defended (default) | 400 | 2.9 ± 0.1 | 24 ± 5 | 0 | 3.5 ± 0.3 | 1,890 | 401 ± 16 | 0 |
| 20% slow, no timeouts, V3 | 400 | 3.0 ± 0.3 | 30 ± 15 | 0 | 3.8 ± 0.4 | 2,000 | 0 | 0 |
| 20% slow, no timeouts, V1 | 400 | 3.4 ± 0.4 | 23 ± 14 | 0 | 4.1 ± 0.4 | 2,000 | 0 | 0 |
| 20% slow, naive per-IP limit 50 | 400 | **17,120 ± 1,700** | 26,300 | **24.6 ± 5.9** | 4.3 ± 0.4 | 1,206 | 100 | 7,508 |
| flood: 1,500 slow + 2,000 normal, defended | 1,500 | 3.0 ± 0.5 | 33 ± 18 | 0 | 3.8 ± 0.9 | 2,337 | 1,200 | 300 |
| flood: 1,500 slow + 2,000 normal, no timeouts | 1,500 | 2.8 ± 0.1 | 21,600 | **35.0 ± 0.04** | 3.9 ± 0.7 | 2,500 | 0 | 5,899 |

- **400 slow clients alone do no harm** with or without timeouts, because 400 extra sockets are well below every cap. The defence matters when the attacker can reach a cap.
- **The flood runs show the real attack.** 1,500 slow connections from one address (127.0.0.1) arrive 3 s before 2,000 students (from 127.0.0.2). With our defaults, the per-IP anonymous cap admitted 1,200 of them and rejected 300, and the frame deadline cut all 1,200 within 15 s. Every student logged in. With the timeouts disabled, the 1,200 slow sockets stayed forever, the 2,500 connection cap filled, and 35% of students (about 700) could not log in at all after 8 retries.
- **The NAT side effect is real.** With a naive per-IP limit of 50 anonymous connections and every student behind one address, a quarter of logins failed and the rest took up to 26 s. That is what a lab behind NAT would see. Our default per-IP cap (1,200) is loose on purpose; it stops a single host from taking all the anonymous slots without locking out a lab, and limits after login are per token.
- The cost of the defence: a legitimate client that stalls for 15 s inside a frame is cut too. It reconnects and resumes; nothing acknowledged is lost.

---

## 7. Analytical capacity model and comparison with measurements

The model is `experiments/capacity.py` (output in `results/capacity.txt`). Inputs we measured, not assumed: server CPU per message 0.36 ms (E1, V3 at 2,000: 9.3 to 9.7 CPU-seconds for about 26,000 messages); commit time 0.44 ms on the VM disk and 5.8 ms with the +5 ms emulation (`commit_ms` in metrics.csv); SYN retransmission times from the trace in 6.2.

### 7.1 Queue sizing for the login burst

Arrival rate λ = N/T: 33/s over 60 s, 200/s over 10 s, 2,000/s over 1 s. A connection sits in the SYN queue for one RTT and in the accept queue until `accept()`.

| burst | SYN queue (RTT 0.02 ms loopback) | SYN queue (RTT 120 ms mobile) | accept queue if accept() stalls 100 ms | measured |
|---|---|---|---|---|
| 60 s | 0.0007 | 4 | 3 | no overflow at backlog 16 |
| 10 s | 0.004 | 24 | 20 | no overflow at backlog 16 |
| 1 s | 0.04 | 240 | 200 | V3: ~109 overflows at backlog 16, none at 1024; V1: overflows even at 1024 |

The model is right that the SYN queue is never the problem (`tcp_max_syn_backlog` 1024 > 240 even for mobile RTTs). For the accept queue the model is only as good as the guess of how long `accept()` can stall. For V3 the stall is short, so backlog 1024 is ample. For V1 at 2,000/s the stall was long enough to overflow 1,024 entries, because accept competes with thousands of starting threads. That is where the simple model breaks: the service time of the accept loop is not a constant but grows with the number of connections already open.

### 7.2 Little's Law

`experiments/littles_law.py` takes λ = committed operations per second, W = mean client-measured time of LOGIN/SAVE/SUBMIT, and compares λW with the mean of the server's `inflight` gauge (requests waiting for or inside a commit), sampled once per second:

| run | λ (ops/s) | W | predicted L = λW | observed L |
|---|---|---|---|---|
| E1 V3, 2,000 clients | 257 | 1.47 ms | 0.38 | 0.19 |
| E1 V1, 4,000 clients | 524 | 107 ms | 56.0 | 50.9 |
| E3 group, disk +5 ms | 200 | 9.6 ms | 1.92 | 1.90 |
| E3 group 20 ms, VM disk | 200 | 14.8 ms | 2.96 | 2.77 |
| E3 each, disk +5 ms | 154 | 2,713 ms | 417 | 419 |

Little's Law holds within a few percent whenever the server-side part dominates W. At low load (first row) the client-measured W includes about 0.7 ms of client event loop and loopback time that the server's `inflight` gauge does not see, so observed L is half the prediction. This is a measurement-boundary effect, not a failure of the law.

### 7.3 Server as a queue

Model: M/M/1 with μ = 1/0.36 ms = 2,778 messages/s for the CPU (one event loop thread), assumptions Poisson arrivals and exponential service.

| E1 load | λ (msg/s) | ρ | predicted CPU | measured CPU (V3) | predicted W | measured SAVE mean |
|---|---|---|---|---|---|---|
| 500 clients | 150 | 0.05 | 5% | 7.9% | 0.38 ms | 1.40 ms |
| 1,000 | 300 | 0.11 | 11% | 13.6% | 0.40 ms | 1.32 ms |
| 2,000 | 600 | 0.22 | 22% | 24.2% | 0.46 ms | 1.32 ms |
| 4,000 | 1,200 | 0.43 | 43% | 42.0% | 0.63 ms | 1.94 ms |

The utilisation part of the model is good (within 3 percentage points). The latency part is off by a roughly constant 0.9 ms: client-measured latency includes the commit (0.44 ms), the client's own Python event loop and two loopback crossings, none of which is server queueing. The growth of latency with load is the part M/M/1 is meant to capture, and it is small in both model and measurement until 4,000 clients, where tail latency grows faster than M/M/1 predicts because arrivals are not Poisson: heartbeats and saves of clients that logged in at the same moment stay synchronised.

For the deadline spike on the slow disk with per-save commit, ρ = 400/175 > 1 and M/M/1 does not apply. A fluid model does: a submit sent at time t (0 ≤ t ≤ 5 s) completes at λt/μ, so it waits t(λ/μ − 1). With μ = 1/5.73 ms = 175/s and λ = 400/s that gives a mean wait of 3.2 s and a maximum of 6.4 s; adding the 67 saves/s that compete for the same writer gives 4.2 s and 8.4 s. Measured: mean 3.7 s, max 7.1 s, which sits between the two, because only some clients had a save due during the spike.

### 7.4 TIME_WAIT estimate

TIME_WAIT count = connection rate × 60 s. One client IP talking to one server ip:port has 28,232 ephemeral ports, so it can sustain at most 28,232 / 60 = 471 new connections per second before `connect()` fails with EADDRNOTAVAIL (unless `tcp_tw_reuse` lets it reuse a TIME_WAIT port). For a NAT-ed lab of 1,000 students using one connection per request at 1.5 requests/s that is 1,500/s, three times the limit. With persistent connections it is one connection per student plus reconnects. E4 measured 719 connections/s for 40 s; the model predicts 28,800 client TIME_WAIT sockets (over the port limit), the kernel showed 12,700 because `tcp_tw_reuse=2` recycled ports on loopback; with the server closing first the server-side count (11,090) and the 60 s drain matched the model's lifetime exactly.

### 7.5 Connection setup under SYN loss

With SYN loss probability p and retransmission times t_k, the expected setup delay given success is Σ(1−p)p^k t_k / Σ(1−p)p^k.

| p | classic 1, 3, 7, 15 s schedule | measured schedule on 6.18 (1, 2, 3, 4, 5, 7, 11, 19, 35 s) |
|---|---|---|
| 0.1% | 1 ms | 1 ms |
| 2% (mobile profile) | 21 ms | 20 ms |
| 20% | 331 ms | 250 ms |

At the 2% loss of the mobile profile the average cost is small, but 2% of mobile students will see a 1 s setup delay and 0.04% a 2 s delay. The login deadline of 10 s leaves room for eight SYN retransmissions' worth of delay on the new kernel.

### 7.6 Dead-peer detection

Worst case keep-alive: idle + interval × probes = 60 + 10 × 3 = 90 s. Worst case heartbeat: 45 s after the last message (up to 60 s after the last successful heartbeat). The scaled measurements in 6.4 matched the formulas within 0.2 s, the 0.2 s being our 0.25 s polling interval.

---

## 8. Security hardening and its side effects

**Slow clients (loopback, E7).** A flood of 1,500 slow connections locked 35% of students out when timeouts were off, and none when they were on (Section 6.7). Two defences do the work: the login deadline (10 s to send a complete LOGIN) and the started-frame deadline (15 s to finish a frame). In the `defended` runs all ~400 slow connections were cut, each counted as a server timeout, while 1,600 normal students logged in with p95 under 3 ms. The side effect is that a student whose link stalls for 15 s in the middle of a message is also cut. They reconnect and RESUME, losing nothing, because nothing un-ACKed was ever counted as saved.

**Per-IP limits and NAT.** A naive per-IP limit of 50 anonymous connections, applied with all students behind one address, made 24.6% of logins fail outright after 8 retries and pushed the login p95 to 17 s. A whole lab would be locked out. Our limits apply per IP only before login (1,200, enough for a lab) and per token after login, so the lab is treated like 1,000 separate students.

**SYN flood (Mininet only, `labnet/run_lab.py E7`).** [Fill in from your lab run: legitimate connect success and setup time with syncookies 0 and 1, `TcpExtSyncookiesSent`, `ListenDrops`.] The expected result is that with syncookies off the SYN queue fills and legitimate SYNs are dropped (setup delays of 1, 2, 3 s and failures), and with syncookies on legitimate clients connect normally while `SyncookiesSent` counts the flood. The side effect of cookies is that the server forgets TCP options it could not encode in the cookie when it is under flood (window scaling and SACK are kept via timestamps on Linux, but only if timestamps are on).

**Isolation.** Attack-style tests (SYN flood) are only in `labnet/run_lab.py`, which builds a Mininet network with no NAT and no default route. The load generator refuses any non-private, non-loopback target. Slow-client tests ran on loopback inside our own VM.

---

## 9. Trade-offs and recommended configuration

| Decision | Recommended | What we gave up | Evidence |
|---|---|---|---|
| Concurrency model | V3 asyncio | Harder to debug than one thread per student; a blocking call in a handler would stall everyone | E1: flat to 4,000 clients, 43 MB and 24% CPU at 2,000; V1 p99 685 ms at 4,000; V2 30 s logins at 2,000 |
| Flush | Group commit without wait, `synchronous=FULL` | 8 ms more latency per save on a 5 ms disk | E3: per-save commit 3.7 s mean and 12.4 s spike; group commit 9.8 ms and 5.0 s |
| Backlog | 1024 (somaxconn ≥ 1024) | A little kernel memory | E2: 109 overflows and 1 s setup delays at backlog 16 in a 1 s burst; none at 1024 for V3 |
| Who closes | Client after final ACK; server RSTs dead peers | Clients carry one TIME_WAIT each | 0 server-side TIME_WAIT in every run |
| Connection reuse | One persistent connection per student | Server holds 2,000 sockets | E4 |
| Heartbeat / dead after | 15 s / 45 s | About 50 bit/s per student; a mobile user silent for 45 s is dropped (and resumes) | Item 4 |
| Keep-alive | 60 s, 3 × 10 s | Little; backstop only | Item 4 |
| Login / frame deadline | 10 s / 15 s | A very slow link can be cut and must resume | E7, 7.5 |
| Limits | 2,500 total, 1,500 anonymous, 1,200 anonymous per IP, per token 5/s burst 20 | A single NAT address can still open 1,200 anonymous sockets | E7 naive per-IP 50: 24.6% login failures |
| SYN cookies | On | TCP options under flood | Mininet E7 |
| TCP_NODELAY | On, and one send() per frame | Slightly more small packets | Item 5: 43 ms vs 1.5 ms |

What each stakeholder gets:

- **Exam cell:** zero lost or duplicated answers in 15 crash and disconnect runs, a clock stored on disk, and all 2,000 submissions acknowledged within the 5 s spike as long as group commit is on.
- **Students:** login p95 about 3 ms on loopback (target 2 s), automatic resume after a drop, and limits that do not punish a lab behind NAT.
- **IT security:** slow clients are cut in 10 to 15 s, anonymous connections are capped, SYN cookies stay on. They should accept that the per-IP cap is deliberately loose.
- **Network admins:** one persistent connection per student, messages under 100 bytes except the paper (20 KB), heartbeats about 50 bit/s per student. The whole exam's steady traffic is well under 1 Mbit/s plus the paper download (5.3 Mbit/s if everyone downloads in the same minute).
- **Management:** one modest VM is enough: at 2,000 students V3 used a quarter of one core, 43 MB of RAM and about 2,000 file descriptors, at three times the real message rate.
- **Helpdesk:** four error codes, each with a meaning and a retry hint; a per-second CSV with connection counts, timeouts, rejections and latency percentiles.

---

## 10. Ethical considerations, limitations and lessons learned

Ethics. The SYN-flood and other attack-style tests only run inside the isolated Mininet lab, and the load generator refuses public addresses. Each member signs the undertaking (D6) not to run these tools on university or production networks.

Limitations.

- Most experiments ran on loopback on one 4-vCPU VM. There was no propagation delay or loss, and the load generator shared the CPU with the server. Latency numbers are therefore far below what students would see; failure points and queue counters are the transferable results.
- Some runs overlapped: E5 and the slow-client half of E7 ran at the same time as E1 on a different port, so the machine-wide `ss -s` snapshots in those runs include both experiments. Per-port TCP state counts and per-process metrics are not affected.
- The VM disk acknowledges fsync in 0.08 ms, far faster than real hardware. E3 emulates a 5 ms disk with a sleep in the writer thread, which models the latency but not the I/O contention.
- The load is compressed in E1 (three times the real message rate) to fit repetitions into the time available.
- E6, the SYN-flood half of E7 and E8 need Mininet and netem, which our test VM did not have. They are scripted in `labnet/run_lab.py`. [Add the results of your lab run here and in 6.4 and Section 8.]

Lessons learned.

1. The two classic pieces of advice we were given turned out to be wrong on our kernel: lowering `tcp_fin_timeout` did not shorten TIME_WAIT at all, and SYN retries are no longer 1, 3, 7 s on Linux 6.x. Measuring was faster than arguing.
2. Group commit is the single biggest performance decision. It turns the durability rule from a throughput cap into a few milliseconds of latency.
3. A thread pool is a bad fit for long-lived connections. We expected it to degrade gracefully; it degraded exactly at the pool size, and half the students waited half a minute.
4. Most of the robustness comes from the protocol (seq numbers, RESUME, ACK-after-commit), not from TCP. TCP's reliability ends at the socket buffer; ours ends at the disk.

---

## 11. References and declaration of tools and AI assistance

1. RFC 9293, Transmission Control Protocol (TCP), 2022.
2. RFC 1122, Requirements for Internet Hosts: Communication Layers, 1989 (section 4.2.3.6 keep-alives, 4.2.3.4 Nagle).
3. RFC 6298, Computing TCP's Retransmission Timer, 2011.
4. RFC 5681, TCP Congestion Control, 2009.
5. RFC 4987, TCP SYN Flooding Attacks and Common Mitigations, 2007.
6. RFC 896, Congestion Control in IP/TCP Internetworks (Nagle), 1984.
7. Linux kernel documentation, ip-sysctl.rst (tcp_max_syn_backlog, somaxconn, tcp_syn_linear_timeouts, tcp_tw_reuse, tcp_fin_timeout, tcp_keepalive_*).
8. SQLite documentation: Write-Ahead Logging; PRAGMA synchronous.
9. J. D. C. Little, "A Proof for the Queuing Formula L = λW", Operations Research 9(3), 1961.
10. R. Jain, D. Chiu, W. Hawe, "A Quantitative Measure of Fairness and Discrimination for Resource Allocation in Shared Computer Systems", DEC TR-301, 1984.

Tools: Python 3.13 standard library, SQLite, iproute2 (`ss`, `nstat`), tcpdump, iptables, Mininet (lab runs).

AI declaration. Claude (Anthropic) generated the design draft, the load generator, the lab and experiment scripts, the analysis scripts, the tests, the server implementation in `server/`, and a first draft of this report. [Each member: state what you reviewed, changed, re-ran and verified yourselves.]
