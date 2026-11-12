"""Payment events racing the expiry sweep and each other, on real threads."""

import pytest

from tests.conftest import refreshed
from tickets import fakepay, inventory, payments
from tickets.models import FakePayment, Order, WebhookEvent

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("attempt", range(15))
def test_payment_and_expiry_racing_for_one_order_have_one_outcome(standing, race, attempt):
    order = inventory.checkout(inventory.place_hold(standing, 2).pk, "ana@example.com")

    def contender(i):
        return inventory.mark_paid(order.pk) if i == 0 else inventory.expire_order(order.pk)

    race(2, contender)

    order = refreshed(order)
    if order.status == Order.Status.PAID:
        assert (refreshed(standing).held, standing.sold) == (0, 2)
        assert not order.refund_due
    else:
        # Expiry got there first: the tickets went back, and the money is owed back.
        assert order.status == Order.Status.EXPIRED
        assert order.refund_due
        assert (refreshed(standing).held, standing.sold) == (0, 0)
    assert inventory.audit() == []


def test_the_same_event_arriving_twice_at_once_is_applied_once(standing, race):
    order = inventory.checkout(inventory.place_hold(standing, 2).pk, "ana@example.com")
    payment = FakePayment(
        order_id=order.pk, amount_cents=order.amount_cents, currency="EUR", outcome="succeeded"
    )
    body = fakepay.encode(fakepay.event_for(payment))
    header = payments.sign(body)

    results = race(6, lambda i: payments.handle(body, header))

    assert sorted(results) == ["duplicate"] * 5 + ["processed"]
    assert WebhookEvent.objects.count() == 1
    assert (refreshed(standing).held, standing.sold) == (0, 2)


def test_webhooks_cross_the_network_when_a_url_is_set(standing, live_server, settings):
    order = inventory.checkout(inventory.place_hold(standing, 1).pk, "ana@example.com")
    payment = fakepay.lookup(order.pk) or FakePayment.objects.create(
        order_id=order.pk, amount_cents=order.amount_cents, currency="EUR", outcome="succeeded"
    )
    settings.FAKEPAY_WEBHOOK_URL = f"{live_server.url}/api/webhooks/payments/"
    settings.ALLOWED_HOSTS = ["*"]

    from tickets.tasks import deliver_webhook

    assert deliver_webhook.delay(fakepay.event_for(payment)).get() == 200
    assert refreshed(order).status == Order.Status.PAID
