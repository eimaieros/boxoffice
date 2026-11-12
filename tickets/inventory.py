"""Every change to ticket stock goes through this module.

The rules it keeps:

* The counters on TicketType only move inside a single UPDATE whose WHERE
  clause carries the condition. There is no read-then-write in Python, so there
  is nothing for a second request to slip between.
* A hold changes status with `UPDATE ... WHERE status = 'active'`. Whoever
  updates the row owns the transition and is the only one who adjusts the
  counters, so a seat can't be given back twice.
* When a transaction locks both a hold and its ticket type, it locks the hold
  first. Nothing here does it the other way round, which is what keeps the
  checkout, a release and the sweep from deadlocking each other.
"""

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


def _reserve(ticket_type_id, quantity):
    # The condition sits on the UPDATE itself. When two requests race for the
    # same row, PostgreSQL makes the second one wait for the first to commit
    # and then re-checks the WHERE clause against the row the first one wrote.
    return (
        TicketType.objects.filter(
            pk=ticket_type_id,
            held__lte=F("capacity") - F("sold") - quantity,
        ).update(held=F("held") + quantity)
        == 1
    )


def place_hold(ticket_type, quantity, now=None):
    now = now or timezone.now()
    if ticket_type.event.starts_at <= now:
        raise SalesClosed()

    with transaction.atomic():
        if not _reserve(ticket_type.pk, quantity):
            # Holds that have lapsed but haven't been swept yet still count as
            # held. Sweep this ticket type now and try once more before telling
            # someone it's sold out when it isn't.
            if not expire_holds(now=now, ticket_type_id=ticket_type.pk) or not _reserve(
                ticket_type.pk, quantity
            ):
                raise SoldOut()
        return Hold.objects.create(
            ticket_type=ticket_type,
            quantity=quantity,
            expires_at=now + timedelta(seconds=settings.HOLD_TTL_SECONDS),
        )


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
    """Turn an active hold into a confirmed order, or raise HoldGone."""
    from .tasks import send_order_confirmation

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

        TicketType.objects.filter(pk=hold.ticket_type_id).update(
            held=F("held") - hold.quantity,
            sold=F("sold") + hold.quantity,
        )
        order = Order.objects.create(
            hold=hold,
            ticket_type=hold.ticket_type,
            quantity=hold.quantity,
            email=email,
            amount_cents=hold.quantity * hold.ticket_type.price_cents,
            currency=hold.ticket_type.currency,
        )
        # After the commit, never before: an email for an order that then rolls
        # back is worse than no email. robust=True because a broker that's down
        # must not turn a confirmed order into a 500; the periodic task picks
        # up anything that didn't go out.
        transaction.on_commit(lambda: send_order_confirmation.delay(str(order.pk)), robust=True)
    return order


def audit():
    """Recount held and sold from the rows and compare with the counters.

    Returns a list of (ticket_type, counted_held, counted_sold) for every type
    whose counters disagree with its holds and orders. Empty means consistent.
    The counting happens in PostgreSQL, so this stays one query per table
    however many orders there are.
    """
    held = dict(
        Hold.objects.filter(status=Hold.Status.ACTIVE)
        .values("ticket_type")
        .annotate(total=Sum("quantity"))
        .values_list("ticket_type", "total")
    )
    sold = dict(
        Order.objects.values("ticket_type")
        .annotate(total=Sum("quantity"))
        .values_list("ticket_type", "total")
    )

    drift = []
    for ticket_type in TicketType.objects.select_related("event").order_by("pk"):
        counted = (held.get(ticket_type.pk, 0), sold.get(ticket_type.pk, 0))
        if (ticket_type.held, ticket_type.sold) != counted:
            drift.append((ticket_type, *counted))
    return drift
