"""Checkout in three steps, so no row lock is ever held while waiting on the payment provider:

1. reserve   (transaction, row locks) validate the cart, take stock, hold the coupon, create a PENDING_PAYMENT order
2. charge    (no transaction)         call the provider with the order id as its idempotency key
3. finalize  (transaction, row locks) PLACED: redeem coupon, emit outbox event
                                      FAILED: put stock back, release coupon, reopen cart

If the process dies between 1 and 3, or the provider times out, the order stays PENDING_PAYMENT with stock and
coupon held. `reconcile_stuck_payments` (Celery beat) asks the provider what happened and finalizes it.
`finalize` locks the order and only acts on PENDING_PAYMENT, so the request and the reconciler can race on the
same order and exactly one of them takes effect.

Lock order everywhere: cart -> order -> products (by id) -> coupon."""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Now
from django.utils import timezone

from shop import errors, money
from shop.models import Cart, Coupon, Order, OrderLine, Product
from shop.services import outbox, payments
from shop.services.carts import _parse_id

logger = logging.getLogger(__name__)

S = Order.Status


@dataclass(frozen=True)
class CheckoutResult:
    order: Order
    replayed: bool


def normalize_code(code: str | None) -> str | None:
    if code is None:
        return None
    code = code.strip().upper()
    return code or None


def checkout(
    cart_id,
    *,
    coupon_code: str | None = None,
    expected_subtotal_cents: int | None = None,
    payment_token: str = payments.TOKEN_OK,
):
    code = normalize_code(coupon_code)
    order, replayed = _reserve(cart_id, code, expected_subtotal_cents)
    if replayed:
        return CheckoutResult(order=order, replayed=True)
    return CheckoutResult(order=_charge(order, payment_token), replayed=False)


def _reserve(cart_id, code: str | None, expected_subtotal_cents: int | None) -> tuple[Order, bool]:
    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(pk=_parse_id(cart_id)).first()
        if cart is None:
            raise errors.CartNotFound("Cart not found.", cart_id=str(cart_id))

        if cart.status == Cart.Status.CHECKED_OUT:
            return _replay(cart, code), True

        items = list(cart.items.order_by("product_id"))
        if not items:
            raise errors.CartEmpty("Cannot check out an empty cart.", cart_id=str(cart.id))

        products = {
            p.id: p
            for p in Product.objects.select_for_update().filter(pk__in=[i.product_id for i in items]).order_by("pk")
        }

        unavailable = [i.product_id for i in items if not products[i.product_id].is_active]
        if unavailable:
            raise errors.ProductUnavailable("Some products are no longer for sale.", product_ids=unavailable)

        shortages = [
            {"product_id": i.product_id, "requested": i.quantity, "available": products[i.product_id].stock}
            for i in items
            if products[i.product_id].stock < i.quantity
        ]
        if shortages:
            raise errors.InsufficientStock("Not enough stock to place this order.", items=shortages)

        lines = [
            OrderLine(
                product_id=i.product_id,
                product_name=products[i.product_id].name,
                unit_price_cents=products[i.product_id].unit_price_cents,
                quantity=i.quantity,
                line_total_cents=money.line_total(products[i.product_id].unit_price_cents, i.quantity),
            )
            for i in items
        ]
        subtotal = sum(line.line_total_cents for line in lines)

        if expected_subtotal_cents is not None and expected_subtotal_cents != subtotal:
            raise errors.PriceChanged(
                "Prices changed since the cart was viewed. Review the cart and retry.",
                expected_subtotal_cents=expected_subtotal_cents,
                current_subtotal_cents=subtotal,
            )

        coupon = None
        if code:
            coupon = Coupon.objects.select_for_update().filter(pk=code).first()
            if coupon is None:
                raise errors.CouponInvalid("Coupon code is not valid.", coupon_code=code)
            if coupon.status != Coupon.Status.AVAILABLE:
                raise errors.CouponAlreadyRedeemed("Coupon has already been used.", coupon_code=code)

        percent = coupon.percent_off if coupon else 0
        discount = money.percent_discount(subtotal, percent)

        for line in lines:
            Product.objects.filter(pk=line.product_id).update(stock=F("stock") - line.quantity)

        order = Order.objects.create(
            id=uuid.uuid4(),
            status=S.PENDING_PAYMENT,
            cart=cart,
            coupon=coupon,
            discount_percent=percent,
            subtotal_cents=subtotal,
            discount_cents=discount,
            total_cents=subtotal - discount,
        )
        for line in lines:
            line.order = order
        OrderLine.objects.bulk_create(lines)

        if coupon:
            coupon.status = Coupon.Status.RESERVED
            coupon.save(update_fields=["status"])

        cart.status = Cart.Status.CHECKED_OUT
        cart.save(update_fields=["status", "updated_at"])

    return order, False


def _charge(order: Order, payment_token: str) -> Order:
    try:
        reference = payments.gateway().charge(
            amount_cents=order.total_cents, idempotency_key=str(order.id), payment_token=payment_token
        )
    except errors.PaymentDeclined:
        finalize(order.id, paid=False, reason="payment_declined")
        raise
    except payments.PaymentUnavailable:
        logger.warning("Payment outcome unknown for order %s; left for reconciliation", order.id)
        return order
    return finalize(order.id, paid=True, payment_reference=reference)


def finalize(order_id, *, paid: bool, payment_reference: str = "", reason: str = "") -> Order:
    """Move a PENDING_PAYMENT order to PLACED or FAILED. A no-op for an order already finalized."""
    cart_id = Order.objects.values_list("cart_id", flat=True).get(pk=order_id)
    with transaction.atomic():
        cart = Cart.objects.select_for_update().get(pk=cart_id)
        order = Order.objects.select_for_update().get(pk=order_id)
        if order.status != S.PENDING_PAYMENT:
            return order

        lines = list(order.lines.order_by("product_id"))
        if not paid:
            list(Product.objects.select_for_update().filter(pk__in=[ln.product_id for ln in lines]).order_by("pk"))
        coupon = Coupon.objects.select_for_update().get(pk=order.coupon_id) if order.coupon_id else None

        if paid:
            order.status = S.PLACED
            order.placed_at = timezone.now()
            order.payment_reference = payment_reference
            if coupon:
                coupon.status = Coupon.Status.REDEEMED
                coupon.redeemed_at = order.placed_at
            outbox.emit(outbox.ORDER_PLACED, {"order_id": str(order.id), "total_cents": order.total_cents})
        else:
            for line in lines:
                Product.objects.filter(pk=line.product_id).update(stock=F("stock") + line.quantity)
            if coupon:
                coupon.status = Coupon.Status.AVAILABLE
            order.status = S.FAILED
            order.failure_reason = reason
            cart.status = Cart.Status.OPEN
            cart.save(update_fields=["status", "updated_at"])

        if coupon:
            coupon.save(update_fields=["status", "redeemed_at"])
        order.save(update_fields=["status", "placed_at", "payment_reference", "failure_reason"])
    return order


def reconcile_stuck_payments(older_than: timedelta | None = None, limit: int = 200) -> dict:
    """Resolve PENDING_PAYMENT orders the request path never finalized, using the provider as the truth."""
    if older_than is None:
        older_than = timedelta(seconds=settings.PAYMENT_PENDING_TIMEOUT_SECONDS)
    stuck = list(
        Order.objects.filter(status=S.PENDING_PAYMENT, created_at__lte=Now() - older_than)
        .order_by("created_at")
        .values_list("id", flat=True)[:limit]
    )
    outcome = {"placed": 0, "failed": 0, "skipped": 0}
    for order_id in stuck:
        try:
            record = payments.gateway().retrieve(idempotency_key=str(order_id))
        except payments.PaymentUnavailable:
            outcome["skipped"] += 1
            continue
        if record.status == "succeeded":
            finalize(order_id, paid=True, payment_reference=record.reference)
            outcome["placed"] += 1
        else:
            finalize(order_id, paid=False, reason="payment_not_confirmed")
            outcome["failed"] += 1
    if stuck:
        logger.info("Reconciled stuck payments: %s", outcome)
    return outcome


def _replay(cart: Cart, code: str | None) -> Order:
    """A checkout of a cart that already has a live order is a retry if it asked for the same thing."""
    order = cart.orders.exclude(status=S.FAILED).get()
    if order.coupon_id == code:
        return order
    raise errors.CartAlreadyCheckedOut(
        "Cart was already checked out with a different request.",
        cart_id=str(cart.id),
        order_id=str(order.id),
    )


def get_order(order_id) -> Order:
    try:
        pk = uuid.UUID(str(order_id))
    except ValueError as exc:
        raise errors.OrderNotFound("Order not found.", order_id=str(order_id)) from exc
    order = Order.objects.prefetch_related("lines").filter(pk=pk).first()
    if order is None:
        raise errors.OrderNotFound("Order not found.", order_id=str(order_id))
    return order
