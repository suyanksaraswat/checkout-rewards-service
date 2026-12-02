from django.core.cache import cache
from django.db import connection
from django.db.models import Count
from drf_spectacular.utils import OpenApiExample, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from shop import errors
from shop.api import serializers as s
from shop.api.docs import error_responses
from shop.api.throttling import CheckoutThrottle
from shop.models import Order, ProcessedEvent
from shop.services import carts, catalog, checkout, coupons, events, outbox, reporting

# ---------- products ----------


class ProductList(APIView):
    @extend_schema(tags=["Products"], summary="List products", responses=s.ProductOut(many=True))
    def get(self, request):
        return Response(s.ProductOut(catalog.list_products(), many=True).data)


class ProductDetail(APIView):
    @extend_schema(
        tags=["Products"],
        summary="Get a product",
        responses={200: s.ProductOut, **error_responses(errors.ProductNotFound)},
    )
    def get(self, request, product_id):
        return Response(s.ProductOut(catalog.get_product(product_id)).data)


# ---------- carts ----------


class CartCreate(APIView):
    @extend_schema(tags=["Carts"], summary="Create an empty cart", request=None, responses={201: s.CartOut})
    def post(self, request):
        cart = carts.create_cart()
        return Response(s.CartOut(carts.build_view(cart)).data, status=status.HTTP_201_CREATED)


class CartDetail(APIView):
    @extend_schema(
        tags=["Carts"],
        summary="View a cart with current prices and totals",
        description=(
            "Prices are always the product's *current* price. `issue` flags lines that would block "
            "checkout right now (stock dropped, product withdrawn)."
        ),
        responses={200: s.CartOut, **error_responses(errors.CartNotFound)},
    )
    def get(self, request, cart_id):
        return Response(s.CartOut(carts.view_cart(cart_id)).data)


class CartItem(APIView):
    @extend_schema(
        tags=["Carts"],
        summary="Add an item or set its quantity",
        description=(
            "Sets the line to exactly `quantity` (it does not increment), so retrying the request is harmless. "
            "Returns 201 when the line was created, 200 when an existing line was updated. "
            "Stock is checked here as early feedback but is **not reserved**; checkout re-checks under lock. "
            "To remove a line use DELETE."
        ),
        request=s.SetQuantityIn,
        responses={
            200: s.CartOut,
            201: s.CartOut,
            **error_responses(
                errors.CartNotFound,
                errors.ProductNotFound,
                errors.CartNotOpen,
                errors.InsufficientStock,
                errors.ProductUnavailable,
                validation=True,
            ),
        },
    )
    def put(self, request, cart_id, product_id):
        body = s.SetQuantityIn(data=request.data)
        body.is_valid(raise_exception=True)
        view, created = carts.set_item_quantity(cart_id, product_id, body.validated_data["quantity"])
        return Response(s.CartOut(view).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @extend_schema(
        tags=["Carts"],
        summary="Remove an item",
        responses={200: s.CartOut, **error_responses(errors.CartNotFound, errors.ItemNotInCart, errors.CartNotOpen)},
    )
    def delete(self, request, cart_id, product_id):
        return Response(s.CartOut(carts.remove_item(cart_id, product_id)).data)


# ---------- checkout & orders ----------


class Checkout(APIView):
    throttle_classes = [CheckoutThrottle]

    @extend_schema(
        tags=["Checkout"],
        summary="Check out a cart (idempotent, retry-safe)",
        description=(
            "1. **Reserve** (one transaction): validate the cart, take stock, hold the coupon, create the order as "
            "`pending_payment`.\n"
            "2. **Charge** the payment provider with no database locks held.\n"
            "3. **Finalize**: `placed` (coupon redeemed), or `failed` (stock and coupon released, cart reopened).\n\n"
            "If the provider's answer is lost (`tok_timeout*`), the order stays `pending_payment` and this returns "
            "**202**; a background reconciler (Celery beat) asks the provider and finalizes it. Poll "
            "`GET /orders/{id}`.\n\n"
            "**Retries:** the cart is the idempotency key. Repeating the request for a cart whose order is pending "
            "or placed, with the same `coupon_code`, returns that order (**202** pending / **200** placed) with "
            "header `Idempotent-Replay: true`. A different request is `409 CART_ALREADY_CHECKED_OUT`. After a "
            "declined payment (**402**) the cart is open again and a new attempt is allowed.\n\n"
            "Rate-limited per client (`429 RATE_LIMITED`, `Retry-After`)."
        ),
        request=s.CheckoutIn,
        responses={
            201: OpenApiResponse(s.OrderOut, description="Order placed."),
            202: OpenApiResponse(s.OrderOut, description="Payment outcome unknown; order is `pending_payment`."),
            200: OpenApiResponse(s.OrderOut, description="Retry of a checkout that already succeeded."),
            **error_responses(
                errors.CartNotFound,
                errors.CartAlreadyCheckedOut,
                errors.InsufficientStock,
                errors.PriceChanged,
                errors.CouponAlreadyRedeemed,
                errors.CartEmpty,
                errors.ProductUnavailable,
                errors.CouponInvalid,
                errors.PaymentDeclined,
                validation=True,
                rate_limited=True,
            ),
        },
        examples=[
            OpenApiExample("No coupon", value={}, request_only=True),
            OpenApiExample(
                "With coupon and price guard",
                value={"coupon_code": "SAVE10-ABCD2345", "expected_subtotal_cents": 4997},
                request_only=True,
            ),
            OpenApiExample(
                "Simulate a lost provider response", value={"payment_token": "tok_timeout"}, request_only=True
            ),
        ],
    )
    def post(self, request, cart_id):
        body = s.CheckoutIn(data=request.data)
        body.is_valid(raise_exception=True)
        result = checkout.checkout(
            cart_id,
            coupon_code=body.validated_data.get("coupon_code"),
            expected_subtotal_cents=body.validated_data.get("expected_subtotal_cents"),
            payment_token=body.validated_data["payment_token"],
        )
        order = checkout.get_order(result.order.id)
        headers = {"Idempotent-Replay": "true"} if result.replayed else {}
        if order.status == Order.Status.PENDING_PAYMENT:
            code = status.HTTP_202_ACCEPTED
        else:
            code = status.HTTP_200_OK if result.replayed else status.HTTP_201_CREATED
        return Response(s.OrderOut(order).data, status=code, headers=headers)


class OrderDetail(APIView):
    @extend_schema(
        tags=["Orders"],
        summary="Get an order",
        description="Lines carry the product name and unit price as charged, independent of later catalogue changes.",
        responses={200: s.OrderOut, **error_responses(errors.OrderNotFound)},
    )
    def get(self, request, order_id):
        return Response(s.OrderOut(checkout.get_order(order_id)).data)


# ---------- admin ----------


class AdminProduct(APIView):
    @extend_schema(
        tags=["Admin"],
        summary="Update a product's price, stock, name or availability",
        description="Changes affect open carts immediately (they show current prices) but never placed orders.",
        request=s.ProductUpdateIn,
        responses={200: s.ProductOut, **error_responses(errors.ProductNotFound, validation=True)},
    )
    def patch(self, request, product_id):
        body = s.ProductUpdateIn(data=request.data)
        body.is_valid(raise_exception=True)
        return Response(s.ProductOut(catalog.update_product(product_id, **body.validated_data)).data)


class AdminCoupons(APIView):
    @extend_schema(tags=["Admin"], summary="List coupons", responses=s.CouponOut(many=True))
    def get(self, request):
        return Response(s.CouponOut(coupons.list_coupons(), many=True).data)

    @extend_schema(
        tags=["Admin"],
        summary="Generate the coupon for the next unrewarded milestone",
        description=(
            "Every n-th placed order (n = `COUPON_EVERY_N_ORDERS`) makes one x% coupon available "
            "(x = `COUPON_PERCENT_OFF`). Each call rewards the oldest unrewarded milestone; if none is "
            "eligible it returns `409 NO_ELIGIBLE_MILESTONE` with the current counts. Concurrent calls can "
            "never produce two coupons for the same milestone."
        ),
        request=None,
        responses={201: s.CouponOut, **error_responses(errors.NoEligibleMilestone)},
    )
    def post(self, request):
        coupon = coupons.generate_coupon()
        return Response(s.CouponOut(coupon).data, status=status.HTTP_201_CREATED)


class AdminReport(APIView):
    @extend_schema(
        tags=["Admin"],
        summary="Sales and coupon summary (read-only)",
        description="Computed from a single consistent snapshot; safe to call repeatedly.",
        responses=s.ReportOut,
    )
    def get(self, request):
        return Response(s.ReportOut(reporting.summary()).data)


class AdminEvents(APIView):
    @extend_schema(
        tags=["Admin"],
        summary="Event pipeline status (outbox -> RabbitMQ -> consumers)",
        description=(
            "How many committed events are still waiting to be published, and how many each consumer has "
            "applied. Every placed order produces one `order.placed` event that each consumer applies once."
        ),
        responses=s.EventsStatusOut,
    )
    def get(self, request):
        processed = dict(ProcessedEvent.objects.values("consumer").annotate(n=Count("id")).values_list("consumer", "n"))
        return Response(
            s.EventsStatusOut(
                {"outbox": outbox.status(), "processed": {name: processed.get(name, 0) for name in events.CONSUMERS()}}
            ).data
        )


# ---------- ops ----------


class Health(APIView):
    @extend_schema(
        tags=["Ops"],
        summary="Liveness/readiness for load balancers",
        description="200 when this instance can reach Postgres and the cache (Redis in Docker); 503 otherwise.",
        responses={200: s.HealthOut, 503: s.HealthOut},
    )
    def get(self, request):
        result = {"database": "ok", "cache": "ok"}
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
        except Exception as exc:  # noqa: BLE001
            result["database"] = f"error: {exc.__class__.__name__}"
        try:
            cache.set("health:ping", "1", timeout=5)
            if cache.get("health:ping") != "1":
                result["cache"] = "error: read mismatch"
        except Exception as exc:  # noqa: BLE001
            result["cache"] = f"error: {exc.__class__.__name__}"
        healthy = all(v == "ok" for v in result.values())
        return Response(result, status=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE)
