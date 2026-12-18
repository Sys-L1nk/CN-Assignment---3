"""V1: thread-per-connection server, and V2: bounded thread pool (--pool N).

python3 -m server.server_threaded --port 9000 --db results/exam.db
python3 -m server.server_threaded --pool 200 ...   (V2)

In V2 a connection holds a worker for its whole life, so connection N+1
waits in the pool queue until another student disconnects. That is the
behaviour E1 is meant to show.
"""
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import protocol as P
from .app import Conn, ExamApp, build_parser, log, tune_socket


def recv_exact(sock, n):
    """F2: loop until n bytes arrive; recv may return any smaller amount."""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf += chunk
    return bytes(buf)


class ThreadedServer:
    def __init__(self, args):
        self.args = args
        self.app = ExamApp(args)
        self.pool = ThreadPoolExecutor(args.pool) if args.pool else None

    def serve_conn(self, sock, ip):
        a, app = self.args, self.app

        def close_from_other_thread():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        conn = Conn(ip, close_from_other_thread)
        tune_socket(sock, a)
        rejected = app.open(conn)
        if rejected:
            try:
                sock.sendall(P.encode(rejected))
            finally:
                sock.close()
            return
        opened = time.monotonic()
        abort = False
        try:
            while True:
                if conn.authed is None:
                    wait = a.login_timeout - (time.monotonic() - opened)
                else:
                    wait = a.idle_timeout
                sock.settimeout(max(wait, 0.001))
                header = recv_exact(sock, 4)
                try:
                    n = P.frame_length(header)
                except P.FrameTooLarge:
                    app.metrics.inc("bad")
                    sock.settimeout(a.write_timeout)
                    sock.sendall(P.encode(P.err(0, "BAD")))
                    break
                sock.settimeout(a.read_timeout)
                body = recv_exact(sock, n)
                t = time.perf_counter()
                sock.settimeout(a.write_timeout)
                try:
                    msg = P.decode(body)
                except P.BadMessage:
                    app.metrics.inc("bad")
                    sock.sendall(P.encode(P.err(0, "BAD")))
                    continue
                box, ev = [], threading.Event()

                def done(reply):
                    box.append(reply)
                    ev.set()
                reply = app.handle(conn, msg, done)
                if reply is None:
                    ev.wait()
                    reply = box[0]
                sock.sendall(P.encode(reply))   # sendall loops over partial writes
                app.metrics.latency(msg["type"], time.perf_counter() - t)
        except socket.timeout:
            app.metrics.inc("timeouts")
            abort = True
        except (ConnectionError, OSError):
            pass
        except Exception:
            log.exception("connection handler failed")
        finally:
            app.close(conn)
            if abort:   # RST, so no TIME_WAIT stays on the server for dead peers
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\0\0\0\0\0\0\0")
            sock.close()

    def main(self):
        threading.stack_size(256 * 1024)   # 2,000 threads x 8 MiB default would be wasteful
        ls = socket.socket()
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ls.bind((self.args.host, self.args.port))
        ls.listen(self.args.backlog)
        log.warning("%s listening on %s:%d", "V2 pool(%d)" % self.args.pool if self.pool
                    else "V1 thread-per-connection", self.args.host, self.args.port)
        while True:
            sock, addr = ls.accept()
            if self.pool:
                self.pool.submit(self.serve_conn, sock, addr[0])
            else:
                threading.Thread(target=self.serve_conn, args=(sock, addr[0]), daemon=True).start()


def main():
    p = build_parser("V1/V2 threaded exam server")
    p.add_argument("--pool", type=int, default=0, help="V2: bounded pool of N workers")
    try:
        ThreadedServer(p.parse_args()).main()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
