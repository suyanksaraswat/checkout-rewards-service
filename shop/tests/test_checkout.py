import pytest

from shop.models import Cart, Coupon, Order, Product

pytestmark = pytest.mark.django_db


def test_checkout_places_order_and_decrements_stock(api, product, cart_with):
    product("mug", price=1250, stock=10)
    product("sticker", price=333, stock=10)
    cart_id = cart_with({"mug": 2, "sticker": 3})

    r = api.post(f"/api/carts/{cart_id}/checkout", {}, format="json")

    assert r.status_code == 201
    order = r.json()
    assert order["status"] == "placed"
    assert order["placed_at"] is not None
    assert (order["subtotal_cents"], order["discount_cents"], order["total_cents"]) == (3499, 0, 3499)
    assert Product.objects.get(pk="mug").stock == 8
    assert Product.objects.get(pk="sticker").stock == 7
    assert api.get(f"/api/orders/{order['id']}").json() == order


def test_order_keeps_what_was_charged_after_catalogue_changes(api, product, cart_with):
    product("mug", price=1250, name="Ceramic Mug")
    cart_id = cart_with({"mug": 2})
    order_id = api.post(f"/api/carts/{cart_id}/checkout", {}, format="json").json()["id"]

    api.patch("/api/admin/products/mug", {"unit_price_cents": 9999, "name": "Renamed"}, format="json")

    line = api.get(f"/api/orders/{order_id}").json()["lines"][0]
    assert (line["product_name"], line["unit_price_cents"], line["line_total_cents"]) == ("Ceramic Mug", 1250, 2500)


def test_coupon_discount_is_applied_and_coupon_consumed(api, product, coupon, cart_with):
    product("sticker", price=333)
    coupon("SAVE10-TEST", percent=10)
    cart_id = cart_with({"sticker": 3})

    r = api.post(f"/api/carts/{cart_id}/checkout", {"coupon_code": " save10-test "}, format="json")

    assert r.status_code == 201
    assert (r.json()["subtotal_cents"], r.json()["discount_cents"], r.json()["total_cents"]) == (999, 100, 899)
    assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.REDEEMED


def test_used_and_unknown_coupons_are_rejected(api, product, coupon, cart_with):
    product("mug")
    coupon("SAVE10-TEST")
    first, second = cart_with({"mug": 1}), cart_with({"mug": 1})
    api.post(f"/api/carts/{first}/checkout", {"coupon_code": "SAVE10-TEST"}, format="json")

    reused = api.post(f"/api/carts/{second}/checkout", {"coupon_code": "SAVE10-TEST"}, format="json")
    unknown = api.post(f"/api/carts/{second}/checkout", {"coupon_code": "NOPE"}, format="json")

    assert (reused.status_code, reused.json()["error"]["code"]) == (409, "COUPON_ALREADY_REDEEMED")
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (422, "COUPON_INVALID")
    assert Cart.objects.get(pk=second).status == Cart.Status.OPEN


def test_declined_payment_releases_coupon_and_stock_and_allows_a_new_attempt(api, product, coupon, cart_with):
    product("mug", stock=5)
    coupon("SAVE10-TEST")
    cart_id = cart_with({"mug": 2})
    url = f"/api/carts/{cart_id}/checkout"

    declined = api.post(url, {"coupon_code": "SAVE10-TEST", "payment_token": "tok_decline"}, format="json")

    assert (declined.status_code, declined.json()["error"]["code"]) == (402, "PAYMENT_DECLINED")
    assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.AVAILABLE
    assert Product.objects.get(pk="mug").stock == 5
    assert Cart.objects.get(pk=cart_id).status == Cart.Status.OPEN
    failed = Order.objects.get()
    assert (failed.status, failed.failure_reason) == (Order.Status.FAILED, "payment_declined")

    retry = api.post(url, {"coupon_code": "SAVE10-TEST"}, format="json")

    assert retry.status_code == 201
    assert retry.json()["status"] == "placed"
    assert retry.json()["id"] != str(failed.id)
    assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.REDEEMED
    assert Product.objects.get(pk="mug").stock == 3


def test_stock_failure_does_not_consume_the_coupon(api, product, coupon, cart_with):
    product("lamp", stock=3)
    coupon("SAVE10-TEST")
    cart_id = cart_with({"lamp": 3})
    api.patch("/api/admin/products/lamp", {"stock": 1}, format="json")

    r = api.post(f"/api/carts/{cart_id}/checkout", {"coupon_code": "SAVE10-TEST"}, format="json")

    assert (r.status_code, r.json()["error"]["code"]) == (409, "INSUFFICIENT_STOCK")
    assert r.json()["error"]["details"]["items"] == [{"product_id": "lamp", "requested": 3, "available": 1}]
    assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.AVAILABLE


def test_price_guard_rejects_a_subtotal_the_customer_did_not_see(api, product, cart_with):
    product("mug", price=1000)
    cart_id = cart_with({"mug": 2})
    seen = api.get(f"/api/carts/{cart_id}").json()["subtotal_cents"]
    api.patch("/api/admin/products/mug", {"unit_price_cents": 1100}, format="json")

    stale = api.post(f"/api/carts/{cart_id}/checkout", {"expected_subtotal_cents": seen}, format="json")
    fresh = api.post(f"/api/carts/{cart_id}/checkout", {"expected_subtotal_cents": 2200}, format="json")

    assert stale.status_code == 409
    assert stale.json()["error"]["details"] == {"expected_subtotal_cents": 2000, "current_subtotal_cents": 2200}
    assert fresh.status_code == 201


def test_retry_returns_the_same_order_and_a_different_request_conflicts(api, product, coupon, cart_with):
    product("mug", stock=10)
    coupon("SAVE10-TEST")
    cart_id = cart_with({"mug": 1})

    first = api.post(f"/api/carts/{cart_id}/checkout", {}, format="json")
    retry = api.post(f"/api/carts/{cart_id}/checkout", {}, format="json")
    different = api.post(f"/api/carts/{cart_id}/checkout", {"coupon_code": "SAVE10-TEST"}, format="json")

    assert (first.status_code, retry.status_code) == (201, 200)
    assert retry.headers["Idempotent-Replay"] == "true"
    assert retry.json() == first.json()
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "CART_ALREADY_CHECKED_OUT"
    assert different.json()["error"]["details"]["order_id"] == first.json()["id"]
    assert Product.objects.get(pk="mug").stock == 9
    assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.AVAILABLE


def test_empty_cart_and_withdrawn_product(api, product, cart_with):
    product("mug")
    empty = api.post("/api/carts").json()["id"]
    cart_id = cart_with({"mug": 1})
    api.patch("/api/admin/products/mug", {"is_active": False}, format="json")

    assert api.post(f"/api/carts/{empty}/checkout", {}, format="json").json()["error"]["code"] == "CART_EMPTY"
    r = api.post(f"/api/carts/{cart_id}/checkout", {}, format="json")
    assert (r.status_code, r.json()["error"]["code"]) == (422, "PRODUCT_UNAVAILABLE")


def test_full_discount_gives_a_zero_total_not_a_negative_one(api, product, coupon, cart_with):
    product("mug", price=1)
    coupon("FREE", percent=100)
    cart_id = cart_with({"mug": 1})

    order = api.post(f"/api/carts/{cart_id}/checkout", {"coupon_code": "FREE"}, format="json").json()

    assert (order["discount_cents"], order["total_cents"]) == (1, 0)
