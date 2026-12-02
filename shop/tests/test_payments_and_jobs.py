"""Two-phase checkout, the stuck-payment reconciler (Celery beat), the transactional outbox (Celery worker),
rate limiting and health. Celery itself is not needed here: tasks are thin wrappers over these services."""

import threading
from datetime import timedelta

import pytest
from django.core import mail

from shop.models import Cart, Coupon, Order, OutboxEvent, ProcessedEvent, Product
from shop.services import checkout, events, outbox
from shop.tests.conftest import race

NOW = timedelta(0)


def pending_checkout(api, cart_id, token, **body):
    r = api.post(f"/api/carts/{cart_id}/checkout", {"payment_token": token, **body}, format="json")
    assert r.status_code == 202, r.json()
    assert r.json()["status"] == "pending_payment"
    return r.json()["id"]


@pytest.mark.django_db
class TestLostPaymentResponses:
    def test_pending_order_holds_stock_and_coupon_and_replays_as_202(self, api, product, coupon, cart_with):
        product("lamp", stock=3)
        coupon("SAVE10-TEST")
        cart_id = cart_with({"lamp": 2})

        order_id = pending_checkout(api, cart_id, "tok_timeout", coupon_code="SAVE10-TEST")
        replay = api.post(f"/api/carts/{cart_id}/checkout", {"coupon_code": "SAVE10-TEST"}, format="json")
        report = api.get("/api/admin/report").json()

        assert (replay.status_code, replay.headers["Idempotent-Replay"], replay.json()["id"]) == (202, "true", order_id)
        assert Product.objects.get(pk="lamp").stock == 1
        assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.RESERVED
        assert (report["orders_placed"], report["orders_pending_payment"], report["coupons"]["reserved"]) == (0, 1, 1)
        assert report["gross_revenue_cents"] == 0

    def test_reconciler_fails_a_never_charged_order_and_releases_everything(self, api, product, coupon, cart_with):
        product("lamp", stock=3)
        coupon("SAVE10-TEST")
        cart_id = cart_with({"lamp": 2})
        order_id = pending_checkout(api, cart_id, "tok_timeout", coupon_code="SAVE10-TEST")

        outcome = checkout.reconcile_stuck_payments(older_than=NOW)

        order = api.get(f"/api/orders/{order_id}").json()
        assert outcome == {"placed": 0, "failed": 1, "skipped": 0}
        assert (order["status"], order["failure_reason"]) == ("failed", "payment_not_confirmed")
        assert Product.objects.get(pk="lamp").stock == 3
        assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.AVAILABLE
        assert Cart.objects.get(pk=cart_id).status == Cart.Status.OPEN
        assert api.post(f"/api/carts/{cart_id}/checkout", {}, format="json").status_code == 201

    def test_reconciler_places_an_order_the_provider_did_charge(self, api, product, coupon, cart_with):
        product("lamp", stock=3)
        coupon("SAVE10-TEST")
        order_id = pending_checkout(api, cart_with({"lamp": 1}), "tok_timeout_after_charge", coupon_code="SAVE10-TEST")

        assert checkout.reconcile_stuck_payments(older_than=NOW)["placed"] == 1

        order = api.get(f"/api/orders/{order_id}").json()
        assert order["status"] == "placed"
        assert order["payment_reference"].startswith("fakepay_")
        assert Coupon.objects.get(pk="SAVE10-TEST").status == Coupon.Status.REDEEMED
        assert Product.objects.get(pk="lamp").stock == 2
        assert OutboxEvent.objects.filter(topic=outbox.ORDER_PLACED).count() == 1

    def test_reconciler_leaves_recent_pending_orders_alone(self, api, product, cart_with):
        product("lamp", stock=3)
        pending_checkout(api, cart_with({"lamp": 1}), "tok_timeout")

        assert checkout.reconcile_stuck_payments(older_than=timedelta(minutes=2)) == {
            "placed": 0,
            "failed": 0,
            "skipped": 0,
        }
        assert Order.objects.get().status == Order.Status.PENDING_PAYMENT


@pytest.mark.django_db(transaction=True)
def test_request_and_reconciler_racing_to_finalize_apply_exactly_one_outcome(api, product, coupon, cart_with):
    """The request path decides "declined" while the reconciler learns "charged". Whichever takes the order
    lock first wins; the loser must see a finalized order and do nothing."""

    def act(kind, order_id):
        if kind == "request":
            return checkout.finalize(order_id, paid=False, reason="payment_declined")
        return checkout.reconcile_stuck_payments(older_than=NOW)

    for attempt in range(8):
        pid, code = f"lamp{attempt}", f"RACE-{attempt}"
        product(pid, stock=5)
        coupon(code, milestone=attempt + 1)
        order_id = pending_checkout(api, cart_with({pid: 2}), "tok_timeout_after_charge", coupon_code=code)

        race(act, [("request", order_id), ("reconciler", order_id)])

        order = Order.objects.get(pk=order_id)
        stock = Product.objects.get(pk=pid).stock
        coupon_status = Coupon.objects.get(pk=code).status
        events = OutboxEvent.objects.filter(payload__order_id=order_id).count()
        if order.status == Order.Status.PLACED:
            assert (stock, coupon_status, events) == (3, Coupon.Status.REDEEMED, 1)
        else:
            assert order.status == Order.Status.FAILED
            assert (stock, coupon_status, events) == (5, Coupon.Status.AVAILABLE, 0)


def place(api, cart_id, **body):
    r = api.post(f"/api/carts/{cart_id}/checkout", body, format="json")
    assert r.status_code == 201, r.json()
    return r.json()["id"]


@pytest.mark.django_db
class TestOutboxAndEvents:
    def test_placed_order_emits_one_event_and_relay_publishes_it(self, api, product, cart_with):
        product("mug")
        place(api, cart_with({"mug": 1}))

        event = OutboxEvent.objects.get()
        assert (event.topic, event.published_at) == (outbox.ORDER_PLACED, None)
        assert outbox.relay() == 1
        event.refresh_from_db()
        assert event.published_at is not None
        assert outbox.relay() == 0

    def test_failed_and_pending_checkouts_emit_nothing(self, api, product, cart_with):
        product("mug")
        api.post(f"/api/carts/{cart_with({'mug': 1})}/checkout", {"payment_token": "tok_decline"}, format="json")
        api.post(f"/api/carts/{cart_with({'mug': 1})}/checkout", {"payment_token": "tok_timeout"}, format="json")

        assert OutboxEvent.objects.count() == 0

    def test_one_event_fans_out_to_every_consumer_exactly_once(self, api, product, cart_with):
        product("mug")
        order_id = place(api, cart_with({"mug": 1}))
        outbox.relay()
        event = OutboxEvent.objects.get()

        with events.connection() as conn:
            events.drain(conn)
            events.publish(event, conn)  # redelivery of the same event (e.g. relay died before commit)
            events.drain(conn)

        assert sorted(ProcessedEvent.objects.values_list("consumer", flat=True)) == ["notifications", "rewards"]
        receipts = [m for m in mail.outbox if order_id in m.subject]
        assert len(receipts) == 1

    def test_a_failing_consumer_does_not_block_the_others(self, api, product, cart_with, monkeypatch):
        product("mug")
        place(api, cart_with({"mug": 1}))
        outbox.relay()

        def broken(payload):
            raise RuntimeError("downstream unavailable")

        consumers = events.CONSUMERS()
        consumers["rewards"] = events.Consumer("rewards", ("order.placed",), broken)
        monkeypatch.setattr(events, "CONSUMERS", lambda: consumers)

        with events.connection() as conn:
            events.drain(conn)

        assert list(ProcessedEvent.objects.values_list("consumer", flat=True)) == ["notifications"]

    def test_unpublishable_events_are_retried_and_do_not_block_others(self, monkeypatch):
        good, bad = (OutboxEvent.objects.create(topic=t, payload={}) for t in ("order.ok", "order.boom"))
        real_publish = events.publish

        def flaky(event, conn=None):
            if event.topic == "order.boom":
                raise ConnectionError("broker unavailable")
            real_publish(event, conn)

        monkeypatch.setattr(events, "publish", flaky)

        assert outbox.relay() == 1
        good.refresh_from_db()
        bad.refresh_from_db()
        assert good.published_at is not None
        assert (bad.published_at, bad.attempts) == (None, 1)
        assert outbox.status() == {"unpublished": 1, "published": 1, "failing": 1}

    def test_milestone_alert_is_sent_once_per_milestone(self, settings, api, product, cart_with):
        settings.COUPON_EVERY_N_ORDERS = 2
        product("mug", stock=10)
        for _ in range(3):
            place(api, cart_with({"mug": 1}))

        outbox.relay()
        with events.connection() as conn:
            events.drain(conn)

        alerts = [m for m in mail.outbox if "milestone" in m.subject]
        assert len(alerts) == 1
        assert "milestone 2" in alerts[0].subject

    def test_admin_events_endpoint_reports_the_pipeline(self, api, product, cart_with):
        product("mug")
        place(api, cart_with({"mug": 1}))
        before = api.get("/api/admin/events").json()
        outbox.relay()
        with events.connection() as conn:
            events.drain(conn)
        after = api.get("/api/admin/events").json()

        assert before == {
            "outbox": {"unpublished": 1, "published": 0, "failing": 0},
            "processed": {"rewards": 0, "notifications": 0},
        }
        assert after == {
            "outbox": {"unpublished": 0, "published": 1, "failing": 0},
            "processed": {"rewards": 1, "notifications": 1},
        }


@pytest.mark.django_db(transaction=True)
def test_parallel_relay_workers_publish_each_event_exactly_once(monkeypatch):
    """SKIP LOCKED lets N workers drain the outbox concurrently without publishing an event twice."""
    created = [OutboxEvent.objects.create(topic="order.count", payload={"n": i}) for i in range(60)]
    seen, lock = [], threading.Lock()

    def record(event, conn=None):
        with lock:
            seen.append(event.payload["n"])

    monkeypatch.setattr(events, "publish", record)

    def worker():
        total = 0
        while published := outbox.relay(batch_size=5):
            total += published
        return total

    published = race(worker, [()] * 4)

    assert sum(published) == 60
    assert sorted(seen) == list(range(60))
    assert not OutboxEvent.objects.filter(pk__in=[e.pk for e in created], published_at__isnull=True).exists()


@pytest.mark.django_db
def test_checkout_is_rate_limited_per_client(settings, api, product, cart_with):
    settings.CHECKOUT_RATE_LIMIT = "2/min"
    product("mug", stock=10)
    carts = [cart_with({"mug": 1}) for _ in range(3)]

    codes = [api.post(f"/api/carts/{c}/checkout", {}, format="json") for c in carts]

    assert [r.status_code for r in codes] == [201, 201, 429]
    assert codes[2].json()["error"]["code"] == "RATE_LIMITED"
    assert int(codes[2].headers["Retry-After"]) > 0
    assert Cart.objects.get(pk=carts[2]).status == Cart.Status.OPEN


@pytest.mark.django_db
def test_health_reports_database_and_cache(api):
    r = api.get("/api/health")
    assert (r.status_code, r.json()) == (200, {"database": "ok", "cache": "ok"})
