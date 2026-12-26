import uuid

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models import F, Q


class Event(models.Model):
    name = models.CharField(max_length=200)
    venue = models.CharField(max_length=200)
    starts_at = models.DateTimeField()

    class Meta:
        ordering = ["starts_at"]

    def __str__(self):
        return self.name


class TicketType(models.Model):
    """One kind of ticket for one event, with its stock kept as counters.

    `held` is what sits in someone's basket, `sold` is what has been paid for.
    The counters are only ever changed by a single conditional UPDATE (see
    `tickets.inventory`), and the check constraints below are the last line:
    if a bug ever tried to sell seat 501 of 500, PostgreSQL refuses the write.
    """

    event = models.ForeignKey(Event, related_name="ticket_types", on_delete=models.CASCADE)
    name = models.CharField(max_length=100)
    price_cents = models.PositiveIntegerField()
    currency = models.CharField(max_length=3, default="EUR")
    capacity = models.PositiveIntegerField()
    held = models.PositiveIntegerField(default=0)
    sold = models.PositiveIntegerField(default=0)
    max_per_order = models.PositiveSmallIntegerField(default=10)

    class Meta:
        ordering = ["event", "price_cents"]
        constraints = [
            # PositiveIntegerField already makes PostgreSQL reject a negative
            # counter; this one rejects the oversell.
            models.CheckConstraint(
                condition=Q(held__lte=F("capacity") - F("sold")),
                name="ticket_type_never_oversold",
            ),
        ]

    def __str__(self):
        return f"{self.event} · {self.name}"

    def save(self, *args, **kwargs):
        """Everything but the counters.

        The admin changes a price by reading the row and writing all of it back.
        In the middle of a sale, that would undo every hold placed in between.
        """
        if not self._state.adding and kwargs.get("update_fields") is None:
            names = {field.name for field in self._meta.concrete_fields if not field.primary_key}
            kwargs["update_fields"] = names - {"held", "sold"}
        super().save(*args, **kwargs)

    @property
    def available(self):
        return self.capacity - self.held - self.sold


class Hold(models.Model):
    """Tickets set aside for one customer for a few minutes.

    A hold leaves ACTIVE exactly once. Every transition is written as
    `UPDATE ... WHERE status = 'active'`, so when the checkout and the expiry
    sweep race for the same hold, one of them updates a row and the other
    updates nothing, and only the winner touches the counters.
    """

    class Status(models.TextChoices):
        ACTIVE = "active"
        RELEASED = "released"
        EXPIRED = "expired"
        CONVERTED = "converted"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ticket_type = models.ForeignKey(TicketType, related_name="holds", on_delete=models.PROTECT)
    quantity = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            # The sweep asks for "active and past expires_at" every 30 seconds;
            # a partial index keeps that cheap however many old holds pile up.
            models.Index(
                fields=["expires_at"],
                condition=Q(status="active"),
                name="hold_active_expiry_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gte=1), name="hold_quantity_positive"),
        ]

    def __str__(self):
        return f"{self.quantity} × {self.ticket_type} ({self.status})"


class Order(models.Model):
    """A checked-out hold waiting for, or past, its payment.

    While an order is pending its tickets still count as held: checkout moves
    them from the basket to the order, it doesn't sell them. They become sold
    when the payment provider confirms the payment, and go back on sale if the
    payment fails or never arrives.
    """

    class Status(models.TextChoices):
        PENDING = "pending"
        PAID = "paid"
        FAILED = "failed"
        EXPIRED = "expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # One hold becomes at most one order, and the database is what says so.
    hold = models.OneToOneField(Hold, related_name="order", on_delete=models.PROTECT)
    ticket_type = models.ForeignKey(TicketType, related_name="orders", on_delete=models.PROTECT)
    quantity = models.PositiveSmallIntegerField()
    email = models.EmailField()
    amount_cents = models.PositiveIntegerField()
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    paid_at = models.DateTimeField(null=True, blank=True)
    # The provider took the money after the order had already expired and its
    # tickets had gone back on sale. Somebody owes this customer a refund.
    refund_due = models.BooleanField(default=False)
    confirmation_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["expires_at"],
                condition=Q(status="pending"),
                name="order_pending_expiry_idx",
            ),
        ]

    def __str__(self):
        return f"Order {self.pk}"


class WebhookEvent(models.Model):
    """Every payment event we have acted on, so a redelivery is a no-op."""

    event_id = models.CharField(max_length=100, unique=True)
    type = models.CharField(max_length=50)
    payload = models.JSONField()
    received_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.event_id


class FakePayment(models.Model):
    """The payment provider's own record of a payment.

    In real life this table lives at Adyen, Mollie or Stripe. It is here only
    so the whole thing runs with one `docker compose up`; our code reads it
    through `tickets.fakepay`, the way it would call a provider's API.
    """

    class Outcome(models.TextChoices):
        SUCCEEDED = "succeeded"
        DECLINED = "declined"

    order_id = models.UUIDField(unique=True)
    amount_cents = models.PositiveIntegerField()
    currency = models.CharField(max_length=3)
    outcome = models.CharField(max_length=10, choices=Outcome.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.outcome} {self.order_id}"


class IdempotencyKey(models.Model):
    """The first response to a checkout, kept so a retry gets the same answer.

    The row is inserted in the same transaction as the order. A second request
    with the same key blocks on the unique index until the first one commits
    or rolls back, so two clicks on "Pay" can't both get through.
    """

    key = models.CharField(max_length=255, unique=True)
    fingerprint = models.CharField(max_length=64)
    response_status = models.PositiveSmallIntegerField()
    response_body = models.JSONField(encoder=DjangoJSONEncoder)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.key
