# boxoffice

**Ticket sales that can't oversell.**

A ticketing backend. A customer puts tickets in a basket and has ten minutes to
check out; if they don't, the tickets go back on sale by themselves. Checkout can
be retried as often as a bad connection needs and still makes one order. The
order is paid when the payment provider says so in a signed webhook, and if that
webhook never arrives, the system asks the provider before giving the tickets
back. And if a bug ever tried to sell seat 501 of 500, PostgreSQL would refuse
the write.

[![CI](https://github.com/eimaieros/boxoffice/actions/workflows/ci.yml/badge.svg)](https://github.com/eimaieros/boxoffice/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![96 tests](https://img.shields.io/badge/tests-96-brightgreen)

Built with Django 6.1, Django REST Framework, PostgreSQL 16, Celery and Redis.
Traced with OpenTelemetry. Runs on Kubernetes, where CI deploys it in the middle
of a sale.

```bash
git clone <this-repo> && cd boxoffice
docker compose up
# → http://localhost:8000/api/events/
```

That starts PostgreSQL, Redis, the API, a Celery worker and Celery beat, and
seeds one event with three ticket types. A stand-in payment provider, fakepay,
runs inside the same stack (more on it [below](#payments)).

## Try it

```bash
# Two Standing tickets into a basket (ticket type 1 comes from the seed)
curl -s -X POST localhost:8000/api/holds/ -H 'Content-Type: application/json' \
     -d '{"ticket_type": 1, "quantity": 2}'
# → 201 {"id": "25b91527-…", "status": "active", "expires_at": "…", …}

# Check out. The key is yours to make up: one per checkout attempt.
curl -si -X POST localhost:8000/api/orders/ -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: 9d0e6b7a-1111-4c2e-9a51-2f6d1c3b7e42' \
     -d '{"hold": "25b91527-…", "email": "you@example.com"}'
# → 201 Created {"id": "b7bbf78f-…", "status": "pending", "pay_url": "/fakepay/orders/b7bbf78f-…/pay/", …}

# The same request again, as a client that never saw the first answer would send it
# → 201 Created, the same order, and the header  Idempotent-Replayed: true

# Pay at the provider. fakepay sends a signed webhook back to the API.
curl -s -X POST localhost:8000/fakepay/orders/b7bbf78f-…/pay/ \
     -H 'Content-Type: application/json' -d '{"outcome": "succeeded"}'
curl -s localhost:8000/api/orders/b7bbf78f-…/
# → {"status": "paid", "paid_at": "…", …}
```

The confirmation email is printed in the worker's log (`docker compose logs worker`).
Use `"outcome": "declined"` instead and the order fails and its tickets go back on sale.
To watch a hold expire, start with `HOLD_TTL_SECONDS=20 docker compose up`, place a
hold and don't pay: within half a minute of the deadline, beat sweeps it and the
tickets are back in `/api/events/`.

And with more buyers than tickets:

```bash
python tools/onsale.py --buyers 2000 --at-once 64
# → 500 held, 1500 sold out, 0 failed
```

---

## What's interesting here

| | |
|---|---|
| **No read-then-write** | Taking tickets and writing the hold is one SQL statement, with the condition on the `UPDATE`. Nothing in Python reads "1 left" and then decides, so two buyers can't both read it. |
| **The database refuses to oversell** | A `CHECK` constraint on the ticket type: `held <= capacity - sold`. It's the backstop for any code that ever skips the rule above. |
| **One winner per hold** | Every change of a hold's status is `UPDATE … WHERE status = 'active'`. Whoever changes the row adjusts the counters; whoever changes nothing gets told why. |
| **Checkout you can retry** | An `Idempotency-Key` header, stored in the same transaction as the order. A retry replays the first answer. A second request with the same key at the same instant waits on the unique index and replays too. |
| **Paid when the provider says so** | Payment arrives as a webhook signed with HMAC-SHA256 over the timestamp and the raw body. A bad or stale signature changes nothing; the same event delivered twice, even at the same instant, is applied once. |
| **Lost webhooks don't lose sales** | An order past its payment deadline isn't expired blindly: the system asks the provider first, and a payment it never heard about is still honoured. Money that arrives after the tickets went back on sale is flagged for a refund, never double-sold. |
| **Holds that expire on their own** | A beat task every 30 seconds with `FOR UPDATE SKIP LOCKED`, in batches. A request that is about to be refused sweeps its own ticket type first. |
| **Email after the payment commits, at least once** | Queued with `transaction.on_commit(…, robust=True)`, and a periodic task resends anything that never went out. |
| **An audit you can run** | `python manage.py audit_inventory` recounts `held` and `sold` from the rows and fails if a counter disagrees. |
| **Races tested for real** | The concurrency tests run threads with their own connections against PostgreSQL and commit for real. |
| **Measured under a sale** | 64 buyers at once after one ticket type: 122 holds a second became 553, by finding [what gave out first](#what-gives-out-first). |
| **Deployed in the middle of one** | CI puts it on a Kubernetes cluster, opens a sale and replaces every pod while it runs. No buyer may get an error, every order has to end up paid, and the stock has to add up. |
| **A payment is one trace** | From the customer's request through Redis, a worker, the webhook and Redis again, to the email. |

---

## How a ticket is kept from being sold twice

Stock is two counters on the ticket type: `held` (in someone's basket) and
`sold`. Taking two tickets is this, and nothing else:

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

One hold written: the tickets are yours. None: there weren't enough. Under READ
COMMITTED, if another transaction updated the same row first, PostgreSQL makes
this one wait for it to commit and then evaluates the `WHERE` again against the
row the other one wrote. The decision and the write are one statement, so there
is no gap between them for anyone to get into.

The `CHECK` constraint is there in case that rule is ever bypassed: a raw update
that tries `sold = capacity, held = 1` is rejected by the database
(`test_the_database_itself_refuses_to_oversell`).

## What gives out first

Every hold for one ticket type queues on that one row's lock, so for a
general-admission ticket at a big on-sale that row is the hot spot. This README
used to say so and add that I hadn't measured it.
[`tools/onsale.py`](tools/onsale.py) is how I did: 3,000 buyers, 64 at a time,
all after the same ticket type, over HTTP.

| Holds per second (p99) | PostgreSQL on the same machine | 1.5 ms away |
|---|---|---|
| As it was | 122 (672 ms) | 107 (828 ms) |
| Database connections kept open | 381 (266 ms) | 217 (506 ms) |
| And a hold in one statement | 553 (136 ms) | 497 (149 ms) |

**First it wasn't the row at all.** Django opens a database connection for every
request unless told otherwise, and opening one took 7 ms, against 4 ms for
everything else in the request. `CONN_MAX_AGE` keeps one per worker.

**Then it was the row, and the reason was mine.** The `UPDATE` and the `INSERT`
of the hold were two statements in a transaction, so the row stayed locked while
the `INSERT` and then the `COMMIT` crossed the network. With PostgreSQL 1.5 ms
away, one ticket type stopped at about 250 holds a second however many workers
were asking. As one statement, the lock never waits for the network, and the
same row takes about 1,900. Payments had a smaller version of the same thing, a
savepoint that did nothing but add a round trip: 214 a second became 330.

**Now it's Python.** The API runs out of CPU long before the row does. The lock
still costs something: the same buyers spread over 64 ticket types get 2,500.
Splitting a ticket type's stock over several rows would win that back, and I
haven't built it because nothing here needs it yet.

*The table: everything on one 2-core Linux machine, the buyers included, 16
gunicorn workers, PostgreSQL 16, median of three runs. The 1.5 ms is a proxy that
delays every packet. The numbers for a single row: `place_hold` and the webhook
handler called directly from 48 processes, through that proxy, without the API
in front.*

## Checkout and the Idempotency-Key

`POST /api/orders/` requires an `Idempotency-Key` header. The client makes one
up (a UUID) for each checkout attempt and sends the same one again only when
retrying that attempt.

1. **Validate first.** A malformed request isn't stored: nothing ran, so the
   client can fix it and use the same key.
2. **Insert the key row** in a transaction.
3. **Check out in the same transaction:** the hold goes from `active` to
   `converted` and the order is created as `pending`. The tickets stay in
   `held`: they move from the basket to the order, and only the payment makes
   them `sold`.
4. **Store the response in the key row** and commit.

Two requests with the same key at the same moment: the second `INSERT` waits on
the unique index until the first transaction ends. If the first committed, the
second gets a unique violation, reads the stored response and returns it with
`Idempotent-Replayed: true`. If the first rolled back, the second insert goes
through and that request runs the checkout itself. There is no moment where both
run.

What the checkout itself answers is stored and replayed too, refusals included:
a client that timed out on a 410 and retries hears 410 again. The same key with
a different body is a 422. Keys are kept for 24 hours.

The `hold` column on the order is also unique, so even two different keys for
the same hold (two browser tabs) end in one order and one 409.

## Holds that expire

A hold gets `expires_at` when it's created (`HOLD_TTL_SECONDS`, 600 by default).
Checkout only converts a hold that is `active` **and** before its `expires_at`,
so a hold past its time can't be paid even if the sweep hasn't reached it yet.
Correctness doesn't depend on when the sweep runs; only availability does.

The sweep (`tickets.tasks.expire_stale_holds`, every 30 seconds from beat):

- selects due holds with `FOR UPDATE SKIP LOCKED`, 500 at a time, one
  transaction per batch, so a backlog doesn't become one long transaction;
- skips any hold a checkout is converting at that instant, and two sweepers
  running side by side split the work instead of waiting on each other;
- gives the tickets back per ticket type in a fixed order. Whenever a
  transaction locks both a hold and its ticket type, the hold comes first,
  which is what keeps the sweep, the checkout and a release from deadlocking
  each other.

Between sweeps, a lapsed hold would still count as held. So when a hold request
is about to be refused, it sweeps that ticket type first and tries once more,
instead of saying "sold out" when it isn't.

When a checkout and the sweep race for the same hold, exactly one of them wins:
either an order exists and the tickets are held for it, or the hold is expired
and the tickets are back on sale. The test runs that race 15 times on every run.

## Payments

An order is `pending` until the payment provider tells us what happened. The
provider here is **fakepay**, a stand-in for Adyen, Mollie or Stripe
([`tickets/fakepay.py`](tickets/fakepay.py)). It records the customer's
payment on its side and sends a webhook back, at least once and with retries.
It shares the process and the database only so the demo stays one
`docker compose up`; our side ([`tickets/payments.py`](tickets/payments.py))
only knows it through the webhooks it receives and one function that asks
about a payment, the way it would call a real provider's API. In
`docker compose` the webhooks really travel over HTTP, from the worker to the
API.

**The webhook is signed.** The header is `t=<timestamp>,v1=<hex>`, an
HMAC-SHA256 of `"<timestamp>.<raw body>"` with a shared secret: the scheme
Stripe documents. The signature is checked over the exact bytes received,
compared in constant time, and refused if the timestamp is more than five
minutes off, so a captured request can't be replayed later.

**It is applied once.** The event id goes into a table with a unique index, in
the same transaction that applies the event. A redelivery finds the row and
does nothing; two copies arriving at the same instant are serialised by the
index, as with the `Idempotency-Key`. An event whose amount or currency doesn't
match the order is rejected and not remembered, so a corrected delivery can
still go through.

**Paid, failed, expired: one winner.** Each outcome is
`UPDATE … WHERE status = 'pending'`. Paid moves the tickets from `held` to
`sold`; failed and expired give them back. When a payment and the payment
deadline (`PAYMENT_TTL_SECONDS`, 15 minutes by default) arrive together, one of
them changes the row and the other changes nothing.

**When the webhook never comes.** A beat task looks at pending orders past
their deadline and, before expiring one, asks the provider about it. If the
customer did pay, the order is paid; only if the provider never saw a payment
do the tickets go back on sale. The question is asked outside any transaction,
and the outcome is the same guarded `UPDATE`, so a webhook landing at that
moment can't be applied twice.

**When the money comes too late.** If the payment lands after the order
expired, the tickets are not taken back from whoever has them now. The order is
flagged `refund_due` instead, for someone to refund. Issuing the refund is
not built.

## Confirmation emails: at least once

The email is sent by a Celery task queued with
`transaction.on_commit(…, robust=True)` when the payment is applied:

- **After the commit, never before.** No email for a payment that then rolled back.
- **`robust=True`.** If Redis is down at that moment, the webhook still gets its
  200 (a 5xx would make the provider resend an event we had already applied)
  and the error is logged.
- **The orders table is the outbox.** `send_pending_confirmations` runs every
  minute and queues the email for any order paid more than two minutes ago that
  doesn't have one yet.
- **Duplicate over missing.** The "sent" mark is written after the email goes
  out, so a worker that dies between the two will send it again. I'd rather a
  customer got their tickets twice than not at all.

## Following a payment

One request pays. What it sets off goes to a worker, back to the API and to a
worker again, and when a customer says the email never came, the question is
where it stopped.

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

That's one trace, with the queries left out here: when it started, how long it
took, and which process it was in. Celery carries the trace in the message's
headers and `urllib` in the webhook's. The full one is in Jaeger at
`localhost:16686`, and it's where the useless savepoint showed up.

Tracing is off, and not even imported, unless `OTEL_EXPORTER_OTLP_ENDPOINT` says
where to send it ([`boxoffice/tracing.py`](boxoffice/tracing.py)). Spans hold the
text of each query and never its values. CI buys a ticket, asks Jaeger for the
trace, and fails if a hop is missing or the customer's address is in it.

## On Kubernetes

```bash
kind create cluster
docker build -t boxoffice:dev . && kind load docker-image boxoffice:dev
kubectl apply -k k8s
tools/deploy_during_sale.sh
```

The last line is the point. It opens a sale from inside the cluster, where eight
buyers at a time hold, check out and pay for two minutes, and replaces every web
and worker pod while they do. It fails if one buyer gets an error, if an order
isn't confirmed as paid, or if the audit finds a ticket out of place. The first
time CI ran it, 10,455 simulated buyers got their ticket, none of them saw an
error and every order was paid. What makes it pass:

- **A pod keeps serving for five seconds after it's told to stop.** It is taken
  out of the Service at the same moment, but not every node hears about it at
  once, and until they do they send it buyers. I took the pause out to see if it
  mattered, and [58 of 6,203 buyers got an error](https://github.com/eimaieros/boxoffice/pull/2).
- **Readiness asks the database, liveness doesn't.** A pod that can't reach
  PostgreSQL gets no traffic. Restarting it wouldn't bring the database back.
- **New pods wait for the migrations** (`migrate --check`), which run once, in a
  Job, and not in every pod at the same time.
- **A worker finishes what it has** before it stops. If it's killed first, Redis
  only hands its tasks out again after an hour, but nothing waits for that: beat
  finds the missing email in the orders table within minutes, and asks the
  provider about the payment when its time runs out.

PostgreSQL and Redis are in there so the cluster stands on its own. Anywhere that
matters they'd be managed services.

## Tests

96 tests, all against PostgreSQL 16: CI runs them on a `postgres:16` service
container, along with `ruff` and a check that the migrations match the models.
One of them sends a webhook over real HTTP to a live server.

```bash
docker compose up -d db
pip install -r requirements-dev.txt
pytest -q
```

[`tests/test_concurrency.py`](tests/test_concurrency.py) and
[`tests/test_payment_races.py`](tests/test_payment_races.py) are the ones to
read. They run with `transaction=True`: every thread has its own connection and commits
for real, which is the only way row locks, unique indexes and `SKIP LOCKED`
behave as they do in production. Before trusting those tests I broke the code
on purpose to see them fail:

- the conditional `UPDATE` replaced by a read-then-write: the last-seats tests fail;
- the idempotency check done as "look the key up, then insert it": the
  double-click test fails;
- `FOR UPDATE SKIP LOCKED` taken out of the sweep: the checkout-against-sweep
  race fails most of the time;
- the `status = 'pending'` condition taken out of marking an order paid: the
  payment-against-expiry race fails;
- the webhook's event id checked with "look it up, then insert it": the test
  that delivers the same event six times at once fails.

## What it doesn't do

- **A real payment provider.** fakepay has no cards, no 3-D Secure and no
  payment page, only the two outcomes. Swapping it for Adyen, Mollie or Stripe
  means replacing `tickets/fakepay.py` and the signature check with theirs;
  the state machine, the dedupe and the reconciliation stay.
- **Refunds.** A late payment is flagged `refund_due`; nothing refunds it.
- **Accounts.** A hold's id is a random UUID and works as its bearer token. A
  real system ties holds to a session.
- **Seat maps.** General admission only: a ticket type is a count, not a set of
  numbered seats.
- **Queueing for an on-sale.** Nothing meters a surge: every request goes
  straight to the API, and past its limit they all get slower together.

## API

| | | |
|---|---|---|
| `GET` | `/api/events/` | Events, their ticket types and what's left |
| `GET` | `/api/events/{id}/` | One event |
| `POST` | `/api/holds/` | `{ticket_type, quantity}` → 201 · 409 `sold_out` or `sales_closed` · 400 above `max_per_order` |
| `GET` | `/api/holds/{id}/` | A hold and its status |
| `DELETE` | `/api/holds/{id}/` | Release → 204, also when already released or expired · 409 if checked out |
| `POST` | `/api/orders/` | `{hold, email}` + `Idempotency-Key` → 201 `pending` with `pay_url` · 410 `hold_expired` · 409 `hold_converted` or `hold_released` · 422 key reused · 400 no key |
| `GET` | `/api/orders/{id}/` | One order: `pending`, `paid`, `failed` or `expired`, and `refund_due` |
| `POST` | `/api/webhooks/payments/` | The provider's signed event → 200 `processed`, `duplicate` or `ignored` · 400 bad signature or amount · 404 unknown order |
| `POST` | `/fakepay/orders/{id}/pay/` | Plays the customer at the provider: `{"outcome": "succeeded" \| "declined"}` → 201, or 200 if already paid |
| `GET` | `/api/health/` | Database reachable |

## Layout

```
tickets/inventory.py     every change to stock: hold, release, sweep, checkout, audit
tickets/idempotency.py   run once per key, replay after
tickets/payments.py      verify a webhook, apply it once, ask the provider when one is lost
tickets/fakepay.py       the stand-in payment provider
tickets/tasks.py         the sweeps, webhook delivery, the confirmation email, the resend net
tickets/views.py         the HTTP layer, kept thin
boxoffice/tracing.py     OpenTelemetry, when there's somewhere to send it
k8s/                     what `kubectl apply -k` needs
tools/                   the sale, the trace check and the deploy in the middle
tests/                   test_concurrency.py and test_payment_races.py first
```

## License

MIT
