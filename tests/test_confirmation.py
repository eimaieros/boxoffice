import uuid
from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

from tests.conftest import refreshed
from tickets import inventory, tasks
from tickets.models import IdempotencyKey, Order

pytestmark = pytest.mark.django_db


def pay(api, hold_id):
    return api.post(
        "/api/orders/",
        {"hold": str(hold_id), "email": "ana@example.com"},
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
    )


def test_the_confirmation_goes_out_after_the_order_commits(
    api, standing, django_capture_on_commit_callbacks
):
    placed = inventory.place_hold(standing, 2)

    with django_capture_on_commit_callbacks(execute=True):
        response = pay(api, placed.pk)

    assert response.status_code == 201
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["ana@example.com"]
    assert "Test night" in mail.outbox[0].subject
    assert refreshed(Order.objects.get()).confirmation_sent_at is not None


def test_a_failed_checkout_sends_nothing(api, standing, django_capture_on_commit_callbacks):
    placed = inventory.place_hold(standing, 1, now=timezone.now() - timedelta(hours=1))

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert pay(api, placed.pk).status_code == 410

    assert callbacks == []
    assert mail.outbox == []


def test_a_broker_outage_does_not_fail_a_paid_order(
    api, standing, monkeypatch, django_capture_on_commit_callbacks
):
    def broker_down(*args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(tasks.send_order_confirmation, "delay", broker_down)
    placed = inventory.place_hold(standing, 1)

    with django_capture_on_commit_callbacks(execute=True):
        response = pay(api, placed.pk)

    assert response.status_code == 201
    assert Order.objects.get().confirmation_sent_at is None


def test_a_confirmation_that_never_got_queued_is_sent_by_the_sweep(standing):
    # In a test wrapped in a transaction, on_commit never fires: exactly the
    # state left behind when the broker was down at commit time.
    order = inventory.checkout(inventory.place_hold(standing, 1).pk, "ana@example.com")
    Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(minutes=5))

    assert tasks.send_pending_confirmations.delay().get() == 1
    assert len(mail.outbox) == 1
    assert tasks.send_pending_confirmations.delay().get() == 0


def test_the_sweep_leaves_recent_orders_to_the_normal_path(standing):
    inventory.checkout(inventory.place_hold(standing, 1).pk, "ana@example.com")

    assert tasks.send_pending_confirmations.delay().get() == 0
    assert mail.outbox == []


def test_a_redelivered_task_does_not_email_twice(standing):
    order = inventory.checkout(inventory.place_hold(standing, 1).pk, "ana@example.com")

    assert tasks.send_order_confirmation.delay(str(order.pk)).get() is True
    assert tasks.send_order_confirmation.delay(str(order.pk)).get() is False
    assert len(mail.outbox) == 1


def test_old_idempotency_keys_are_purged(db, settings):
    settings.IDEMPOTENCY_KEY_TTL_SECONDS = 3600
    old = IdempotencyKey.objects.create(
        key="old", fingerprint="x", response_status=201, response_body={}
    )
    IdempotencyKey.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=2))
    IdempotencyKey.objects.create(key="new", fingerprint="x", response_status=201, response_body={})

    assert tasks.purge_idempotency_keys.delay().get() == 1
    assert list(IdempotencyKey.objects.values_list("key", flat=True)) == ["new"]
