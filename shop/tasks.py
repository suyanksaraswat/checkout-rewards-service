"""Celery tasks. Thin wrappers: the logic lives in services and is idempotent, so a task that runs twice
(at-least-once delivery, beat overlap, a retried worker) is harmless."""

from celery import shared_task

from shop.services import checkout, outbox


@shared_task(acks_late=True)
def relay_outbox() -> int:
    total = 0
    while published := outbox.relay():
        total += published
    return total


@shared_task(acks_late=True)
def reconcile_stuck_payments() -> dict:
    return checkout.reconcile_stuck_payments()
