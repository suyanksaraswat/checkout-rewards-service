"""Payment seam, shaped like a real provider: `charge` is idempotent per key and `retrieve` lets the
reconciler ask what happened to a charge whose outcome we never recorded.

The fake decides the outcome from a test token (like Stripe's test cards), so every path can be exercised from
Swagger, unit tests and the end-to-end suite. It keeps its "provider-side" records in the Django cache (Redis in
Docker), so the web process and the Celery worker see the same charges, as they would with a real provider."""

import uuid
from dataclasses import dataclass
from typing import Literal, Protocol

from django.core.cache import cache

from shop import errors

ChargeStatus = Literal["succeeded", "not_found"]

TOKEN_OK = "tok_ok"
TOKEN_DECLINE = "tok_decline"
TOKEN_TIMEOUT = "tok_timeout"  # provider unreachable: nothing was charged
TOKEN_TIMEOUT_AFTER_CHARGE = "tok_timeout_after_charge"  # charged, but our request never got the answer
TEST_TOKENS = [TOKEN_OK, TOKEN_DECLINE, TOKEN_TIMEOUT, TOKEN_TIMEOUT_AFTER_CHARGE]


class PaymentUnavailable(Exception):
    """The provider could not be reached or timed out: the outcome is unknown, not failed."""


@dataclass(frozen=True)
class ChargeRecord:
    status: ChargeStatus
    reference: str = ""


class PaymentGateway(Protocol):
    def charge(self, *, amount_cents: int, idempotency_key: str, payment_token: str) -> str:
        """Return a payment reference; raise errors.PaymentDeclined or PaymentUnavailable."""

    def retrieve(self, *, idempotency_key: str) -> ChargeRecord: ...


class FakePaymentGateway:
    @staticmethod
    def _key(idempotency_key: str) -> str:
        return f"fakepay:{idempotency_key}"

    def _record(self, amount_cents: int, idempotency_key: str) -> str:
        reference = "no_charge" if amount_cents == 0 else f"fakepay_{uuid.uuid4().hex[:16]}"
        cache.add(self._key(idempotency_key), reference, timeout=None)  # same key -> same charge
        return cache.get(self._key(idempotency_key))

    def charge(self, *, amount_cents: int, idempotency_key: str, payment_token: str = TOKEN_OK) -> str:
        if payment_token == TOKEN_DECLINE:
            raise errors.PaymentDeclined("Payment was declined.", payment_token=payment_token)
        if payment_token == TOKEN_TIMEOUT:
            raise PaymentUnavailable("Payment provider timed out.")
        reference = self._record(amount_cents, idempotency_key)
        if payment_token == TOKEN_TIMEOUT_AFTER_CHARGE:
            raise PaymentUnavailable("Payment provider timed out after charging.")
        return reference

    def retrieve(self, *, idempotency_key: str) -> ChargeRecord:
        reference = cache.get(self._key(idempotency_key))
        return ChargeRecord("succeeded", reference) if reference else ChargeRecord("not_found")


_gateway: PaymentGateway = FakePaymentGateway()


def gateway() -> PaymentGateway:
    return _gateway
