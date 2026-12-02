"""Load profile for the checkout service.

Shopper        browses, builds carts and checks out (mostly approved, some declined, some with a lost provider
               response that the background reconciler must resolve), and sometimes retries a checkout to
               exercise idempotent replay.
FlashSaleBuyer everyone races for the limited lamp (enable with FLASH_SALE=1; then it is the only user class).
Admin          reads the report and requests coupons at a low rate.

Expected business outcomes (409 out of stock, 402 declined) are counted as successes under their own names, so
the stats table shows them separately; 429 and 5xx are failures. verify.py checks the invariants afterwards."""

import os
import random
import threading
from collections import Counter

from locust import HttpUser, between, events, task

PRODUCTS = ["tshirt", "mug", "notebook", "sticker", "headphones"]
LAMP = "lamp-limited"
FLASH_SALE = os.environ.get("FLASH_SALE") == "1"

_instances: Counter = Counter()
_lock = threading.Lock()


def _seen(response) -> None:
    instance = response.headers.get("X-Instance")
    if instance:
        with _lock:
            _instances[instance] += 1


class ShopClient(HttpUser):
    abstract = True

    def new_cart(self, items: dict[str, int]) -> str | None:
        r = self.client.post("/api/carts", name="/api/carts")
        _seen(r)
        if r.status_code != 201:
            return None
        cart_id = r.json()["id"]
        for pid, qty in items.items():
            with self.client.put(
                f"/api/carts/{cart_id}/items/{pid}",
                json={"quantity": qty},
                name="/api/carts/[id]/items/[product]",
                catch_response=True,
            ) as put:
                _seen(put)
                if put.status_code in (200, 201):
                    put.success()
                elif put.status_code == 409 and put.json()["error"]["code"] == "INSUFFICIENT_STOCK":
                    put.success()  # stock ran out between browsing and adding: an expected outcome
                    return None
                else:
                    put.failure(f"{put.status_code} {put.text[:200]}")
                    return None
        return cart_id

    def checkout(self, cart_id: str, body: dict, label: str = "checkout"):
        """POST checkout; returns (status, json). Business outcomes are successes with a distinct name."""
        with self.client.post(
            f"/api/carts/{cart_id}/checkout", json=body, name=f"/api/carts/[id]/{label}", catch_response=True
        ) as r:
            _seen(r)
            code = r.status_code
            data = r.json() if r.headers.get("Content-Type", "").startswith("application/json") else {}
            if code in (200, 201, 202):
                r.success()
            elif code == 409 and data.get("error", {}).get("code") == "INSUFFICIENT_STOCK":
                r.success()
                r.request_meta["name"] = f"/api/carts/[id]/{label} -> 409 out of stock"
            elif code == 402:
                r.success()
                r.request_meta["name"] = f"/api/carts/[id]/{label} -> 402 declined"
            else:
                r.failure(f"{code} {r.text[:200]}")
            return code, data


class Shopper(ShopClient):
    weight = 20
    wait_time = between(0.2, 1.0)

    @task(3)
    def browse(self):
        r = self.client.get("/api/products", name="/api/products")
        _seen(r)

    @task(1)
    def view_missing_cart(self):
        with self.client.get(
            "/api/carts/00000000-0000-0000-0000-000000000000", name="/api/carts/[id] (404)", catch_response=True
        ) as r:
            _seen(r)
            if r.status_code == 404:
                r.success()
            else:
                r.failure(f"expected 404, got {r.status_code}")

    @task(6)
    def purchase(self):
        picks = random.sample(PRODUCTS, random.randint(1, 3))
        cart_id = self.new_cart({pid: random.randint(1, 2) for pid in picks})
        if not cart_id:
            return
        cart = self.client.get(f"/api/carts/{cart_id}", name="/api/carts/[id]")
        _seen(cart)
        roll = random.random()
        token = "tok_decline" if roll < 0.03 else "tok_timeout" if roll < 0.05 else "tok_ok"
        body = {"expected_subtotal_cents": cart.json()["subtotal_cents"], "payment_token": token}
        code, order = self.checkout(cart_id, body)

        if code in (201, 202) and random.random() < 0.05:
            replay_code, replay = self.checkout(cart_id, body, label="checkout (retry)")
            if replay_code not in (200, 202) or replay.get("id") != order.get("id"):
                events.request.fire(
                    request_type="CHECK",
                    name="idempotent replay returned the same order",
                    response_time=0,
                    response_length=0,
                    exception=AssertionError(f"retry got {replay_code} {replay.get('id')} != {order.get('id')}"),
                )

        if code in (201, 202):
            r = self.client.get(f"/api/orders/{order['id']}", name="/api/orders/[id]")
            _seen(r)


class Admin(ShopClient):
    weight = 1
    wait_time = between(2, 5)

    @task(4)
    def report(self):
        r = self.client.get("/api/admin/report", name="/api/admin/report")
        _seen(r)

    @task(1)
    def generate_coupon(self):
        with self.client.post("/api/admin/coupons", name="/api/admin/coupons", catch_response=True) as r:
            _seen(r)
            if r.status_code in (201, 409):
                r.success()
            else:
                r.failure(f"{r.status_code} {r.text[:200]}")


class FlashSaleBuyer(ShopClient):
    """Every user tries to buy one limited lamp, once."""

    weight = 1
    wait_time = between(0, 0.1)

    def on_start(self):
        self.done = False

    @task
    def buy_lamp(self):
        if self.done:
            return
        self.done = True
        cart_id = self.new_cart({LAMP: 1})
        if cart_id:
            self.checkout(cart_id, {}, label="checkout (flash sale)")


if FLASH_SALE:
    Shopper.abstract = Admin.abstract = True
else:
    FlashSaleBuyer.abstract = True


@events.test_stop.add_listener
def report_instances(environment, **kwargs):
    total = sum(_instances.values())
    if not total:
        return
    print("\nRequests per API instance (X-Instance):")
    for instance, count in _instances.most_common():
        print(f"  {instance}  {count:>7}  {count / total:6.1%}")
    path = os.environ.get("INSTANCES_OUT")
    if path:
        with open(path, "w") as fh:
            fh.write("\n".join(f"{i} {c}" for i, c in _instances.most_common()) + "\n")
