import logging
import signal

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from kombu.mixins import ConsumerMixin

from shop.services import events

logger = logging.getLogger(__name__)


class Worker(ConsumerMixin):
    def __init__(self, connection, names):
        self.connection = connection
        self.names = names

    def get_consumers(self, Consumer, channel):
        consumers = events.kombu_consumers(channel, self.names)
        for c in consumers:
            c.callbacks.insert(0, lambda body, message: close_old_connections())
        return consumers

    def on_consume_ready(self, connection, channel, consumers, **kwargs):
        for name in self.names or events.CONSUMERS():
            logger.info("Consuming queue %s", name)


class Command(BaseCommand):
    help = "Consume domain events from RabbitMQ. Run N copies to have N containers compete for each queue."

    def add_arguments(self, parser):
        parser.add_argument(
            "--consumer", action="append", choices=sorted(events.CONSUMERS()), help="Limit to these consumers."
        )

    def handle(self, *args, **options):
        with events.connection() as conn:
            conn.ensure_connection(max_retries=30)
            with conn.channel() as channel:
                for entity in events.topology():
                    entity.maybe_bind(channel)
                    entity.declare()
            worker = Worker(conn, options["consumer"])
            signal.signal(signal.SIGTERM, lambda *_: setattr(worker, "should_stop", True))
            worker.run()
