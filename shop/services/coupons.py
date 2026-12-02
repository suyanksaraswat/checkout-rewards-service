"""Milestone coupons. Milestone k is reached when the store has placed k*n orders; each milestone
earns at most one coupon, enforced by the unique constraint on Coupon.milestone."""

import secrets

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Max, OuterRef, Subquery

from shop import errors
from shop.models import Coupon, Order

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _new_code(percent: int) -> str:
    return f"SAVE{percent}-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))


def milestone_status() -> dict:
    n = settings.COUPON_EVERY_N_ORDERS
    orders_placed = Order.objects.filter(status=Order.Status.PLACED).count()
    last = Coupon.objects.aggregate(m=Max("milestone"))["m"] or 0
    next_milestone = last + n
    return {
        "every_n_orders": n,
        "percent_off": settings.COUPON_PERCENT_OFF,
        "orders_placed": orders_placed,
        "last_rewarded_milestone": last,
        "next_milestone": next_milestone,
        "unrewarded_milestones": max(0, (orders_placed - last) // n),
    }


def generate_coupon() -> Coupon:
    """Create the coupon for the oldest unrewarded milestone, or raise NoEligibleMilestone.

    Two admins racing for the same milestone both compute it; the unique constraint lets one insert,
    the other retries and re-evaluates against what was just committed."""
    for _ in range(3):
        try:
            with transaction.atomic():
                status = milestone_status()
                if status["orders_placed"] < status["next_milestone"]:
                    raise errors.NoEligibleMilestone("No unrewarded order milestone has been reached yet.", **status)
                return Coupon.objects.create(
                    code=_new_code(settings.COUPON_PERCENT_OFF),
                    percent_off=settings.COUPON_PERCENT_OFF,
                    milestone=status["next_milestone"],
                )
        except IntegrityError:
            continue
    raise errors.Conflict("Coupon generation is contended; retry the request.")


def list_coupons():
    holders = Order.objects.exclude(status=Order.Status.FAILED).filter(coupon_id=OuterRef("pk")).values("id")[:1]
    return Coupon.objects.annotate(order_id=Subquery(holders))
