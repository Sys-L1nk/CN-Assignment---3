# What we are building, and how the code works

This is the plain-language walkthrough of the project. Read it before the viva. The formal write-up is in REPORT.md.

## The idea in one paragraph

The university wants to run a timed online exam for 2,000 students at once. Every student's browser or app keeps a TCP connection open to one exam server. Through that connection the student logs in, downloads the paper, saves answers every 30 seconds, sends a heartbeat, and finally presses Submit. The assignment is to build that server, build a fake "2,000 students" client to hammer it, and then use the load to study what TCP itself does: queues filling up during the login burst, TIME_WAIT sockets, Nagle's algorithm, keep-alive, SYN floods and so on. The server is the test subject. The real topic is the transport layer.

## The one rule that drives the design

An answer that the server has acknowledged must never be lost, even if the server is killed with `kill -9` a millisecond later. Everything else (speed, fairness, limits) is negotiable. That rule decides three things:

1. The server writes the answer to disk and waits for the disk to confirm (fsync) before it sends the ACK.
2. A client that never got its ACK sends the same request again with the same sequence number, so the server must recognise a repeat and not store it twice.
3. After a crash or a dropped connection, the client asks "what do you already have?" (RESUME) and resends anything missing.

## What travels over the wire

TCP is a byte stream. It does not keep message boundaries, so one `recv()` can return half a message or two messages glued together. We put a 4-byte length in front of every JSON message:

```
[ 00 00 00 2A ][ {"type":"SAVE","seq":7,"qid":"3","answer":"B"} ]
   length = 42        42 bytes of JSON
```

The reader always reads exactly 4 bytes, then exactly that many more. `recv_exact()` in `server_threaded.py` loops until it has them. The asyncio server uses `readexactly()`, which does the same loop for us. Frames bigger than 16 KiB from a client are refused, so nobody can make the server allocate a gigabyte.

Message types: LOGIN, RESUME, GET_PAPER, SAVE, HEARTBEAT, SUBMIT. Every reply is either `ACK` (with the same `seq` and the server's `remaining_ms`, because the server clock is the official one) or `ERR` with a code: BUSY (try again after `retry_after_ms`), AUTH, LATE or BAD.

## The files and what each one does

| File | Job |
|---|---|
| `server/protocol.py` | Framing, encode and decode, the ACK and ERR shapes, the fake question paper |
| `server/store.py` | SQLite database in WAL mode with `synchronous=FULL`. Three tables: students, answers, meta (exam end time) |
| `server/committer.py` | One writer thread. Takes saves from a queue, writes a batch in one transaction, waits for the commit, then lets each ACK go out |
| `server/session.py` | Tokens, the "what is saved" cache, idempotency checks, the exam clock |
| `server/limits.py` | Connection caps, per-IP cap before login, per-token rate limit after login, one live connection per student |
| `server/metrics.py` | Counters and latency percentiles written to a CSV once a second |
| `server/app.py` | The request logic. Both servers call `handle()` for every message, so the logic is written once |
| `server/server_async.py` | V3: asyncio, one thread handles all 2,000 sockets |
| `server/server_threaded.py` | V1: one thread per connection. With `--pool N` it is V2, a fixed pool of N threads |
| `loadgen/loadgen.py` | The 2,000 fake students: arrival burst, auto-save, heartbeats, random disconnects, slow clients, deadline spike, and a final check that nothing was lost |
| `experiments/` | `plan.py` defines every experiment, `runner.py` runs one and keeps the evidence, `summarize.py` makes the tables, plus three small demos |
| `labnet/run_lab.py` | The Mininet experiments that need delay, loss and an attacker host (E6, E7 SYN flood, E8) |

## How a SAVE moves through the server

1. The bytes arrive and the framing code reads one complete message.
2. `app.handle()` checks the student is logged in and under the rate limit (5 messages a second, burst of 20).
3. If the `seq` is not newer than what is already stored for that question, it is a retry or an old message. The server sends ACK straight away and writes nothing. This is idempotency (F4).
4. Otherwise the save goes into the committer queue. If the queue is full the student gets `ERR BUSY` with a retry time, never a silent drop.
5. The writer thread grabs everything waiting in the queue (up to 100), runs one transaction and one fsync for all of them, then updates the in-memory cache.
6. Only now is the ACK sent. If the server dies before this point, the client never got an ACK and will resend after it reconnects.

The batching in step 5 is "group commit". While one fsync is running, new saves pile up in the queue, and the next fsync covers all of them. Under a quiet load each save gets its own commit and waits almost nothing. Under the deadline spike hundreds share one commit. We first tried waiting 20 ms for a batch to fill. The experiments showed that this only added latency, so the default is now "no wait, take what is there".

## Sessions, resume and the takeover rule

At LOGIN the server creates a random token (`secrets.token_urlsafe`) and saves it in the database before replying, so it still works after a restart. If a student's Wi-Fi drops, the app opens a new connection and sends RESUME with the token. The server replies with `{qid: seq}` for every saved answer, and the client resends anything newer. If the old connection is still half-open on the server, the new one takes over and the old one is closed. That way each student only ever holds one connection.

The exam end time is also stored in the database the first time the server starts. A crash does not restart the clock.

## Protecting the server

- Too many connections: a hard cap (2,500). Extra connections get `ERR BUSY` and are closed.
- People who connect and never log in: they must log in within 10 seconds, and there is a cap on unauthenticated connections (1,500 total).
- Slow-loris clients that start a message and trickle one byte every few seconds: once a frame has started it must finish within 15 seconds.
- NAT: a whole lab can share one public IP. A per-IP limit of, say, 50 would lock the lab out (E7 shows this). So the per-IP limit is only for anonymous connections and is set at 1,200. After login, limits are per token, which do not care about NAT.
- Dead peers: if the app sends nothing for 45 seconds (three missed heartbeats) the server drops it. TCP keep-alive (60 s idle, then 3 probes 10 s apart) is the backstop.
- When the server drops a dead or abusive client it sends a reset instead of a normal close, so it does not collect TIME_WAIT sockets. In normal operation the client closes first, so TIME_WAIT lands on the 2,000 clients (one each) instead of 2,000 on the server.

## Three concurrency models, and why asyncio wins

- V1, a thread per connection, is the simplest to write. Each thread blocks on `recv()`. It works at 2,000, but each thread costs a stack and the OS has to schedule them all.
- V2, a fixed pool, caps the threads. But exam connections are long-lived, so a worker is stuck with one student for the whole exam. With a pool of 1,000 and 2,000 students, half the students just wait in the pool queue. That is the failure E1 shows.
- V3, asyncio, uses one thread and the kernel's epoll to watch every socket. An idle connection costs a few kilobytes instead of a thread. This is the recommended model.

The disk work is the same in all three: one writer thread with group commit.

## What we measured and how

`experiments/plan.py` runs each configuration with seeds 1 to 5. For every run `runner.py` keeps the client log, the server's per-second metrics, the kernel TCP counter deltas (the same counters `nstat` shows), a TCP state count every half second, and an `ss` snapshot. `summarize.py` turns those into mean ± 95% confidence interval tables. The numbers are in REPORT.md.

Some experiments need network emulation (delay, loss, bandwidth limits) and an attacker host. This cloud machine had no netem and no Mininet, so E6, the SYN-flood part of E7 and E8 are scripted in `labnet/run_lab.py` for you to run on your own Ubuntu VM. Everything else was run here on loopback.

## Things you will probably be asked in the viva

- Why length-prefix and not newline? JSON answers may contain newlines, and a length lets the reader know exactly how much to wait for.
- Why fsync before ACK? Because an ACK is a promise. Without the fsync a power cut loses answers the student was told were saved.
- Why does a repeated SAVE not create a duplicate? Each (student, question) row stores the highest `seq`. The SQL upsert only replaces it when the new `seq` is bigger.
- Who closes the connection? The client, after its last ACK. TIME_WAIT then sits on the client, which only makes one connection. The server only closes dead or abusive peers, and it uses a reset for those.
- Does lowering `tcp_fin_timeout` shorten TIME_WAIT? No. We set it to 10 and the TIME_WAIT sockets still lasted 60 to 65 seconds. `tcp_fin_timeout` controls FIN_WAIT_2, not TIME_WAIT, which is fixed at 60 s in Linux.
- What delays does a lost SYN cause? On this kernel (6.18, `tcp_syn_linear_timeouts=4`) the retries came at 1, 2, 3, 4, 5, 7, 11, 19 and 35 seconds. Older kernels double every time: 1, 3, 7, 15 s.
- Why TCP_NODELAY? If a client writes the header and the body in two `send()` calls, Nagle holds the body until the header is ACKed, and the server delays that ACK by about 40 ms. We measured 43 ms per SAVE with Nagle on and 1.5 ms with it off.

## AI declaration

The statement requires every piece of AI-generated code to be declared, and the core server logic is supposed to be written by the group. Claude wrote the code in this repository, the server included. Declare it in the report (section 11 has a draft), go through every file until you can explain it line by line, and check with your instructor whether AI-written server code is acceptable under the course rules.
