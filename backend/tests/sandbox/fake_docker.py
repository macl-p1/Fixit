"""A small stand-in for the docker SDK client, recording every call the executor makes."""

import io
import tarfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from docker.errors import NotFound

ExecHandler = Callable[[list[str]], tuple[int, bytes]]


def default_handler(cmd: list[str]) -> tuple[int, bytes]:
    return 0, f"ran {' '.join(cmd)}\n".encode()


@dataclass
class FakeContainer:
    client: "FakeClient"
    options: dict[str, Any]
    id: str = "c0ffee"
    started: bool = False
    removed: bool = False
    killed: bool = False
    archives: list[tuple[str, bytes]] = field(default_factory=list)
    networks: dict[str, Any] = field(default_factory=dict)

    @property
    def attrs(self) -> dict[str, Any]:
        return {"NetworkSettings": {"Networks": dict(self.networks)}}

    def start(self) -> None:
        self.started = True
        self.networks = {self.options["network"]: {}}

    def put_archive(self, path: str, data: bytes) -> bool:
        self.archives.append((path, data))
        return True

    def get_archive(self, path: str) -> tuple[Iterator[bytes], dict[str, Any]]:
        if self.client.junit is None:
            raise NotFound("no such file")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            data = self.client.junit.encode()
            info = tarfile.TarInfo("junit.xml")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        return iter([buf.getvalue()]), {}

    def reload(self) -> None:
        pass

    def kill(self) -> None:
        self.killed = True

    def remove(self, force: bool = False) -> None:
        self.removed = True


class FakeSocket:
    def __init__(self, on_close: Callable[[bytes], None]) -> None:
        self.data = bytearray()
        self.on_close = on_close

    def sendall(self, data: bytes) -> None:
        self.data.extend(data)

    def shutdown(self, how: int) -> None:
        pass

    def recv(self, size: int) -> bytes:
        return b""

    def close(self) -> None:
        self.on_close(bytes(self.data))


class FakeContainers:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client
        self.created: list[FakeContainer] = []

    def create(self, **options: Any) -> FakeContainer:
        if self.client.fail_create:
            raise RuntimeError("image not found")
        container = FakeContainer(self.client, options)
        self.created.append(container)
        return container

    def get(self, container_id: str) -> "FakePeer":
        for net, peers in self.client.networks.peers.items():
            for peer in peers:
                if peer["id"] == container_id:
                    return FakePeer(net, peer)
        raise NotFound(f"no container {container_id}")


@dataclass
class FakePeer:
    """Another container on a network (the egress proxy), as `docker inspect` shows it."""

    network: str
    info: dict[str, Any]

    @property
    def name(self) -> str:
        return str(self.info["name"])

    @property
    def attrs(self) -> dict[str, Any]:
        entry = {"IPAddress": self.info["ip"], "Aliases": list(self.info.get("aliases", []))}
        return {"Name": "/" + self.name, "NetworkSettings": {"Networks": {self.network: entry}}}


class FakeNetwork:
    def __init__(self, client: "FakeClient", name: str) -> None:
        self.client, self.name = client, name

    @property
    def id(self) -> str:
        return self.name

    @property
    def attrs(self) -> dict[str, Any]:
        nets = self.client.networks
        options = dict(nets.options.get(self.name, {}))
        peers = nets.peers.get(self.name, [])
        return {
            "Name": self.name,
            "Internal": self.name in nets.internal,
            "EnableIPv6": self.name in nets.ipv6,
            "Options": options,
            "IPAM": {"Config": [{"Subnet": nets.subnets.get(self.name, "172.30.0.0/16")}]},
            "Containers": {
                p["id"]: {"Name": p["name"], "IPv4Address": f"{p['ip']}/16"} for p in peers
            },
        }

    def disconnect(self, container: FakeContainer, force: bool = False) -> None:
        self.client.events.append(f"disconnect {self.name}")
        if not self.client.keep_network:
            container.networks.pop(self.name, None)


class FakeNetworks:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client
        # The compose stack creates the sandbox network as an internal network with an
        # isolated gateway (the host has no address on it), and the proxy as its only peer.
        self.existing: set[str] = {"buildfix-sandbox"}
        self.internal: set[str] = {"buildfix-sandbox"}
        self.ipv6: set[str] = set()
        self.options: dict[str, dict[str, str]] = {
            "buildfix-sandbox": {
                "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
                "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
            }
        }
        self.subnets: dict[str, str] = {}
        self.peers: dict[str, list[dict[str, Any]]] = {
            "buildfix-sandbox": [
                {
                    "id": "proxy1",
                    "name": "buildfix-sandbox-proxy-1",
                    "aliases": ["sandbox-proxy"],
                    "ip": "172.30.0.2",
                }
            ]
        }

    def list(self, names: list[str] | None = None) -> list[FakeNetwork]:
        return [FakeNetwork(self.client, n) for n in (names or []) if n in self.existing]

    def create(self, name: str, **kwargs: Any) -> FakeNetwork:
        self.existing.add(name)
        self.client.events.append(f"create network {name}")
        return FakeNetwork(self.client, name)

    def get(self, name: str) -> FakeNetwork:
        return FakeNetwork(self.client, name)


class FakeAPI:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client
        self.execs: dict[str, dict[str, Any]] = {}

    def exec_create(self, container: str, cmd: list[str], **kwargs: Any) -> dict[str, str]:
        exec_id = f"exec{len(self.execs)}"
        self.execs[exec_id] = {"cmd": cmd, "kwargs": kwargs}
        self.client.events.append("exec " + " ".join(cmd))
        return {"Id": exec_id}

    def exec_start(self, exec_id: str, stream: bool = False, socket: bool = False) -> Any:
        entry = self.execs[exec_id]
        if socket:
            container = self.client.containers.created[-1]
            return FakeSocket(lambda data: container.archives.append(("/work", data)))
        return self._stream(entry)

    def _stream(self, entry: dict[str, Any]) -> Iterator[bytes]:
        inner = entry["cmd"][4:] if entry["cmd"][:2] == ["timeout", "-k"] else entry["cmd"]
        if inner[:1] == ["head"] and inner[-1].startswith("/tmp/junit"):
            files = {"/tmp/junit.xml": self.client.junit, **self.client.files}
            content = files.get(inner[-1])
            limit = int(inner[2]) if inner[1:2] == ["-c"] else None
            data = b"" if content is None else content.encode()[:limit]
            code, output = (1, b"") if content is None else (0, data)
        elif len(inner) > 4 and "BUILDFIX-OFFLINE" in inner[4]:
            code, output = self.client.offline_probe  # the post-disconnect network check
        else:
            code, output = self.client.handler(inner)
        entry["exit"] = code
        yield output

    def exec_inspect(self, exec_id: str) -> dict[str, Any]:
        return {"ExitCode": self.execs[exec_id].get("exit", 0)}


class FakeClient:
    def __init__(
        self,
        handler: ExecHandler = default_handler,
        junit: str | None = None,
        files: dict[str, str] | None = None,
    ) -> None:
        self.handler = handler
        self.junit = junit
        self.files = dict(files or {})
        self.events: list[str] = []
        self.keep_network = False
        self.fail_create = False
        self.containers = FakeContainers(self)
        self.networks = FakeNetworks(self)
        self.api = FakeAPI(self)
        self.runtimes: dict[str, Any] = {"runc": {}}
        # What the in-container check reports after the network is disconnected.
        self.offline_probe: tuple[int, bytes] = (0, b"BUILDFIX-OFFLINE\n")

    def info(self) -> dict[str, Any]:
        return {"Runtimes": dict(self.runtimes)}
