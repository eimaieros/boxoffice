from datetime import timedelta

import pytest
from django.utils import timezone

from tests.conftest import refreshed
from tickets import inventory
from tickets.models import Hold

pytestmark = pytest.mark.django_db


def hold(api, ticket_type, quantity):
    return api.post(
        "/api/holds/", {"ticket_type": ticket_type.pk, "quantity": quantity}, format="json"
    )


def test_a_hold_takes_tickets_off_sale(api, standing):
    response = hold(api, standing, 3)

    assert response.status_code == 201
    assert response.json()["status"] == "active"
    assert refreshed(standing).available == 7
    listed = api.get(f"/api/events/{standing.event_id}/").json()["ticket_types"][0]
    assert listed["available"] == 7


def test_a_hold_is_one_statement(standing, django_assert_num_queries):
    """The ticket type's row is locked from the UPDATE to the commit. A second
    statement in there puts a network round trip inside that lock."""
    with django_assert_num_queries(1):
        placed = inventory.place_hold(standing, 2)

    assert refreshed(placed).quantity == 2
    assert placed.ticket_type == standing


def test_asking_for_more_than_is_left_is_409_and_changes_nothing(api, make_ticket_type):
    few = make_ticket_type(capacity=2)

    response = hold(api, few, 3)

    assert response.status_code == 409
    assert response.json()["code"] == "sold_out"
    assert refreshed(few).held == 0
    assert not Hold.objects.exists()


def test_quantity_above_the_per_order_limit_is_400(api, make_ticket_type):
    front_row = make_ticket_type(max_per_order=2)

    response = hold(api, front_row, 3)

    assert response.status_code == 400
    assert "quantity" in response.json()
    assert refreshed(front_row).held == 0


@pytest.mark.parametrize("quantity", [0, -1])
def test_quantity_must_be_at_least_one(api, standing, quantity):
    assert hold(api, standing, quantity).status_code == 400


def test_unknown_ticket_type_is_400(api, db):
    response = api.post("/api/holds/", {"ticket_type": 999, "quantity": 1}, format="json")
    assert response.status_code == 400


def test_no_holds_once_the_event_has_started(api, standing):
    standing.event.starts_at = timezone.now() - timedelta(minutes=1)
    standing.event.save()

    response = hold(api, standing, 1)

    assert response.status_code == 409
    assert response.json()["code"] == "sales_closed"


def test_releasing_puts_the_tickets_back_once(api, standing):
    hold_id = hold(api, standing, 4).json()["id"]

    assert api.delete(f"/api/holds/{hold_id}/").status_code == 204
    assert api.delete(f"/api/holds/{hold_id}/").status_code == 204
    assert refreshed(standing).held == 0
    assert api.get(f"/api/holds/{hold_id}/").json()["status"] == "released"


def test_releasing_an_unknown_hold_is_404(api, db):
    assert api.delete("/api/holds/7b0f3c1e-0000-4000-8000-000000000000/").status_code == 404


def test_a_checked_out_hold_cannot_be_released(api, standing):
    placed = inventory.place_hold(standing, 2)
    inventory.checkout(placed.pk, "ana@example.com")

    response = api.delete(f"/api/holds/{placed.pk}/")

    assert response.status_code == 409
    assert response.json()["code"] == "hold_converted"
    # The tickets now belong to the order waiting for payment, so still held.
    assert (refreshed(standing).held, standing.sold) == (2, 0)


def test_lapsed_holds_are_swept_before_saying_sold_out(api, make_ticket_type):
    """The sweep runs every 30 seconds. In between, a lapsed hold must not keep
    the last tickets off sale: the request that needs them sweeps first."""
    two_left = make_ticket_type(capacity=2)
    lapsed = inventory.place_hold(two_left, 2, now=timezone.now() - timedelta(hours=1))

    response = hold(api, two_left, 1)

    assert response.status_code == 201
    assert refreshed(lapsed).status == Hold.Status.EXPIRED
    assert refreshed(two_left).held == 1


def test_a_hold_lasts_for_the_configured_time(standing, settings):
    settings.HOLD_TTL_SECONDS = 300
    now = timezone.now()

    placed = inventory.place_hold(standing, 1, now=now)

    assert placed.expires_at == now + timedelta(seconds=300)
