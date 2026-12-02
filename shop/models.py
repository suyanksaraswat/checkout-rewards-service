import uuid

from django.db import models
from django.db.models import Q
from django.db.models.functions import Now


class Product(models.Model):
    id = models.CharField(primary_key=True, max_length=40)
    name = models.CharField(max_length=200)
    unit_price_cents = models.PositiveBigIntegerField()
    stock = models.IntegerField()
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(condition=Q(stock__gte=0), name="product_stock_non_negative"),
        ]

    def __str__(self):
        return self.id


class Cart(models.Model):
    class Status(models.TextChoices):
        OPEN = "open"
        CHECKED_OUT = "checked_out"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField()
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["added_at", "id"]
        constraints = [
            models.UniqueConstraint(fields=["cart", "product"], name="cart_item_unique_product"),
            models.CheckConstraint(condition=Q(quantity__gte=1), name="cart_item_quantity_positive"),
        ]


class Coupon(models.Model):
    class Status(models.TextChoices):
        AVAILABLE = "available"
        RESERVED = "reserved"  # held by an order whose payment is not yet confirmed
        REDEEMED = "redeemed"

    code = models.CharField(primary_key=True, max_length=32)
    percent_off = models.PositiveSmallIntegerField()
    milestone = models.PositiveIntegerField(unique=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.AVAILABLE)
    created_at = models.DateTimeField(auto_now_add=True)
    redeemed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["milestone"]
        constraints = [
            models.CheckConstraint(
                condition=Q(percent_off__gte=1, percent_off__lte=100), name="coupon_percent_in_range"
            ),
        ]


class Order(models.Model):
    class Status(models.TextChoices):
        PENDING_PAYMENT = "pending_payment"
        PLACED = "placed"
        FAILED = "failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING_PAYMENT)
    cart = models.ForeignKey(Cart, on_delete=models.PROTECT, related_name="orders")
    coupon = models.ForeignKey(Coupon, null=True, blank=True, on_delete=models.PROTECT, related_name="orders")
    discount_percent = models.PositiveSmallIntegerField(default=0)
    subtotal_cents = models.PositiveBigIntegerField()
    discount_cents = models.PositiveBigIntegerField()
    total_cents = models.PositiveBigIntegerField()
    payment_reference = models.CharField(max_length=64, default="")
    failure_reason = models.CharField(max_length=64, default="", blank=True)
    # Database clock, not the app container's: N containers' clocks drift, and the reconciler's "pending for
    # longer than T" must be measured against one clock.
    created_at = models.DateTimeField(db_default=Now(), db_index=True)
    placed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(total_cents=models.F("subtotal_cents") - models.F("discount_cents")),
                name="order_total_is_subtotal_minus_discount",
            ),
            # A failed attempt releases its cart and coupon; any other order holds them exclusively.
            models.UniqueConstraint(fields=["cart"], condition=~Q(status="failed"), name="one_live_order_per_cart"),
            models.UniqueConstraint(
                fields=["coupon"], condition=~Q(status="failed"), name="coupon_held_by_one_live_order"
            ),
        ]


class OutboxEvent(models.Model):
    """Written in the same transaction as the state change it describes; relayed to handlers by Celery."""

    topic = models.CharField(max_length=64)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["id"], condition=Q(published_at__isnull=True), name="outbox_unpublished"),
        ]


class OrderLine(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    product_name = models.CharField(max_length=200)
    unit_price_cents = models.PositiveBigIntegerField()
    quantity = models.PositiveIntegerField()
    line_total_cents = models.PositiveBigIntegerField()

    class Meta:
        ordering = ["id"]


class ProcessedEvent(models.Model):
    """Inbox: one row per (consumer, event) applied. Inserted in the same transaction as the consumer's effect,
    so a redelivered message is recognised and skipped."""

    consumer = models.CharField(max_length=64)
    event_id = models.BigIntegerField()
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["consumer", "event_id"], name="event_processed_once_per_consumer")
        ]
