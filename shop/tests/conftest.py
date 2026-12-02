import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.core.cache import cache
from django.db import connection
from kombu import Queue
from rest_framework.test import APIClient

from shop.models import Coupon, Product
from shop.services import events


@pytest.fixture
def api():
    return APIClient()


@pytest.fixture
def product(db):
    def make(pid="mug", price=1250, stock=10, name=None, active=True):
        return Product.objects.create(
            id=pid, name=name or pid.title(), unit_price_cents=price, stock=stock, is_active=active
        )

    return make


@pytest.fixture
def coupon(db):
    def make(code="SAVE10-TEST", percent=10, milestone=5):
        return Coupon.objects.create(code=code, percent_off=percent, milestone=milestone)

    return make


@pytest.fixture
def cart_with(api):
    """Create a cart over HTTP holding {product_id: quantity}; returns the cart id."""

    def make(items: dict[str, int]):
        cart_id = api.post("/api/carts").json()["id"]
        for pid, qty in items.items():
            r = api.put(f"/api/carts/{cart_id}/items/{pid}", {"quantity": qty}, format="json")
            assert r.status_code in (200, 201), r.json()
        return cart_id

    return make


@pytest.fixture(autouse=True)
def isolated_cache(settings):
    """Unit tests use the in-process cache (Redis only in Docker); clear it so fake-payment records and
    rate-limit counters never leak between tests. Rate limiting is off except in its own test."""
    settings.CHECKOUT_RATE_LIMIT = None
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def empty_event_queues():
    """Unit tests publish to kombu's in-memory broker, which is process-global: start each test empty."""

    def purge():
        with events.connection() as conn:
            for entity in events.topology():
                bound = entity(conn.default_channel)
                bound.declare()
                if isinstance(entity, Queue):
                    bound.purge()

    purge()
    yield
    purge()


def race(fn, args_list):
    """Run fn(*args) for every args tuple at the same instant, each on its own thread and DB connection.

    A barrier releases all threads together so the requests genuinely overlap inside the database."""
    barrier = threading.Barrier(len(args_list))

    def run(args):
        try:
            barrier.wait(timeout=10)
            return fn(*args)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=len(args_list)) as pool:
        return list(pool.map(run, args_list))


def checkout_over_http(cart_id, body=None):
    response = APIClient().post(f"/api/carts/{cart_id}/checkout", body or {}, format="json")
    return response.status_code, response.json()
