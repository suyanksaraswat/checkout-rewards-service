"""Checkout: one database transaction that either places the order and applies every side effect
(stock, coupon, cart state) or applies none of them.

Lock order is always cart -> products (sorted by id) -> coupon. Every writer that takes more than one
of these locks takes them in this order, so concurrent checkouts cannot deadlock each other."""

import uuid
from dataclasses import dataclass

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from shop import errors, money
from shop.models import Cart, Coupon, Order, OrderLine, Product
from shop.services import payments
from shop.services.carts import _parse_id


@dataclass(frozen=True)
class CheckoutResult:
    order: Order
    replayed: bool


def normalize_code(code: str | None) -> str | None:
    if code is None:
        return None
    code = code.strip().upper()
    return code or None


def checkout(cart_id, *, coupon_code: str | None = None, expected_subtotal_cents: int | None = None):
    code = normalize_code(coupon_code)
    with transaction.atomic():
        cart = Cart.objects.select_for_update().filter(pk=_parse_id(cart_id)).first()
        if cart is None:
            raise errors.CartNotFound("Cart not found.", cart_id=str(cart_id))

        if cart.status == Cart.Status.CHECKED_OUT:
            return _replay(cart, code)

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
            if coupon.status == Coupon.Status.REDEEMED:
                raise errors.CouponAlreadyRedeemed("Coupon has already been used.", coupon_code=code)

        percent = coupon.percent_off if coupon else 0
        discount = money.percent_discount(subtotal, percent)
        total = subtotal - discount
        order_id = uuid.uuid4()

        for line in lines:
            Product.objects.filter(pk=line.product_id).update(stock=F("stock") - line.quantity)

        order = Order.objects.create(
            id=order_id,
            cart=cart,
            coupon=coupon,
            discount_percent=percent,
            subtotal_cents=subtotal,
            discount_cents=discount,
            total_cents=total,
        )
        for line in lines:
            line.order = order
        OrderLine.objects.bulk_create(lines)

        if coupon:
            coupon.status = Coupon.Status.REDEEMED
            coupon.redeemed_at = timezone.now()
            coupon.save(update_fields=["status", "redeemed_at"])

        cart.status = Cart.Status.CHECKED_OUT
        cart.save(update_fields=["status", "updated_at"])

        # Last step before commit: a decline raises and rolls back stock, coupon and cart together.
        order.payment_reference = payments.gateway().charge(amount_cents=total, idempotency_key=str(order.id))
        order.save(update_fields=["payment_reference"])

    return CheckoutResult(order=order, replayed=False)


def _replay(cart: Cart, code: str | None) -> CheckoutResult:
    """A checkout of an already checked-out cart is a retry if it asked for the same thing."""
    order = cart.order
    if order.coupon_id == code:
        return CheckoutResult(order=order, replayed=True)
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
