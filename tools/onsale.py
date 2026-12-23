"""Open the sale: many buyers, one ticket type, all at once.

    docker compose up
    python tools/onsale.py --buyers 2000 --at-once 64

Every buyer asks for one ticket over HTTP; with --pay they also check out and
pay for it. At the end the tickets handed out are compared with what the API
says is left, so a run that oversold, or lost a ticket, fails instead of
printing a nice number. Standard library only.

Holds last ten minutes, so unpaid tickets come back by themselves after a run.
"""

import argparse
import asyncio
import itertools
import json
import sys
import time
import uuid
from collections import Counter
from urllib.parse import urlsplit


class Refused(Exception):
    """An answer the buyer shouldn't have got."""


class Sale:
    def __init__(self, args):
        url = urlsplit(args.url)
        self.server = (url.hostname, url.port or 80)
        self.args = args
        self.outcomes, self.failures = Counter(), Counter()
        self.times, self.orders = [], []

    async def request(self, method, path, body=None, headers=""):
        payload = json.dumps(body).encode() if body is not None else b""
        head = (
            f"{method} {path} HTTP/1.1\r\nHost: {self.server[0]}\r\nConnection: close\r\n{headers}"
            f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
        )
        async with asyncio.timeout(30):
            reader, writer = await asyncio.open_connection(*self.server)
            try:
                writer.write(head.encode() + payload)
                raw = await reader.read()
            finally:
                writer.close()
        if not raw:
            raise ConnectionResetError("closed without an answer")
        headers, _, content = raw.partition(b"\r\n\r\n")
        status = int(headers.split(b" ", 2)[1])
        if status not in (200, 201, 409):
            raise Refused(f"HTTP {status} from {method} {path.split('/')[2]}")
        return status, json.loads(content)

    async def buy(self):
        wanted = {"ticket_type": self.args.ticket_type, "quantity": 1}
        status, hold = await self.request("POST", "/api/holds/", wanted)
        if status == 409:
            return "sold out"
        if self.args.pay:
            _, order = await self.request(
                "POST",
                "/api/orders/",
                {"hold": hold["id"], "email": "buyer@example.com"},
                f"Idempotency-Key: {uuid.uuid4()}\r\n",
            )
            await self.request("POST", order["pay_url"], {"outcome": "succeeded"})
            self.orders.append(order["id"])
        return "held"

    async def line(self, buyers, closes):
        """One place at the counter: when a buyer leaves, the next steps up."""
        for _ in buyers:
            asked = time.perf_counter()
            if asked > closes:
                return
            try:
                self.outcomes[await self.buy()] += 1
            except (OSError, TimeoutError, Refused) as exc:
                self.failures[str(exc) or type(exc).__name__] += 1
            else:
                self.times.append((time.perf_counter() - asked) * 1000)

    async def tickets_left(self):
        _, events = await self.request("GET", "/api/events/")
        for event in events:
            for listed in event["ticket_types"]:
                if listed["id"] == self.args.ticket_type:
                    return listed["available"]
        raise SystemExit(f"onsale: no ticket type {self.args.ticket_type} in /api/events/")

    async def unpaid(self):
        """The payment arrives by webhook, so give the workers time to deliver it."""
        waiting, deadline = self.orders, time.perf_counter() + 90
        while waiting and time.perf_counter() < deadline:
            still = []
            for order in waiting:
                if (await self.request("GET", f"/api/orders/{order}/"))[1]["status"] != "paid":
                    still.append(order)
            waiting = still
            await asyncio.sleep(1 if waiting else 0)
        return len(waiting)

    async def run(self):
        args = self.args
        before = await self.tickets_left()
        opened = time.perf_counter()
        buyers = itertools.count() if args.seconds else iter(range(args.buyers))
        closes = opened + args.seconds if args.seconds else float("inf")
        await asyncio.gather(*(self.line(buyers, closes) for _ in range(args.at_once)))
        took = time.perf_counter() - opened

        held, failed = self.outcomes["held"], self.failures.total()
        total = self.outcomes.total() + failed
        print(
            f"{total} buyers, {args.at_once} at once, {took:.1f} s: {total / took:.0f} per second"
        )
        print(f"  {held} held, {self.outcomes['sold out']} sold out, {failed} failed")
        if self.times:
            self.times.sort()
            p50, p95, p99 = (self.times[int(len(self.times) * p)] for p in (0.50, 0.95, 0.99))
            print(f"  p50 {p50:.0f} ms, p95 {p95:.0f} ms, p99 {p99:.0f} ms")
        for failure, count in self.failures.most_common():
            print(f"  {count} × {failure}")

        problems = [f"{failed} buyers got an error"] if failed else []
        if args.pay:
            unpaid = await self.unpaid()
            print(f"  {len(self.orders) - unpaid} orders paid, {unpaid} still waiting")
            if unpaid:
                problems.append(f"{unpaid} orders were never confirmed")
        after = await self.tickets_left()
        print(f"  {before} left before, {after} after")
        if not failed and before - after != held:
            problems.append(f"{held} handed out, but the stock moved by {before - after}")
        for problem in problems:
            print(f"onsale: {problem}")
        return 1 if problems else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--ticket-type", type=int, default=1)
    parser.add_argument("--buyers", type=int, default=2000)
    parser.add_argument("--at-once", type=int, default=64)
    parser.add_argument("--seconds", type=float, help="keep buyers coming this long instead")
    parser.add_argument("--pay", action="store_true", help="check out and pay, not just hold")
    sys.exit(asyncio.run(Sale(parser.parse_args()).run()))
