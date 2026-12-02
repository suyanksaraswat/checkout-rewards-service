"""Competing and repeated operations. Each test releases N threads at once against a real Postgres, each
with its own connection, so these exercise the row locks and constraints rather than test-client ordering.
Without the locks these assertions fail (see DECISIONS.md, "Verifying the tests can fail")."""

from collections import Counter

import pytest
from rest_framework.test import APIClient

from shop.models import Cart, Coupon, Order, Product
from shop.tests.conftest import checkout_over_http, race

pytestmark = pytest.mark.django_db(transaction=True)


def statuses(results):
    return Counter(code for code, _ in results)


def test_concurrent_checkouts_never_oversell(product, cart_with):
    product("lamp", stock=3)
    product("mug", stock=1000)
    carts = [cart_with({"lamp": 1, "mug": 1}) if i % 2 else cart_with({"mug": 1, "lamp": 1}) for i in range(12)]

    results = race(checkout_over_http, [(c,) for c in carts])

    assert statuses(results) == {201: 3, 409: 9}
    assert {body["error"]["code"] for code, body in results if code == 409} == {"INSUFFICIENT_STOCK"}
    assert Product.objects.get(pk="lamp").stock == 0
    assert Product.objects.get(pk="mug").stock == 1000 - 3
    assert Order.objects.count() == 3


def test_concurrent_checkouts_with_mixed_quantities_sell_at_most_the_stock(product, cart_with):
    product("lamp", stock=5)
    quantities = [2, 1, 3, 2, 1, 2, 1, 3, 2, 1]
    carts = [cart_with({"lamp": q}) for q in quantities]

    results = race(checkout_over_http, [(c,) for c in carts])

    sold = sum(body["lines"][0]["quantity"] for code, body in results if code == 201)
    assert 0 < sold <= 5
    assert Product.objects.get(pk="lamp").stock == 5 - sold
    assert all(code in (201, 409) for code, _ in results)


def test_retrying_the_same_checkout_concurrently_creates_one_order(product, cart_with):
    product("mug", stock=10)
    cart_id = cart_with({"mug": 2})

    results = race(checkout_over_http, [(cart_id,)] * 8)

    # Retries that land while the first attempt is still charging see it pending (202); later ones see it
    # placed (200). Either way they all get the same order and nothing is charged or decremented twice.
    codes = statuses(results)
    assert codes[201] == 1
    assert codes[200] + codes[202] == 7
    assert len({body["id"] for _, body in results}) == 1
    assert Order.objects.get().status == Order.Status.PLACED
    assert Product.objects.get(pk="mug").stock == 8


def test_one_coupon_cannot_be_redeemed_by_two_concurrent_checkouts(product, coupon, cart_with):
    # Distinct products per cart, so product row locks cannot serialize these checkouts and hide a missing
    # coupon lock: the coupon is the only contended row.
    for i in range(6):
        product(f"item{i}", price=1000, stock=100)
    coupon("SAVE10-RACE")
    carts = [cart_with({f"item{i}": 1}) for i in range(6)]

    results = race(checkout_over_http, [(c, {"coupon_code": "SAVE10-RACE"}) for c in carts])

    assert statuses(results) == {201: 1, 409: 5}
    assert {body["error"]["code"] for code, body in results if code == 409} == {"COUPON_ALREADY_REDEEMED"}
    winner = next(body for code, body in results if code == 201)
    assert winner["discount_cents"] == 100
    coupon_row = Coupon.objects.get(pk="SAVE10-RACE")
    assert coupon_row.status == Coupon.Status.REDEEMED
    assert str(Order.objects.get(coupon=coupon_row).id) == winner["id"]
    assert Cart.objects.filter(status=Cart.Status.OPEN).count() == 5


def test_concurrent_admin_generation_rewards_each_milestone_once(settings, product, cart_with):
    settings.COUPON_EVERY_N_ORDERS = 2
    product("mug", stock=100)
    for _ in range(4):
        checkout_over_http(cart_with({"mug": 1}))

    results = race(lambda: APIClient().post("/api/admin/coupons").status_code, [()] * 8)

    assert Counter(results) == {201: 2, 409: 6}
    assert sorted(Coupon.objects.values_list("milestone", flat=True)) == [2, 4]


def test_cart_edit_racing_checkout_is_either_included_or_rejected(product, cart_with):
    product("mug", stock=1000)
    product("tshirt", stock=1000)

    def act(kind, cart_id):
        if kind == "edit":
            return APIClient().put(f"/api/carts/{cart_id}/items/tshirt", {"quantity": 1}, format="json").status_code
        return checkout_over_http(cart_id)

    for _ in range(10):
        cart_id = cart_with({"mug": 1})

        edit_status, (checkout_status, order) = race(act, [("edit", cart_id), ("checkout", cart_id)])
        ordered = {line["product_id"] for line in order["lines"]}

        assert checkout_status == 201
        if edit_status == 201:
            assert ordered == {"mug", "tshirt"}, "edit was accepted but missed by the order"
        else:
            assert edit_status == 409
            assert ordered == {"mug"}
