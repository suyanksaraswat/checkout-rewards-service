import uuid

import pytest

pytestmark = pytest.mark.django_db


def test_cart_shows_current_prices_and_totals(api, product, cart_with):
    product("mug", price=1250, stock=10)
    product("sticker", price=333, stock=10)
    cart_id = cart_with({"mug": 2, "sticker": 3})

    body = api.get(f"/api/carts/{cart_id}").json()

    assert body["subtotal_cents"] == 2 * 1250 + 3 * 333
    assert body["item_count"] == 5
    assert body["checkout_ready"] is True
    assert {i["product_id"]: i["line_total_cents"] for i in body["items"]} == {"mug": 2500, "sticker": 999}


def test_put_sets_quantity_rather_than_incrementing(api, product):
    product("mug", stock=10)
    cart_id = api.post("/api/carts").json()["id"]

    first = api.put(f"/api/carts/{cart_id}/items/mug", {"quantity": 2}, format="json")
    retry = api.put(f"/api/carts/{cart_id}/items/mug", {"quantity": 2}, format="json")

    assert (first.status_code, retry.status_code) == (201, 200)
    assert retry.json()["items"][0]["quantity"] == 2


@pytest.mark.parametrize("quantity", [0, -1, 2.5, "2", True, None, 101])
def test_invalid_quantities_never_enter_the_cart(api, product, quantity):
    product("mug", stock=500)
    cart_id = api.post("/api/carts").json()["id"]

    r = api.put(f"/api/carts/{cart_id}/items/mug", {"quantity": quantity}, format="json")

    assert r.status_code == 400
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert api.get(f"/api/carts/{cart_id}").json()["items"] == []


def test_unknown_inactive_and_over_stock_products_are_rejected(api, product):
    product("mug", stock=2)
    product("retired", active=False)
    cart_id = api.post("/api/carts").json()["id"]

    unknown = api.put(f"/api/carts/{cart_id}/items/nope", {"quantity": 1}, format="json")
    inactive = api.put(f"/api/carts/{cart_id}/items/retired", {"quantity": 1}, format="json")
    too_many = api.put(f"/api/carts/{cart_id}/items/mug", {"quantity": 3}, format="json")

    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "PRODUCT_NOT_FOUND")
    assert (inactive.status_code, inactive.json()["error"]["code"]) == (422, "PRODUCT_UNAVAILABLE")
    assert (too_many.status_code, too_many.json()["error"]["code"]) == (409, "INSUFFICIENT_STOCK")
    assert too_many.json()["error"]["details"]["items"] == [{"product_id": "mug", "requested": 3, "available": 2}]


def test_remove_item_and_missing_cart(api, product, cart_with):
    product("mug")
    cart_id = cart_with({"mug": 1})

    assert api.delete(f"/api/carts/{cart_id}/items/mug").json()["items"] == []
    assert api.delete(f"/api/carts/{cart_id}/items/mug").json()["error"]["code"] == "ITEM_NOT_IN_CART"
    assert api.get(f"/api/carts/{uuid.uuid4()}").json()["error"]["code"] == "CART_NOT_FOUND"
    assert api.get("/api/carts/not-a-uuid").status_code == 404


def test_checked_out_cart_is_frozen(api, product, cart_with):
    product("mug")
    product("tshirt")
    cart_id = cart_with({"mug": 1})
    order_id = api.post(f"/api/carts/{cart_id}/checkout", {}, format="json").json()["id"]

    add = api.put(f"/api/carts/{cart_id}/items/tshirt", {"quantity": 1}, format="json")
    remove = api.delete(f"/api/carts/{cart_id}/items/mug")

    for r in (add, remove):
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "CART_NOT_OPEN"
        assert r.json()["error"]["details"]["order_id"] == order_id


def test_cart_flags_lines_that_would_block_checkout(api, product, cart_with):
    product("mug", stock=5)
    cart_id = cart_with({"mug": 4})
    api.patch("/api/admin/products/mug", {"stock": 3}, format="json")

    body = api.get(f"/api/carts/{cart_id}").json()

    assert body["items"][0]["issue"] == "INSUFFICIENT_STOCK"
    assert body["checkout_ready"] is False
