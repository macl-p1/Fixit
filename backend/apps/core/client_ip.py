"""The client's IP address for rate limiting, without trusting forged headers.

X-Forwarded-For is client-controlled except for the entries appended by proxies we run.
It is read only when the direct peer (REMOTE_ADDR) is inside TRUSTED_PROXY_NETWORKS, and then
the entry TRUSTED_PROXY_COUNT positions from the right is taken: the address the outermost
trusted proxy (the AWS load balancer) saw. Anything malformed falls back to REMOTE_ADDR.

Note: the Next.js server only *adds* X-Forwarded-For when it is missing, so in development
(no load balancer) leave TRUSTED_PROXY_COUNT at 0.
"""

import ipaddress
from functools import lru_cache

from django.conf import settings
from django.http import HttpRequest


@lru_cache(maxsize=8)
def _networks(raw: tuple[str, ...]) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    return tuple(ipaddress.ip_network(n.strip(), strict=False) for n in raw if n.strip())


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def client_ip(request: HttpRequest) -> str:
    remote = str(request.META.get("REMOTE_ADDR", "") or "")
    count = int(settings.TRUSTED_PROXY_COUNT)
    peer = _ip(remote)
    if count <= 0 or peer is None:
        return remote
    if not any(peer in net for net in _networks(tuple(settings.TRUSTED_PROXY_NETWORKS))):
        return remote  # not from our proxy: its X-Forwarded-For is just a client header
    hops = [h.strip() for h in str(request.META.get("HTTP_X_FORWARDED_FOR", "")).split(",")]
    hops = [h for h in hops if h]
    if len(hops) < count:
        return remote
    candidate = _ip(hops[-count])
    return str(candidate) if candidate is not None else remote
