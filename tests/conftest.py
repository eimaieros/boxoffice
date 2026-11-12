import threading
from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from tickets.models import Event, TicketType


@pytest.fixture
def api():
    return APIClient()


@pytest.fixture
def event(db):
    return Event.objects.create(
        name="Test night", venue="Main hall", starts_at=timezone.now() + timedelta(days=7)
    )


@pytest.fixture
def make_ticket_type(event):
    def make(capacity=10, price_cents=2500, max_per_order=10, name="Standing"):
        return TicketType.objects.create(
            event=event,
            name=name,
            price_cents=price_cents,
            capacity=capacity,
            max_per_order=max_per_order,
        )

    return make


@pytest.fixture
def standing(make_ticket_type):
    return make_ticket_type()


@pytest.fixture
def race():
    """Start `n` threads at the same instant and collect what each returned or raised.

    Each thread gets its own database connection (Django keeps one per thread),
    so this is real contention inside PostgreSQL, not something the test fakes.
    """

    def run(n, fn):
        barrier = threading.Barrier(n)
        results = [None] * n

        def worker(i):
            try:
                barrier.wait()
                results[i] = fn(i)
            except Exception as exc:  # collected and asserted on by the test
                results[i] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        return results

    return run


def refreshed(obj):
    obj.refresh_from_db()
    return obj
