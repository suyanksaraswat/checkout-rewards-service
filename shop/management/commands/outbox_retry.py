from django.core.management.base import BaseCommand

from shop.models import OutboxEvent


class Command(BaseCommand):
    help = "Give unpublished outbox events that exhausted their attempts a fresh set (e.g. after a broker outage)."

    def handle(self, *args, **options):
        count = OutboxEvent.objects.filter(published_at__isnull=True, attempts__gt=0).update(attempts=0, last_error="")
        self.stdout.write(f"Reset {count} event(s); the relay will publish them on its next run.")
