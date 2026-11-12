"""Run an operation once per Idempotency-Key and replay its response after.

Validation happens before this is called and is not stored: if the request was
malformed nothing ran, and the client can fix it and reuse the key. Once the
operation has run, its response is the answer for that key, errors included,
so a retry after a timeout hears exactly what the first attempt would have said.
"""

import hashlib
import json

from django.db import IntegrityError, transaction

from .models import IdempotencyKey

KEY_REUSED = {
    "detail": "This Idempotency-Key was already used with a different request.",
    "code": "idempotency_key_reused",
}


def fingerprint(data):
    canonical = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def run_once(key, request_fingerprint, operation):
    """Returns (status, body, replayed).

    `operation` returns (status, body) and runs inside the same transaction as
    the key row. A concurrent request with the same key blocks on the unique
    index until this transaction ends: if it commits, that request replays
    the stored response; if it rolls back, that request runs the operation
    itself. Either way the operation's effects happen at most once.
    """
    with transaction.atomic():
        try:
            with transaction.atomic():
                record = IdempotencyKey.objects.create(
                    key=key,
                    fingerprint=request_fingerprint,
                    response_status=0,
                    response_body={},
                )
        except IntegrityError:
            record = IdempotencyKey.objects.get(key=key)
            if record.fingerprint != request_fingerprint:
                return 422, KEY_REUSED, False
            return record.response_status, record.response_body, True

        status, body = operation()
        record.response_status = status
        record.response_body = body
        record.save(update_fields=["response_status", "response_body"])
        return status, body, False
