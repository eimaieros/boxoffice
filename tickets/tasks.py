from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from . import inventory
from .models import IdempotencyKey, Order

SWEEP_BATCH = 500


@shared_task
def expire_stale_holds():
    """Runs every 30 seconds from beat.

    One transaction per batch, so a backlog of thousands of lapsed holds
    doesn't become one long transaction holding thousands of row locks.
    """
    total = 0
    while True:
        expired = inventory.expire_holds(batch_size=SWEEP_BATCH)
        total += expired
        if expired < SWEEP_BATCH:
            return total


@shared_task(bind=True, max_retries=5)
def send_order_confirmation(self, order_id):
    """Email the confirmation. At least once, not exactly once.

    The flag is set after the email goes out, so a worker that dies in between
    sends it again on the retry. A ticket confirmation arriving twice is a
    shrug; one that never arrives is a support ticket.
    """
    order = Order.objects.select_related("ticket_type__event").get(pk=order_id)
    if order.confirmation_sent_at is not None:
        return False

    event = order.ticket_type.event
    try:
        send_mail(
            subject=f"Your tickets for {event.name}",
            message=(
                f"Order {order.pk}\n\n"
                f"{order.quantity} × {order.ticket_type.name}\n"
                f"{event.name}, {event.venue}\n"
                f"{event.starts_at:%A %d %B %Y, %H:%M} UTC\n\n"
                f"Total: {order.amount_cents / 100:.2f} {order.currency}\n"
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[order.email],
        )
    except OSError as exc:  # smtplib's errors are OSErrors too
        raise self.retry(exc=exc, countdown=2**self.request.retries * 30) from exc

    Order.objects.filter(pk=order.pk).update(confirmation_sent_at=timezone.now())
    return True


@shared_task
def send_pending_confirmations(older_than_seconds=120):
    """The safety net for confirmations that were never queued.

    `on_commit(..., robust=True)` means an order still succeeds when the
    broker is down at that moment; the orders table itself is the record of
    what still has to be sent.
    """
    cutoff = timezone.now() - timedelta(seconds=older_than_seconds)
    pending = Order.objects.filter(
        confirmation_sent_at__isnull=True, created_at__lte=cutoff
    ).values_list("pk", flat=True)[:200]
    for order_id in pending:
        send_order_confirmation.delay(str(order_id))
    return len(pending)


@shared_task
def purge_idempotency_keys():
    cutoff = timezone.now() - timedelta(seconds=settings.IDEMPOTENCY_KEY_TTL_SECONDS)
    deleted, _ = IdempotencyKey.objects.filter(created_at__lt=cutoff).delete()
    return deleted
