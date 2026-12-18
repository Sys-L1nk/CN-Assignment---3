"""F8: connection, rate and NAT-aware limits.

Before login a connection is anonymous, so the only key is the source IP. A
whole lab can sit behind one NAT address, so the per-IP cap is loose (1,200)
and the real protection is the short login deadline plus the total cap on
unauthenticated connections. After login every limit is per session token,
which is the same for a student behind NAT or not.
"""
import threading
import time


class TokenBucket:
    def __init__(self, rate, burst):
        self.rate, self.burst = rate, burst
        self.tokens, self.t = float(burst), time.monotonic()

    def take(self):
        """Returns 0 if allowed, otherwise seconds until a token is available."""
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.t) * self.rate)
        self.t = now
        if self.tokens >= 1:
            self.tokens -= 1
            return 0.0
        return (1 - self.tokens) / self.rate


class Limits:
    def __init__(self, max_conns=2500, unauth_total=1500, unauth_per_ip=1200,
                 rate=5.0, burst=20, max_inflight=4000):
        self.max_conns, self.unauth_total = max_conns, unauth_total
        self.unauth_per_ip, self.rate, self.burst = unauth_per_ip, rate, burst
        self.max_inflight = max_inflight
        self.lock = threading.Lock()
        self.conns = 0
        self.unauth = 0
        self.unauth_by_ip = {}
        self.inflight = 0
        self.buckets = {}   # token -> TokenBucket
        self.owner = {}     # token -> connection object holding it (one live connection per token)

    def open(self, ip):
        """Called at accept. Returns None if accepted, else an error reason."""
        with self.lock:
            if self.conns >= self.max_conns:
                return "max_conns"
            if self.unauth >= self.unauth_total:
                return "unauth_total"
            if self.unauth_by_ip.get(ip, 0) >= self.unauth_per_ip:
                return "unauth_per_ip"
            self.conns += 1
            self.unauth += 1
            self.unauth_by_ip[ip] = self.unauth_by_ip.get(ip, 0) + 1
            return None

    def _drop_unauth(self, ip):
        self.unauth -= 1
        n = self.unauth_by_ip[ip] - 1
        if n:
            self.unauth_by_ip[ip] = n
        else:
            del self.unauth_by_ip[ip]

    def authenticated(self, ip, token, conn):
        """Moves a connection from the per-IP pool to the per-token pool.
        Returns the previous connection for this token (the caller closes it)."""
        with self.lock:
            if conn.gone:   # closed while its LOGIN was being committed
                return None
            if conn.authed is None:
                self._drop_unauth(ip)
            old = self.owner.get(token)
            self.owner[token] = conn
            conn.authed = token
            self.buckets.setdefault(token, TokenBucket(self.rate, self.burst))
            return old if old is not conn else None

    def close(self, ip, conn):
        with self.lock:
            token = conn.authed
            conn.gone = True
            self.conns -= 1
            if token is None:
                self._drop_unauth(ip)
            elif self.owner.get(token) is conn:
                del self.owner[token]

    def allow(self, token):
        """Per-session rate limit. 0 = allowed, else retry-after seconds."""
        with self.lock:
            return self.buckets[token].take()

    def begin(self):
        with self.lock:
            if self.inflight >= self.max_inflight:
                return False
            self.inflight += 1
            return True

    def end(self):
        with self.lock:
            self.inflight -= 1

    def snapshot(self):
        with self.lock:
            return {"conns": self.conns, "unauth": self.unauth, "inflight": self.inflight,
                    "max_unauth_one_ip": max(self.unauth_by_ip.values(), default=0)}
