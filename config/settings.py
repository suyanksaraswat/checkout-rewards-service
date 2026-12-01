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
        conn_max_age=0,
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

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
}
