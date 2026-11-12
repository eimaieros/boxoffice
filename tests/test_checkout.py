import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from tests.conftest import refreshed
from tickets import inventory
from tickets.models import Hold, IdempotencyKey, Order

pytestmark = pytest.mark.django_db


def checkout(api, hold_id, email="ana@example.com", key=None):
    headers = {} if key is False else {"HTTP_IDEMPOTENCY_KEY": key or str(uuid.uuid4())}
    return api.post(
        "/api/orders/", {"hold": str(hold_id), "email": email}, format="json", **headers
    )


def lapse(hold):
    Hold.objects.filter(pk=hold.pk).update(expires_at=timezone.now() - timedelta(seconds=1))


def test_checkout_makes_an_order_that_waits_for_payment(api, make_ticket_type):
    seated = make_ticket_type(price_cents=6500)
    placed = inventory.place_hold(seated, 3)

    response = checkout(api, placed.pk)

    assert response.status_code == 201
    body = response.json()
    assert (body["quantity"], body["amount_cents"], body["currency"]) == (3, 19500, "EUR")
    assert body["status"] == "pending"
    assert body["pay_url"] == f"/fakepay/orders/{body['id']}/pay/"
    assert refreshed(placed).status == Hold.Status.CONVERTED
    # Not sold yet: the tickets move from the basket to the order.
    assert (refreshed(seated).held, seated.sold) == (3, 0)
    assert inventory.audit() == []
    assert api.get(f"/api/orders/{body['id']}/").json() == body


def test_without_an_idempotency_key_nothing_happens(api, standing):
    placed = inventory.place_hold(standing, 1)

    response = checkout(api, placed.pk, key=False)

    assert response.status_code == 400
    assert response.json()["code"] == "idempotency_key_required"
    assert refreshed(placed).status == Hold.Status.ACTIVE
    assert not Order.objects.exists()


def test_a_retry_with_the_same_key_gets_the_same_order(api, standing):
    placed = inventory.place_hold(standing, 2)
    key = str(uuid.uuid4())

    first = checkout(api, placed.pk, key=key)
    retry = checkout(api, placed.pk, key=key)

    assert (first.status_code, retry.status_code) == (201, 201)
    assert retry.json() == first.json()
    assert retry["Idempotent-Replayed"] == "true"
    assert not first.has_header("Idempotent-Replayed")
    assert Order.objects.count() == 1
    assert (refreshed(standing).held, standing.sold) == (2, 0)


def test_the_same_key_with_a_different_request_is_422(api, standing):
    placed = inventory.place_hold(standing, 1)
    key = str(uuid.uuid4())
    checkout(api, placed.pk, email="ana@example.com", key=key)

    response = checkout(api, placed.pk, email="rui@example.com", key=key)

    assert response.status_code == 422
    assert response.json()["code"] == "idempotency_key_reused"
    assert Order.objects.get().email == "ana@example.com"


def test_a_malformed_request_does_not_use_up_the_key(api, standing):
    placed = inventory.place_hold(standing, 1)
    key = str(uuid.uuid4())

    assert checkout(api, placed.pk, email="not-an-email", key=key).status_code == 400
    assert not IdempotencyKey.objects.exists()
    assert checkout(api, placed.pk, key=key).status_code == 201


def test_an_expired_hold_is_410(api, standing):
    placed = inventory.place_hold(standing, 2)
    lapse(placed)

    response = checkout(api, placed.pk)

    assert response.status_code == 410
    assert response.json()["code"] == "hold_expired"
    assert not Order.objects.exists()
    assert refreshed(standing).sold == 0


def test_the_answer_to_a_failed_checkout_is_replayed_too(api, standing):
    """A client that timed out on a 410 and retries must hear 410 again, even
    though by then the outcome is stored rather than recomputed."""
    placed = inventory.place_hold(standing, 1)
    lapse(placed)
    key = str(uuid.uuid4())

    first = checkout(api, placed.pk, key=key)
    retry = checkout(api, placed.pk, key=key)

    assert (first.status_code, retry.status_code) == (410, 410)
    assert retry["Idempotent-Replayed"] == "true"


def test_a_hold_can_only_be_checked_out_once(api, standing):
    placed = inventory.place_hold(standing, 2)
    checkout(api, placed.pk)

    second = checkout(api, placed.pk)

    assert second.status_code == 409
    assert second.json()["code"] == "hold_converted"
    assert Order.objects.count() == 1
    assert (refreshed(standing).held, standing.sold) == (2, 0)


def test_a_released_hold_cannot_be_checked_out(api, standing):
    placed = inventory.place_hold(standing, 1)
    inventory.release_hold(placed.pk)

    response = checkout(api, placed.pk)

    assert response.status_code == 409
    assert response.json()["code"] == "hold_released"


def test_an_unknown_hold_is_404(api, db):
    response = checkout(api, uuid.uuid4())

    assert response.status_code == 404
    assert response.json()["code"] == "hold_not_found"


def test_an_unknown_order_is_404(api, db):
    assert api.get(f"/api/orders/{uuid.uuid4()}/").status_code == 404
