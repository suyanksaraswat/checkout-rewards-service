"""Read-only summary over PLACED orders (pending and failed attempts are not revenue).

All queries run in one REPEATABLE READ snapshot, so the figures reconcile with each other even while orders
are being placed."""

from django.db import connection, transaction
from django.db.models import Count, Q, Sum

from shop.models import Coupon, Order, OrderLine, Product
from shop.services import coupons


def summary() -> dict:
    owns_transaction = not connection.in_atomic_block
    with transaction.atomic():
        if owns_transaction and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

        placed = Order.objects.filter(status=Order.Status.PLACED)
        totals = placed.aggregate(
            orders=Count("id"),
            gross=Sum("subtotal_cents", default=0),
            discounts=Sum("discount_cents", default=0),
            net=Sum("total_cents", default=0),
        )
        per_product = list(
            OrderLine.objects.filter(order__status=Order.Status.PLACED)
            .values("product_id")
            .annotate(quantity=Sum("quantity"), gross=Sum("line_total_cents"))
            .order_by("product_id")
        )
        names = dict(Product.objects.filter(pk__in=[r["product_id"] for r in per_product]).values_list("pk", "name"))
        coupon_counts = Coupon.objects.aggregate(
            generated=Count("code"),
            available=Count("code", filter=Q(status=Coupon.Status.AVAILABLE)),
            reserved=Count("code", filter=Q(status=Coupon.Status.RESERVED)),
            redeemed=Count("code", filter=Q(status=Coupon.Status.REDEEMED)),
        )
        pending = Order.objects.filter(status=Order.Status.PENDING_PAYMENT).count()
        milestones = coupons.milestone_status()

    return {
        "orders_placed": totals["orders"],
        "orders_pending_payment": pending,
        "gross_revenue_cents": totals["gross"],
        "discounts_cents": totals["discounts"],
        "net_revenue_cents": totals["net"],
        "products": [
            {
                "product_id": r["product_id"],
                "name": names.get(r["product_id"], ""),
                "quantity_sold": r["quantity"],
                "gross_revenue_cents": r["gross"],
            }
            for r in per_product
        ],
        "coupons": coupon_counts,
        "milestones": milestones,
    }
