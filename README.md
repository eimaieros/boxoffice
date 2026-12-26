# boxoffice

**Ticket sales that can't oversell.**

A ticketing backend. You put tickets in a basket and have ten minutes to check
out; if you don't, they go back on sale by themselves. The order is paid when the
payment provider says so in a signed webhook, and if that webhook never arrives,
the system asks the provider before giving the tickets back. And if a bug ever
tried to sell seat 501 of 500, PostgreSQL would refuse the write.

[![CI](https://github.com/eimaieros/boxoffice/actions/workflows/ci.yml/badge.svg)](https://github.com/eimaieros/boxoffice/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

```bash
git clone https://github.com/eimaieros/boxoffice && cd boxoffice
docker compose up
# http://localhost:8000/api/events/
```

That starts PostgreSQL, Redis, the API, a Celery worker and Celery beat, with one
event on sale and a stand-in for the payment provider, called fakepay. It's
Django 6.1 with Django REST Framework.

## Try it

```bash
# Two Standing tickets into a basket (ticket type 1 comes from the seed)
curl -s -X POST localhost:8000/api/holds/ -H 'Content-Type: application/json' \
     -d '{"ticket_type": 1, "quantity": 2}'
# 201 {"id": "25b91527-…", "status": "active", "expires_at": "…", …}

# Check out. The key is yours to make up, one per attempt.
curl -si -X POST localhost:8000/api/orders/ -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: 9d0e6b7a-1111-4c2e-9a51-2f6d1c3b7e42' \
     -d '{"hold": "25b91527-…", "email": "you@example.com"}'
# 201 {"id": "b7bbf78f-…", "status": "pending", "pay_url": "/fakepay/orders/b7bbf78f-…/pay/", …}

# Send exactly the same thing again: the same order, with  Idempotent-Replayed: true

# Pay. fakepay sends a signed webhook back to the API.
curl -s -X POST localhost:8000/fakepay/orders/b7bbf78f-…/pay/ \
     -H 'Content-Type: application/json' -d '{"outcome": "succeeded"}'
curl -s localhost:8000/api/orders/b7bbf78f-…/
# {"status": "paid", "paid_at": "…", …}
```

The confirmation email is in the worker's log (`docker compose logs worker`). With
`"outcome": "declined"` the order fails and its tickets go back on sale. To watch a
hold run out, start with `HOLD_TTL_SECONDS=20 docker compose up`, place one and
don't pay.

And with more buyers than tickets:

```bash
python tools/onsale.py --buyers 2000 --at-once 64
# 500 held, 1500 sold out, 0 failed
```

## How a ticket is kept from being sold twice

Stock is two counters on the ticket type: `held`, in somebody's basket, and `sold`.
Taking two tickets is this, and nothing else:

```sql
WITH reserved AS (
    UPDATE tickets_tickettype
       SET held = held + 2
     WHERE id = 1
       AND held <= capacity - sold - 2
    RETURNING id
)
INSERT INTO tickets_hold (…)
SELECT … FROM reserved;
```

One hold written: the tickets are yours. None: there weren't enough. If somebody
else got to the row first, PostgreSQL makes this wait for them to commit and then
checks the `WHERE` again, against what they wrote. The decision and the write are
one statement, so nothing fits in between. Behind it there is a `CHECK` constraint,
`held <= capacity - sold`, for the day some code goes around it.

Holds and orders change the same way, with `UPDATE … WHERE status = 'active'`.
Whoever changes the row moves the tickets, and whoever changes nothing is told why.
So when a checkout and the end of its hold arrive together, one of them wins.

The admin did go around it. To change a price it read the row and wrote all of it
back, the counters too. 91 price changes in the middle of 1,200 holds left the
counter at 553, with the other 647 tickets ready to be sold again. Saving a ticket
type doesn't write its counters any more, and `python manage.py audit_inventory`
counts the rows and fails if a counter disagrees.

## What gives out first

Every buyer after the same ticket queues on that one row.
[`tools/onsale.py`](tools/onsale.py) opens a sale to see where it stops: 3,000
buyers, 64 at a time, all after the same ticket type, over HTTP.

| Holds per second (p99) | PostgreSQL on the same machine | 1.5 ms away |
|---|---|---|
| As it was | 122 (672 ms) | 107 (828 ms) |
| Database connections kept open | 381 (266 ms) | 217 (506 ms) |
| And a hold in one statement | 553 (136 ms) | 497 (149 ms) |

First it wasn't the row at all. Django opens a database connection for every request
unless told otherwise, and that took 7 ms, against 4 ms for everything else.

Then it was the row, and the reason was mine. The `UPDATE` and the `INSERT` of the
hold were two statements, so the row stayed locked while the `INSERT` and then the
`COMMIT` crossed the network. With PostgreSQL 1.5 ms away, one ticket type stopped at
about 250 holds a second, however many workers were asking. As one statement the lock
never waits for the network, and the same row takes about 1,900. Payments had a
smaller version of it, a savepoint that did nothing but add a round trip.

Now it's Python: the API runs out of CPU long before the row does. The lock still
costs something, because the same buyers spread over 64 ticket types get 2,500.
Splitting the stock over several rows would win that back, and nothing here needs it
yet.

*One 2-core Linux machine for everything, buyers included. 16 gunicorn workers,
PostgreSQL 16, median of three runs. The 1.5 ms is a proxy that delays every packet.
The numbers for one row call the code directly from 48 processes, without the API.*

## A checkout you can send again

On a bad connection the answer gets lost, and the customer presses the button again.
The `Idempotency-Key` header says that it's the same attempt. It is written in the
same transaction as the order, together with the answer. A second request with that
key waits on the unique index until the first one is done and gets the same answer,
refusals included. If the first one rolled back, the second does the work. The same
key with another body is a 422.

Two tabs with two different keys still end in one order and one 409: a hold can only
become one.

## Holds that run out

A hold that is past its time can't be paid for, even if nobody has swept it yet, so
when the sweep runs only changes how soon the tickets are back. It runs every 30
seconds, 500 holds at a time, with `FOR UPDATE SKIP LOCKED`: it leaves alone what a
checkout is changing at that moment, and two of them share the work. Before anyone is
told "sold out", the holds of that ticket type are swept once more.

## Getting paid

The webhook is signed the way Stripe documents, an HMAC-SHA256 of the time and the
exact bytes. A signature that is wrong or five minutes old changes nothing. The
event's id goes into a table with a unique index, in the transaction that applies it,
so the same event delivered twice is applied once. If the amount doesn't match the
order, it is refused and not remembered.

Webhooks get lost. Before an unpaid order expires, the provider is asked about it, and
if the customer did pay, the order is paid. If the money comes after the tickets went
back on sale, they stay with whoever has them now and the order is marked
`refund_due`.

The confirmation email is queued after the payment commits. The orders table is the
list of what still has to go out: every minute, whatever was paid more than two
minutes ago and has no email yet is queued again, whether the broker lost it or the
mail server was down. A worker that dies at the wrong moment sends it twice. I'd
rather a customer got their tickets twice than not at all.

fakepay ([`tickets/fakepay.py`](tickets/fakepay.py)) stands in for Adyen, Mollie or
Stripe. It shares the process and the database so that this stays one
`docker compose up`, but our side only knows it through its webhooks and one function
that asks about a payment.

## Following a payment

One request pays. What it sets off goes to a worker, back to the API and to a worker
again, and when a customer says the email never came, the question is where it
stopped.

```bash
docker compose -f docker-compose.yml -f docker-compose.tracing.yml up
python tools/one_trace.py
```

```
     0.0 ms     4.1 ms  web     POST fakepay/orders/<uuid:order_id>/pay/
     3.0 ms     0.9 ms  web       apply_async/tickets.tasks.deliver_webhook
     5.3 ms     7.3 ms  worker      run/tickets.tasks.deliver_webhook
     5.5 ms     6.8 ms  worker        POST
     6.1 ms     5.8 ms  web             POST api/webhooks/payments/
    11.0 ms     0.7 ms  web               apply_async/tickets.tasks.send_order_confirmation
    13.0 ms    13.8 ms  worker              run/tickets.tasks.send_order_confirmation
```

That's one OpenTelemetry trace: when each step started, how long it took and where it
ran. The queries are left out here and are all in Jaeger, at `localhost:16686`, without
their values. CI buys a ticket and fails if a step is missing or the customer's
address is in there. Without `OTEL_EXPORTER_OTLP_ENDPOINT` none of it is even imported.

## Replacing every pod in the middle of a sale

```bash
kind create cluster
docker build -t boxoffice:dev . && kind load docker-image boxoffice:dev
kubectl apply -k k8s
tools/deploy_during_sale.sh
```

The last line opens a sale from inside the cluster, where eight buyers at a time hold,
check out and pay for two minutes, and replaces every web and worker pod while they
do. It fails if one buyer gets an error, if an order isn't paid, or if the audit finds
a ticket out of place. The first time CI ran it, 10,455 simulated buyers got their
ticket and none of them saw an error.

What makes it pass is mostly five seconds. A pod that is told to stop keeps serving
for that long, because not every node hears at once that it's gone. I took the pause
out to see if it mattered, and [58 of 6,203 buyers got an
error](https://github.com/eimaieros/boxoffice/pull/2). The rest: a pod that can't
reach PostgreSQL gets no traffic but isn't restarted, new pods wait for the
migrations, and a worker finishes what it has before it stops.

## Tests

They run on PostgreSQL, in CI on 16 and on 19. With [uv](https://docs.astral.sh/uv/):

```bash
docker compose up -d db
uv run pytest
```

[`test_concurrency.py`](tests/test_concurrency.py) and
[`test_payment_races.py`](tests/test_payment_races.py) are the ones to read. Every
thread has its own connection and commits for real, or row locks and unique indexes
wouldn't behave as they do in production. I broke the code on purpose to see them
fail. With a read before the write, the last five seats went to ten buyers. With "look
the key up, then insert it", the second click of a double click got an error instead of
its order.

## What it doesn't do

- **Take real money.** fakepay has no cards and no payment page, only the two
  outcomes. A real provider replaces `tickets/fakepay.py` and the signature check.
- **Refund.** A late payment is marked `refund_due`, for a person to deal with.
- **Know who you are.** There are no accounts. A hold's id is a random UUID, and
  whoever has it can use it. So nobody is stopped from holding everything, ten
  tickets at a time.
- **Seats.** A ticket type is a number of tickets, not a map.
- **Queue people before the sale.** Every request goes straight to the API, and past
  its limit they all get slower together.

## API

| | | |
|---|---|---|
| `GET` | `/api/events/`, `/api/events/{id}/` | events, their ticket types and what's left |
| `POST` | `/api/holds/` | `{ticket_type, quantity}` → 201 · 409 `sold_out` or `sales_closed` · 400 above `max_per_order` |
| `GET` | `/api/holds/{id}/` | a hold and its status |
| `DELETE` | `/api/holds/{id}/` | give it back → 204, also if it was gone already · 409 if checked out |
| `POST` | `/api/orders/` | `{hold, email}` and `Idempotency-Key` → 201 `pending`, with `pay_url` · 410 `hold_expired` · 409 `hold_converted` or `hold_released` · 422 key reused · 400 no key |
| `GET` | `/api/orders/{id}/` | `pending`, `paid`, `failed` or `expired`, and `refund_due` |
| `POST` | `/api/webhooks/payments/` | a signed event → 200 `processed`, `duplicate` or `ignored` · 400 bad signature or amount · 404 unknown order |
| `POST` | `/fakepay/orders/{id}/pay/` | the customer at the provider: `{"outcome": "succeeded" \| "declined"}` |
| `GET` | `/api/health/` | the database answers |

MIT © [Rodrigo Figueiredo](https://rodrigofigueiredo.dev)
