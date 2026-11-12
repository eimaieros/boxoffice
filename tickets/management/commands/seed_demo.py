from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from tickets.models import Event, TicketType


class Command(BaseCommand):
    help = "Create one event with three ticket types, unless it already exists."

    def handle(self, *args, **options):
        event, created = Event.objects.get_or_create(
            name="Demo night",
            defaults={"venue": "Main hall", "starts_at": timezone.now() + timedelta(days=30)},
        )
        if created:
            TicketType.objects.bulk_create(
                [
                    TicketType(event=event, name="Standing", price_cents=4500, capacity=500),
                    TicketType(event=event, name="Seated", price_cents=6500, capacity=200),
                    TicketType(
                        event=event,
                        name="Front row",
                        price_cents=12000,
                        capacity=20,
                        max_per_order=2,
                    ),
                ]
            )
        state = "created" if created else "already there"
        self.stdout.write(f"Event {event.pk}: {event.name} ({state})")
