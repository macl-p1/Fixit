"""BuildFix sandbox egress proxy: the only way out of the sandbox network (SPEC §3.6).

Sandbox containers sit on an ``internal`` Docker network with no route to the host, other
networks, instance metadata or the internet. This proxy is attached to that network and to an
egress network, and forwards exactly one thing: HTTPS ``CONNECT`` tunnels to an allowlist of
package-index hosts (PyPI by default) on port 443.

Rules, in order:
- only ``CONNECT host:443``; any other method gets 405, any other port 403;
- the host must be a DNS name on the allowlist, compared exactly (no IP literals, no
  suffix matching, no trailing dot tricks);
- the name is resolved once, here; if *any* returned address is not globally routable
  (loopback, private, link-local/metadata, CGNAT, multicast, reserved, NAT64, 6to4, ...)
  the request is refused, and the tunnel connects to a validated *address*, never to the
  name again, so DNS rebinding can't swap in an internal address after the check;
- header size, connect time, idle time, tunnel lifetime and concurrent tunnels are capped.

TLS runs end to end between pip and the index, so the proxy never sees request contents and
a wrong address can't impersonate the index. Standard library only; no credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import socket
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

DEFAULT_ALLOWED_HOSTS = ("pypi.org", "files.pythonhosted.org")
ALLOWED_PORT = 443
MAX_HEADER_BYTES = 8192
HEADER_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 60.0
MAX_TUNNEL_SECONDS = 900.0
MAX_TUNNELS = 32

_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
# Global-looking ranges that can still lead somewhere internal.
_EXTRA_BLOCKED = (
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64: embeds an IPv4 address
    ipaddress.ip_network("64:ff9b:1::/48"),  # local-use NAT64
    ipaddress.ip_network("2002::/16"),  # 6to4: embeds an IPv4 address
    ipaddress.ip_network("2001::/32"),  # Teredo
)

log = logging.getLogger("egress-proxy")

Resolver = Callable[[str, int], Awaitable[list[str]]]


class Refused(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class Target:
    host: str
    port: int


def address_allowed(raw: str) -> bool:
    """True only for globally routable unicast addresses."""
    try:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return address_allowed(str(ip.ipv4_mapped))
        if any(ip in net for net in _EXTRA_BLOCKED):
            return False
    return bool(ip.is_global) and not ip.is_multicast


def parse_connect(head: bytes, allowed_hosts: Iterable[str]) -> Target:
    """Validate the request line of a CONNECT request. Raises ``Refused``."""
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError as exc:
        raise Refused(400, "non-ASCII request") from exc
    line = text.split("\r\n", 1)[0]
    parts = line.split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise Refused(400, "malformed request line")
    method, authority, _ = parts
    if method != "CONNECT":
        raise Refused(405, f"method {method[:16]!r} not allowed")
    host, sep, port_text = authority.rpartition(":")
    if not sep or not port_text.isdigit() or len(port_text) > 5:
        raise Refused(400, "CONNECT target must be host:port")
    host = host.lower()
    if host.startswith("[") or _is_ip_literal(host):
        raise Refused(403, "IP address targets are not allowed")
    if not _HOSTNAME.match(host):
        raise Refused(403, "invalid host name")
    if host not in {h.strip().lower() for h in allowed_hosts if h.strip()}:
        raise Refused(403, f"host {host!r} is not on the allowlist")
    port = int(port_text)
    if port != ALLOWED_PORT:
        raise Refused(403, f"port {port} is not allowed")
    return Target(host, port)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # inet_aton also accepts forms like "127.1" or "0x7f.1"; refuse those too.
        try:
            socket.inet_aton(host)
        except OSError:
            return False
        return True
    return True


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def choose_address(target: Target, resolve: Resolver) -> str:
    """Resolve once; refuse if any answer is not globally routable (rebinding defence)."""
    try:
        addresses = await asyncio.wait_for(resolve(target.host, target.port), CONNECT_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        raise Refused(502, "could not resolve host") from exc
    unique = list(dict.fromkeys(addresses))
    if not unique:
        raise Refused(502, "host has no addresses")
    bad = [a for a in unique if not address_allowed(a)]
    if bad:
        raise Refused(403, f"host resolves to a non-public address ({bad[0]})")
    return unique[0]


class EgressProxy:
    def __init__(
        self,
        allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
        *,
        resolve: Resolver = system_resolver,
        max_tunnels: int = MAX_TUNNELS,
        idle_timeout: float = IDLE_TIMEOUT,
        max_tunnel_seconds: float = MAX_TUNNEL_SECONDS,
    ) -> None:
        self.allowed_hosts = tuple(h.strip().lower() for h in allowed_hosts if h.strip())
        self.resolve = resolve
        self.idle_timeout = idle_timeout
        self.max_tunnel_seconds = max_tunnel_seconds
        self._slots = asyncio.Semaphore(max_tunnels)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        upstream: asyncio.StreamWriter | None = None
        if self._slots.locked():
            await _reply(writer, 503, "too many tunnels")
            return
        async with self._slots:
            try:
                try:
                    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
                except asyncio.IncompleteReadError as exc:
                    if not exc.partial:  # connect-and-close (the executor's reachability probe)
                        return
                    raise Refused(400, "incomplete request header") from exc
                except (asyncio.LimitOverrunError, TimeoutError) as exc:
                    raise Refused(400, "incomplete or oversized request header") from exc
                target = parse_connect(head, self.allowed_hosts)
                address = await choose_address(target, self.resolve)
                try:
                    up_reader, upstream = await asyncio.wait_for(
                        asyncio.open_connection(address, target.port), CONNECT_TIMEOUT
                    )
                except (OSError, TimeoutError) as exc:
                    raise Refused(502, "could not connect upstream") from exc
                log.info("allow %s %s:%s via %s", peer, target.host, target.port, address)
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await asyncio.wait_for(
                    asyncio.gather(self._pipe(reader, upstream), self._pipe(up_reader, writer)),
                    self.max_tunnel_seconds,
                )
            except Refused as exc:
                log.warning("deny %s: %s", peer, exc.reason)
                await _reply(writer, exc.status, exc.reason)
            except (TimeoutError, OSError, asyncio.CancelledError):
                pass
            finally:
                for w in (upstream, writer):
                    if w is not None:
                        w.close()

    async def _pipe(self, src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await asyncio.wait_for(src.read(65536), self.idle_timeout)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except (TimeoutError, OSError):
            pass
        finally:
            if dst.can_write_eof():
                with contextlib.suppress(OSError):
                    dst.write_eof()


async def _reply(writer: asyncio.StreamWriter, status: int, reason: str) -> None:
    phrases = {
        400: "Bad Request",
        403: "Forbidden",
        405: "Method Not Allowed",
        502: "Bad Gateway",
        503: "Service Unavailable",
    }
    body = f"buildfix egress proxy: {reason}\n".encode("ascii", "replace")
    try:
        writer.write(
            f"HTTP/1.1 {status} {phrases.get(status, 'Error')}\r\n"
            f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
    except OSError:
        pass


async def serve(host: str, port: int, allowed_hosts: Iterable[str]) -> None:
    proxy = EgressProxy(allowed_hosts)
    server = await asyncio.start_server(proxy.handle, host, port, limit=MAX_HEADER_BYTES)
    log.info("listening on %s:%s, allowed hosts: %s", host, port, ", ".join(proxy.allowed_hosts))
    async with server:
        await server.serve_forever()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    hosts = os.environ.get("PROXY_ALLOWED_HOSTS", ",".join(DEFAULT_ALLOWED_HOSTS)).split(",")
    port = int(os.environ.get("PROXY_PORT", "3128"))
    asyncio.run(serve("0.0.0.0", port, hosts))  # noqa: S104 - reachable only on the sandbox net


if __name__ == "__main__":
    main()
