"""Fixtures for the end-to-end suite. Everything goes over real HTTP to the stack started by
`docker compose up`: gunicorn workers in separate processes, Postgres, Redis, Celery worker and beat.

The stack keeps state between runs, so tests set the stock they rely on (PATCH) instead of assuming seed values."""

import os
import time
from collections.abc import Callable

import httpx
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")


def new_client() -> httpx.Client:
    return httpx.Client(base_url=f"{BASE_URL}/api", timeout=30)


@pytest.fixture(scope="session", autouse=True)
def stack_is_healthy():
    deadline = time.monotonic() + 90
    last = None
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{BASE_URL}/api/health", timeout=3)
            if r.status_code == 200:
                return
            last = r.text
        except httpx.HTTPError as exc:
            last = repr(exc)
        time.sleep(1)
    pytest.fail(f"stack not healthy at {BASE_URL}: {last}")


@pytest.fixture
def api():
    with new_client() as client:
        yield client


@pytest.fixture
def set_stock(api) -> Callable[[str, int], None]:
    def set_(product_id: str, stock: int) -> None:
        r = api.patch(f"/admin/products/{product_id}", json={"stock": stock, "is_active": True})
        assert r.status_code == 200, r.text

    return set_


@pytest.fixture
def cart_with(api) -> Callable[[dict[str, int]], str]:
    def make(items: dict[str, int]) -> str:
        r = api.post("/carts")
        assert r.status_code == 201, r.text
        cart_id = r.json()["id"]
        for pid, qty in items.items():
            r = api.put(f"/carts/{cart_id}/items/{pid}", json={"quantity": qty})
            assert r.status_code in (200, 201), r.text
        return cart_id

    return make


def eventually(fetch: Callable[[], dict], done: Callable[[dict], bool], timeout: float = 60, every: float = 1):
    """Poll until `done(fetch())` holds; return the last value. Used for work done by Celery worker/beat."""
    deadline = time.monotonic() + timeout
    value = fetch()
    while not done(value):
        if time.monotonic() > deadline:
            pytest.fail(f"condition not met within {timeout}s; last value: {value}")
        time.sleep(every)
        value = fetch()
    return value
