"""V3: event-driven server (asyncio, one thread for all sockets).

python3 -m server.server_async --port 9000 --db results/exam.db
"""
import asyncio
import time

from . import protocol as P
from .app import Conn, ExamApp, build_parser, log, tune_socket


class AsyncServer:
    def __init__(self, args):
        self.args = args
        self.app = ExamApp(args)

    async def write(self, writer, msg):
        writer.write(P.encode(msg))
        await asyncio.wait_for(writer.drain(), self.args.write_timeout)

    async def handle(self, reader, writer):
        loop = asyncio.get_running_loop()
        a, app = self.args, self.app
        sock = writer.get_extra_info("socket")
        ip = (writer.get_extra_info("peername") or ("?",))[0]
        tune_socket(sock, a)
        conn = Conn(ip, lambda: loop.call_soon_threadsafe(writer.transport.abort))
        rejected = app.open(conn)
        if rejected:
            writer.write(P.encode(rejected))
            writer.close()
            return
        opened = time.monotonic()
        abort = False
        try:
            while True:
                # waiting for the next frame: login deadline before auth, idle timeout after
                if conn.authed is None:
                    wait = a.login_timeout - (time.monotonic() - opened)
                else:
                    wait = a.idle_timeout
                header = await asyncio.wait_for(reader.readexactly(4), max(wait, 0.001))
                try:
                    n = P.frame_length(header)
                except P.FrameTooLarge:
                    app.metrics.inc("bad")
                    await self.write(writer, P.err(0, "BAD"))
                    break
                # a started frame must finish quickly (stops slow-trickle clients)
                body = await asyncio.wait_for(reader.readexactly(n), a.read_timeout)
                t = time.perf_counter()
                try:
                    msg = P.decode(body)
                except P.BadMessage:
                    app.metrics.inc("bad")
                    await self.write(writer, P.err(0, "BAD"))
                    continue
                fut = None

                def done(reply):
                    loop.call_soon_threadsafe(fut.set_result, reply)
                fut = loop.create_future()
                reply = app.handle(conn, msg, done)
                if reply is None:
                    reply = await fut
                await self.write(writer, reply)
                app.metrics.latency(msg["type"], time.perf_counter() - t)
                if a.close_after_reply and msg["type"] not in ("LOGIN", "RESUME"):
                    break   # E4 only: server closes first after each real request
        except asyncio.TimeoutError:
            # dead, idle or slow peer: reset instead of FIN so no TIME_WAIT stays on the server
            app.metrics.inc("timeouts")
            abort = True
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except Exception:
            log.exception("connection handler failed")
        finally:
            app.close(conn)
            writer.transport.abort() if abort else writer.close()

    async def main(self):
        srv = await asyncio.start_server(self.handle, self.args.host, self.args.port,
                                         backlog=self.args.backlog, reuse_address=True)
        log.warning("V3 asyncio listening on %s:%d", self.args.host, self.args.port)
        async with srv:
            await srv.serve_forever()


def main():
    args = build_parser("V3 asyncio exam server").parse_args()
    try:
        asyncio.run(AsyncServer(args).main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
