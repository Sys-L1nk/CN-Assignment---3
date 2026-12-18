"""F9: counters, latency percentiles and a once-per-second CSV for graphs."""
import csv
import logging
import os
import resource
import threading
import time

OPS = ("LOGIN", "RESUME", "GET_PAPER", "SAVE", "HEARTBEAT", "SUBMIT")
COUNTERS = ("accepted", "rejected", "closed", "timeouts", "busy", "rate_limited",
            "bad", "auth_fail", "late", "takeovers", "commits", "committed_ops")

log = logging.getLogger("exam")


def pct(v, p):
    if not v:
        return ""
    v = sorted(v)
    return round(v[min(len(v) - 1, int(p * len(v)))] * 1000, 3)


class Metrics:
    def __init__(self, path=None, interval=1.0, gauges=lambda: {}):
        self.lock = threading.Lock()
        self.total = dict.fromkeys(COUNTERS, 0)
        self._reset()
        self.gauges = gauges
        self.path, self.interval = path, interval

    def start(self):
        if self.path:
            threading.Thread(target=self._writer, name="metrics", daemon=True).start()

    def _reset(self):
        self.count = dict.fromkeys(COUNTERS, 0)
        self.lat = {op: [] for op in OPS}
        self.commit_s = []
        self.batch = []

    def inc(self, name, n=1):
        with self.lock:
            self.count[name] += n
            self.total[name] += n

    def latency(self, op, seconds):
        with self.lock:
            if op in self.lat:
                self.lat[op].append(seconds)

    def commit(self, seconds, size):
        with self.lock:
            self.count["commits"] += 1
            self.total["commits"] += 1
            self.count["committed_ops"] += size
            self.total["committed_ops"] += size
            self.commit_s.append(seconds)
            self.batch.append(size)

    def _writer(self):
        cols = (["time", "fds", "rss_mb", "cpu_s", "threads"] + list(COUNTERS)
                + ["commit_ms_mean", "batch_mean"]
                + [f"{op}_{k}" for op in OPS for k in ("n", "p50_ms", "p95_ms", "p99_ms")])
        new = not os.path.exists(self.path)
        with open(self.path, "a", newline="") as f:
            w = csv.writer(f)
            g = self.gauges()
            if new:
                w.writerow(cols + list(g))
            while True:
                time.sleep(self.interval)
                with self.lock:
                    count, lat, cs, bt = self.count, self.lat, self.commit_s, self.batch
                    self._reset()
                ru = resource.getrusage(resource.RUSAGE_SELF)
                row = [round(time.time(), 3), len(os.listdir("/proc/self/fd")),
                       round(ru.ru_maxrss / 1024, 1), round(ru.ru_utime + ru.ru_stime, 2),
                       threading.active_count()]
                row += [count[c] for c in COUNTERS]
                row += [round(1000 * sum(cs) / len(cs), 3) if cs else "",
                        round(sum(bt) / len(bt), 1) if bt else ""]
                for op in OPS:
                    v = lat[op]
                    row += [len(v), pct(v, .5), pct(v, .95), pct(v, .99)]
                row += list(self.gauges().values())
                w.writerow(row)
                f.flush()
