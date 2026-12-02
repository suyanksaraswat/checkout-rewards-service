from django.conf import settings
from rest_framework.throttling import SimpleRateThrottle


class CheckoutThrottle(SimpleRateThrottle):
    """Per-client checkout limit. Counters live in the shared cache (Redis in Docker), so the limit holds
    across every API instance; it also slows brute-force guessing of coupon codes through checkout."""

    scope = "checkout"

    def get_rate(self):
        return settings.CHECKOUT_RATE_LIMIT

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}
