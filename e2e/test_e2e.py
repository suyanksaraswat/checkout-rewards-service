"""End-to-end checks against the running stack (`make e2e`): nginx in front of several API replicas, Celery
worker and beat, Postgres and Redis. Requests go through the load balancer, so the concurrent races below
(oversell, retry storm, coupon) genuinely land on different API containers and processes; only the database
serializes them.

Each test uses its own seeded product so the tests do not disturb each other's stock, and sets that stock first
because the stack keeps data between runs."""

import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx

from e2e.conftest import BASE_URL, eventually, new_client


def checkout(cart_id: str, body: dict | None = None):
    with new_client() as client:
        r = client.post(f"/carts/{cart_id}/checkout", json=body or {})
        return r.status_code, r.json(), r.headers


def concurrently(fn, args_list):
    with ThreadPoolExecutor(max_workers=len(args_list)) as pool:
        return list(pool.map(lambda args: fn(*args), args_list))


def stock(api, product_id: str) -> int:
    return api.get(f"/products/{product_id}").json()["stock"]


def test_health_reports_database_and_cache(api):
    r = api.get("/health")
    assert r.status_code == 200
    assert r.json() == {"database": "ok", "cache": "ok"}


def test_requests_are_spread_across_api_replicas_and_carry_a_request_id():
    instances = set()
    for _ in range(30):
        # A new connection per request, so nginx picks an upstream each time.
        r = httpx.get(f"{BASE_URL}/api/health", headers={"Connection": "close"}, timeout=10)
        assert r.status_code == 200
        assert r.headers.get("X-Request-ID")
        instances.add(r.headers.get("X-Instance"))

    assert None not in instances
    if int(os.environ.get("E2E_EXPECT_REPLICAS", "1")) > 1:
        assert len(instances) >= 2, f"all requests hit one replica: {instances}"

    echoed = httpx.get(f"{BASE_URL}/api/health", headers={"X-Request-ID": "e2e-abc"}, timeout=10)
    assert echoed.headers.get("X-Request-ID") == "e2e-abc"


def test_concurrent_checkouts_across_processes_never_oversell(api, set_stock, cart_with):
    set_stock("lamp-limited", 3)
    carts = [cart_with({"lamp-limited": 1}) for _ in range(20)]

    results = concurrently(checkout, [(c,) for c in carts])

    assert Counter(code for code, _, _ in results) == {201: 3, 409: 17}
    assert {body["error"]["code"] for code, body, _ in results if code == 409} == {"INSUFFICIENT_STOCK"}
    assert stock(api, "lamp-limited") == 0


def test_retry_storm_on_one_cart_places_one_order(api, set_stock, cart_with):
    set_stock("mug", 100)
    cart_id = cart_with({"mug": 2})

    results = concurrently(checkout, [(cart_id,)] * 10)

    # One request places the order. The rest are replays: 200 if they read it after payment was confirmed,
    # 202 if they read it while the first request was still between reserve and finalize.
    codes = Counter(code for code, _, _ in results)
    assert codes[201] == 1
    assert codes[200] + codes[202] == 9
    assert all(h.get("Idempotent-Replay") == "true" for code, _, h in results if code != 201)
    order_ids = {body["id"] for _, body, _ in results}
    assert len(order_ids) == 1
    assert api.get(f"/orders/{order_ids.pop()}").json()["status"] == "placed"
    assert stock(api, "mug") == 98


def test_stuck_payment_is_failed_by_the_reconciler_and_releases_stock(api, set_stock, cart_with):
    set_stock("notebook", 50)
    cart_id = cart_with({"notebook": 2})

    code, order, _ = checkout(cart_id, {"payment_token": "tok_timeout"})
    assert (code, order["status"]) == (202, "pending_payment")
    assert stock(api, "notebook") == 48  # held while the outcome is unknown

    replay_code, replay, headers = checkout(cart_id, {"payment_token": "tok_timeout"})
    assert (replay_code, replay["id"], headers.get("Idempotent-Replay")) == (202, order["id"], "true")

    final = eventually(lambda: api.get(f"/orders/{order['id']}").json(), lambda o: o["status"] != "pending_payment")
    assert (final["status"], final["failure_reason"]) == ("failed", "payment_not_confirmed")
    assert api.get(f"/carts/{cart_id}").json()["status"] == "open"
    assert stock(api, "notebook") == 50


def test_charge_whose_response_was_lost_is_placed_by_the_reconciler(api, set_stock, cart_with):
    set_stock("headphones", 50)
    cart_id = cart_with({"headphones": 1})

    code, order, _ = checkout(cart_id, {"payment_token": "tok_timeout_after_charge"})
    assert (code, order["status"]) == (202, "pending_payment")

    final = eventually(lambda: api.get(f"/orders/{order['id']}").json(), lambda o: o["status"] != "pending_payment")
    assert final["status"] == "placed"
    assert final["payment_reference"]
    assert stock(api, "headphones") == 49


def test_declined_payment_reopens_the_cart_and_a_retry_succeeds(api, set_stock, cart_with):
    set_stock("sticker", 100)
    cart_id = cart_with({"sticker": 3})

    code, body, _ = checkout(cart_id, {"payment_token": "tok_decline"})
    assert (code, body["error"]["code"]) == (402, "PAYMENT_DECLINED")
    assert api.get(f"/carts/{cart_id}").json()["status"] == "open"
    assert stock(api, "sticker") == 100

    code, order, _ = checkout(cart_id, {"payment_token": "tok_ok"})
    assert (code, order["status"]) == (201, "placed")
    assert stock(api, "sticker") == 97


def test_order_events_fan_out_to_every_consumer(api, set_stock, cart_with):
    """order.placed goes outbox -> Celery worker -> RabbitMQ exchange -> one queue per consumer."""
    set_stock("notebook", 1000)
    before = api.get("/admin/events").json()

    code, _, _ = checkout(cart_with({"notebook": 1}), {"payment_token": "tok_ok"})
    assert code == 201

    def caught_up(now):
        return (
            now["processed"]["rewards"] >= before["processed"]["rewards"] + 1
            and now["processed"]["notifications"] >= before["processed"]["notifications"] + 1
            and now["outbox"]["unpublished"] == 0
        )

    eventually(lambda: api.get("/admin/events").json(), caught_up, timeout=30)


def test_milestone_coupon_is_generated_and_redeemed_exactly_once(api, set_stock, cart_with):
    set_stock("tshirt", 10_000)

    def milestones():
        return api.get("/admin/report").json()["milestones"]

    while milestones()["unrewarded_milestones"] < 1:
        code, _, _ = checkout(cart_with({"tshirt": 1}))
        assert code == 201

    r = api.post("/admin/coupons")
    assert r.status_code == 201, r.text
    code = r.json()["code"]

    carts = [cart_with({"tshirt": 1}) for _ in range(5)]
    results = concurrently(checkout, [(c, {"coupon_code": code}) for c in carts])

    assert Counter(status for status, _, _ in results) == {201: 1, 409: 4}
    assert {b["error"]["code"] for s, b, _ in results if s == 409} == {"COUPON_ALREADY_REDEEMED"}
    coupons = {c["code"]: c for c in api.get("/admin/coupons").json()}
    winner = next(b for s, b, _ in results if s == 201)
    assert coupons[code]["status"] == "redeemed"
    assert coupons[code]["order_id"] == winner["id"]
