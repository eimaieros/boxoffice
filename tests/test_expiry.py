from datetime import timedelta

import pytest
from django.utils import timezone

from tests.conftest import refreshed
from tickets import inventory, tasks
from tickets.models import Hold

pytestmark = pytest.mark.django_db


def test_the_sweep_expires_only_holds_past_their_time(standing):
    now = timezone.now()
    lapsed = inventory.place_hold(standing, 2, now=now - timedelta(hours=1))
    fresh = inventory.place_hold(standing, 3, now=now)

    assert inventory.expire_holds(now=now) == 1

    assert refreshed(lapsed).status == Hold.Status.EXPIRED
    assert refreshed(fresh).status == Hold.Status.ACTIVE
    assert refreshed(standing).held == 3


def test_sweeping_twice_gives_nothing_back_twice(standing):
    inventory.place_hold(standing, 2, now=timezone.now() - timedelta(hours=1))

    assert inventory.expire_holds() == 1
    assert inventory.expire_holds() == 0
    assert refreshed(standing).held == 0


def test_the_sweep_leaves_checked_out_and_released_holds_alone(standing):
    past = timezone.now() - timedelta(hours=1)
    sold = inventory.place_hold(standing, 1, now=past)
    inventory.checkout(sold.pk, "ana@example.com", now=past)
    released = inventory.place_hold(standing, 1, now=past)
    inventory.release_hold(released.pk)

    assert inventory.expire_holds() == 0
    # The checked-out ticket sits in an order waiting for payment.
    assert (refreshed(standing).held, standing.sold) == (1, 0)


def test_the_task_works_through_a_backlog_in_batches(standing, monkeypatch):
    monkeypatch.setattr(tasks, "SWEEP_BATCH", 2)
    past = timezone.now() - timedelta(hours=1)
    for _ in range(5):
        inventory.place_hold(standing, 1, now=past)

    assert tasks.expire_stale_holds.delay().get() == 5
    assert refreshed(standing).held == 0


def test_checkout_loses_to_a_sweep_that_got_there_first(standing):
    placed = inventory.place_hold(standing, 1, now=timezone.now() - timedelta(hours=1))
    inventory.expire_holds()

    with pytest.raises(inventory.HoldGone) as gone:
        inventory.checkout(placed.pk, "ana@example.com")

    assert gone.value.status == Hold.Status.EXPIRED
    assert (refreshed(standing).held, standing.sold) == (0, 0)
