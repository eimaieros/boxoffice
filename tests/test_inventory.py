import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models import F

from tests.conftest import refreshed
from tickets import inventory
from tickets.models import Event, TicketType

pytestmark = pytest.mark.django_db


def test_the_database_itself_refuses_to_oversell(standing):
    """The last line of defence: even a write that skips tickets.inventory
    can't sell more than the capacity."""
    with pytest.raises(IntegrityError), transaction.atomic():
        TicketType.objects.filter(pk=standing.pk).update(sold=F("capacity"), held=1)


def test_the_database_refuses_a_negative_counter(standing):
    with pytest.raises(IntegrityError), transaction.atomic():
        TicketType.objects.filter(pk=standing.pk).update(held=F("held") - 1)


def test_changing_the_price_in_the_middle_of_a_sale_keeps_the_holds(standing):
    """`standing` was read before the hold. Saving all of it, as the admin does,
    would write `held` back as it was, and sell those three tickets again."""
    inventory.place_hold(standing, 3)

    standing.price_cents = 3000
    standing.save()

    assert refreshed(standing).price_cents == 3000
    assert standing.held == 3
    assert inventory.audit() == []


def test_the_admin_changes_a_price_but_not_what_was_sold(admin_client, standing):
    hold = inventory.place_hold(standing, 1)
    assert admin_client.get(f"/admin/tickets/hold/{hold.pk}/change/").status_code == 200
    assert admin_client.post(f"/admin/tickets/hold/{hold.pk}/delete/").status_code == 403

    prices = {
        "ticket_types-TOTAL_FORMS": 1,
        "ticket_types-INITIAL_FORMS": 1,
        "ticket_types-0-id": standing.pk,
        "ticket_types-0-event": standing.event_id,
        "ticket_types-0-name": standing.name,
        "ticket_types-0-price_cents": 3000,
        "ticket_types-0-currency": "EUR",
        "ticket_types-0-capacity": standing.capacity,
        "ticket_types-0-max_per_order": standing.max_per_order,
    }
    event = {"name": "Test night", "venue": "Main hall", "starts_at_0": "2030-01-01"}
    changed = admin_client.post(
        f"/admin/tickets/event/{standing.event_id}/change/",
        {**event, "starts_at_1": "21:00:00", **prices},
    )

    assert changed.status_code == 302
    assert refreshed(standing).price_cents == 3000


def test_the_audit_is_clean_after_holds_releases_and_orders(standing):
    inventory.checkout(inventory.place_hold(standing, 2).pk, "ana@example.com")
    inventory.release_hold(inventory.place_hold(standing, 1).pk)
    inventory.place_hold(standing, 3)

    assert inventory.audit() == []
    call_command("audit_inventory")


def test_the_audit_command_fails_on_drift(standing, capsys):
    inventory.place_hold(standing, 2)
    TicketType.objects.filter(pk=standing.pk).update(held=5)

    with pytest.raises(CommandError):
        call_command("audit_inventory")

    assert "held=5" in capsys.readouterr().out


def test_the_event_list_shows_what_is_left(api, make_ticket_type):
    standing = make_ticket_type(capacity=100, name="Standing")
    make_ticket_type(capacity=20, price_cents=9000, name="Front row")
    inventory.place_hold(standing, 4)

    events = api.get("/api/events/").json()

    assert [t["available"] for t in events[0]["ticket_types"]] == [96, 20]


def test_seeding_twice_makes_one_event(db):
    call_command("seed_demo")
    call_command("seed_demo")

    assert Event.objects.count() == 1
    assert TicketType.objects.count() == 3


def test_health(api, db):
    assert api.get("/api/health/").json() == {"status": "ok"}
