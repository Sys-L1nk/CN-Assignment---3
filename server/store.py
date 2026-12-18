"""F4, F5: durable storage in SQLite (WAL, synchronous=FULL).

Only the writer thread (see committer.py) writes. load_all() is used once at
start-up to rebuild the in-memory session state after a crash.
"""
import sqlite3
import time


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS students(
                id TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL,
                submitted INTEGER NOT NULL DEFAULT 0, submitted_at REAL);
            CREATE TABLE IF NOT EXISTS answers(
                student TEXT NOT NULL, qid TEXT NOT NULL, seq INTEGER NOT NULL,
                answer TEXT, saved_at REAL, PRIMARY KEY(student, qid));
        """)

    def exam_end(self, duration):
        """The exam end time is fixed the first time the server starts, so a
        restart never resets the timer."""
        row = self.db.execute("SELECT value FROM meta WHERE key='exam_end'").fetchone()
        if row:
            return float(row[0])
        end = time.time() + duration
        self.db.execute("INSERT INTO meta VALUES('exam_end', ?)", (str(end),))
        return end

    def apply_batch(self, ops):
        """Run a list of operations in ONE transaction and return after commit.
        ("login", student, token) | ("save", student, qid, seq, answer) | ("submit", student)"""
        now = time.time()
        cur = self.db.cursor()
        cur.execute("BEGIN")
        try:
            for op in ops:
                if op[0] == "save":
                    _, student, qid, seq, answer = op
                    cur.execute(
                        "INSERT INTO answers VALUES(?,?,?,?,?) "
                        "ON CONFLICT(student, qid) DO UPDATE SET seq=excluded.seq, "
                        "answer=excluded.answer, saved_at=excluded.saved_at "
                        "WHERE excluded.seq > answers.seq",
                        (student, qid, seq, answer, now))
                elif op[0] == "login":
                    cur.execute("INSERT OR IGNORE INTO students(id, token) VALUES(?,?)", op[1:])
                elif op[0] == "submit":
                    cur.execute("UPDATE students SET submitted=1, submitted_at=? "
                                "WHERE id=? AND submitted=0", (now, op[1]))
            cur.execute("COMMIT")
        except BaseException:
            cur.execute("ROLLBACK")
            raise

    def save_batch(self, rows):
        """rows: (student, qid, seq, answer). Upsert only when new seq > stored seq."""
        self.apply_batch([("save", *r) for r in rows])

    def saved(self, student):
        """{qid: seq}"""
        return dict(self.db.execute(
            "SELECT qid, seq FROM answers WHERE student=?", (student,)))

    def load_all(self):
        students = {sid: (tok, bool(sub)) for sid, tok, sub in
                    self.db.execute("SELECT id, token, submitted FROM students")}
        answers = {}
        for student, qid, seq in self.db.execute("SELECT student, qid, seq FROM answers"):
            answers.setdefault(student, {})[qid] = seq
        return students, answers

    def close(self):
        self.db.close()
