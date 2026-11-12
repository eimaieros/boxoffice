from django.core.management.base import BaseCommand, CommandError

from tickets import inventory


class Command(BaseCommand):
    help = "Recount held and sold from holds and orders; fail if a counter disagrees."

    def handle(self, *args, **options):
        drift = inventory.audit()
        for ticket_type, held, sold in drift:
            self.stdout.write(
                f"{ticket_type}: counters say held={ticket_type.held} sold={ticket_type.sold}, "
                f"rows say held={held} sold={sold}"
            )
        if drift:
            raise CommandError(f"{len(drift)} ticket type(s) out of step with their rows.")
        self.stdout.write(self.style.SUCCESS("Counters match the holds and orders."))
