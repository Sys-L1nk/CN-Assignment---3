"""F3, F4: sessions, resume and idempotency.

The in-memory state is a cache of what is already committed to disk. It is
rebuilt from the database at start-up, and it is only updated by the writer
thread after a commit (applied()). So RESUME never reports a save that could
still be lost.
"""
import secrets
import threading
import time


class Sessions:
    def __init__(self, store, exam_seconds, grace_seconds=120):
        self.lock = threading.Lock()
        students, answers = store.load_all()
        self.token_of = {sid: tok for sid, (tok, _) in students.items()}   # durable + pending
        self.durable = set(students)                                         # login committed
        self.student_of = {tok: sid for sid, (tok, _) in students.items()}  # durable only
        self.submitted = {sid for sid, (_, sub) in students.items() if sub}
        self.answers = answers                                               # {sid: {qid: seq}}
        self.exam_end = store.exam_end(exam_seconds)
        self.grace = grace_seconds

    def remaining_ms(self):
        return max(0, int((self.exam_end - time.time()) * 1000))

    def closed(self):
        """Saves and submits are refused after the end plus a grace period
        (the grace covers the client's retries of a submit sent in time)."""
        return time.time() > self.exam_end + self.grace

    def login(self, student):
        """Returns (token, needs_commit). The same student always gets the same token."""
        with self.lock:
            tok = self.token_of.get(student)
            if tok is None:
                tok = secrets.token_urlsafe(24)
                self.token_of[student] = tok
            return tok, student not in self.durable

    def lookup(self, token):
        with self.lock:
            return self.student_of.get(token)

    def saved(self, student):
        with self.lock:
            return dict(self.answers.get(student, {}))

    def stored_seq(self, student, qid):
        with self.lock:
            return self.answers.get(student, {}).get(qid, -1)

    def is_submitted(self, student):
        with self.lock:
            return student in self.submitted

    def applied(self, op):
        """Called by the writer thread after the op is committed."""
        with self.lock:
            if op[0] == "login":
                _, sid, tok = op
                self.durable.add(sid)
                self.student_of[self.token_of[sid]] = sid
            elif op[0] == "save":
                _, sid, qid, seq, _ = op
                q = self.answers.setdefault(sid, {})
                if seq > q.get(qid, -1):
                    q[qid] = seq
            elif op[0] == "submit":
                self.submitted.add(op[1])
