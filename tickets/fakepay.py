"""A stand-in for the payment provider.

Plays the part Adyen, Mollie or Stripe would: it records the customer's
payment on its side, tells us about it with a signed webhook, delivered at
least once and retried if we don't answer, and answers when we ask about a
payment directly. It shares our process and database only so the demo is one
`docker compose up`; tickets.payments only ever talks to it through
`lookup()` and the webhooks it sends.
"""

import json
import uuid

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import FakePayment, Order


def lookup(order_id):
    """What the provider knows about the payment for this order, if anything."""
    return FakePayment.objects.filter(order_id=order_id).first()


def pay(order_id, outcome):
    """The customer finishes (or fails) paying on the provider's page.

    One payment per order: paying twice returns the first payment and sends
    nothing new, which is what a provider's own idempotency gives you.
    Returns (payment, created).
    """
    from .tasks import deliver_webhook

    order = Order.objects.get(pk=order_id)
    try:
        with transaction.atomic():
            payment = FakePayment.objects.create(
                order_id=order.pk,
                amount_cents=order.amount_cents,
                currency=order.currency,
                outcome=outcome,
            )
            transaction.on_commit(lambda: deliver_webhook.delay(event_for(payment)))
    except IntegrityError:
        return FakePayment.objects.get(order_id=order.pk), False
    return payment, True


def event_for(payment):
    succeeded = payment.outcome == FakePayment.Outcome.SUCCEEDED
    return {
        "id": f"evt_{uuid.uuid4().hex}",
        "type": "payment.succeeded" if succeeded else "payment.failed",
        "created": int(timezone.now().timestamp()),
        "data": {
            "order_id": str(payment.order_id),
            "amount_cents": payment.amount_cents,
            "currency": payment.currency,
        },
    }


def encode(event):
    return json.dumps(event, separators=(",", ":"), sort_keys=True).encode()
