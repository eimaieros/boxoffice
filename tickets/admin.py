from django.contrib import admin

from .models import Event, Hold, IdempotencyKey, Order, TicketType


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


@admin.register(Hold)
class HoldAdmin(admin.ModelAdmin):
    list_display = ["id", "ticket_type", "quantity", "status", "expires_at"]
    list_filter = ["status"]
    readonly_fields = [f.name for f in Hold._meta.fields]


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ["id", "ticket_type", "quantity", "email", "amount_cents", "created_at"]
    readonly_fields = [f.name for f in Order._meta.fields]


@admin.register(IdempotencyKey)
class IdempotencyKeyAdmin(admin.ModelAdmin):
    list_display = ["key", "response_status", "created_at"]
    readonly_fields = [f.name for f in IdempotencyKey._meta.fields]
