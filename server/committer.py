"""F5: the single writer thread and the flush policy.

Every state change (login, save, submit) goes through submit(). The writer
thread collects operations into a batch (group commit: everything that queued
up while the previous commit was running, at most max_batch ops, optionally
waiting max_wait seconds for more), writes them in one transaction with
synchronous=FULL, and only then runs each operation's callback. The callback
sends the ACK, so an ACK always means "on disk".

policy="each" commits every operation on its own (per-save fsync), for E3.
"""
import queue
import threading
import time


class Busy(Exception):
    pass


class Committer:
    def __init__(self, store, sessions, metrics, policy="group",
                 max_batch=100, max_wait=0.02, max_queue=5000, extra_fsync=0.0):
        self.store, self.sessions, self.metrics = store, sessions, metrics
        self.policy, self.max_batch, self.max_wait = policy, max_batch, max_wait
        self.extra_fsync = extra_fsync  # emulates a slower disk (E3); 0 in normal runs
        self.q = queue.Queue(maxsize=max_queue)
        threading.Thread(target=self._run, name="committer", daemon=True).start()

    def qsize(self):
        return self.q.qsize()

    def submit(self, op, callback):
        """callback(error_or_None) runs on the writer thread after commit."""
        try:
            self.q.put_nowait((op, callback))
        except queue.Full:
            raise Busy()

    def _run(self):
        while True:
            batch = [self.q.get()]
            if self.policy == "group":
                # take whatever queued up while the previous commit was running;
                # with max_wait > 0 also wait a little for more to arrive
                deadline = time.monotonic() + self.max_wait
                while len(batch) < self.max_batch:
                    left = deadline - time.monotonic()
                    try:
                        batch.append(self.q.get(timeout=left) if left > 0 else self.q.get_nowait())
                    except queue.Empty:
                        break
            t = time.perf_counter()
            error = None
            try:
                self.store.apply_batch([op for op, _ in batch])
                if self.extra_fsync:
                    time.sleep(self.extra_fsync)
            except Exception as e:  # disk full, I/O error: tell every waiter
                error = e
            self.metrics.commit(time.perf_counter() - t, len(batch))
            for op, cb in batch:
                if error is None:
                    self.sessions.applied(op)
                cb(error)
