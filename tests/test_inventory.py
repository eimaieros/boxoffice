import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models import F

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
