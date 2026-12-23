"""Every change to ticket stock goes through this module.

The rules it keeps:

* The counters on TicketType only move inside a single UPDATE whose WHERE
  clause carries the condition. There is no read-then-write in Python, so there
  is nothing for a second request to slip between.
* A hold or an order changes status with `UPDATE ... WHERE status = <the
  one it must be in>`. Whoever updates the row owns the transition and is the
  only one who adjusts the counters, so a seat can't be given back, or sold,
  twice.
* When a transaction locks both a hold and its ticket type, it locks the hold
  first. Nothing here does it the other way round, which is what keeps the
  checkout, a release and the sweep from deadlocking each other.
"""

import uuid
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from .models import Hold, Order, TicketType


class InventoryError(Exception):
    code = "inventory_error"
    message = "That didn't work."


class SoldOut(InventoryError):
    code = "sold_out"
    message = "There aren't enough tickets left for that."


class SalesClosed(InventoryError):
    code = "sales_closed"
    message = "Sales for this event have closed."


class HoldGone(InventoryError):
    """The hold exists but can no longer be checked out or released."""

    def __init__(self, status):
        self.status = status
        self.code = f"hold_{status}"
        self.message = {
            Hold.Status.EXPIRED: "This hold has expired and the tickets went back on sale.",
            Hold.Status.RELEASED: "This hold was released.",
            Hold.Status.CONVERTED: "This hold has already been checked out.",
        }[status]
        super().__init__(self.message)


# Take the tickets and write the hold in one statement. The condition sits on
# the UPDATE itself: when two requests race for the same row, PostgreSQL makes
# the second one wait for the first to commit and then re-checks the WHERE
# clause against the row the first one wrote.
#
# One statement also means one round trip. The ticket type's row stays locked
# until the commit, and with the UPDATE and the INSERT sent separately it was
# locked while the network and Python did their part. At a big on-sale every
# buyer is in that queue.
PLACE_HOLD = """
    WITH reserved AS (
        UPDATE tickets_tickettype
           SET held = held + %(quantity)s
         WHERE id = %(ticket_type)s
           AND held <= capacity - sold - %(quantity)s
        RETURNING id
    )
    INSERT INTO tickets_hold (id, ticket_type_id, quantity, status, expires_at, created_at)
    SELECT %(id)s, id, %(quantity)s, %(status)s, %(expires_at)s, %(created_at)s
      FROM reserved
    RETURNING id, ticket_type_id, quantity, status, expires_at, created_at
"""


def _reserve(ticket_type_id, quantity, expires_at):
    """The new hold, or None if there weren't enough tickets left."""
    placed = Hold.objects.raw(
        PLACE_HOLD,
        {
            "id": uuid.uuid4(),
            "ticket_type": ticket_type_id,
            "quantity": quantity,
            "status": Hold.Status.ACTIVE,
            "expires_at": expires_at,
            "created_at": timezone.now(),
        },
    )
    return next(iter(placed), None)


def place_hold(ticket_type, quantity, now=None):
    now = now or timezone.now()
    if ticket_type.event.starts_at <= now:
        raise SalesClosed()

    expires_at = now + timedelta(seconds=settings.HOLD_TTL_SECONDS)
    hold = _reserve(ticket_type.pk, quantity, expires_at)
    # Holds that have lapsed but haven't been swept yet still count as held.
    # Sweep this ticket type now and try once more before telling someone it's
    # sold out when it isn't.
    if hold is None and expire_holds(now=now, ticket_type_id=ticket_type.pk):
        hold = _reserve(ticket_type.pk, quantity, expires_at)
    if hold is None:
        raise SoldOut()
    return hold


def release_hold(hold_id):
    """Give the tickets back. Safe to call twice; refuses a checked-out hold."""
    with transaction.atomic():
        hold = Hold.objects.get(pk=hold_id)
        released = Hold.objects.filter(pk=hold_id, status=Hold.Status.ACTIVE).update(
            status=Hold.Status.RELEASED
        )
        if released:
            TicketType.objects.filter(pk=hold.ticket_type_id).update(held=F("held") - hold.quantity)
            return True
        hold.refresh_from_db(fields=["status"])
        if hold.status == Hold.Status.CONVERTED:
            raise HoldGone(hold.status)
        return False


def expire_holds(now=None, ticket_type_id=None, batch_size=500):
    """Expire holds past their time and put the tickets back on sale.

    SKIP LOCKED lets two sweepers run side by side without waiting on each
    other, and leaves alone any hold a checkout is converting at that moment.
    Returns how many holds it expired.
    """
    now = now or timezone.now()
    with transaction.atomic():
        due = Hold.objects.filter(status=Hold.Status.ACTIVE, expires_at__lte=now)
        if ticket_type_id is not None:
            due = due.filter(ticket_type_id=ticket_type_id)
        rows = list(
            due.select_for_update(skip_locked=True)
            .order_by("expires_at")
            .values_list("pk", "ticket_type_id", "quantity")[:batch_size]
        )
        if not rows:
            return 0

        Hold.objects.filter(pk__in=[pk for pk, _, _ in rows]).update(status=Hold.Status.EXPIRED)
        per_type = defaultdict(int)
        for _, type_id, quantity in rows:
            per_type[type_id] += quantity
        # Same order every time, so two sweeps never wait on each other in a circle.
        for type_id in sorted(per_type):
            TicketType.objects.filter(pk=type_id).update(held=F("held") - per_type[type_id])
    return len(rows)


def checkout(hold_id, email, now=None):
    """Turn an active hold into an order waiting for payment, or raise HoldGone.

    The tickets stay in `held`: they move from the basket to the order, and
    only the payment provider's confirmation turns them into `sold`.
    """
    now = now or timezone.now()
    with transaction.atomic():
        converted = Hold.objects.filter(
            pk=hold_id, status=Hold.Status.ACTIVE, expires_at__gt=now
        ).update(status=Hold.Status.CONVERTED)
        hold = Hold.objects.select_related("ticket_type").get(pk=hold_id)
        if not converted:
            # Still "active" but past its time means the sweep hasn't reached
            # it yet. For the customer it has expired all the same.
            raise HoldGone(
                Hold.Status.EXPIRED if hold.status == Hold.Status.ACTIVE else hold.status
            )

        return Order.objects.create(
            hold=hold,
            ticket_type=hold.ticket_type,
            quantity=hold.quantity,
            email=email,
            amount_cents=hold.quantity * hold.ticket_type.price_cents,
            currency=hold.ticket_type.currency,
            expires_at=now + timedelta(seconds=settings.PAYMENT_TTL_SECONDS),
        )


def mark_paid(order_id, now=None):
    """The provider says the money arrived. Returns the order's status after.

    If the order was still pending, its tickets are sold. If it had already
    expired or failed, the tickets are back on sale and may belong to someone
    else by now, so they are not taken back: the order is flagged for a refund.
    """
    from .tasks import send_order_confirmation

    now = now or timezone.now()
    # No savepoint: the webhook that calls this is already in a transaction,
    # and closing one here is another round trip with the ticket type locked.
    with transaction.atomic(savepoint=False):
        paid = Order.objects.filter(pk=order_id, status=Order.Status.PENDING).update(
            status=Order.Status.PAID, paid_at=now
        )
        order = Order.objects.get(pk=order_id)
        if paid:
            TicketType.objects.filter(pk=order.ticket_type_id).update(
                held=F("held") - order.quantity,
                sold=F("sold") + order.quantity,
            )
            # After the commit, never before: an email for a payment that then
            # rolls back is worse than no email. robust=True because a broker
            # that's down must not turn a paid order into a failed webhook; the
            # periodic task picks up anything that didn't go out.
            transaction.on_commit(lambda: send_order_confirmation.delay(str(order.pk)), robust=True)
        elif order.status in (Order.Status.EXPIRED, Order.Status.FAILED) and not order.refund_due:
            Order.objects.filter(pk=order_id).update(refund_due=True)
            order.refund_due = True
        return order.status


def mark_failed(order_id):
    """The provider says the payment failed: give the tickets back."""
    with transaction.atomic(savepoint=False):
        failed = Order.objects.filter(pk=order_id, status=Order.Status.PENDING).update(
            status=Order.Status.FAILED
        )
        order = Order.objects.get(pk=order_id)
        if failed:
            TicketType.objects.filter(pk=order.ticket_type_id).update(
                held=F("held") - order.quantity
            )
        return order.status


def expire_order(order_id):
    """Give back the tickets of an order whose payment never came."""
    with transaction.atomic():
        expired = Order.objects.filter(pk=order_id, status=Order.Status.PENDING).update(
            status=Order.Status.EXPIRED
        )
        if expired:
            order = Order.objects.get(pk=order_id)
            TicketType.objects.filter(pk=order.ticket_type_id).update(
                held=F("held") - order.quantity
            )
        return bool(expired)


def audit():
    """Recount held and sold from the rows and compare with the counters.

    held is what sits in active holds plus what sits in orders waiting for
    payment; sold is what is in paid orders. Returns a list of
    (ticket_type, counted_held, counted_sold) for every type whose counters
    disagree. Empty means consistent. The counting happens in PostgreSQL, so
    this stays a handful of queries however many orders there are.
    """

    def totals(queryset):
        return dict(
            queryset.values("ticket_type")
            .annotate(total=Sum("quantity"))
            .values_list("ticket_type", "total")
        )

    in_holds = totals(Hold.objects.filter(status=Hold.Status.ACTIVE))
    in_pending = totals(Order.objects.filter(status=Order.Status.PENDING))
    sold = totals(Order.objects.filter(status=Order.Status.PAID))

    drift = []
    for ticket_type in TicketType.objects.select_related("event").order_by("pk"):
        counted = (
            in_holds.get(ticket_type.pk, 0) + in_pending.get(ticket_type.pk, 0),
            sold.get(ticket_type.pk, 0),
        )
        if (ticket_type.held, ticket_type.sold) != counted:
            drift.append((ticket_type, *counted))
    return drift
