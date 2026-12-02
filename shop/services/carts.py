"""Cart lifecycle. Every mutation locks the cart row so it serializes with checkout of the same cart:
an edit either lands before checkout reads the items, or sees the cart is no longer open."""

import uuid
from dataclasses import dataclass

from django.conf import settings
from django.db import transaction

from shop import errors, money
from shop.models import Cart, CartItem, Order, Product


@dataclass(frozen=True)
class CartLine:
    product_id: str
    name: str
    unit_price_cents: int
    quantity: int
    line_total_cents: int
    available_stock: int
    issue: str | None


@dataclass(frozen=True)
class CartView:
    cart: Cart
    lines: list[CartLine]
    subtotal_cents: int
    order_id: uuid.UUID | None

    @property
    def item_count(self) -> int:
        return sum(line.quantity for line in self.lines)

    @property
    def checkout_ready(self) -> bool:
        return self.cart.status == Cart.Status.OPEN and bool(self.lines) and not any(line.issue for line in self.lines)


def _parse_id(cart_id) -> uuid.UUID:
    try:
        return cart_id if isinstance(cart_id, uuid.UUID) else uuid.UUID(str(cart_id))
    except ValueError as exc:
        raise errors.CartNotFound("Cart not found.", cart_id=str(cart_id)) from exc


def _lock_open_cart(cart_id) -> Cart:
    cart = Cart.objects.select_for_update().filter(pk=_parse_id(cart_id)).first()
    if cart is None:
        raise errors.CartNotFound("Cart not found.", cart_id=str(cart_id))
    if cart.status != Cart.Status.OPEN:
        raise errors.CartNotOpen(
            "Cart has already been checked out and can no longer change.",
            cart_id=str(cart.id),
            order_id=str(live_order_id(cart)),
        )
    return cart


def live_order_id(cart: Cart) -> uuid.UUID | None:
    """The cart's pending or placed order; failed attempts do not count."""
    return cart.orders.exclude(status=Order.Status.FAILED).values_list("id", flat=True).first()


def create_cart() -> Cart:
    return Cart.objects.create()


def view_cart(cart_id) -> CartView:
    cart = Cart.objects.filter(pk=_parse_id(cart_id)).first()
    if cart is None:
        raise errors.CartNotFound("Cart not found.", cart_id=str(cart_id))
    return build_view(cart)


def build_view(cart: Cart) -> CartView:
    order_id = live_order_id(cart) if cart.status == Cart.Status.CHECKED_OUT else None
    lines = []
    for item in cart.items.select_related("product"):
        product = item.product
        if not product.is_active:
            issue = "PRODUCT_UNAVAILABLE"
        elif product.stock < item.quantity:
            issue = "INSUFFICIENT_STOCK"
        else:
            issue = None
        lines.append(
            CartLine(
                product_id=product.id,
                name=product.name,
                unit_price_cents=product.unit_price_cents,
                quantity=item.quantity,
                line_total_cents=money.line_total(product.unit_price_cents, item.quantity),
                available_stock=product.stock,
                issue=issue if cart.status == Cart.Status.OPEN else None,
            )
        )
    subtotal = sum(line.line_total_cents for line in lines)
    return CartView(cart=cart, lines=lines, subtotal_cents=subtotal, order_id=order_id)


def set_item_quantity(cart_id, product_id: str, quantity: int) -> tuple[CartView, bool]:
    """Set (not increment) a line's quantity, creating it if needed. Retrying the same call is harmless."""
    if not 1 <= quantity <= settings.MAX_LINE_QUANTITY:
        raise errors.DomainError(f"quantity must be between 1 and {settings.MAX_LINE_QUANTITY}.")
    with transaction.atomic():
        cart = _lock_open_cart(cart_id)
        product = Product.objects.filter(pk=product_id).first()
        if product is None:
            raise errors.ProductNotFound("Product not found.", product_id=product_id)
        if not product.is_active:
            raise errors.ProductUnavailable("Product is not available for sale.", product_id=product_id)
        if quantity > product.stock:
            raise errors.InsufficientStock(
                "Not enough stock for the requested quantity.",
                items=[{"product_id": product.id, "requested": quantity, "available": product.stock}],
            )
        _, created = CartItem.objects.update_or_create(cart=cart, product=product, defaults={"quantity": quantity})
        cart.save(update_fields=["updated_at"])
    return build_view(cart), created


def remove_item(cart_id, product_id: str) -> CartView:
    with transaction.atomic():
        cart = _lock_open_cart(cart_id)
        deleted, _ = CartItem.objects.filter(cart=cart, product_id=product_id).delete()
        if not deleted:
            raise errors.ItemNotInCart("Product is not in this cart.", product_id=product_id)
        cart.save(update_fields=["updated_at"])
    return build_view(cart)
