"""Real races against real PostgreSQL.

These run with transaction=True: every thread commits for real on its own
connection, which is the only way locks, unique indexes and SKIP LOCKED
behave the way they do in production. A test wrapped in one transaction
would pass whether or not any of this worked.
"""

import uuid
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from tests.conftest import refreshed
from tickets import inventory
from tickets.models import Hold, Order

pytestmark = pytest.mark.django_db(transaction=True)


def test_the_last_seats_go_to_exactly_that_many_buyers(make_ticket_type, race):
    five_left = make_ticket_type(capacity=5)

    results = race(25, lambda i: inventory.place_hold(five_left, 1))

    holds = [r for r in results if isinstance(r, Hold)]
    refused = [r for r in results if isinstance(r, inventory.SoldOut)]
    assert (len(holds), len(refused)) == (5, 20)
    assert refreshed(five_left).held == 5
    assert inventory.audit() == []


def test_mixed_quantities_never_oversell_and_never_refuse_without_reason(make_ticket_type, race):
    ten_left = make_ticket_type(capacity=10)
    quantities = [1, 2, 3] * 6

    results = race(len(quantities), lambda i: inventory.place_hold(ten_left, quantities[i]))

    assert all(isinstance(r, (Hold, inventory.SoldOut)) for r in results), results
    granted = sum(q for q, r in zip(quantities, results, strict=True) if isinstance(r, Hold))
    left = refreshed(ten_left).available
    assert ten_left.held == granted <= 10
    # Stock only goes down in this test, so a refusal is only correct if even
    # now there isn't enough left for what that request asked for.
    for quantity, result in zip(quantities, results, strict=True):
        if isinstance(result, inventory.SoldOut):
            assert left < quantity


def test_a_double_click_on_pay_makes_one_order(standing, race):
    placed = inventory.place_hold(standing, 2)
    key = str(uuid.uuid4())

    def pay(i):
        return Client().post(
            "/api/orders/",
            {"hold": str(placed.pk), "email": "ana@example.com"},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    responses = race(8, pay)

    assert {r.status_code for r in responses} == {201}
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.has_header("Idempotent-Replayed") for r in responses) == 7
    assert Order.objects.count() == 1
    assert (refreshed(standing).held, standing.sold) == (2, 0)


def test_two_tabs_with_different_keys_still_make_one_order(standing, race):
    placed = inventory.place_hold(standing, 2)

    def pay(i):
        return Client().post(
            "/api/orders/",
            {"hold": str(placed.pk), "email": "ana@example.com"},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

    responses = race(8, pay)

    assert sorted(r.status_code for r in responses) == [201] + [409] * 7
    assert Order.objects.count() == 1
    assert (refreshed(standing).held, standing.sold) == (2, 0)


@pytest.mark.parametrize("attempt", range(15))
def test_checkout_and_sweep_racing_for_one_hold_have_exactly_one_winner(standing, race, attempt):
    deadline = timezone.now()
    placed = inventory.place_hold(standing, 2, now=deadline - timedelta(minutes=10))

    def contender(i):
        if i == 0:
            return inventory.checkout(
                placed.pk, "ana@example.com", now=deadline - timedelta(seconds=1)
            )
        return inventory.expire_holds(now=deadline + timedelta(seconds=1))

    checkout_result, sweep_result = race(2, contender)

    if isinstance(checkout_result, Order):
        assert sweep_result == 0
        assert (refreshed(standing).held, standing.sold) == (2, 0)
    else:
        assert isinstance(checkout_result, inventory.HoldGone)
        assert sweep_result == 1
        assert (refreshed(standing).held, standing.sold) == (0, 0)
    assert inventory.audit() == []


def test_two_sweepers_split_the_work_instead_of_doubling_it(standing, race):
    past = timezone.now() - timedelta(hours=1)
    for _ in range(10):
        inventory.place_hold(standing, 1, now=past)

    results = race(2, lambda i: inventory.expire_holds())

    assert sum(results) == 10
    assert refreshed(standing).held == 0
    assert Hold.objects.filter(status=Hold.Status.EXPIRED).count() == 10
