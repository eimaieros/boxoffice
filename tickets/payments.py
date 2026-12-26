"""Our side of the payment provider: verify its webhooks, act on them once,
and ask it directly when a webhook never arrives.

The signature scheme is the one Stripe documents, and Adyen and Mollie use
the same idea: an HMAC-SHA256 of "<timestamp>.<raw body>" with a shared
secret, sent as `t=<timestamp>,v1=<hex>`. The timestamp is inside the signed
string, so an old request can't be replayed with a fresh time.
"""

import hashlib
import hmac
import json
import time
import uuid

from django.conf import settings
from django.db import IntegrityError, transaction

from . import fakepay, inventory
from .models import Order, WebhookEvent

SIGNATURE_HEADER = "Fakepay-Signature"
TOLERANCE_SECONDS = 300


class InvalidSignature(Exception):
    pass


class InvalidEvent(Exception):
    pass


def sign(body, timestamp=None, secret=None):
    timestamp = int(timestamp if timestamp is not None else time.time())
    secret = secret or settings.PAYMENT_WEBHOOK_SECRET
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify(body, header, now=None, secret=None):
    try:
        parts = dict(item.split("=", 1) for item in (header or "").split(","))
        timestamp = int(parts["t"])
        received = parts["v1"]
    except (KeyError, ValueError) as exc:
        raise InvalidSignature("Malformed signature header.") from exc
    now = int(now if now is not None else time.time())
    if abs(now - timestamp) > TOLERANCE_SECONDS:
        raise InvalidSignature("Signature timestamp is outside the tolerance.")
    expected = sign(body, timestamp=timestamp, secret=secret).split("v1=", 1)[1]
    # compare_digest takes the same time however many characters match. As bytes,
    # because it won't compare a string with an accent in it.
    if not hmac.compare_digest(expected.encode(), received.encode()):
        raise InvalidSignature("Signature does not match.")


def handle(body, header):
    """Verify, parse and apply one webhook. Returns "processed" or "duplicate"."""
    verify(body, header)
    try:
        event = json.loads(body)
        event_id, event_type = event["id"], event["type"]
        data = event["data"]
        order_id = uuid.UUID(data["order_id"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise InvalidEvent("Unreadable event.") from exc
    if event_type not in ("payment.succeeded", "payment.failed"):
        return "ignored"

    with transaction.atomic():
        # Same trick as the Idempotency-Key: the row is inserted in the
        # transaction that applies the event. A redelivery that arrives while
        # the first copy is being processed waits on the unique index, then
        # finds the row and does nothing.
        try:
            with transaction.atomic():
                WebhookEvent.objects.create(event_id=event_id, type=event_type, payload=event)
        except IntegrityError:
            return "duplicate"

        order = Order.objects.get(pk=order_id)  # Order.DoesNotExist -> 404
        if (data.get("amount_cents"), data.get("currency")) != (order.amount_cents, order.currency):
            raise InvalidEvent("Amount or currency does not match the order.")
        if event_type == "payment.succeeded":
            inventory.mark_paid(order.pk)
        else:
            inventory.mark_failed(order.pk)
    return "processed"


def reconcile(order):
    """Settle a pending order past its deadline by asking the provider.

    Webhooks get lost. Before giving the tickets back, ask whether the money
    arrived anyway: if it did, the order is paid; if the provider never saw a
    payment, it expires. The question is asked outside any transaction, and
    each outcome is a guarded UPDATE, so a webhook landing at the same moment
    can't be applied twice.
    """
    payment = fakepay.lookup(order.pk)
    if payment is not None and payment.outcome == payment.Outcome.SUCCEEDED:
        return inventory.mark_paid(order.pk)
    if payment is not None:
        return inventory.mark_failed(order.pk)
    return Order.Status.EXPIRED if inventory.expire_order(order.pk) else order.status
