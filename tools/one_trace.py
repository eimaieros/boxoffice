"""Buy a ticket, then check that everything the payment set off is one trace.

    docker compose -f docker-compose.yml -f docker-compose.tracing.yml up
    python tools/one_trace.py

The payment is a single request, but it goes on through Redis to a worker, back
to the API as a webhook, and through Redis again to the email. This makes up a
trace id, sends it with the payment the way an instrumented front end would,
and asks Jaeger for it. If any hop drops the trace, the email isn't in it and
this fails. It also fails if the customer's address is. Standard library only.
"""

import argparse
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
import uuid

CUSTOMER = "ana@example.com"
HOPS = [
    ("web", "fakepay/orders"),
    ("worker", "deliver_webhook"),
    ("web", "webhooks/payments"),
    ("worker", "send_order_confirmation"),
]


def call(url, body=None, **headers):
    data = json.dumps(body).encode() if body is not None else None
    headers = {name.replace("_", "-"): value for name, value in headers.items()}
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", **headers}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def spans_of(jaeger, trace_id):
    try:
        found = call(f"{jaeger}/api/traces/{trace_id}")["data"]
    except (urllib.error.URLError, ConnectionError):
        return []
    return [
        {**span, "service": trace["processes"][span["processID"]]["serviceName"]}
        for trace in found or []
        for span in trace["spans"]
    ]


def missing(spans):
    return [
        f"{service} {name}"
        for service, name in HOPS
        if not any(s["service"] == service and name in s["operationName"] for s in spans)
    ]


def show(spans):
    ids = {span["spanID"] for span in spans}
    children = {}
    for span in spans:
        parent = next((r["spanID"] for r in span["references"] if r["spanID"] in ids), None)
        children.setdefault(parent, []).append(span)
    start = min(span["startTime"] for span in spans)

    def walk(parent, depth):
        for span in sorted(children.get(parent, []), key=lambda s: s["startTime"]):
            at, took = (span["startTime"] - start) / 1000, span["duration"] / 1000
            name = "  " * depth + " ".join(span["operationName"].split())
            print(f"{at:8.1f} ms {took:7.1f} ms  {span['service']:7} {name[:70]}")
            walk(span["spanID"], depth + 1)

    walk(None, 0)


def main(args):
    hold = call(f"{args.url}/api/holds/", {"ticket_type": args.ticket_type, "quantity": 1})
    order = call(
        f"{args.url}/api/orders/",
        {"hold": hold["id"], "email": CUSTOMER},
        Idempotency_Key=str(uuid.uuid4()),
    )
    trace_id = secrets.token_hex(16)
    call(
        f"{args.url}{order['pay_url']}",
        {"outcome": "succeeded"},
        traceparent=f"00-{trace_id}-{secrets.token_hex(8)}-01",
    )

    deadline = time.monotonic() + 60
    while missing(spans := spans_of(args.jaeger, trace_id)) and time.monotonic() < deadline:
        time.sleep(1)
    if spans:
        show(spans)
    if gone := missing(spans):
        print(f"one_trace: trace {trace_id} never reached: {', '.join(gone)}")
        return 1
    if CUSTOMER in json.dumps(spans):
        print(f"one_trace: {CUSTOMER} is in the trace")
        return 1
    print(f"one_trace: {len(spans)} spans, one trace: {args.jaeger}/trace/{trace_id}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--jaeger", default="http://localhost:16686")
    parser.add_argument("--ticket-type", type=int, default=1)
    sys.exit(main(parser.parse_args()))
