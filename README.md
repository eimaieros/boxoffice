# boxoffice

**Ticket sales that can't oversell.**

A ticketing backend. A customer puts tickets in a basket and has ten minutes to
pay; if they don't, the tickets go back on sale by themselves. Checkout can be
retried as often as a bad connection needs and still makes one order. And if a
bug ever tried to sell seat 501 of 500, PostgreSQL would refuse the write.

[![CI](https://github.com/eimaieros/boxoffice/actions/workflows/ci.yml/badge.svg)](https://github.com/eimaieros/boxoffice/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![62 tests](https://img.shields.io/badge/tests-62-brightgreen)

Built with Django 5.2 (LTS), Django REST Framework, PostgreSQL 16, Celery and Redis.

```bash
git clone <this-repo> && cd boxoffice
docker compose up
# → http://localhost:8000/api/events/
```

That starts PostgreSQL, Redis, the API, a Celery worker and Celery beat, and
seeds one event with three ticket types.

## Try it

```bash
# Two Standing tickets into a basket (ticket type 1 comes from the seed)
curl -s -X POST localhost:8000/api/holds/ -H 'Content-Type: application/json' \
     -d '{"ticket_type": 1, "quantity": 2}'
# → 201 {"id": "25b91527-…", "status": "active", "expires_at": "…", …}

# Pay. The key is yours to make up: one per checkout attempt.
curl -si -X POST localhost:8000/api/orders/ -H 'Content-Type: application/json' \
     -H 'Idempotency-Key: 9d0e6b7a-1111-4c2e-9a51-2f6d1c3b7e42' \
     -d '{"hold": "25b91527-…", "email": "you@example.com"}'
# → 201 Created, the order

# The same request again, as a client that never saw the first answer would send it
# → 201 Created, the same order, and the header  Idempotent-Replayed: true
```

The confirmation email is printed in the worker's log (`docker compose logs worker`).
To watch a hold expire, start with `HOLD_TTL_SECONDS=20 docker compose up`, place a
hold and don't pay: within half a minute of the deadline, beat sweeps it and the
tickets are back in `/api/events/`.

---

## What's interesting here

| | |
|---|---|
| **No read-then-write** | Taking tickets is one conditional `UPDATE`. Nothing in Python reads "1 left" and then decides, so two buyers can't both read it. |
| **The database refuses to oversell** | A `CHECK` constraint on the ticket type: `held <= capacity - sold`. It's the backstop for any code that ever skips the rule above. |
| **One winner per hold** | Every change of a hold's status is `UPDATE … WHERE status = 'active'`. Whoever changes the row adjusts the counters; whoever changes nothing gets told why. |
| **Checkout you can retry** | An `Idempotency-Key` header, stored in the same transaction as the order. A retry replays the first answer. A second request with the same key at the same instant waits on the unique index and replays too. |
| **Holds that expire on their own** | A beat task every 30 seconds with `FOR UPDATE SKIP LOCKED`, in batches. A request that is about to be refused sweeps its own ticket type first. |
| **Email after commit, at least once** | Queued with `transaction.on_commit(…, robust=True)`, and a periodic task resends anything that never went out. |
| **An audit you can run** | `python manage.py audit_inventory` recounts `held` and `sold` from the rows and fails if a counter disagrees. |
| **Races tested for real** | The concurrency tests run threads with their own connections against PostgreSQL and commit for real. |

---

## How a ticket is kept from being sold twice

Stock is two counters on the ticket type: `held` (in someone's basket) and
`sold`. Taking two tickets is this, and nothing else:

```sql
UPDATE tickets_tickettype
   SET held = held + 2
 WHERE id = 1
   AND held <= capacity - sold - 2;
```

One row updated: the tickets are yours. None: there weren't enough. Under READ
COMMITTED, if another transaction updated the same row first, PostgreSQL makes
this one wait for it to commit and then evaluates the `WHERE` again against the
row the other one wrote. The decision and the write are one statement, so there
is no gap between them for anyone to get into.

The `CHECK` constraint is there in case that rule is ever bypassed: a raw update
that tries `sold = capacity, held = 1` is rejected by the database
(`test_the_database_itself_refuses_to_oversell`).

**The cost.** Every hold for one ticket type queues on that one row's lock. For
a general-admission ticket at a big on-sale, that row is the hot spot. I haven't
measured where it gives out. The usual fix is to split a ticket type's stock
across several rows and pick one per request; I haven't built it.

## Checkout and the Idempotency-Key

`POST /api/orders/` requires an `Idempotency-Key` header. The client makes one
up (a UUID) for each checkout attempt and sends the same one again only when
retrying that attempt.

1. **Validate first.** A malformed request isn't stored: nothing ran, so the
   client can fix it and use the same key.
2. **Insert the key row** in a transaction.
3. **Check out in the same transaction:** the hold goes from `active` to
   `converted`, `held` moves to `sold`, the order is created.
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
either an order exists and the tickets are sold, or the hold is expired and the
tickets are back on sale. The test runs that race 15 times on every run.

## Confirmation emails: at least once

The email is sent by a Celery task queued with
`transaction.on_commit(…, robust=True)`:

- **After the commit, never before.** No email for an order that then rolled back.
- **`robust=True`.** If Redis is down at that moment, the order is still a 201
  and the error is logged.
- **The orders table is the outbox.** `send_pending_confirmations` runs every
  minute and queues the email for any order older than two minutes that doesn't
  have one yet.
- **Duplicate over missing.** The "sent" mark is written after the email goes
  out, so a worker that dies between the two will send it again. I'd rather a
  customer got their tickets twice than not at all.

## Tests

62 tests, all against PostgreSQL 16: CI runs them on a `postgres:16` service
container, along with `ruff` and a check that the migrations match the models.

```bash
docker compose up -d db
pip install -r requirements-dev.txt
pytest -q
```

[`tests/test_concurrency.py`](tests/test_concurrency.py) is the one to read. It
runs with `transaction=True`: every thread has its own connection and commits
for real, which is the only way row locks, unique indexes and `SKIP LOCKED`
behave as they do in production. Before trusting those tests I broke the code
on purpose to see them fail:

- the conditional `UPDATE` replaced by a read-then-write: the last-seats tests fail;
- the idempotency check done as "look the key up, then insert it": the
  double-click test fails;
- `FOR UPDATE SKIP LOCKED` taken out of the sweep: the checkout-against-sweep
  race fails most of the time.

## What it doesn't do

- **Payments.** Checkout is where a payment provider would go, and that is its
  own problem: the charge happens outside the database transaction, so it needs
  the provider's own idempotency key and a way to reconcile a charge that went
  through with an order that didn't commit. Here an order is confirmed when its
  hold converts.
- **Accounts.** A hold's id is a random UUID and works as its bearer token. A
  real system ties holds to a session.
- **Seat maps.** General admission only: a ticket type is a count, not a set of
  numbered seats.
- **Queueing for an on-sale.** Nothing meters a surge; every request goes
  straight to the row lock described above.

## API

| | | |
|---|---|---|
| `GET` | `/api/events/` | Events, their ticket types and what's left |
| `GET` | `/api/events/{id}/` | One event |
| `POST` | `/api/holds/` | `{ticket_type, quantity}` → 201 · 409 `sold_out` or `sales_closed` · 400 above `max_per_order` |
| `GET` | `/api/holds/{id}/` | A hold and its status |
| `DELETE` | `/api/holds/{id}/` | Release → 204, also when already released or expired · 409 if checked out |
| `POST` | `/api/orders/` | `{hold, email}` + `Idempotency-Key` → 201 · 410 `hold_expired` · 409 `hold_converted` or `hold_released` · 422 key reused · 400 no key |
| `GET` | `/api/orders/{id}/` | One order |
| `GET` | `/api/health/` | Database reachable |

## Layout

```
tickets/inventory.py     every change to stock: hold, release, sweep, checkout, audit
tickets/idempotency.py   run once per key, replay after
tickets/tasks.py         the sweep, the confirmation email, the resend net, key purge
tickets/views.py         the HTTP layer, kept thin
tests/                   test_concurrency.py first
```

## License

MIT
