# Online-Exam Server: design and proposal draft (D1)

## Problem
2,000 students over TCP: login burst, auto-save every 30 s, heartbeats, reconnects,
a submit spike at the deadline, and hostile or accidental overload.
The hard rule: **an acknowledged answer is never lost.**

## Stakeholder matrix (in priority order)
| Priority | Stakeholder | Requirement | Conflicts with | Resolution | Measured by |
|---|---|---|---|---|---|
|1|Exam cell|No lost acked answers, server clock|Latency (fsync)|Group commit|Lost count after kill -9|
|2|Students|Fast login, resume|Timeouts, IP limits|Per-token limits, RESUME|p95 login, failure %|
|3|IT security|Survive SYN flood, slow clients|NAT users|SYN cookies, login deadline|Legit success under attack|
|4|Network admins|Uplink not saturated|Large buffers|Cap buffers, small messages|Uplink Mbit/s|
|5|Management|One modest server|Spare capacity|Event loop|CPU, RSS, fds|
|6|Helpdesk|Clear failures|Complex tuning|Named error codes, few knobs|Error counters|

## Architecture
```mermaid
flowchart LR
  C[Clients] -->|length-prefixed JSON over TCP| A[Acceptor / event loop or threads]
  A --> L[limits] --> S[session]
  S --> Q[write queue] --> W[writer thread, group commit] --> D[(SQLite WAL)]
  W -->|ACK after commit| A
  A --> M[metrics]
```

## Protocol
Frame = 4-byte big-endian length N, then N bytes of UTF-8 JSON.
Client frames: N <= 16 KiB. Server frames: N <= 1 MiB.
Every request has `type` and `seq` (increasing per student). The reply echoes `seq`.

| Request | Fields | ACK fields |
|---|---|---|
|LOGIN|student_id, password|token, remaining_ms|
|RESUME|token|remaining_ms, saved {qid: seq}, submitted|
|GET_PAPER|none|questions, remaining_ms|
|SAVE|qid, answer|remaining_ms|
|HEARTBEAT|none|remaining_ms|
|SUBMIT|none|remaining_ms|

Errors: `{"type":"ERR","seq":n,"code":"BUSY|AUTH|LATE|BAD","retry_after_ms":n}`.
A retry reuses the same seq. The server applies a SAVE only if seq is greater than
the stored seq for (student, qid), and ACKs duplicates again. A second SUBMIT returns
the same result. After RESUME the client resends anything not listed in `saved`.

## Starting values (to be confirmed by experiments)
| Decision | Value | Reason |
|---|---|---|
|Model|asyncio (V3); threads (V1) as baseline|Idle connections are cheap in V3|
|Flush|Group commit: whatever queued during the previous commit, max 100 ops, no extra wait; synchronous=FULL|Survives power loss, shares fsync cost; E3 showed a 20 ms wait only adds latency|
|listen backlog / somaxconn|1024 / 4096|Absorbs about 5 s of a 200/s burst|
|Heartbeat / dead after|15 s / 45 s|Tolerates two lost heartbeats|
|Keep-alive idle, interval, probes|60, 10, 3|About 90 s backstop|
|Login deadline / read deadline for a started frame|10 s / 15 s|Stops slow clients; 10 s covers a mobile client that needs a few SYN and data retransmissions|
|Max connections|2,500|2,000 students plus reconnect headroom|
|Unauthenticated connections per IP|1,200|A lab NAT can hold 1,000 students|
|Unauthenticated connections total|1,500|Flood protection that reserves room for logged-in users|
|After login|1 live connection per token, 5 msg/s, burst 20|NAT independent|
|Overload|ERR BUSY with retry_after; never drop a queued SAVE silently|Predictable|
|Client retry|Backoff 0.5 s x 2^n, cap 8 s, full jitter|Spreads reconnect storms|
|Who closes|Client closes after the SUBMIT ACK; server closes only dead or abusive peers|TIME_WAIT lands on clients|

## Test plan
E1-E8 as in the statement, 5 seeds each, mean and 95% CI. Keep CSV, ss, nstat and pcap files.

## Risks
| Risk | Mitigation |
|---|---|
|Load generator is the bottleneck|Watch its CPU; split across hosts|
|VM disk fsync is unrealistic|Report measured fsync time and hardware|
|fd limit|ulimit -n 65535 on both sides|
|Netem differs from real Wi-Fi/mobile|State as a limitation|

## Work split
TODO: names. Suggested: (A) servers, (B) store/session/limits, (C) lab, load tests, analysis.
