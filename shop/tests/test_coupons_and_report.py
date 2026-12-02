import pytest

from shop.models import Coupon, Order

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def every_second_order(settings):
    settings.COUPON_EVERY_N_ORDERS = 2
    settings.COUPON_PERCENT_OFF = 10


def place_orders(api, cart_with, count, pid="mug", coupon_code=None):
    ids = []
    for _ in range(count):
        cart_id = cart_with({pid: 1})
        body = {"coupon_code": coupon_code} if coupon_code else {}
        r = api.post(f"/api/carts/{cart_id}/checkout", body, format="json")
        assert r.status_code == 201, r.json()
        ids.append(r.json()["id"])
    return ids


def test_coupon_only_after_milestone_and_once_per_milestone(api, product, cart_with):
    product("mug", stock=100)

    place_orders(api, cart_with, 1)
    too_early = api.post("/api/admin/coupons")
    place_orders(api, cart_with, 1)
    earned = api.post("/api/admin/coupons")
    again = api.post("/api/admin/coupons")

    assert (too_early.status_code, too_early.json()["error"]["code"]) == (409, "NO_ELIGIBLE_MILESTONE")
    assert too_early.json()["error"]["details"]["next_milestone"] == 2
    assert earned.status_code == 201
    assert (earned.json()["milestone"], earned.json()["percent_off"], earned.json()["status"]) == (2, 10, "available")
    assert again.status_code == 409
    assert again.json()["error"]["details"]["next_milestone"] == 4


def test_missed_milestones_are_each_rewarded_once(api, product, cart_with):
    product("mug", stock=100)
    place_orders(api, cart_with, 5)

    results = [api.post("/api/admin/coupons").status_code for _ in range(3)]

    assert results == [201, 201, 409]
    assert list(Coupon.objects.values_list("milestone", flat=True)) == [2, 4]


@pytest.mark.django_db(transaction=True)
def test_report_reconciles_with_orders_and_coupons_and_does_not_mutate(api, product, cart_with):
    product("mug", price=1250, stock=100)
    product("sticker", price=333, stock=100)
    place_orders(api, cart_with, 2, pid="mug")
    code = api.post("/api/admin/coupons").json()["code"]
    place_orders(api, cart_with, 1, pid="sticker", coupon_code=code)
    cart_id = cart_with({"sticker": 3})
    api.post(f"/api/carts/{cart_id}/checkout", {}, format="json")
    api.post("/api/admin/coupons")

    first = api.get("/api/admin/report").json()
    second = api.get("/api/admin/report").json()

    assert first == second
    orders = [api.get(f"/api/orders/{o.id}").json() for o in Order.objects.all()]
    assert first["orders_placed"] == len(orders) == 4
    assert first["gross_revenue_cents"] == sum(o["subtotal_cents"] for o in orders) == 2 * 1250 + 333 + 999
    assert first["discounts_cents"] == sum(o["discount_cents"] for o in orders) == 33
    assert first["net_revenue_cents"] == first["gross_revenue_cents"] - first["discounts_cents"]
    assert {p["product_id"]: p["quantity_sold"] for p in first["products"]} == {"mug": 2, "sticker": 4}
    assert first["coupons"] == {"generated": 2, "available": 1, "reserved": 0, "redeemed": 1}
    assert first["orders_pending_payment"] == 0
    assert first["coupons"]["redeemed"] == sum(1 for o in orders if o["coupon_code"])
