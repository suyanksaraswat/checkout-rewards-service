from django.conf import settings
from rest_framework import serializers

from shop.models import Coupon, Order, OrderLine, Product
from shop.services import payments


class StrictIntegerField(serializers.IntegerField):
    """Accepts JSON integers only: rejects "2", 2.5, 2.0 and true instead of coercing them."""

    def to_internal_value(self, data):
        if isinstance(data, bool) or not isinstance(data, int):
            self.fail("invalid")
        return super().to_internal_value(data)


# ---------- inputs ----------


class SetQuantityIn(serializers.Serializer):
    quantity = StrictIntegerField(min_value=1, max_value=settings.MAX_LINE_QUANTITY)


class CheckoutIn(serializers.Serializer):
    coupon_code = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=32,
        help_text="Optional coupon to redeem. Case-insensitive.",
    )
    expected_subtotal_cents = StrictIntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text=(
            "Optional guard: the subtotal the client showed the customer (from GET /carts/{id}). "
            "If current prices produce a different subtotal, checkout fails with PRICE_CHANGED instead "
            "of charging an amount the customer did not see."
        ),
    )
    payment_token = serializers.ChoiceField(
        choices=payments.TEST_TOKENS,
        default=payments.TOKEN_OK,
        help_text=(
            "Fake provider test token (like a test card): tok_ok approves, tok_decline declines, tok_timeout "
            "never reaches the provider, tok_timeout_after_charge charges but loses the response. The last two "
            "return 202 and are resolved by the background reconciler."
        ),
    )


class ProductUpdateIn(serializers.Serializer):
    name = serializers.CharField(required=False, max_length=200)
    unit_price_cents = StrictIntegerField(required=False, min_value=0)
    stock = StrictIntegerField(required=False, min_value=0)
    is_active = serializers.BooleanField(required=False)


# ---------- outputs ----------


class ProductOut(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = ["id", "name", "unit_price_cents", "stock", "is_active"]


class CartLineOut(serializers.Serializer):
    product_id = serializers.CharField()
    name = serializers.CharField()
    unit_price_cents = serializers.IntegerField(help_text="Current price; charged at checkout.")
    quantity = serializers.IntegerField()
    line_total_cents = serializers.IntegerField()
    available_stock = serializers.IntegerField()
    issue = serializers.ChoiceField(
        choices=["INSUFFICIENT_STOCK", "PRODUCT_UNAVAILABLE"],
        allow_null=True,
        help_text="Set when this line would currently block checkout.",
    )


class CartOut(serializers.Serializer):
    id = serializers.UUIDField(source="cart.id")
    status = serializers.ChoiceField(choices=["open", "checked_out"], source="cart.status")
    items = CartLineOut(many=True, source="lines")
    item_count = serializers.IntegerField()
    subtotal_cents = serializers.IntegerField()
    checkout_ready = serializers.BooleanField()
    order_id = serializers.UUIDField(allow_null=True)
    created_at = serializers.DateTimeField(source="cart.created_at")
    updated_at = serializers.DateTimeField(source="cart.updated_at")


class OrderLineOut(serializers.ModelSerializer):
    class Meta:
        model = OrderLine
        fields = ["product_id", "product_name", "unit_price_cents", "quantity", "line_total_cents"]


class OrderOut(serializers.ModelSerializer):
    cart_id = serializers.UUIDField()
    coupon_code = serializers.CharField(source="coupon_id", allow_null=True)
    lines = OrderLineOut(many=True)

    class Meta:
        model = Order
        fields = [
            "id",
            "status",
            "failure_reason",
            "cart_id",
            "lines",
            "subtotal_cents",
            "coupon_code",
            "discount_percent",
            "discount_cents",
            "total_cents",
            "payment_reference",
            "created_at",
            "placed_at",
        ]


class CouponOut(serializers.ModelSerializer):
    order_id = serializers.UUIDField(
        allow_null=True, read_only=True, help_text="The order holding (reserved) or that redeemed this coupon."
    )

    class Meta:
        model = Coupon
        fields = ["code", "percent_off", "milestone", "status", "created_at", "redeemed_at", "order_id"]


class MilestoneOut(serializers.Serializer):
    every_n_orders = serializers.IntegerField()
    percent_off = serializers.IntegerField()
    orders_placed = serializers.IntegerField()
    last_rewarded_milestone = serializers.IntegerField()
    next_milestone = serializers.IntegerField()
    unrewarded_milestones = serializers.IntegerField()


class ProductSalesOut(serializers.Serializer):
    product_id = serializers.CharField()
    name = serializers.CharField()
    quantity_sold = serializers.IntegerField()
    gross_revenue_cents = serializers.IntegerField()


class CouponCountsOut(serializers.Serializer):
    generated = serializers.IntegerField()
    available = serializers.IntegerField()
    reserved = serializers.IntegerField(help_text="Held by an order awaiting payment confirmation.")
    redeemed = serializers.IntegerField()


class ReportOut(serializers.Serializer):
    orders_placed = serializers.IntegerField()
    orders_pending_payment = serializers.IntegerField(help_text="Stock and coupons held, payment unconfirmed.")
    gross_revenue_cents = serializers.IntegerField(help_text="Sum of order subtotals, before discounts.")
    discounts_cents = serializers.IntegerField()
    net_revenue_cents = serializers.IntegerField(help_text="gross_revenue_cents - discounts_cents.")
    products = ProductSalesOut(many=True)
    coupons = CouponCountsOut()
    milestones = MilestoneOut()


class OutboxStatusOut(serializers.Serializer):
    unpublished = serializers.IntegerField(help_text="Committed events not yet confirmed by RabbitMQ.")
    published = serializers.IntegerField()
    failing = serializers.IntegerField(help_text="Unpublished events with at least one failed publish attempt.")


class EventsStatusOut(serializers.Serializer):
    outbox = OutboxStatusOut()
    processed = serializers.DictField(
        child=serializers.IntegerField(), help_text="Events applied per consumer (inbox rows)."
    )


class HealthOut(serializers.Serializer):
    database = serializers.CharField()
    cache = serializers.CharField()


class ErrorBody(serializers.Serializer):
    code = serializers.CharField(help_text="Stable machine-readable code. Branch on this.")
    message = serializers.CharField(help_text="Human-readable; may change.")
    details = serializers.DictField(help_text="Code-specific context, e.g. shortages or the existing order id.")


class ErrorOut(serializers.Serializer):
    error = ErrorBody()
