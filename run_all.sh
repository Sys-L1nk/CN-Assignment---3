#!/usr/bin/env bash
# Reproduces every loopback result in REPORT.md. Run as root (the demos use
# iptables and sysctl) on an isolated VM, from the project root. ~3 hours.
# Mininet experiments (E6, E7 SYN flood, E8): sudo python3 labnet/run_lab.py E6|E7|E8
set -euo pipefail
ulimit -n 65535 || true
mkdir -p results/transport
python3 experiments/capacity.py | tee results/capacity.txt
for S in server.server_async server.server_threaded; do
  SERVER=$S python3 -m unittest tests.test_server -v
done
python3 experiments/plan.py E1 E2 E3 E4 E5 E7
for e in E1 E2 E3 E4 E5 E7; do python3 experiments/summarize.py results/$e > /dev/null; done

# transport-layer demos (each prints its evidence)
python3 -m server.server_async --port 9200 --db /tmp/nagle.db --rate 1000 --burst 1000 & pid=$!
sleep 1
for nag in "" "--nagle"; do
  python3 experiments/nagle_demo.py --port 9200 --split $nag --student "s$nag"
  python3 experiments/nagle_demo.py --port 9200 $nag --student "w$nag"
done | tee results/transport/nagle_demo.txt
kill $pid; rm -f /tmp/nagle.db*
python3 experiments/deadpeer_demo.py | tee results/transport/deadpeer.txt
python3 experiments/timewait_demo.py 10 | tee results/transport/timewait_fin_timeout.txt
python3 experiments/syn_demo.py | tee results/transport/syn_retrans.txt
