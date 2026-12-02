"""OpenAPI helpers: document each endpoint's error codes as examples of the shared error shape."""

from collections import defaultdict

from drf_spectacular.utils import OpenApiExample, OpenApiResponse

from shop import errors
from shop.api.serializers import ErrorOut

VALIDATION = (
    "VALIDATION_ERROR",
    400,
    "Request body is invalid.",
    {"fields": {"quantity": ["A valid integer is required."]}},
)

EXAMPLE_DETAILS = {
    errors.InsufficientStock: {"items": [{"product_id": "lamp-limited", "requested": 3, "available": 2}]},
    errors.CartAlreadyCheckedOut: {"cart_id": "…", "order_id": "…"},
    errors.CartNotOpen: {"cart_id": "…", "order_id": "…"},
    errors.PriceChanged: {"expected_subtotal_cents": 2500, "current_subtotal_cents": 2700},
    errors.CouponInvalid: {"coupon_code": "SAVE10-XXXX"},
    errors.CouponAlreadyRedeemed: {"coupon_code": "SAVE10-ABCD2345"},
    errors.NoEligibleMilestone: {"orders_placed": 3, "next_milestone": 5, "unrewarded_milestones": 0},
}


def error_responses(*error_types, validation: bool = False, rate_limited: bool = False) -> dict:
    by_status = defaultdict(list)
    for err in error_types:
        by_status[err.status].append(
            OpenApiExample(
                err.code, value={"error": {"code": err.code, "message": "…", "details": EXAMPLE_DETAILS.get(err, {})}}
            )
        )
    if validation:
        code, status, message, details = VALIDATION
        by_status[status].append(
            OpenApiExample(code, value={"error": {"code": code, "message": message, "details": details}})
        )
    if rate_limited:
        by_status[429].append(
            OpenApiExample(
                "RATE_LIMITED",
                value={"error": {"code": "RATE_LIMITED", "message": "Request was throttled.", "details": {}}},
            )
        )
    return {
        status: OpenApiResponse(ErrorOut, description=", ".join(e.name for e in examples), examples=examples)
        for status, examples in by_status.items()
    }
