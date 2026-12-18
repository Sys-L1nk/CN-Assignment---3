#!/usr/bin/env python3
"""Exam client simulator (protocol in DESIGN.md). Lab/private targets only."""
import argparse, asyncio, csv, ipaddress, json, random, socket, struct, time

async def send(w, msg):
    data = json.dumps(msg).encode()
    w.write(struct.pack("!I", len(data)) + data)
    await w.drain()

async def recv(r):
    n = struct.unpack("!I", await r.readexactly(4))[0]
    if n > 1 << 20:
        raise ConnectionError("frame too large")
    return json.loads(await r.readexactly(n))

class Client:
    def __init__(self, i, a, rows):
        self.i, self.a, self.rows = i, a, rows
        self.rng = random.Random(a.seed * 100000 + i)
        self.seq, self.token, self.w, self.acked = 0, None, None, {}

    def log(self, op, secs, ok):
        self.rows.append((self.a.group, self.i, op, f"{secs:.6f}", int(ok), time.time()))

    def drop(self):
        if self.w:
            self.w.close()
            self.w = None

    async def connect(self):
        src = self.a.source_ips
        t = time.monotonic()
        try:
            self.r, self.w = await asyncio.open_connection(
                self.a.host, self.a.port,
                local_addr=(src[self.i % len(src)], 0) if src else None)
        except BaseException:  # includes cancellation by the attempt timeout
            self.log("CONNECT", time.monotonic() - t, False)
            raise
        # asyncio turns TCP_NODELAY on by default, so set it explicitly both ways
        self.w.get_extra_info("socket").setsockopt(
            socket.IPPROTO_TCP, socket.TCP_NODELAY, int(not self.a.nagle))
        self.log("CONNECT", time.monotonic() - t, True)

    async def rpc(self, msg):
        await send(self.w, msg)
        while True:
            rep = await recv(self.r)
            if rep.get("seq") == msg["seq"]:
                return rep

    async def request(self, kind, **fields):
        """Retry with the same seq until ACKed (backoff with full jitter)."""
        self.seq += 1
        msg = {"type": kind, "seq": self.seq, **fields}
        start = time.monotonic()
        async def attempt():
            if not self.w:
                await self.connect()
                if self.token and kind != "RESUME":
                    self.seq += 1
                    rep = await self.rpc({"type": "RESUME", "seq": self.seq,
                                          "token": self.token})
                    if rep["type"] != "ACK":
                        raise ConnectionError("resume refused")
            return await self.rpc(msg)

        for n in range(self.a.retries):
            try:
                rep = await asyncio.wait_for(attempt(), self.a.timeout)
                if rep["type"] == "ACK" or kind == "GET_PAPER" and rep["type"] == "PAPER":
                    self.log(kind, time.monotonic() - start, True)
                    if self.a.per_request:
                        self.drop()
                    return rep
                await asyncio.sleep(rep.get("retry_after_ms", 0) / 1000)
            except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                self.drop()
            await asyncio.sleep(self.rng.uniform(0, min(8, 0.5 * 2 ** n)))
        self.log(kind, time.monotonic() - start, False)
        return None

    async def slow(self, end):
        """Holds a connection by trickling an unfinished frame."""
        try:
            await self.connect()
            self.w.write(struct.pack("!I", 1000))
            while time.monotonic() < end:
                self.w.write(b" ")
                await self.w.drain()
                await asyncio.sleep(5)
        except OSError:
            self.log("SLOW_CUT", 0, True)
        self.drop()

    async def run(self, t0):
        a, end = self.a, t0 + self.a.duration
        await asyncio.sleep(self.rng.uniform(0, a.arrival))
        if self.rng.random() < a.slow:
            return await self.slow(end)
        rep = await self.request("LOGIN", student_id=f"{a.group}-{self.i}", password="exam")
        if not rep:
            return
        self.token = rep["token"]
        await self.request("GET_PAPER")
        submit_at = end - self.rng.uniform(0, a.spike)
        next_save = time.monotonic() + self.rng.uniform(0, a.save_every)
        next_hb = time.monotonic() + a.hb_every
        fail_at = (self.rng.uniform(time.monotonic(), submit_at)
                   if self.rng.random() < a.disconnect else float("inf"))
        while True:
            due = min(next_save, next_hb, fail_at, submit_at)
            await asyncio.sleep(max(0, due - time.monotonic()))
            if due == submit_at:
                break
            if due == fail_at:
                if self.w:
                    self.w.transport.abort()
                    self.w = None
                await asyncio.sleep(self.rng.uniform(1, 5))
                fail_at = float("inf")
            elif due == next_save:
                qid, ans = str(self.rng.randint(1, 30)), self.rng.choice("ABCD")
                rep = await self.request("SAVE", qid=qid, answer=ans)
                if rep:  # rep["seq"], not self.seq: a RESUME may have advanced it
                    self.acked[qid] = rep["seq"]
                next_save += a.save_every
            else:
                await self.request("HEARTBEAT")
                next_hb += a.hb_every
        await self.request("SUBMIT")
        # correctness check: every acknowledged save must still be on the server
        self.drop()
        rep = await self.request("RESUME", token=self.token)
        if rep is None:
            self.log("UNVERIFIED", 0, False)
        else:
            for qid, seq in self.acked.items():
                if rep.get("saved", {}).get(qid, -1) < seq:
                    self.log("LOST", 0, False)
        self.drop()

def args():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9000)
    p.add_argument("--clients", type=int, default=100)
    p.add_argument("--group", default="lab")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--duration", type=float, default=120)
    p.add_argument("--arrival", type=float, default=60)
    p.add_argument("--spike", type=float, default=5)
    p.add_argument("--save-every", type=float, default=30)
    p.add_argument("--hb-every", type=float, default=15)
    p.add_argument("--disconnect", type=float, default=0.05)
    p.add_argument("--slow", type=float, default=0.0)
    p.add_argument("--timeout", type=float, default=10)
    p.add_argument("--retries", type=int, default=8)
    p.add_argument("--nagle", action="store_true")
    p.add_argument("--per-request", action="store_true")
    p.add_argument("--source-ips", nargs="*")
    p.add_argument("--out", default="results/run.csv")
    a = p.parse_args()
    ip = ipaddress.ip_address(socket.gethostbyname(a.host))
    if not (ip.is_private or ip.is_loopback):
        p.error("target must be a private or loopback address")
    return a

async def main():
    a, rows = args(), []
    t0 = time.monotonic()
    await asyncio.gather(*(Client(i, a, rows).run(t0) for i in range(a.clients)))
    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["group", "client", "op", "seconds", "ok", "time"])
        w.writerows(rows)
    print("lost:", sum(r[2] == "LOST" for r in rows),
          "unverified:", sum(r[2] == "UNVERIFIED" for r in rows),
          "failed:", sum(not r[4] for r in rows), "rows:", len(rows))

if __name__ == "__main__":
    asyncio.run(main())
