"""Transactional outbox.

`emit()` inserts an event in the caller's transaction, so an event exists if and only if the state change
committed. After commit a Celery task is nudged to relay it; a periodic beat task re-runs the relay as a safety
net (broker down, worker crash). Relay claims rows with SELECT ... FOR UPDATE SKIP LOCKED, so any number of
workers can drain the outbox in parallel, and publishes each to RabbitMQ (see events.py), marking it published
only after the broker confirms.

If a worker dies after publishing but before its transaction commits, the event is published again later:
delivery is at-least-once, and consumers dedupe through the inbox table."""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from shop.models import OutboxEvent
from shop.services import events

logger = logging.getLogger(__name__)

ORDER_PLACED = "order.placed"
MAX_ATTEMPTS = 10


def emit(topic: str, payload: dict) -> OutboxEvent:
    event = OutboxEvent.objects.create(topic=topic, payload=payload)
    if settings.OUTBOX_DISPATCH_ON_COMMIT:
        from shop.tasks import relay_outbox

        transaction.on_commit(relay_outbox.delay)
    return event


def relay(batch_size: int = 100) -> int:
    """Deliver a batch of unpublished events. Returns how many were published."""
    published = 0
    with transaction.atomic():
        batch = list(
            OutboxEvent.objects.select_for_update(skip_locked=True)
            .filter(published_at__isnull=True, attempts__lt=MAX_ATTEMPTS)
            .order_by("id")[:batch_size]
        )
        if not batch:
            return 0
        with events.connection() as conn:
            for event in batch:
                try:
                    events.publish(event, conn)
                except Exception as exc:  # noqa: BLE001 - one unpublishable event must not block the batch
                    event.attempts += 1
                    event.last_error = repr(exc)[:1000]
                    logger.warning("Outbox event %s not published (attempt %s): %r", event.id, event.attempts, exc)
                else:
                    event.published_at = timezone.now()
                    published += 1
                event.save(update_fields=["attempts", "last_error", "published_at"])
    return published


def status() -> dict:
    unpublished = OutboxEvent.objects.filter(published_at__isnull=True)
    return {
        "unpublished": unpublished.filter(attempts__lt=MAX_ATTEMPTS).count(),
        "published": OutboxEvent.objects.filter(published_at__isnull=False).count(),
        "failing": unpublished.filter(attempts__gt=0).count(),
    }
