import smtplib
import uuid
from datetime import timedelta

import pytest
from django.core import mail
from django.utils import timezone

from tests.conftest import refreshed
from tickets import inventory, tasks
from tickets.models import IdempotencyKey, Order

pytestmark = pytest.mark.django_db


def pending_order(ticket_type, quantity=1):
    return inventory.checkout(inventory.place_hold(ticket_type, quantity).pk, "ana@example.com")


def test_the_confirmation_goes_out_after_the_payment_commits(
    standing, webhook, django_capture_on_commit_callbacks
):
    order = pending_order(standing, 2)

    with django_capture_on_commit_callbacks(execute=True):
        assert webhook(order).status_code == 200

    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["ana@example.com"]
    assert "Test night" in mail.outbox[0].subject
    assert refreshed(order).confirmation_sent_at is not None


def test_checking_out_alone_sends_nothing(api, standing, django_capture_on_commit_callbacks):
    placed = inventory.place_hold(standing, 1)

    with django_capture_on_commit_callbacks(execute=True):
        response = api.post(
            "/api/orders/",
            {"hold": str(placed.pk), "email": "ana@example.com"},
            format="json",
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )

    assert response.status_code == 201
    assert mail.outbox == []


def test_a_failed_payment_sends_nothing(standing, webhook, django_capture_on_commit_callbacks):
    order = pending_order(standing)

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        webhook(order, "payment.failed")

    assert callbacks == []
    assert mail.outbox == []


def test_a_broker_outage_does_not_fail_the_webhook(
    standing, webhook, monkeypatch, django_capture_on_commit_callbacks
):
    def broker_down(*args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(tasks.send_order_confirmation, "delay", broker_down)
    order = pending_order(standing)

    with django_capture_on_commit_callbacks(execute=True):
        response = webhook(order)

    # A 5xx here would make the provider retry an event we have already applied.
    assert response.status_code == 200
    assert refreshed(order).status == Order.Status.PAID
    assert order.confirmation_sent_at is None


def test_a_confirmation_that_never_got_queued_is_sent_by_the_sweep(standing):
    # In a test wrapped in a transaction, on_commit never fires: exactly the
    # state left behind when the broker was down at commit time.
    order = pending_order(standing)
    inventory.mark_paid(order.pk, now=timezone.now() - timedelta(minutes=5))

    assert tasks.send_pending_confirmations.delay().get() == 1
    assert len(mail.outbox) == 1
    assert tasks.send_pending_confirmations.delay().get() == 0


def test_a_mail_server_that_is_down_is_left_to_the_sweep(standing, monkeypatch):
    order = pending_order(standing)
    inventory.mark_paid(order.pk, now=timezone.now() - timedelta(minutes=5))

    def down(**kwargs):
        raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    with monkeypatch.context() as outage:
        outage.setattr(tasks, "send_mail", down)
        assert tasks.send_order_confirmation.delay(str(order.pk)).get() is False
    assert refreshed(order).confirmation_sent_at is None

    assert tasks.send_pending_confirmations.delay().get() == 1
    assert len(mail.outbox) == 1


def test_the_sweep_leaves_recent_payments_to_the_normal_path(standing):
    inventory.mark_paid(pending_order(standing).pk)

    assert tasks.send_pending_confirmations.delay().get() == 0
    assert mail.outbox == []


def test_the_sweep_never_emails_an_unpaid_order(standing):
    order = pending_order(standing)
    Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(hours=1))

    assert tasks.send_pending_confirmations.delay().get() == 0


def test_a_redelivered_task_does_not_email_twice(standing):
    order = pending_order(standing)
    inventory.mark_paid(order.pk)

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
