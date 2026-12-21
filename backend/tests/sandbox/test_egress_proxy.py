"""The sandbox egress proxy (sandbox-images/egress-proxy/proxy.py): allowlist, SSRF,
internal-address and DNS-rebinding defences. Pure Python, no Docker."""

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[3] / "sandbox-images" / "egress-proxy" / "proxy.py"
_spec = importlib.util.spec_from_file_location("buildfix_egress_proxy", _PATH)
assert _spec and _spec.loader
proxy = importlib.util.module_from_spec(_spec)
sys.modules["buildfix_egress_proxy"] = proxy
_spec.loader.exec_module(proxy)

ALLOWED = ("pypi.org", "files.pythonhosted.org")


def req(line: str) -> bytes:
    return f"{line}\r\nHost: x\r\n\r\n".encode()


# -- request validation ---------------------------------------------------------------------


@pytest.mark.parametrize("host", ["pypi.org", "files.pythonhosted.org", "PyPI.org"])
def test_allows_connect_to_allowlisted_hosts_on_443(host: str) -> None:
    target = proxy.parse_connect(req(f"CONNECT {host}:443 HTTP/1.1"), ALLOWED)
    assert (target.host, target.port) == (host.lower(), 443)


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ("GET http://pypi.org/simple/ HTTP/1.1", 405),  # plain HTTP proxying
        ("POST http://169.254.169.254/ HTTP/1.1", 405),
        ("CONNECT example.com:443 HTTP/1.1", 403),  # not on the allowlist
        ("CONNECT evil.pypi.org:443 HTTP/1.1", 403),  # no suffix matching
        ("CONNECT pypi.org.evil.com:443 HTTP/1.1", 403),
        ("CONNECT pypi.org.:443 HTTP/1.1", 403),  # trailing-dot variant
        ("CONNECT pypi.org:80 HTTP/1.1", 403),  # only 443
        ("CONNECT pypi.org:22 HTTP/1.1", 403),
        ("CONNECT 151.101.0.223:443 HTTP/1.1", 403),  # IP literals, even public ones
        ("CONNECT 169.254.169.254:443 HTTP/1.1", 403),
        ("CONNECT 127.1:443 HTTP/1.1", 403),  # inet_aton short form
        ("CONNECT 0x7f.1:443 HTTP/1.1", 403),
        ("CONNECT [::1]:443 HTTP/1.1", 403),
        ("CONNECT localhost:443 HTTP/1.1", 403),
        ("CONNECT redis:6379 HTTP/1.1", 403),
        ("CONNECT pypi.org HTTP/1.1", 400),  # no port
        ("CONNECT pypi.org:443", 400),
        ("CONNECT pypi.org:443 HTTP/1.1 extra", 400),
    ],
)
def test_refuses_everything_else(line: str, status: int) -> None:
    with pytest.raises(proxy.Refused) as exc:
        proxy.parse_connect(req(line), ALLOWED)
    assert exc.value.status == status


def test_refuses_non_ascii() -> None:
    with pytest.raises(proxy.Refused):
        # a Cyrillic letter in the host name (homograph)
        proxy.parse_connect("CONNECT pypі.org:443 HTTP/1.1\r\n\r\n".encode(), ALLOWED)  # noqa: RUF001


# -- address checks (SSRF / internal access) --------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.17.0.1",  # Docker bridge gateway
        "172.20.0.1",
        "192.168.1.1",
        "169.254.169.254",  # instance metadata
        "100.64.0.1",  # CGNAT
        "0.0.0.0",  # noqa: S104 - an address under test, not a bind
        "224.0.0.1",
        "255.255.255.255",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:10.0.0.1",  # IPv4-mapped private
        "::ffff:169.254.169.254",
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "2002:a00:1::1",  # 6to4 of 10.0.0.1
        "not-an-ip",
    ],
)
def test_internal_addresses_are_refused(address: str) -> None:
    assert proxy.address_allowed(address) is False


@pytest.mark.parametrize("address", ["151.101.0.223", "2a04:4e42::223", "::ffff:151.101.0.223"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert proxy.address_allowed(address) is True


def resolver(answers: list[str]):  # type: ignore[no-untyped-def]
    calls: list[str] = []

    async def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        return list(answers)

    resolve.calls = calls  # type: ignore[attr-defined]
    return resolve


def test_rebinding_any_internal_answer_refuses_the_request() -> None:
    target = proxy.Target("pypi.org", 443)
    with pytest.raises(proxy.Refused) as exc:
        asyncio.run(proxy.choose_address(target, resolver(["151.101.0.223", "10.0.0.7"])))
    assert exc.value.status == 403


def test_resolution_failure_is_a_502() -> None:
    async def broken(host: str, port: int) -> list[str]:
        raise OSError("no dns")

    with pytest.raises(proxy.Refused) as exc:
        asyncio.run(proxy.choose_address(proxy.Target("pypi.org", 443), broken))
    assert exc.value.status == 502


# -- the running proxy --------------------------------------------------------------------


async def _exchange(server_port: int, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", server_port)
    writer.write(payload)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(4096), 5)
    writer.close()
    return data


async def _with_proxy(p, payload: bytes) -> bytes:  # type: ignore[no-untyped-def]
    server = await asyncio.start_server(p.handle, "127.0.0.1", 0, limit=proxy.MAX_HEADER_BYTES)
    port = server.sockets[0].getsockname()[1]
    async with server:
        return await _exchange(port, payload)


def test_running_proxy_refuses_a_host_that_resolves_to_loopback() -> None:
    """End to end: an allowlisted name whose DNS answer is internal never gets a tunnel, and
    the proxy connects to nothing (the resolver is called once, no second lookup)."""
    resolve = resolver(["127.0.0.1"])
    p = proxy.EgressProxy(ALLOWED, resolve=resolve)
    data = asyncio.run(_with_proxy(p, req("CONNECT pypi.org:443 HTTP/1.1")))
    assert data.startswith(b"HTTP/1.1 403")
    assert resolve.calls == ["pypi.org"]  # type: ignore[attr-defined]


def test_running_proxy_refuses_plain_http_and_oversized_headers() -> None:
    p = proxy.EgressProxy(ALLOWED, resolve=resolver(["151.101.0.223"]))
    assert asyncio.run(_with_proxy(p, req("GET http://pypi.org/ HTTP/1.1"))).startswith(
        b"HTTP/1.1 405"
    )
    huge = b"CONNECT pypi.org:443 HTTP/1.1\r\nX: " + b"a" * 20_000 + b"\r\n\r\n"
    assert asyncio.run(_with_proxy(p, huge)).startswith(b"HTTP/1.1 400")


def test_running_proxy_tunnels_to_the_validated_address_only() -> None:
    """The tunnel goes to the address that passed the check: a local echo server stands in
    for PyPI (with the public-address rule relaxed for this one test)."""

    async def scenario() -> bytes:
        async def echo(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            w.write(b"pong:" + await r.read(4))
            await w.drain()
            w.close()

        upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
        up_port = upstream.sockets[0].getsockname()[1]
        seen: list[tuple[str, int]] = []

        async def resolve(host: str, port: int) -> list[str]:
            seen.append((host, port))
            return ["127.0.0.1"]

        p = proxy.EgressProxy(ALLOWED, resolve=resolve)
        original = proxy.address_allowed
        proxy.address_allowed = lambda a: True  # type: ignore[assignment]
        original_port = proxy.ALLOWED_PORT
        proxy.ALLOWED_PORT = up_port
        try:
            server = await asyncio.start_server(p.handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            async with server, upstream:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(req(f"CONNECT pypi.org:{up_port} HTTP/1.1") + b"ping")
                await writer.drain()
                data = await asyncio.wait_for(reader.read(4096), 5)
                data += await asyncio.wait_for(reader.read(4096), 5)
                writer.close()
                return data
        finally:
            proxy.address_allowed = original  # type: ignore[assignment]
            proxy.ALLOWED_PORT = original_port

    data = asyncio.run(scenario())
    assert data.startswith(b"HTTP/1.1 200 Connection established\r\n\r\n")
    assert data.endswith(b"pong:ping")


def test_connect_and_close_is_not_logged_as_a_denial(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        p = proxy.EgressProxy(ALLOWED, resolve=resolver(["151.101.0.223"]))
        server = await asyncio.start_server(p.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await asyncio.sleep(0.1)

    asyncio.run(scenario())
    assert "deny" not in caplog.text
