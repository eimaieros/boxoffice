from django.contrib import admin

from .models import Event, FakePayment, Hold, IdempotencyKey, Order, TicketType, WebhookEvent


class TicketTypeInline(admin.TabularInline):
    model = TicketType
    extra = 0
    # The counters belong to tickets.inventory. Editing them by hand here is
    # exactly the drift `manage.py audit_inventory` exists to catch.
    readonly_fields = ["held", "sold"]


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ["name", "venue", "starts_at"]
    inlines = [TicketTypeInline]


class ReadOnlyAdmin(admin.ModelAdmin):
    """To look at. Deleting a hold here would leave its tickets counted as held
    for good, and deleting a key or an event would let it happen twice."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Hold)
class HoldAdmin(ReadOnlyAdmin):
    list_display = ["id", "ticket_type", "quantity", "status", "expires_at"]
    list_filter = ["status"]


@admin.register(Order)
class OrderAdmin(ReadOnlyAdmin):
    list_display = ["id", "ticket_type", "quantity", "status", "refund_due", "created_at"]
    list_filter = ["status", "refund_due"]


@admin.register(IdempotencyKey)
class IdempotencyKeyAdmin(ReadOnlyAdmin):
    list_display = ["key", "response_status", "created_at"]


@admin.register(WebhookEvent)
class WebhookEventAdmin(ReadOnlyAdmin):
    list_display = ["event_id", "type", "received_at"]


@admin.register(FakePayment)
class FakePaymentAdmin(ReadOnlyAdmin):
    list_display = ["order_id", "outcome", "amount_cents", "created_at"]
