"""Payment seam. The fake always approves; tests swap in a declining gateway to prove a failed
payment rolls back stock and leaves the coupon unused."""

import uuid
from typing import Protocol

from shop import errors


class PaymentGateway(Protocol):
    def charge(self, *, amount_cents: int, idempotency_key: str) -> str:
        """Return a payment reference, or raise errors.PaymentDeclined."""


class FakePaymentGateway:
    def charge(self, *, amount_cents: int, idempotency_key: str) -> str:
        if amount_cents == 0:
            return "no_charge"
        return f"fakepay_{uuid.uuid4().hex[:16]}"


class DecliningPaymentGateway:
    def charge(self, *, amount_cents: int, idempotency_key: str) -> str:
        raise errors.PaymentDeclined("Payment was declined.")


_gateway: PaymentGateway = FakePaymentGateway()


def gateway() -> PaymentGateway:
    return _gateway


def use_gateway(new: PaymentGateway) -> PaymentGateway:
    global _gateway
    previous, _gateway = _gateway, new
    return previous
