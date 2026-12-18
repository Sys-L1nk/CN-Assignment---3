"""Black-box tests for your server.
SERVER=server.server_async python3 -m unittest tests.test_server -v"""
import json, os, socket, struct, subprocess, sys, tempfile, time, unittest

def frame(m):
    d = json.dumps(m).encode()
    return struct.pack("!I", len(d)) + d

def read(f):
    head = f.read(4)
    if len(head) < 4:
        raise ConnectionError("closed")
    return json.loads(f.read(struct.unpack("!I", head)[0]))

class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.conns = []
        self.start()

    def start(self):
        self.proc = subprocess.Popen([sys.executable, "-m", os.environ.get("SERVER", "server.server_async"),
            "--port", str(self.port), "--db", self.tmp.name + "/exam.db"])
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                time.sleep(.05)
        self.fail("server did not start")

    def tearDown(self):
        for s, f in self.conns:
            f.close(); s.close()
        self.proc.kill(); self.proc.wait(); self.tmp.cleanup()

    def conn(self):
        s = socket.create_connection(("127.0.0.1", self.port), 5)
        self.conns.append((s, s.makefile("rb")))
        return self.conns[-1]

    def call(self, c, m):
        c[0].sendall(frame(m)); return read(c[1])

    def login(self, c):
        return self.call(c, {"type": "LOGIN", "seq": 1, "student_id": "t1", "password": "exam"})["token"]

    def save(self, c, seq, ans="A"):
        return self.call(c, {"type": "SAVE", "seq": seq, "qid": "1", "answer": ans})

    def resume(self, token):
        return self.call(self.conn(), {"type": "RESUME", "seq": 9, "token": token})

    def test_byte_by_byte(self):
        c = self.conn()
        for b in frame({"type": "LOGIN", "seq": 1, "student_id": "t1", "password": "exam"}):
            c[0].sendall(bytes([b])); time.sleep(.002)
        self.assertEqual(read(c[1])["type"], "ACK")

    def test_two_frames_in_one_write(self):
        c = self.conn(); self.login(c)
        c[0].sendall(frame({"type": "HEARTBEAT", "seq": 2}) + frame({"type": "HEARTBEAT", "seq": 3}))
        self.assertEqual({read(c[1])["seq"], read(c[1])["seq"]}, {2, 3})

    def test_duplicate_and_stale_save(self):
        c = self.conn(); token = self.login(c)
        for seq in (5, 5, 4):
            self.assertEqual(self.save(c, seq)["type"], "ACK")
        self.assertEqual(self.resume(token)["saved"], {"1": 5})

    def test_acked_save_survives_kill(self):
        c = self.conn(); token = self.login(c)
        self.assertEqual(self.save(c, 2)["type"], "ACK")
        self.proc.kill(); self.proc.wait(); self.start()
        self.assertEqual(self.resume(token)["saved"], {"1": 2})

    def test_oversize_frame_is_rejected(self):
        c = self.conn()
        c[0].sendall(struct.pack("!I", 10_000_000))
        try:
            self.assertEqual(read(c[1])["type"], "ERR")
        except ConnectionError:
            pass

    # ---- tests added by the group -------------------------------------------
    def test_requests_need_login(self):
        c = self.conn()
        self.assertEqual(self.save(c, 1)["code"], "AUTH")

    def test_wrong_token_and_password(self):
        self.assertEqual(self.resume("nope")["code"], "AUTH")
        c = self.conn()
        r = self.call(c, {"type": "LOGIN", "seq": 1, "student_id": "t1", "password": "x"})
        self.assertEqual(r["code"], "AUTH")

    def test_ack_carries_seq_and_server_time(self):
        c = self.conn(); self.login(c)
        r = self.call(c, {"type": "HEARTBEAT", "seq": 7})
        self.assertEqual((r["type"], r["seq"]), ("ACK", 7))
        self.assertGreater(r["remaining_ms"], 0)

    def test_submit_is_idempotent(self):
        c = self.conn(); token = self.login(c)
        a = self.call(c, {"type": "SUBMIT", "seq": 2})
        b = self.call(c, {"type": "SUBMIT", "seq": 2})
        self.assertEqual((a["type"], b["type"]), ("ACK", "ACK"))
        self.assertTrue(self.resume(token)["submitted"])
        self.assertEqual(self.save(self.conns[-1], 3)["code"], "LATE")

    def test_same_student_same_token(self):
        self.assertEqual(self.login(self.conn()), self.login(self.conn()))

    def test_resume_on_new_connection_takes_over(self):
        c1 = self.conn(); token = self.login(c1)
        self.save(c1, 2, "B")
        c2 = self.conn()
        r = self.call(c2, {"type": "RESUME", "seq": 3, "token": token})
        self.assertEqual(r["saved"], {"1": 2})
        self.assertEqual(self.save(c2, 4)["type"], "ACK")
        c1[0].settimeout(2)
        with self.assertRaises((ConnectionError, OSError)):
            self.save(c1, 5)   # the old connection was closed by the server

    def test_token_and_timer_survive_restart(self):
        c = self.conn(); token = self.login(c)
        before = self.call(c, {"type": "HEARTBEAT", "seq": 2})["remaining_ms"]
        self.proc.kill(); self.proc.wait(); time.sleep(1); self.start()
        r = self.resume(token)
        self.assertEqual(r["type"], "ACK")
        self.assertLess(r["remaining_ms"], before - 500)   # the clock kept running

    def test_paper(self):
        c = self.conn(); self.login(c)
        r = self.call(c, {"type": "GET_PAPER", "seq": 2})
        self.assertEqual(r["type"], "PAPER")
        self.assertEqual(len(r["questions"]), 30)

    def test_rate_limit_per_session(self):
        c = self.conn(); self.login(c)
        for i in range(25):
            c[0].sendall(frame({"type": "HEARTBEAT", "seq": 10 + i}))
        codes = [read(c[1]).get("code") for _ in range(25)]
        self.assertIn("BUSY", codes)

    def test_bad_json_gets_err(self):
        c = self.conn()
        c[0].sendall(struct.pack("!I", 3) + b"{{{")
        self.assertEqual(read(c[1])["code"], "BAD")

    def test_slow_client_is_cut(self):
        s = socket.create_connection(("127.0.0.1", self.port), 5)
        s.sendall(struct.pack("!I", 100) + b"x")   # starts a frame and stalls
        s.settimeout(30)
        t = time.time()
        try:
            self.assertEqual(s.recv(10), b"")
        except ConnectionResetError:
            pass
        self.assertLess(time.time() - t, 20)
        s.close()
