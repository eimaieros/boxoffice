import time
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from tests.conftest import refreshed
from tickets import fakepay, inventory, payments, tasks
from tickets.models import FakePayment, Order, WebhookEvent

pytestmark = pytest.mark.django_db


def pending_order(ticket_type, quantity=2):
    return inventory.checkout(inventory.place_hold(ticket_type, quantity).pk, "ana@example.com")


def past_deadline(order):
    Order.objects.filter(pk=order.pk).update(expires_at=timezone.now() - timedelta(seconds=1))


def test_a_successful_payment_sells_the_tickets(standing, webhook):
    order = pending_order(standing)

    response = webhook(order)

    assert (response.status_code, response.json()) == (200, {"status": "processed"})
    assert refreshed(order).status == Order.Status.PAID
    assert order.paid_at is not None
    assert (refreshed(standing).held, standing.sold) == (0, 2)
    assert inventory.audit() == []


def test_a_failed_payment_puts_the_tickets_back(standing, webhook):
    order = pending_order(standing)

    webhook(order, "payment.failed")

    assert refreshed(order).status == Order.Status.FAILED
    assert (refreshed(standing).held, standing.sold) == (0, 0)
    assert inventory.audit() == []


def test_a_bad_signature_changes_nothing(standing, webhook):
    order = pending_order(standing)

    response = webhook(order, signature=f"t={int(time.time())},v1={'0' * 64}")

    assert response.status_code == 400
    assert refreshed(order).status == Order.Status.PENDING
    assert not WebhookEvent.objects.exists()


def test_a_signature_with_an_accent_in_it_is_only_a_bad_signature(standing, webhook):
    response = webhook(pending_order(standing), signature=f"t={int(time.time())},v1=é")

    assert response.status_code == 400


def test_an_event_about_something_that_isnt_an_order_is_refused(standing, webhook):
    """And not a 500, which the provider would send again for days."""
    response = webhook(pending_order(standing), order_id="not-a-uuid")

    assert response.status_code == 400
    assert not WebhookEvent.objects.exists()


def test_a_replayed_old_signature_is_rejected(standing, webhook):
    """A copy of a genuine request, captured and sent again later, must not count."""
    order = pending_order(standing)
    body = fakepay.encode(
        fakepay.event_for(
            FakePayment(
                order_id=order.pk,
                amount_cents=order.amount_cents,
                currency="EUR",
                outcome="succeeded",
            )
        )
    )
    stale = payments.sign(body, timestamp=time.time() - 3600)

    with pytest.raises(payments.InvalidSignature):
        payments.handle(body, stale)
    assert refreshed(order).status == Order.Status.PENDING


def test_the_same_event_delivered_twice_is_applied_once(standing, webhook):
    order = pending_order(standing)

    first = webhook(order, event_id="evt_1")
    again = webhook(order, event_id="evt_1")

    assert (first.json(), again.json()) == ({"status": "processed"}, {"status": "duplicate"})
    assert (refreshed(standing).held, standing.sold) == (0, 2)


def test_an_event_for_the_wrong_amount_is_rejected_and_not_remembered(standing, webhook):
    order = pending_order(standing)

    response = webhook(order, event_id="evt_wrong", amount_cents=1)

    assert response.status_code == 400
    assert refreshed(order).status == Order.Status.PENDING
    # Not stored, so a corrected delivery with the same id can still be applied.
    assert not WebhookEvent.objects.filter(event_id="evt_wrong").exists()


def test_an_event_for_an_unknown_order_is_404(standing, webhook):
    ghost = Order(pk=uuid.uuid4(), amount_cents=100, currency="EUR")

    assert webhook(ghost).status_code == 404


def test_money_that_arrives_after_expiry_is_flagged_for_a_refund(standing, webhook):
    """The tickets went back on sale and may be someone else's by now. We don't
    take them back; we owe this customer their money."""
    order = pending_order(standing)
    inventory.expire_order(order.pk)

    webhook(order)

    assert refreshed(order).status == Order.Status.EXPIRED
    assert order.refund_due is True
    assert (refreshed(standing).held, standing.sold) == (0, 0)


def test_a_lost_webhook_is_caught_by_asking_the_provider(standing):
    order = pending_order(standing)
    # The customer paid, but the webhook never arrived: in a test wrapped in a
    # transaction, the delivery queued on commit never runs.
    fakepay.pay(order.pk, "succeeded")
    past_deadline(order)

    assert tasks.expire_unpaid_orders.delay().get() == {"paid": 1}
    assert refreshed(order).status == Order.Status.PAID
    assert (refreshed(standing).held, standing.sold) == (0, 2)


def test_an_order_nobody_paid_expires_and_its_tickets_go_back(standing):
    order = pending_order(standing)
    past_deadline(order)

    assert tasks.expire_unpaid_orders.delay().get() == {"expired": 1}
    assert refreshed(order).status == Order.Status.EXPIRED
    assert (refreshed(standing).held, standing.sold) == (0, 0)
    assert inventory.audit() == []


def test_an_order_the_provider_chokes_on_doesnt_hold_up_the_rest(standing, monkeypatch):
    first, second = pending_order(standing), pending_order(standing)
    past_deadline(second)
    Order.objects.filter(pk=first.pk).update(expires_at=timezone.now() - timedelta(hours=1))
    lookup = fakepay.lookup

    def choke(order_id):
        if order_id == first.pk:
            raise ConnectionError("no answer")
        return lookup(order_id)

    monkeypatch.setattr(fakepay, "lookup", choke)

    assert tasks.expire_unpaid_orders.delay().get() == {"unsettled": 1, "expired": 1}
    assert refreshed(first).status == Order.Status.PENDING
    assert refreshed(second).status == Order.Status.EXPIRED


def test_orders_still_within_their_deadline_are_left_alone(standing):
    order = pending_order(standing)

    assert tasks.expire_unpaid_orders.delay().get() == {}
    assert refreshed(order).status == Order.Status.PENDING


def test_paying_through_fakepay_end_to_end(api, standing, django_capture_on_commit_callbacks):
    order = pending_order(standing)

    with django_capture_on_commit_callbacks(execute=True):
        first = api.post(
            f"/fakepay/orders/{order.pk}/pay/", {"outcome": "succeeded"}, format="json"
        )
        again = api.post(
            f"/fakepay/orders/{order.pk}/pay/", {"outcome": "succeeded"}, format="json"
        )

    assert (first.status_code, again.status_code) == (201, 200)
    assert refreshed(order).status == Order.Status.PAID
    # Paying twice is one payment and one event, not two.
    assert FakePayment.objects.count() == 1
    assert WebhookEvent.objects.count() == 1
    assert api.get(f"/api/orders/{order.pk}/").json()["pay_url"] is None


def test_paying_for_an_unknown_order_at_fakepay_is_404(api, db):
    response = api.post(
        f"/fakepay/orders/{uuid.uuid4()}/pay/", {"outcome": "succeeded"}, format="json"
    )
    assert response.status_code == 404
