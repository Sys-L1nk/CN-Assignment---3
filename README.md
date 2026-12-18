# Online-exam server project

A TCP exam server for 2,000 students (three concurrency models), a load
generator that behaves like the students, and the experiments that study
what TCP does under each exam-day situation.

Start with EXPLAINED.md (plain-language walkthrough), then REPORT.md.

## Requirements

Linux, Python 3.10+ (tested on 3.13), iproute2 (`ss`, `nstat`), tcpdump,
iptables for the demos. Mininet + hping3 for `labnet/run_lab.py`. No pip
packages are needed.

## Run the server

```
python3 -m server.server_async    --port 9000 --db results/exam.db --metrics results/metrics.csv   # V3 (recommended)
python3 -m server.server_threaded --port 9000 --db results/exam.db                                  # V1
python3 -m server.server_threaded --port 9000 --db results/exam.db --pool 200                       # V2
```

`--help` lists every knob (backlog, flush policy, timeouts, limits, buffer
sizes, TCP_NODELAY). Delete the .db file to start a new exam; the exam end
time is stored in it so that a restart keeps the clock.

## Tests

```
SERVER=server.server_async    python3 -m unittest tests.test_server -v
SERVER=server.server_threaded python3 -m unittest tests.test_server -v
```

16 tests: framing (byte-by-byte, two frames in one write, oversize, bad JSON),
idempotent SAVE and SUBMIT, kill -9 durability, token and timer surviving a
restart, takeover on RESUME, auth, rate limit, slow-client cut.

## Experiments

| ID | How | Where |
|---|---|---|
|E1|`python3 experiments/plan.py E1`: V1, V2, V3 at 100 to 4,000 clients|loopback|
|E2|`plan.py E2`: 2,000 logins over 1, 10, 60 s; backlog 1024 vs 16|loopback|
|E3|`plan.py E3`: 2,000 submits in 5 s; per-save vs group commit; disk 0 / +5 ms; Nagle|loopback|
|E4|`plan.py E4`: persistent vs per-request, client closes vs server closes|loopback|
|E5|`plan.py E5`: 5% disconnects; kill -9 at 45 s and restart|loopback|
|E6|`sudo python3 labnet/run_lab.py E6`|Mininet|
|E7|`plan.py E7` (slow clients, NAT limits); `labnet/run_lab.py E7` (SYN flood)|loopback + Mininet|
|E8|`labnet/run_lab.py E8` (paper download, buffers, cubic vs bbr); Nagle in `experiments/nagle_demo.py`|Mininet + loopback|

Each run keeps its evidence in `results/<exp>/<config>/s<seed>_*`. Then
`python3 experiments/summarize.py results/E1 [columns]` prints a mean ± 95% CI
table and writes `summary.md` / `summary.csv`. `run_all.sh` does all of it.

After E5, "lost" and "unverified" must be 0.

SYN-flood tests run only inside the Mininet lab (no route to any real
network). Do not point hping3 or the load generator at anything else.

## AI declaration (include in report)

Claude (Anthropic) generated the design draft, load generator, lab scripts,
analysis scripts, tests, run script, and the server implementation in
`server/`. [Each member: describe what you reviewed, changed and tested.]
