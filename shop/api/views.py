from drf_spectacular.utils import OpenApiExample, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from shop import errors
from shop.api import serializers as s
from shop.api.docs import error_responses
from shop.services import carts, catalog, checkout, coupons, reporting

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
    @extend_schema(
        tags=["Checkout"],
        summary="Check out a cart (idempotent, retry-safe)",
        description=(
            "Validates the cart, reserves stock, applies an optional coupon, takes (fake) payment and places "
            "the order in a single transaction. Any failure leaves stock, coupon and cart untouched.\n\n"
            "**Retries:** the cart is the idempotency key. Repeating the request for a cart that is already "
            "checked out with the same `coupon_code` returns the original order with **200** and header "
            "`Idempotent-Replay: true`. Any other request against a checked-out cart is "
            "`409 CART_ALREADY_CHECKED_OUT` and includes the existing `order_id`."
        ),
        request=s.CheckoutIn,
        responses={
            201: OpenApiResponse(s.OrderOut, description="Order placed."),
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
            ),
        },
        examples=[
            OpenApiExample("No coupon", value={}, request_only=True),
            OpenApiExample(
                "With coupon and price guard",
                value={"coupon_code": "SAVE10-ABCD2345", "expected_subtotal_cents": 4997},
                request_only=True,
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
        )
        order = checkout.get_order(result.order.id)
        if result.replayed:
            return Response(s.OrderOut(order).data, status=status.HTTP_200_OK, headers={"Idempotent-Replay": "true"})
        return Response(s.OrderOut(order).data, status=status.HTTP_201_CREATED)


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
