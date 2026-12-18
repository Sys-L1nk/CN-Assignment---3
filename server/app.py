"""Request handling shared by every concurrency model (V1, V2, V3).

The servers only move bytes; this module decides what each request does.
handle() either returns a reply at once, or returns None and later calls
done(reply) from the writer thread once the change is on disk.
"""
import argparse
import logging
import socket

from . import protocol as P
from .committer import Busy, Committer
from .limits import Limits
from .metrics import Metrics
from .session import Sessions
from .store import Store

log = logging.getLogger("exam")
MAX_ANSWER = 4096


def build_parser(description):
    p = argparse.ArgumentParser(description=description)
    a = p.add_argument
    a("--host", default="0.0.0.0")
    a("--port", type=int, default=9000)
    a("--db", default="results/exam.db")
    a("--backlog", type=int, default=1024)
    a("--exam-seconds", type=float, default=3 * 3600, help="exam length, fixed at first start")
    a("--flush", choices=("group", "each"), default="group")
    a("--batch", type=int, default=100)
    a("--batch-wait", type=float, default=0.0, help="seconds to wait for more ops; 0 = batch what queued during the last commit")
    a("--extra-fsync-ms", type=float, default=0, help="E3: add this much to every commit to emulate a slower disk")
    a("--nagle", action="store_true", help="leave Nagle on (default sets TCP_NODELAY)")
    a("--sndbuf", type=int, default=0, help="SO_SNDBUF bytes, 0 = kernel default")
    a("--rcvbuf", type=int, default=0)
    a("--paper-kb", type=int, default=20)
    a("--login-timeout", type=float, default=10)
    a("--read-timeout", type=float, default=15)
    a("--idle-timeout", type=float, default=45)
    a("--write-timeout", type=float, default=30)
    a("--keepalive", default="60,10,3", help="idle,interval,probes")
    a("--max-conns", type=int, default=2500)
    a("--unauth-total", type=int, default=1500)
    a("--unauth-per-ip", type=int, default=1200)
    a("--rate", type=float, default=5)
    a("--burst", type=int, default=20)
    a("--max-inflight", type=int, default=4000)
    a("--close-after-reply", action="store_true", help="E4: server closes first after every reply")
    a("--metrics", default=None, help="CSV file, one row per second")
    a("--log-level", default="WARNING")
    return p


def tune_socket(sock, args):
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 0 if args.nagle else 1)
    idle, intvl, cnt = (int(x) for x in args.keepalive.split(","))
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, idle)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, intvl)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, cnt)
    if args.sndbuf:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, args.sndbuf)
    if args.rcvbuf:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, args.rcvbuf)


class Conn:
    """What the app needs to know about one connection."""
    def __init__(self, ip, close):
        self.ip, self.close = ip, close
        self.authed = None   # session token once logged in
        self.gone = False
        self.student = None


class ExamApp:
    def __init__(self, args):
        logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(message)s")
        self.args = args
        self.store = Store(args.db)
        self.sessions = Sessions(self.store, args.exam_seconds)
        self.limits = Limits(args.max_conns, args.unauth_total, args.unauth_per_ip,
                             args.rate, args.burst, args.max_inflight)
        self.metrics = Metrics(args.metrics, gauges=self.gauges)
        self.committer = Committer(self.store, self.sessions, self.metrics, args.flush,
                                   args.batch, args.batch_wait,
                                   extra_fsync=args.extra_fsync_ms / 1000)
        self.paper = P.make_paper(args.paper_kb)
        self.metrics.start()

    def gauges(self):
        return {**self.limits.snapshot(), "write_queue": self.committer.qsize()}

    # ---- connection lifecycle -------------------------------------------------
    def open(self, conn):
        reason = self.limits.open(conn.ip)
        if reason:
            self.metrics.inc("rejected")
            log.info("reject %s: %s", conn.ip, reason)
            return P.err(0, "BUSY", 2000)
        self.metrics.inc("accepted")
        return None

    def close(self, conn):
        self.limits.close(conn.ip, conn)
        self.metrics.inc("closed")

    def _bind(self, conn, token, student):
        conn.student = student
        old = self.limits.authenticated(conn.ip, token, conn)
        if old is not None:   # the student reconnected: the old connection is stale
            self.metrics.inc("takeovers")
            old.close()

    # ---- requests --------------------------------------------------------------
    def handle(self, conn, msg, done):
        seq, kind = msg["seq"], msg["type"]
        s = self.sessions
        if kind == "LOGIN":
            sid = msg.get("student_id")
            if not isinstance(sid, str) or not sid or len(sid) > 64 or msg.get("password") != "exam":
                self.metrics.inc("auth_fail")
                return P.err(seq, "AUTH")
            token, needs_commit = s.login(sid)
            reply = lambda: P.ack(seq, s.remaining_ms(), token=token)
            if not needs_commit:
                self._bind(conn, token, sid)
                return reply()
            return self._commit(("login", sid, token), seq, done,
                                lambda: (self._bind(conn, token, sid), reply())[1])
        if kind == "RESUME":
            token = msg.get("token")
            sid = s.lookup(token) if isinstance(token, str) else None
            if sid is None:
                self.metrics.inc("auth_fail")
                return P.err(seq, "AUTH")
            self._bind(conn, token, sid)
            return P.ack(seq, s.remaining_ms(), saved=s.saved(sid), submitted=s.is_submitted(sid))
        if conn.authed is None:
            self.metrics.inc("auth_fail")
            return P.err(seq, "AUTH")
        wait = self.limits.allow(conn.authed)
        if wait:
            self.metrics.inc("rate_limited")
            return P.err(seq, "BUSY", int(wait * 1000) + 1)
        sid = conn.student
        if kind == "HEARTBEAT":
            return P.ack(seq, s.remaining_ms())
        if kind == "GET_PAPER":
            return {"type": "PAPER", "seq": seq, "remaining_ms": s.remaining_ms(),
                    "questions": self.paper}
        if kind == "SUBMIT":
            if s.is_submitted(sid):           # retry after a lost ACK: same answer again
                return P.ack(seq, s.remaining_ms(), submitted=True)
            if s.closed():
                self.metrics.inc("late")
                return P.err(seq, "LATE")
            return self._commit(("submit", sid), seq, done,
                                lambda: P.ack(seq, s.remaining_ms(), submitted=True))
        if kind == "SAVE":
            qid, answer = msg.get("qid"), msg.get("answer")
            if not isinstance(qid, str) or not isinstance(answer, str) or len(answer) > MAX_ANSWER:
                self.metrics.inc("bad")
                return P.err(seq, "BAD")
            if s.is_submitted(sid) or s.closed():
                self.metrics.inc("late")
                return P.err(seq, "LATE")
            if seq <= s.stored_seq(sid, qid):  # duplicate or older retry: already durable
                return P.ack(seq, s.remaining_ms())
            return self._commit(("save", sid, qid, seq, answer), seq, done,
                                lambda: P.ack(seq, s.remaining_ms()))
        return P.err(seq, "BAD")

    def _commit(self, op, seq, done, on_ok):
        if not self.limits.begin():
            self.metrics.inc("busy")
            return P.err(seq, "BUSY", 500)

        def cb(error):
            self.limits.end()
            if error is not None:
                log.error("commit failed: %s", error)
                done(P.err(seq, "BUSY", 1000))
            else:
                done(on_ok())
        try:
            self.committer.submit(op, cb)
        except Busy:
            self.limits.end()
            self.metrics.inc("busy")
            return P.err(seq, "BUSY", 500)
        return None
