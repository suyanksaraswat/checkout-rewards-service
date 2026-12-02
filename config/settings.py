import os
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-insecure-key")
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "*").split(",")

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "shop",
]

MIDDLEWARE = [
    "shop.middleware.RequestContextMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
    }
]

DATABASES = {
    "default": dj_database_url.parse(
        os.environ.get("DATABASE_URL", "postgres://shop:shop@localhost:5433/shop"),
        # Reuse connections: opening one per request forks a Postgres backend each time, which the load test
        # showed dominating CPU once several api replicas share one database. Health checks drop dead ones.
        conn_max_age=int(os.environ.get("DB_CONN_MAX_AGE", "60")),
        conn_health_checks=True,
    )
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

USE_TZ = True
TIME_ZONE = "UTC"
STATIC_URL = "static/"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [],
    "UNAUTHENTICATED_USER": None,
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "EXCEPTION_HANDLER": "shop.api.exception_handler.handle",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Checkout & Rewards API",
    "DESCRIPTION": (
        "Carts, idempotent checkout, orders, milestone coupons and admin reporting.\n\n"
        "**Money** is always an integer number of minor units (cents), never a float.\n\n"
        '**Errors** always have the shape `{"error": {"code", "message", "details"}}`; '
        "clients should branch on `code`, not on `message`.\n\n"
        "**Admin** operations live under `/api/admin/`. Authentication is out of scope; in production "
        "that prefix would sit behind staff auth."
    ),
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "TAGS": [
        {"name": "Products", "description": "Catalogue (read-only for customers)."},
        {"name": "Carts", "description": "Create a cart and set item quantities."},
        {"name": "Checkout", "description": "Turn a cart into an order. Safe to retry."},
        {"name": "Orders", "description": "Placed orders with price snapshots."},
        {"name": "Admin", "description": "Administrative operations (would require staff auth)."},
        {"name": "Ops", "description": "Health checks for load balancers and orchestrators."},
    ],
}

# n: every n-th successfully placed order earns a coupon. x: the coupon's percent off.
COUPON_EVERY_N_ORDERS = int(os.environ.get("COUPON_EVERY_N_ORDERS", "5"))
COUPON_PERCENT_OFF = int(os.environ.get("COUPON_PERCENT_OFF", "10"))
if COUPON_EVERY_N_ORDERS < 1:
    raise ImproperlyConfigured("COUPON_EVERY_N_ORDERS must be >= 1")
if not 1 <= COUPON_PERCENT_OFF <= 100:
    raise ImproperlyConfigured("COUPON_PERCENT_OFF must be between 1 and 100")

MAX_LINE_QUANTITY = 100

# ---------- Redis, Celery, scheduled jobs ----------
# Redis is optional: without REDIS_URL (unit tests, bare `make run`) the cache is in-process and no Celery
# tasks are dispatched. With it (docker compose) Redis backs the cache, rate limits and the Celery broker.
REDIS_URL = os.environ.get("REDIS_URL")

if REDIS_URL:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": REDIS_URL}}
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# RabbitMQ carries Celery tasks and domain events (see shop/services/events.py). Without it (the free single-container
# Render deploy) both fall back to Redis: same kombu code, but no dead-letter queues. Unit tests use kombu's in-memory
# transport, so neither broker is needed to run them.
RABBITMQ_URL = os.environ.get("RABBITMQ_URL")
CELERY_BROKER_URL = RABBITMQ_URL or REDIS_URL or "memory://"
EVENTS_BROKER_URL = RABBITMQ_URL or REDIS_URL or "memory://"
EVENTS_PREFETCH = int(os.environ.get("EVENTS_PREFETCH", "10"))
ORDER_RECEIPTS_EMAIL = os.environ.get("ORDER_RECEIPTS_EMAIL", "customer@store.test")
CELERY_TASK_ACKS_LATE = True  # a task lost with its worker is redelivered; every task is idempotent
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_IGNORE_RESULT = True
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

# How long a checkout may sit in PENDING_PAYMENT before the reconciler asks the provider what happened.
PAYMENT_PENDING_TIMEOUT_SECONDS = int(os.environ.get("PAYMENT_PENDING_TIMEOUT_SECONDS", "120"))
RECONCILE_INTERVAL_SECONDS = float(os.environ.get("RECONCILE_INTERVAL_SECONDS", "60"))
OUTBOX_RELAY_INTERVAL_SECONDS = float(os.environ.get("OUTBOX_RELAY_INTERVAL_SECONDS", "30"))

CELERY_BEAT_SCHEDULE = {
    "reconcile-stuck-payments": {"task": "shop.tasks.reconcile_stuck_payments", "schedule": RECONCILE_INTERVAL_SECONDS},
    # Safety net: events are normally relayed right after commit; this catches any whose nudge was lost.
    "relay-outbox": {"task": "shop.tasks.relay_outbox", "schedule": OUTBOX_RELAY_INTERVAL_SECONDS},
}
OUTBOX_DISPATCH_ON_COMMIT = bool(RABBITMQ_URL or REDIS_URL)

# Per-client checkout rate limit, shared across instances through the Redis cache. "off" disables it.
_rate = os.environ.get("CHECKOUT_RATE_LIMIT", "120/min")
CHECKOUT_RATE_LIMIT = None if _rate == "off" else _rate

ADMINS = [("Store admin", os.environ.get("ADMIN_EMAIL", "admin@store.test"))]
SERVER_EMAIL = "shop@store.test"
EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"request_context": {"()": "shop.middleware.RequestContextFilter"}},
    "formatters": {
        "plain": {"format": "%(asctime)s %(levelname)s [%(instance)s %(request_id)s] %(name)s: %(message)s"}
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "filters": ["request_context"], "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
}
