"""Domain events over RabbitMQ.

The outbox relay publishes each committed event once to the durable topic exchange `shop.events`. Every consumer
owns a durable queue bound by routing key, so one event fans out to all of them, and each consumer can be scaled
to N containers that compete for its queue. A consumer that keeps failing on a message rejects it into its own
dead-letter queue instead of blocking the queue or retrying forever.

Delivery is at-least-once (publisher confirms + persistent messages + manual ack after commit). Processing is
effectively-once: the consumer records (consumer, event_id) in the inbox table in the same transaction as its
effect, so a redelivered message is acknowledged without being processed again.

In unit tests the broker is kombu's in-memory transport: same code path, no RabbitMQ needed (it has no
dead-lettering; that is exercised against the real broker)."""

import logging
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial

from django.conf import settings
from django.core.cache import cache
from django.core.mail import mail_admins, send_mail
from django.db import IntegrityError, transaction
from kombu import Connection, Exchange, Queue

from shop.models import OutboxEvent, ProcessedEvent
from shop.services import coupons

logger = logging.getLogger(__name__)

EXCHANGE = Exchange("shop.events", type="topic", durable=True)
DEAD_LETTER_EXCHANGE = Exchange("shop.events.dlx", type="topic", durable=True)


@dataclass(frozen=True)
class Consumer:
    name: str
    routing_keys: tuple[str, ...]
    handle: Callable[[dict], None]

    def queues(self) -> list[Queue]:
        main = [
            Queue(
                self.name,
                exchange=EXCHANGE,
                routing_key=key,
                durable=True,
                queue_arguments={
                    "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE.name,
                    "x-dead-letter-routing-key": self.name,
                },
            )
            for key in self.routing_keys
        ]
        dead_letters = Queue(f"{self.name}.dlq", exchange=DEAD_LETTER_EXCHANGE, routing_key=self.name, durable=True)
        return [*main, dead_letters]


def notify_if_milestone_reached(payload: dict) -> None:
    """Tell admins a coupon can be generated. The inbox dedupes per event; Redis SET NX dedupes per milestone,
    since several orders can observe the same reached milestone."""
    status = coupons.milestone_status()
    n = status["every_n_orders"]
    latest = (status["orders_placed"] // n) * n
    if latest <= status["last_rewarded_milestone"]:
        return
    if cache.add(f"milestone-notified:{latest}", payload["order_id"], timeout=None):
        logger.info("Milestone %s reached; a coupon can be generated", latest)
        mail_admins(
            f"Order milestone {latest} reached",
            f"{status['unrewarded_milestones']} milestone(s) await coupon generation. POST /api/admin/coupons.",
        )


def send_order_receipt(payload: dict) -> None:
    send_mail(
        f"Your order {payload['order_id']}",
        f"Thanks for your order. Total charged: {payload['total_cents']} cents.",
        settings.SERVER_EMAIL,
        [settings.ORDER_RECEIPTS_EMAIL],
    )


def _consumers() -> dict[str, Consumer]:
    return {
        "rewards": Consumer("rewards", ("order.placed",), notify_if_milestone_reached),
        "notifications": Consumer("notifications", ("order.*",), send_order_receipt),
    }


CONSUMERS = _consumers  # called lazily so handlers can be monkeypatched in tests


def topology() -> list:
    return [EXCHANGE, DEAD_LETTER_EXCHANGE, *(q for c in CONSUMERS().values() for q in c.queues())]


def connection() -> Connection:
    return Connection(settings.EVENTS_BROKER_URL, transport_options={"confirm_publish": True})


def publish(event: OutboxEvent, conn: Connection | None = None) -> None:
    """Publish one outbox event. Returns only once the broker has confirmed it (raises otherwise)."""
    own = conn is None
    conn = conn or connection()
    try:
        conn.Producer().publish(
            {"event_id": event.id, "topic": event.topic, "payload": event.payload},
            exchange=EXCHANGE,
            routing_key=event.topic,
            declare=topology(),  # a topic exchange drops messages no queue is bound to yet
            delivery_mode=2,
            message_id=str(event.id),
            serializer="json",
            retry=True,
            retry_policy={"max_retries": 3, "interval_start": 0.2, "interval_step": 0.5},
        )
    finally:
        if own:
            conn.release()


def process(consumer: Consumer, body: dict) -> bool:
    """Apply a consumer's handler at most once per event. Returns False for a duplicate delivery."""
    try:
        with transaction.atomic():
            ProcessedEvent.objects.create(consumer=consumer.name, event_id=body["event_id"])
            consumer.handle(body["payload"])
    except IntegrityError:
        return False
    return True


def on_message(consumer: Consumer, body: dict, message) -> None:
    try:
        processed = process(consumer, body)
    except Exception:
        logger.exception("Consumer %s failed on event %s; dead-lettering", consumer.name, body.get("event_id"))
        message.reject(requeue=False)
        return
    if not processed:
        logger.info("Consumer %s skipped duplicate event %s", consumer.name, body["event_id"])
    message.ack()


def kombu_consumers(channel_or_conn, names: list[str] | None = None) -> list:
    """One kombu consumer per logical consumer, each bound to its own queue(s) with its own callback."""
    selected = [c for n, c in CONSUMERS().items() if names is None or n in names]
    return [
        channel_or_conn.Consumer(
            [q for q in c.queues() if not q.name.endswith(".dlq")],
            accept=["json"],
            callbacks=[partial(_callback, c)],
            prefetch_count=settings.EVENTS_PREFETCH,
        )
        for c in selected
    ]


def _callback(consumer: Consumer, body: dict, message) -> None:
    on_message(consumer, body, message)


def drain(conn: Connection, names: list[str] | None = None, timeout: float = 0.2) -> None:
    """Consume until the queues are idle. Used by tests; production runs the consume_events command."""
    with ExitStack() as stack:
        for kc in kombu_consumers(conn, names):
            stack.enter_context(kc)
        while True:
            try:
                conn.drain_events(timeout=timeout)
            except TimeoutError:
                return
