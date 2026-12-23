"""Open the sale: many buyers, one ticket type, all at once.

    docker compose up
    python tools/onsale.py --buyers 2000 --at-once 64

Every buyer asks for one ticket over HTTP. At the end the tickets handed out
are compared with what the API says is left, so a run that oversold, or lost a
ticket, fails instead of printing a nice number. Standard library only.

Holds last ten minutes, so the tickets come back by themselves after a run.
"""

import argparse
import asyncio
import itertools
import json
import sys
import time
from collections import Counter
from urllib.parse import urlsplit

ANSWERS = {201: "held", 409: "sold out"}


async def request(server, method, path, body=None):
    payload = json.dumps(body).encode() if body is not None else b""
    head = (
        f"{method} {path} HTTP/1.1\r\nHost: {server[0]}\r\nConnection: close\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
    )
    async with asyncio.timeout(30):
        reader, writer = await asyncio.open_connection(*server)
        try:
            writer.write(head.encode() + payload)
            raw = await reader.read()
        finally:
            writer.close()
    if not raw:
        raise ConnectionResetError("closed without an answer")
    headers, _, content = raw.partition(b"\r\n\r\n")
    return int(headers.split(b" ", 2)[1]), content


async def tickets_left(server, ticket_type):
    _, content = await request(server, "GET", "/api/events/")
    for event in json.loads(content):
        for listed in event["ticket_types"]:
            if listed["id"] == ticket_type:
                return listed["available"]
    raise SystemExit(f"onsale: no ticket type {ticket_type} in /api/events/")


async def sale(args):
    url = urlsplit(args.url)
    server = (url.hostname, url.port or 80)
    order = {"ticket_type": args.ticket_type, "quantity": 1}
    outcomes, failures, times = Counter(), Counter(), []
    # One shared iterator: each customer who is done makes room for the next.
    buyers = itertools.count() if args.seconds else iter(range(args.buyers))

    async def queue():
        for _ in buyers:
            asked = time.perf_counter()
            if args.seconds and asked - opened > args.seconds:
                return
            try:
                status, _ = await request(server, "POST", "/api/holds/", order)
            except (OSError, TimeoutError) as exc:
                failures[type(exc).__name__] += 1
                continue
            times.append((time.perf_counter() - asked) * 1000)
            if status in ANSWERS:
                outcomes[ANSWERS[status]] += 1
            else:
                failures[f"HTTP {status}"] += 1

    before = await tickets_left(server, args.ticket_type)
    opened = time.perf_counter()
    await asyncio.gather(*(queue() for _ in range(args.at_once)))
    took = time.perf_counter() - opened
    after = await tickets_left(server, args.ticket_type)

    total, failed = outcomes.total() + failures.total(), failures.total()
    print(f"{total} buyers, {args.at_once} at once, {took:.1f} s: {total / took:.0f} per second")
    print(f"  {outcomes['held']} held, {outcomes['sold out']} sold out, {failed} failed")
    if times:
        times.sort()
        p50, p95, p99 = (times[int(len(times) * p)] for p in (0.50, 0.95, 0.99))
        print(f"  p50 {p50:.0f} ms, p95 {p95:.0f} ms, p99 {p99:.0f} ms")
    for failure, count in failures.most_common():
        print(f"  {count} × {failure}")
    print(f"  {before} left before, {after} after")
    if before - after != outcomes["held"]:
        print(f"onsale: {outcomes['held']} handed out, but the stock moved by {before - after}")
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--ticket-type", type=int, default=1)
    parser.add_argument("--buyers", type=int, default=2000)
    parser.add_argument("--at-once", type=int, default=64)
    parser.add_argument("--seconds", type=float, help="keep buyers coming this long instead")
    sys.exit(asyncio.run(sale(parser.parse_args())))
