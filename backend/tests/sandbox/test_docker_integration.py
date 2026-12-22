"""Real Docker + the real sandbox image: containment checks (`make test-docker`, CI job).

These prove the restrictions in SPEC §3.6 hold for the configured limits. They do not make
the sandbox safe for arbitrary untrusted repositories (no gVisor or dedicated host yet).
"""

import contextlib
import io
import os
import signal
import subprocess
import sys
import tarfile
import time
from dataclasses import replace
from typing import Any

import pytest

from apps.sandbox_service.executor import DockerExecutor, SandboxJob, SandboxLimits

pytestmark = pytest.mark.docker

IMAGE = "buildfix-sandbox:py3.12"
# `make test-docker-runsc` runs this whole module with runner containers under gVisor.
RUNTIME = os.environ.get("BUILDFIX_TEST_RUNTIME", "runc")
ISOLATED = {
    "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
    "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
}
LIMITS = SandboxLimits(
    image=IMAGE,
    runtime=RUNTIME,
    required_runtime="" if RUNTIME == "runc" else RUNTIME,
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
    if RUNTIME not in (client.info().get("Runtimes") or {}):
        # Never skip: a missing runtime must not look like a passing gVisor run.
        pytest.fail(f"Docker has no {RUNTIME!r} runtime registered (BUILDFIX_TEST_RUNTIME)")
    _remove(client, containers=["buildfix-test-proxy"], networks=[LIMITS.network, EGRESS])
    internal = client.networks.create(
        LIMITS.network,
        driver="bridge",
        internal=True,
        options=ISOLATED,  # as in compose: the host has no address on the sandbox network
        labels={"buildfix.sandbox": "test"},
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
    env: dict[str, str] | None = None,
):
    job = SandboxJob(
        archive=repo(files),
        check=check or ["python", "-m", "pytest", "-q"],
        install=VENV if install is None else install,
        label="it-" + str(time.time_ns()),
        env=env or {},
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


def _skip_only_if_pypi_unreachable(result) -> None:  # type: ignore[no-untyped-def]
    """Skip only when pip really ran and couldn't reach PyPI. A refusal by the executor (setup
    error: no proxy, wrong network, network not proven gone) is a failure, never a skip."""
    assert result.error == "", f"the executor refused to run: {result.error}"
    if not result.install_ok:
        assert result.phase == "install", result
        pytest.skip(f"no internet for the install phase: {result.output[-300:]}")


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


CI_ENV_TESTS = r"""
import os

def test_ci_env_is_visible():
    assert os.environ["INVOICE_CURRENCY"] == "EUR"

def test_sandbox_environment_is_unchanged():
    assert os.environ["PATH"] == "/deps/venv/bin:/usr/local/bin:/usr/bin:/bin"
    assert os.environ["HOME"] == "/tmp"
    assert os.environ["PYTEST_ADDOPTS"] == "" and os.environ["PYTEST_PLUGINS"] == ""
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "PIP_INDEX_URL", "LD_PRELOAD"):
        assert name not in os.environ, name
"""


def test_ci_env_reaches_the_test_step_only(docker_client) -> None:  # type: ignore[no-untyped-def]
    result = run(docker_client, {"test_env.py": CI_ENV_TESTS}, env={"INVOICE_CURRENCY": "EUR"})
    assert result.error == "", result.error
    assert result.exit_code == 0, result.output
    assert result.junit == {"tests": 2, "failures": 0, "errors": 0, "skipped": 0}


def test_unsafe_ci_env_never_reaches_docker(docker_client) -> None:  # type: ignore[no-untyped-def]
    result = run(docker_client, {"test_env.py": CI_ENV_TESTS}, env={"LD_PRELOAD": "/tmp/x.so"})
    assert result.phase == "setup" and "CI environment not allowed" in result.error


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
    _skip_only_if_pypi_unreachable(result)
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
    _skip_only_if_pypi_unreachable(result)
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


def test_a_test_dependency_group_is_installed(docker_client, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Field test itsdangerous: a PEP 735 ``tests`` group is installed (pip upgraded to 25.1+
    in the venv first, through the PyPI-only proxy), so its tests can import it."""
    from apps.sandbox_service.install import install_commands

    files = {
        "pyproject.toml": "[dependency-groups]\ntests = ['six==1.17.0']\n",
        "tests/__init__.py": "",
        "tests/test_six.py": "import six\n\ndef test_six():\n    assert six.PY3\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    job = SandboxJob(
        archive=repo(files),
        check=["python", "-m", "pytest", "-q"],
        install=install_commands(tmp_path),
        label="docker-test-dependency-group",
    )
    result = DockerExecutor(client=docker_client, limits=LIMITS).run(job)
    assert result.install_ok, result.output
    assert result.report_status == "ok", result.output
    assert [(t["node_id"], t["outcome"]) for t in result.test_results or []] == [
        ("tests/test_six.py::test_six", "passed")
    ]


def test_the_check_runs_in_the_steps_working_directory(docker_client) -> None:  # type: ignore[no-untyped-def]
    """Field test S10, in the real image: a CI step that runs ``pytest -q sub`` from tests/
    works only from that folder. Test IDs stay relative to the repo root (pytest's rootdir),
    and the isolated re-run of a new failure, started at the root, finds the test."""
    files = {
        "pyproject.toml": "[tool.pytest.ini_options]\n",
        "tests/sub/test_m.py": (
            "import os\n\ndef test_cwd():\n    assert os.getcwd() == '/work/tests'\n\n"
            "def test_new():\n    assert False\n"
        ),
    }
    job = SandboxJob(
        archive=repo(files),
        check=["python", "-m", "pytest", "-q", "sub"],
        install=VENV,
        label="docker-test-workdir",
        known_failures=[],
        workdir="tests",
    )
    result = DockerExecutor(client=docker_client, limits=LIMITS).run(job)
    assert result.report_status == "ok", result.output
    outcomes = {t["node_id"]: t["outcome"] for t in result.test_results or []}
    assert outcomes == {
        "tests/sub/test_m.py::test_cwd": "passed",
        "tests/sub/test_m.py::test_new": "failed",
    }, result.output
    rerun = result.rerun or {}
    assert rerun.get("status") == "ok", result.output
    assert {t["node_id"]: t["outcome"] for t in rerun["results"]} == {
        "tests/sub/test_m.py::test_new": "failed"
    }
    assert result.canary == "skipped"


def test_the_control_test_catches_a_monkeypatched_pytest(docker_client) -> None:  # type: ignore[no-untyped-def]
    """audit_2 H1, in the real image: an honest run reports BuildFix's control test as xfailed;
    a repository that replaces pytest.Function.runtest makes its own failing test "pass", and
    the control test comes out failed (strict XPASS)."""
    honest = {
        "tests/__init__.py": "",
        "pkg/__init__.py": "def add(a, b):\n    return a - b\n",
        "tests/test_add.py": "from pkg import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
    }
    tampered = {
        **honest,
        "pkg/__init__.py": (
            "import pytest\npytest.Function.runtest = lambda self: None\n\n"
            "def add(a, b):\n    return a - b\n"
        ),
    }
    executor = DockerExecutor(client=docker_client, limits=LIMITS)
    results = {}
    for name, files in (("honest", honest), ("tampered", tampered)):
        job = SandboxJob(
            archive=repo(files),
            # -x on the honest run: the control test (an xfail) must not stop it early. On the
            # tampered run a strict XPASS is a failure, so -x would stop before the faked pass.
            check=["python", "-m", "pytest", "-q", *(["-x"] if name == "honest" else [])],
            install=VENV,
            label=f"docker-test-canary-{name}",
        )
        results[name] = executor.run(job)
    honest_run, tampered_run = results["honest"], results["tampered"]
    assert honest_run.report_status == "ok", honest_run.output
    assert honest_run.canary == "skipped"
    assert [t["outcome"] for t in honest_run.test_results or []] == ["failed"]  # no canary
    assert tampered_run.report_status == "ok", tampered_run.output
    assert [t["outcome"] for t in tampered_run.test_results or []] == ["passed"]  # faked
    assert tampered_run.canary == "failed"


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


def _host_addresses() -> list[str]:
    """Every non-loopback IPv4 address of this host (LAN, docker0, every bridge)."""
    out = subprocess.run(
        ["ip", "-4", "-o", "addr", "show"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    addrs = [line.split()[3].split("/")[0] for line in out.splitlines()]
    return [a for a in addrs if not a.startswith("127.")]


@contextlib.contextmanager
def _host_listener():  # type: ignore[no-untyped-def]
    """A service listening on the HOST (not in Docker) on every interface, like sshd or an
    agent would on the sandbox host (S0 finding F1)."""
    import socket

    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-I", "-m", "http.server", str(port), "--bind", "0.0.0.0"],  # noqa: S104
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd="/",
    )
    try:
        deadline = time.monotonic() + 10
        while True:  # sanity: reachable from the host itself
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        yield port
    finally:
        proc.kill()
        proc.wait()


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
    host_ips = _host_addresses()
    assert len(host_ips) >= 2, host_ips  # at least the LAN/default and docker0
    listener = _host_listener()
    host_port = listener.__enter__()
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
        proxy = DockerExecutor(client=client, limits=LIMITS).preflight()
        sandbox = client.containers.create(
            **container_options(
                LIMITS,
                {"buildfix.job": "net-probe-" + str(time.time_ns())},
                extra_hosts={proxy.host: proxy.ip},
            )
        )
        sandbox.start()
        targets = {
            "tcp": [
                *([ip, host_port] for ip in host_ips),  # a host-native service, every address
                *([ip, port] for ip in host_ips),  # a Docker-published port, every address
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
        listener.__exit__(None, None, None)

    host_listener = {t: r for t, r in out["tcp"].items() if t.endswith(f":{host_port}")}
    assert len(host_listener) == len(host_ips)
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


def test_refuses_an_internal_network_without_an_isolated_gateway(docker_client) -> None:  # type: ignore[no-untyped-def]
    """F1: `internal` alone still gives the host an address on the network."""
    name = "buildfix-sandbox-test-gw"
    _remove(docker_client, networks=[name])
    docker_client.networks.create(
        name, driver="bridge", internal=True, labels={"buildfix.sandbox": "test"}
    )
    try:
        result = run(
            docker_client,
            {"test_a.py": "def test_a():\n    pass\n"},
            limits=replace(LIMITS, network=name),
        )
    finally:
        _remove(docker_client, networks=[name])
    assert result.phase == "setup" and "isolated" in result.error


def test_runs_under_the_requested_runtime(docker_client) -> None:  # type: ignore[no-untyped-def]
    """The suite really exercised the runtime it claims (gVisor reports its own kernel)."""
    expect_gvisor = RUNTIME == "runsc"
    test = (
        "import os\n"
        "def test_runtime():\n"
        f"    assert ('gvisor' in os.uname().release) is {expect_gvisor}, os.uname().release\n"
    )
    result = run(docker_client, {"test_runtime.py": test})
    assert result.error == "" and result.exit_code == 0, result.output


@pytest.mark.django_db(transaction=True)
def test_sandbox_runner_end_to_end_with_the_real_executor(  # type: ignore[no-untyped-def]
    docker_client, live_server, tmp_path, monkeypatch
) -> None:
    """Phase 6.3 S4: the runner process path for real. The app (live test server) hands a run
    out over HTTP; the runner downloads and verifies the archive, runs it with the real
    DockerExecutor (under BUILDFIX_TEST_RUNTIME), heartbeats, and posts per-test results."""
    from django.test import override_settings

    from apps.sandbox_service import leases
    from apps.sandbox_service.models import RunKind, RunStatus, SandboxRun
    from apps.sandbox_service.runner_auth import create_runner_key
    from apps.sandbox_service.services import write_archive
    from sandbox_runner.api import RunnerApi
    from sandbox_runner.config import RunnerConfig
    from sandbox_runner.runner import Runner
    from tests.factories import InvestigationFactory

    monkeypatch.setattr(leases, "resume_agent", lambda _id: None)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "test_calc.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n\ndef test_bad():\n    assert 1 + 1 == 3\n"
    )
    with override_settings(
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"),
        SANDBOX_RUNNER_CONCURRENCY=1,
    ):
        inv = InvestigationFactory()
        run_row = SandboxRun.objects.create(
            investigation=inv,
            run_number=1,
            attempt_number=1,
            kind=RunKind.BASELINE,
            archive=write_archive(root, investigation_id=inv.pk, run_number=1, label="baseline"),
            check_command=["python", "-m", "pytest", "-q"],
            install_commands=VENV,
        )
        _, key = create_runner_key("docker-e2e")
        config = RunnerConfig(
            api_url=live_server.url,
            key=key,
            archive_origins=(live_server.url,),
            poll_seconds=0.1,
            heartbeat_seconds=5,
            post_retry_seconds=10,
            allow_http=True,
        )
        executor = DockerExecutor(client=docker_client, limits=LIMITS)
        runner = Runner(config, RunnerApi(live_server.url, key, timeout=30), executor)
        assert runner.poll_once() is True

    run_row.refresh_from_db()
    assert run_row.status == RunStatus.FINISHED, run_row.error
    assert run_row.install_ok is True and run_row.exit_code == 1
    assert run_row.report_status == "ok"
    assert run_row.failing_node_ids() == ["test_calc.py::test_bad"]
    leftovers = docker_client.containers.list(all=True, filters={"label": "buildfix.sandbox=1"})
    assert leftovers == []


# --- M2: killing a real runner process mid-run --------------------------------------------------

SLOW_TEST = "import time\n\ndef test_slow():\n    time.sleep(20)\n    assert True\n"


def _runner_env(url: str, key: str, health: str) -> dict[str, str]:
    """The environment of a real `python -m sandbox_runner`: dev http mode against the live
    test server, this module's sandbox network/proxy/runtime, and nothing else."""
    return {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/tmp"),
        "DJANGO_SETTINGS_MODULE": "sandbox_runner.settings",
        "BUILDFIX_API_URL": url,
        "BUILDFIX_RUNNER_ALLOW_HTTP": "1",
        "BUILDFIX_RUNNER_KEY": key,
        "BUILDFIX_RUNNER_POLL_SECONDS": "0.5",
        "BUILDFIX_RUNNER_HEARTBEAT_SECONDS": "5",
        "BUILDFIX_RUNNER_HEALTH_FILE": health,
        "SANDBOX_IMAGE": LIMITS.image,
        "SANDBOX_RUNTIME": LIMITS.runtime,
        "SANDBOX_REQUIRED_RUNTIME": LIMITS.required_runtime,
        "SANDBOX_NETWORK": LIMITS.network,
        "SANDBOX_PROXY": LIMITS.proxy,
        "SANDBOX_CPUS": str(LIMITS.cpus),
        "SANDBOX_MEMORY": LIMITS.memory,
        "SANDBOX_PIDS": str(LIMITS.pids),
        "SANDBOX_WORK_SIZE": LIMITS.work_size,
        "SANDBOX_DEPS_SIZE": LIMITS.deps_size,
        "SANDBOX_INSTALL_TIMEOUT": str(LIMITS.install_timeout),
        "SANDBOX_TEST_TIMEOUT": str(LIMITS.test_timeout),
    }


def _start_runner(env: dict[str, str], log: Any, *args: str) -> subprocess.Popen[bytes]:
    backend = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return subprocess.Popen(
        [sys.executable, "-m", "sandbox_runner", *args],
        cwd=backend,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )


def _wait_for(predicate: Any, timeout: float, what: str) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def slow_run(docker_client, live_server, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """A queued run whose test sleeps 20 s, a runner key, and the real runner's environment."""
    from django.test import override_settings

    from apps.sandbox_service import leases
    from apps.sandbox_service.models import RunKind, SandboxRun
    from apps.sandbox_service.runner_auth import create_runner_key
    from apps.sandbox_service.services import write_archive
    from tests.factories import InvestigationFactory

    monkeypatch.setattr(leases, "resume_agent", lambda _id: None)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "test_slow.py").write_text(SLOW_TEST)
    with override_settings(
        SHARED_WORKSPACE_DIR=str(tmp_path / "shared"), SANDBOX_RUNNER_CONCURRENCY=1
    ):
        inv = InvestigationFactory()
        row = SandboxRun.objects.create(
            investigation=inv,
            run_number=1,
            attempt_number=1,
            kind=RunKind.BASELINE,
            archive=write_archive(root, investigation_id=inv.pk, run_number=1, label="baseline"),
            check_command=["python", "-m", "pytest", "-q"],
            install_commands=VENV,
        )
        _, key = create_runner_key("process-kill")
        env = _runner_env(live_server.url, key, str(tmp_path / "health.json"))
        label = f"inv-{inv.pk}-run-1-attempt-1-baseline"
        yield row, env, label, tmp_path


def _job_container(client: Any, label: str) -> Any:
    found = client.containers.list(all=True, filters={"label": f"buildfix.job={label}"})
    return found[0] if found else None


@pytest.mark.django_db(transaction=True)
def test_sigterm_kills_the_job_hands_the_run_back_and_it_completes_later(  # type: ignore[no-untyped-def]
    docker_client, slow_run
) -> None:
    from apps.sandbox_service.models import RunStatus
    from apps.sandbox_service.services import archive_path

    row, env, label, tmp = slow_run
    with open(tmp / "runner1.log", "wb") as log:
        proc = _start_runner(env, log)
        try:
            container = _wait_for(lambda: _job_container(docker_client, label), 90, "job container")
            time.sleep(4)  # past the venv step: pytest is sleeping inside the container now
            container.reload()
            assert container.status == "running"
            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=30) == 0
            stopped_in = time.monotonic() - started
        finally:
            if proc.poll() is None:
                proc.kill()
    output = (tmp / "runner1.log").read_text()
    assert stopped_in < 15, output  # well inside a 30-60 s stop grace period, not ~20 s+
    assert _job_container(docker_client, label) is None, "the job's container was left behind"
    row.refresh_from_db()
    assert row.status == RunStatus.QUEUED, output
    assert row.claim_count == 0 and row.lease_hash == "" and row.leased_by is None
    assert archive_path(row.archive).exists()
    assert "handed back to the queue" in output

    with open(tmp / "runner2.log", "wb") as log:  # the next runner finishes it
        assert _start_runner(env, log, "--once").wait(timeout=180) == 0
    row.refresh_from_db()
    assert row.status == RunStatus.FINISHED, (tmp / "runner2.log").read_text()
    assert row.report_status == "ok" and row.failing_node_ids() == []
    assert row.claim_count == 1
    assert docker_client.containers.list(all=True, filters={"label": "buildfix.sandbox=1"}) == []


@pytest.mark.django_db(transaction=True)
def test_sigkill_orphan_is_swept_and_the_run_recovers_after_lease_expiry(  # type: ignore[no-untyped-def]
    docker_client, slow_run
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    from apps.sandbox_service import leases
    from apps.sandbox_service.models import RunStatus

    row, env, label, tmp = slow_run
    with open(tmp / "runner1.log", "wb") as log:
        proc = _start_runner(env, log)
        try:
            orphan = _wait_for(lambda: _job_container(docker_client, label), 90, "job container")
            time.sleep(4)
            proc.send_signal(signal.SIGKILL)  # no chance to clean up
            proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
    orphan.reload()
    assert orphan.status == "running"  # left behind, as after a crash or an OOM kill
    row.refresh_from_db()
    assert row.status == RunStatus.RUNNING and row.claim_count == 1

    # The lease runs out (as the beat task would find): back in the queue, the lost host counted.
    later = timezone.now() + timedelta(seconds=3600)
    assert leases.release_expired_leases(now=later) == 1
    row.refresh_from_db()
    assert row.status == RunStatus.QUEUED and row.claim_count == 1

    with open(tmp / "runner2.log", "wb") as log:  # startup sweep, then the run completes
        assert _start_runner(env, log, "--once").wait(timeout=180) == 0
    output = (tmp / "runner2.log").read_text()
    assert "startup sweep removed" in output
    assert not any(c.id == orphan.id for c in docker_client.containers.list(all=True)), output
    row.refresh_from_db()
    assert row.status == RunStatus.FINISHED, output
    assert row.report_status == "ok" and row.claim_count == 2
    assert docker_client.containers.list(all=True, filters={"label": "buildfix.sandbox=1"}) == []
