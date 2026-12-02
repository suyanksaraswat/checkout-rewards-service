#!/bin/sh
# Free-tier Render deploy: one container runs every process the compose stack spreads over many
# (no paid background workers there). Redis replaces RabbitMQ as the broker; see README "Live demo".
set -e
python manage.py migrate --noinput
python manage.py seed
# Celery worker with embedded beat (reconciler + outbox relay). Solo pool keeps memory inside 512 MB.
celery -A config worker -B --pool solo --loglevel INFO &
# Domain-event consumers (rewards + notifications) with the inbox for effectively-once processing.
python manage.py consume_events &
exec gunicorn config.wsgi -b "0.0.0.0:${PORT:-8000}" --workers "${WEB_CONCURRENCY:-1}" --threads 8
