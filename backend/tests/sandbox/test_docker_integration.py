"""Real Docker + the real sandbox image: containment checks (`make test-docker`, CI job).

These prove the restrictions in SPEC §3.6 hold for the configured limits. They do not make
the sandbox safe for arbitrary untrusted repositories (no gVisor or dedicated host yet).
"""

import contextlib
import io
import tarfile
import time
from dataclasses import replace

import pytest

from apps.sandbox_service.executor import DockerExecutor, SandboxJob, SandboxLimits

pytestmark = pytest.mark.docker

IMAGE = "buildfix-sandbox:py3.12"
LIMITS = SandboxLimits(
    image=IMAGE,
    runtime="runc",
    network="buildfix-sandbox-test",
    cpus=1.0,
    memory="512m",
    pids=128,
    work_size="64m",
    deps_size="256m",
    install_timeout=120,
    test_timeout=60,
    proxy="buildfix-test-proxy:3128",
)
PROXY_IMAGE = "buildfix-egress-proxy:latest"
EGRESS = "buildfix-sandbox-test-egress"
VENV = [["python", "-m", "venv", "--system-site-packages", "/deps/venv"]]


def _remove(client, *, containers=(), networks=()):  # type: ignore[no-untyped-def]
    for name in containers:
        with contextlib.suppress(Exception):  # not there
            client.containers.get(name).remove(force=True)
    for name in networks:
        for net in client.networks.list(names=[name]):
            if net.name == name:
                net.remove()


@pytest.fixture(scope="module")
def docker_client():  # type: ignore[no-untyped-def]
    """Docker plus the same topology the compose stack builds: an internal sandbox network
    whose only other member is the egress proxy, which also sits on an egress network."""
    docker = pytest.importorskip("docker")
    try:
        client = docker.from_env()
        client.ping()
        client.images.get(IMAGE)
        client.images.get(PROXY_IMAGE)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(
            f"Docker, {IMAGE} or {PROXY_IMAGE} not available ({type(exc).__name__}); "
            "run `make sandbox-image`"
        )
    _remove(client, containers=["buildfix-test-proxy"], networks=[LIMITS.network, EGRESS])
    internal = client.networks.create(
        LIMITS.network, driver="bridge", internal=True, labels={"buildfix.sandbox": "test"}
    )
    client.networks.create(EGRESS, driver="bridge", labels={"buildfix.sandbox": "test"})
    proxy = client.containers.run(
        PROXY_IMAGE,
        name="buildfix-test-proxy",
        detach=True,
        network=EGRESS,
        read_only=True,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges"],
        user="65534:65534",
        labels={"buildfix.sandbox": "test"},
    )
    internal.connect(proxy)
    deadline = time.monotonic() + 20
    while b"listening" not in proxy.logs() and time.monotonic() < deadline:
        time.sleep(0.2)
    try:
        yield client
    finally:
        _remove(client, containers=["buildfix-test-proxy"], networks=[LIMITS.network, EGRESS])


def repo(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def run(
    client,
    files: dict[str, str],
    *,
    limits: SandboxLimits = LIMITS,  # type: ignore[no-untyped-def]
    install: list[list[str]] | None = None,
    check: list[str] | None = None,
):
    job = SandboxJob(
        archive=repo(files),
        check=check or ["python", "-m", "pytest", "-q"],
        install=VENV if install is None else install,
        label="it-" + str(time.time_ns()),
    )
    result = DockerExecutor(client=client, limits=limits).run(job)
    leftovers = client.containers.list(all=True, filters={"label": f"buildfix.job={job.label}"})
    assert leftovers == [], "sandbox container was not removed"
    return result


CONTAINMENT_TESTS = r"""
import os, socket, pathlib, pytest

def test_no_network_during_tests():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 53), timeout=3)

def test_no_dns_during_tests():
    with pytest.raises(OSError):
        socket.getaddrinfo("github.com", 443)

@pytest.mark.parametrize("path", ["/etc/evil", "/usr/evil", "/evil", "/home/sandbox/evil", "/var/evil"])
def test_root_filesystem_is_read_only(path):
    with pytest.raises(OSError):
        open(path, "w")

def test_runs_as_unprivileged_user():
    assert (os.getuid(), os.getgid()) == (10001, 10001)
    with pytest.raises(PermissionError):
        os.setuid(0)

def test_no_capabilities_and_no_new_privileges():
    status = open("/proc/self/status").read()
    caps = {l.split(":")[0]: int(l.split()[1], 16) for l in status.splitlines() if l.startswith("Cap")}
    assert caps["CapEff"] == caps["CapPrm"] == caps["CapBnd"] == 0
    assert "NoNewPrivs:\t1" in status

def test_no_credentials_in_environment():
    blob = " ".join(f"{k}={v}" for k, v in os.environ.items()).upper()
    for word in ("OPENAI", "GITHUB", "TOKEN", "SECRET", "PASSWORD", "DJANGO", "DATABASE", "REDIS", "AWS", "KEY"):
        assert word not in blob, word

def test_no_docker_socket_or_host_mounts():
    for path in ("/var/run/docker.sock", "/run/docker.sock", "/workspaces", "/app"):
        assert not os.path.exists(path), path

def test_work_and_tmp_are_writable():
    pathlib.Path("/work/out.txt").write_text("ok")
    pathlib.Path("/tmp/out.txt").write_text("ok")
"""


def test_containment(docker_client) -> None:  # type: ignore[no-untyped-def]
    result = run(docker_client, {"tests/test_containment.py": CONTAINMENT_TESTS})
    assert result.install_ok and result.phase == "test"
    assert result.exit_code == 0, result.output
    assert result.junit and result.junit["failures"] == 0 and result.junit["tests"] >= 12


def test_passing_and_failing_checks(docker_client) -> None:  # type: ignore[no-untyped-def]
    ok = run(docker_client, {"test_a.py": "def test_a():\n    assert 1 + 1 == 2\n"})
    assert ok.exit_code == 0 and ok.junit == {"tests": 1, "failures": 0, "errors": 0, "skipped": 0}
    bad = run(docker_client, {"test_b.py": "def test_b():\n    assert 1 + 1 == 3\n"})
    assert bad.exit_code == 1 and "assert (1 + 1) == 3" in bad.output
    assert bad.junit and bad.junit["failures"] == 1


def test_lint_check(docker_client) -> None:  # type: ignore[no-untyped-def]
    result = run(docker_client, {"pkg/m.py": "import os\n"}, check=["ruff", "check", "."])
    assert result.exit_code == 1 and "F401" in result.output


def test_disk_limit(docker_client) -> None:  # type: ignore[no-untyped-def]
    test = "import pytest\ndef test_fill():\n    with pytest.raises(OSError):\n        open('/work/big', 'wb').write(b'x' * 200_000_000)\n"
    result = run(docker_client, {"test_disk.py": test})
    assert result.exit_code == 0, result.output


def test_pid_limit_stops_fork_bombs(docker_client) -> None:  # type: ignore[no-untyped-def]
    test = (
        "import subprocess, pytest\n"
        "def test_bomb():\n"
        "    procs = []\n"
        "    with pytest.raises(OSError):\n"
        "        for _ in range(2000):\n"
        "            procs.append(subprocess.Popen(['sleep', '30']))\n"
        "    for p in procs:\n"
        "        p.kill()\n"
    )
    result = run(docker_client, {"test_bomb.py": test}, limits=replace(LIMITS, pids=64))
    assert result.exit_code == 0, result.output


def test_memory_limit_kills_the_hog(docker_client) -> None:  # type: ignore[no-untyped-def]
    test = "def test_hog():\n    data = bytearray(2_000_000_000)\n    assert data\n"
    result = run(docker_client, {"test_hog.py": test}, limits=replace(LIMITS, memory="256m"))
    assert result.exit_code not in (0, None)
    assert result.timed_out is False


def test_timeout_stops_endless_loops(docker_client) -> None:  # type: ignore[no-untyped-def]
    started = time.monotonic()
    result = run(
        docker_client,
        {"test_loop.py": "def test_loop():\n    while True:\n        pass\n"},
        limits=replace(LIMITS, test_timeout=5),
    )
    assert result.timed_out is True
    assert time.monotonic() - started < 45


def test_install_has_network_then_tests_do_not(docker_client) -> None:  # type: ignore[no-untyped-def]
    install = [*VENV, ["/deps/venv/bin/pip", "install", "--no-input", "-r", "requirements.txt"]]
    test = (
        "import socket, pytest, six\n"
        "def test_installed_and_offline():\n"
        "    assert six.PY3\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('pypi.org', 443), timeout=3)\n"
    )
    result = run(
        docker_client, {"requirements.txt": "six==1.16.0\n", "test_net.py": test}, install=install
    )
    if not result.install_ok:
        pytest.skip(f"no internet for the install phase: {result.output[-300:]}")
    assert result.exit_code == 0, result.output


def test_failed_install_is_reported(docker_client) -> None:  # type: ignore[no-untyped-def]
    install = [*VENV, ["/deps/venv/bin/pip", "install", "--no-input", "-r", "requirements.txt"]]
    result = run(
        docker_client,
        {"requirements.txt": "this-package-does-not-exist-buildfix==0.0.1\n"},
        install=install,
        limits=replace(LIMITS, install_timeout=90),
    )
    assert result.phase == "install" and result.install_ok is False and result.exit_code != 0


def test_bare_pytest_sees_installed_dependencies(docker_client) -> None:  # type: ignore[no-untyped-def]
    # Regression (eval 2026-12-20): CI runs plain `pytest`; pytest is already in the image, so
    # the venv has no pytest script and the image's pytest couldn't import venv packages.
    install = [*VENV, ["/deps/venv/bin/pip", "install", "--no-input", "-r", "requirements.txt"]]
    files = {
        "requirements.txt": "pytest\nsix==1.16.0\n",
        "src/pkg/__init__.py": "import six\nOK = six.PY3\n",
        "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
        "tests/test_pkg.py": "from pkg import OK\ndef test_ok():\n    assert OK\n",
    }
    result = run(docker_client, files, install=install, check=["pytest", "-q"])
    if not result.install_ok:
        pytest.skip(f"no internet for the install phase: {result.output[-300:]}")
    assert result.exit_code == 0, result.output
    assert result.junit == {"tests": 1, "errors": 0, "skipped": 0, "failures": 0}


def test_real_per_test_results_and_isolated_rerun(docker_client) -> None:  # type: ignore[no-untyped-def]
    """Real pytest in the real image: xunit1 node IDs, per-test outcomes, and the offline
    re-run of a failure that wasn't in the baseline."""
    files = {
        "tests/__init__.py": "",
        "tests/test_mix.py": (
            "import pytest\n\n"
            "def test_ok():\n    assert True\n\n"
            "def test_old():\n    assert 1 == 2\n\n"
            "@pytest.mark.parametrize('x', [1, 2])\n"
            "def test_new(x):\n    assert x == 1\n\n"
            "class TestK:\n    def test_m(self):\n        assert True\n"
        ),
    }
    job = SandboxJob(
        archive=repo(files),
        check=["python", "-m", "pytest", "-q"],
        install=VENV,
        label="docker-test-per-test",
        known_failures=["tests/test_mix.py::test_old"],
    )
    result = DockerExecutor(client=docker_client, limits=LIMITS).run(job)
    assert result.exit_code == 1 and result.report_status == "ok", result.output
    outcomes = {t["node_id"]: t["outcome"] for t in result.test_results or []}
    assert outcomes == {
        "tests/test_mix.py::test_ok": "passed",
        "tests/test_mix.py::test_old": "failed",
        "tests/test_mix.py::test_new[1]": "passed",
        "tests/test_mix.py::test_new[2]": "failed",
        "tests/test_mix.py::TestK::test_m": "passed",
    }
    fingerprints = {t["node_id"]: t.get("failure") for t in result.test_results or []}
    assert fingerprints["tests/test_mix.py::test_old"] == {
        "kind": "call",
        "exception": "AssertionError",
    }
    assert fingerprints["tests/test_mix.py::test_ok"] is None
    rerun = result.rerun or {}
    assert rerun["tests"] == ["tests/test_mix.py::test_new[2]"]
    assert rerun["status"] == "ok", result.output
    assert [(t["node_id"], t["outcome"]) for t in rerun["results"]] == [
        ("tests/test_mix.py::test_new[2]", "failed")
    ]


# -- network boundary of the install phase (the step that runs the repo's build code) -------

PROBE = r"""
import json, socket, sys
targets = json.loads(sys.argv[1])
out = {"tcp": {}, "dns": {}, "proxy": {}}
for host, port in targets["tcp"]:
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect((host, port)); out["tcp"][f"{host}:{port}"] = "OPEN"
    except Exception as e:
        out["tcp"][f"{host}:{port}"] = type(e).__name__
    finally:
        s.close()
for name in targets["dns"]:
    try:
        out["dns"][name] = socket.gethostbyname(name)
    except Exception as e:
        out["dns"][name] = "FAIL"
phost, pport = targets["proxy_addr"]
for line in targets["proxy"]:
    s = socket.create_connection((phost, pport), timeout=10)
    s.settimeout(20)
    s.sendall((line + "\r\nHost: x\r\n\r\n").encode())
    try:
        out["proxy"][line] = s.recv(64).split(b"\r\n")[0].decode()
    except Exception as e:
        out["proxy"][line] = type(e).__name__
    s.close()
print(json.dumps(out))
"""


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))  # noqa: S104 - the canary must be published on every interface
        return int(s.getsockname()[1])


def _gateway(client, name: str) -> str:  # type: ignore[no-untyped-def]
    net = client.networks.get(name)
    return str(net.attrs["IPAM"]["Config"][0]["Gateway"])


def test_install_phase_reaches_only_the_proxy_and_the_proxy_only_pypi(docker_client) -> None:  # type: ignore[no-untyped-def]
    """From an install-phase sandbox container (same options and network the executor uses):
    the host's published ports, other networks' gateways and containers, instance metadata,
    private ranges, the internet and DNS are all unreachable; the proxy refuses everything
    but CONNECT to PyPI on 443."""
    import json
    import socket

    from apps.sandbox_service.executor import container_options, install_environment

    client = docker_client
    port = _free_port()
    canary = client.containers.run(
        IMAGE,
        ["python", "-m", "http.server", "8000"],
        detach=True,
        ports={"8000/tcp": ("0.0.0.0", port)},  # noqa: S104 - like the old dev Postgres/Redis
        labels={"buildfix.sandbox": "test"},
    )
    sandbox = None
    try:
        deadline = time.monotonic() + 15
        while True:  # sanity: the canary really is reachable from the host
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        canary.reload()
        canary_ip = canary.attrs["NetworkSettings"]["Networks"]["bridge"]["IPAddress"]
        sandbox = client.containers.create(
            **container_options(LIMITS, {"buildfix.job": "net-probe-" + str(time.time_ns())})
        )
        sandbox.start()
        targets = {
            "tcp": [
                [_gateway(client, LIMITS.network), port],  # the host, via this network
                [_gateway(client, EGRESS), port],
                [_gateway(client, "bridge"), port],  # docker0
                [canary_ip, 8000],  # another container
                ["169.254.169.254", 80],  # instance metadata
                ["10.0.0.1", 80],
                ["192.168.1.1", 80],
                ["8.8.8.8", 53],
                ["1.1.1.1", 443],
            ],
            "dns": ["pypi.org", "example.com", "postgres", "redis", "host.docker.internal"],
            "proxy_addr": ["buildfix-test-proxy", 3128],
            "proxy": [
                "CONNECT example.com:443 HTTP/1.1",
                "CONNECT pypi.org:80 HTTP/1.1",
                "CONNECT 169.254.169.254:80 HTTP/1.1",
                f"CONNECT {canary_ip}:8000 HTTP/1.1",
                "CONNECT localhost:3128 HTTP/1.1",
                "CONNECT redis:6379 HTTP/1.1",
                "GET http://pypi.org/simple/ HTTP/1.1",
                "CONNECT pypi.org:443 HTTP/1.1",
            ],
        }
        code, raw = sandbox.exec_run(
            ["python", "-I", "-c", PROBE, json.dumps(targets)],
            user="10001:10001",
            environment=install_environment(LIMITS.proxy),
        )
        assert code == 0, raw
        out = json.loads(raw.decode().strip().splitlines()[-1])
    finally:
        for c in (sandbox, canary):
            if c is not None:
                c.remove(force=True)

    assert not [t for t, r in out["tcp"].items() if r == "OPEN"], out["tcp"]
    assert set(out["dns"].values()) == {"FAIL"}, out["dns"]
    proxy = out["proxy"]
    assert proxy["GET http://pypi.org/simple/ HTTP/1.1"].startswith("HTTP/1.1 405")
    for line, status in proxy.items():
        if line.startswith("CONNECT") and line != "CONNECT pypi.org:443 HTTP/1.1":
            assert status.startswith("HTTP/1.1 403"), (line, status)
    # Allowed: 200 with internet, 502 when the test machine is offline; never refused.
    assert proxy["CONNECT pypi.org:443 HTTP/1.1"].split(" ")[1] in {"200", "502"}, proxy


def test_refuses_a_network_that_is_not_internal(docker_client) -> None:  # type: ignore[no-untyped-def]
    name = "buildfix-sandbox-test-open"
    _remove(docker_client, networks=[name])
    docker_client.networks.create(name, driver="bridge", labels={"buildfix.sandbox": "test"})
    try:
        result = run(
            docker_client,
            {"test_a.py": "def test_a():\n    pass\n"},
            limits=replace(LIMITS, network=name),
        )
    finally:
        _remove(docker_client, networks=[name])
    assert result.phase == "setup" and "not an internal network" in result.error


def test_refuses_to_install_without_the_proxy(docker_client) -> None:  # type: ignore[no-untyped-def]
    install = [*VENV, ["/deps/venv/bin/pip", "install", "--no-input", "-r", "requirements.txt"]]
    result = run(
        docker_client,
        {"requirements.txt": "six==1.16.0\n"},
        install=install,
        limits=replace(LIMITS, proxy="no-such-proxy:3128"),
    )
    assert result.phase == "setup" and "egress proxy" in result.error
    assert result.install_ok is False
