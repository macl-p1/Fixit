"""DRF throttles keyed on the trustworthy client IP (apps/core/client_ip.py)."""

from rest_framework import throttling
from rest_framework.request import Request

from .client_ip import client_ip


class ScopedRateThrottle(throttling.ScopedRateThrottle):
    def get_ident(self, request: Request) -> str:
        return client_ip(request._request)
