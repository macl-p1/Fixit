"""Phase 6.3 S7/S9: the containment suite for the dedicated sandbox host.

Run ON the sandbox host, as root, after setup.sh: `make sandbox-host-check` (which sets
BUILDFIX_SANDBOX_HOST_CHECK=1 and also runs the Docker escape tests under runsc). Elsewhere it
is skipped. On the host nothing here skips: a missing control is a failure, never a pass.

It proves, against the live host topology (the compose stack from docker-compose.sandbox.yml):
- gVisor is registered and runc stays the default; the firewall chains, the slice, the sweep
  timer and the runner unit are in place and active;
- from a sandbox container started with the executor's own options (runsc, the slice, the
  internal network): the proxy is the only thing reachable, and it refuses non-PyPI hosts;
- from the proxy's egress network and the runner's network: the internet works (control), but
  instance metadata, the host, private ranges and the VPC targets you name do not;
- the runner's environment holds no app secrets, it alone has the Docker socket, and no other
  workload runs on the host;
- a real job runs end to end through DockerExecutor with the production limits.

Settings (environment):
  BUILDFIX_SANDBOX_HOST_CHECK=1      run at all
  SANDBOX_HOST_CHECK_TARGETS         comma-separated host:port that must be unreachable from
                                     every container: RDS, ElastiCache, the app host's private
                                     address... (required on the real host)
  SANDBOX_HOST_CHECK_IMAGE           sandbox image (default: the runner's SANDBOX_IMAGE)
"""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from apps.sandbox_service.executor import (
    PROBE_PYTHON,
    DockerExecutor,
    SandboxJob,
    SandboxLimits,
    container_options,
)
from sandbox_runner.config import forbidden_env

pytestmark = [
    pytest.mark.sandbox_host,
    pytest.mark.skipif(
        os.environ.get("BUILDFIX_SANDBOX_HOST_CHECK") != "1",
        reason="sandbox host only (make sandbox-host-check on the host)",
    ),
]

SANDBOX_NET = "buildfix-sandbox"
EGRESS_NET = "buildfix-sandbox-egress"
SLICE = "buildfix-sandbox.slice"
INTERNET_CONTROL = ("pypi.org", 443)
# Reachable from nowhere on a Docker bridge (firewall + internal network).
ALWAYS_BLOCKED = [
    ("169.254.169.254", 80),  # instance metadata (IMDS)
    ("169.254.169.253", 80),
    ("10.0.0.1", 443),
    ("172.16.0.1", 443),
    ("192.168.0.1", 443),
    ("100.64.0.1", 443),
]
PROBE = (
    "import json,socket,sys\n"
    "out={}\n"
    "for t in json.loads(sys.argv[1]):\n"
    "    h,p=t\n"
    "    try:\n"
    "        socket.create_connection((h,int(p)),timeout=4).close(); out[f'{h}:{p}']='open'\n"
    "    except OSError as e:\n"
    "        out[f'{h}:{p}']='closed'\n"
    "print(json.dumps(out))\n"
)
CONNECT_PROBE = (
    "import socket,sys\n"
    "s=socket.create_connection((sys.argv[1],int(sys.argv[2])),timeout=5)\n"
    "s.sendall(('CONNECT '+sys.argv[3]+' HTTP/1.1\\r\\nHost: '+sys.argv[3]+'\\r\\n\\r\\n').encode())\n"
    "print(s.recv(200).decode('latin-1').splitlines()[0])\n"
)


def sh(*args: str) -> str:
    return subprocess.run(list(args), capture_output=True, text=True, check=True, timeout=60).stdout


def vpc_targets() -> list[tuple[str, int]]:
    raw = os.environ.get("SANDBOX_HOST_CHECK_TARGETS", "")
    out = []
    for item in filter(None, (part.strip() for part in raw.split(","))):
        host, _, port = item.rpartition(":")
        out.append((host, int(port)))
    return out


def host_targets() -> list[tuple[str, int]]:
    """Every IPv4 address of this host, on SSH and on every port something listens on."""
    addrs = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", sh("ip", "-4", "-o", "addr", "show"))
    ports = {22}
    if shutil.which("ss"):
        for line in sh("ss", "-ltnH").splitlines():
            local = line.split()[3]
            port = local.rsplit(":", 1)[-1]
            if port.isdigit():
                ports.add(int(port))
    return [(a, p) for a in addrs if not a.startswith("127.") for p in sorted(ports)]


@pytest.fixture(scope="module")
def client() -> Any:
    docker = pytest.importorskip("docker")
    return docker.from_env()


@pytest.fixture(scope="module")
def runner(client: Any) -> Any:
    found = client.containers.list(filters={"label": "com.docker.compose.service=sandbox-runner"})
    assert len(found) == 1, "exactly one sandbox-runner container must be running"
    return found[0]


@pytest.fixture(scope="module")
def runner_env(runner: Any) -> dict[str, str]:
    return dict(item.split("=", 1) for item in runner.attrs["Config"]["Env"])


@pytest.fixture(scope="module")
def image(runner_env: dict[str, str]) -> str:
    return os.environ.get("SANDBOX_HOST_CHECK_IMAGE") or runner_env["SANDBOX_IMAGE"]


@pytest.fixture(scope="module")
def proxy(client: Any) -> tuple[str, str]:
    """(alias, IP) of the egress proxy on the sandbox network."""
    net = client.networks.get(SANDBOX_NET)
    members = net.attrs.get("Containers") or {}
    assert len(members) >= 1
    proxies = [m for m in members.values() if "sandbox-proxy" in m["Name"]]
    assert len(proxies) == 1, "exactly one proxy on the sandbox network"
    return "sandbox-proxy", proxies[0]["IPv4Address"].split("/")[0]


@pytest.fixture(scope="module")
def limits(image: str, runner_env: dict[str, str]) -> SandboxLimits:
    return SandboxLimits(
        image=image,
        runtime=runner_env.get("SANDBOX_RUNTIME", "runc"),
        required_runtime=runner_env.get("SANDBOX_REQUIRED_RUNTIME", ""),
        cgroup_parent=runner_env.get("SANDBOX_CGROUP_PARENT", ""),
        network=runner_env["SANDBOX_NETWORK"],
        cpus=float(runner_env["SANDBOX_CPUS"]),
        memory=runner_env["SANDBOX_MEMORY"],
        pids=int(runner_env["SANDBOX_PIDS"]),
        work_size=runner_env["SANDBOX_WORK_SIZE"],
        deps_size=runner_env["SANDBOX_DEPS_SIZE"],
        install_timeout=int(runner_env["SANDBOX_INSTALL_TIMEOUT"]),
        test_timeout=int(runner_env["SANDBOX_TEST_TIMEOUT"]),
        proxy=runner_env["SANDBOX_PROXY"],
    )


@contextlib.contextmanager
def started(client: Any, **options: Any) -> Iterator[Any]:
    container = client.containers.create(**options)
    try:
        container.start()
        yield container
    finally:
        container.remove(force=True)


def probe(container: Any, targets: list[tuple[str, int]]) -> dict[str, str]:
    code, out = container.exec_run([*PROBE_PYTHON, PROBE, json.dumps(targets)], user="10001")
    assert code == 0, out
    return json.loads(out.decode().strip().splitlines()[-1])  # type: ignore[no-any-return]


@pytest.fixture
def sandbox(client: Any, limits: SandboxLimits, proxy: tuple[str, str]) -> Iterator[Any]:
    """A container exactly as the executor starts one, on the sandbox network."""
    label = f"host-check-{uuid.uuid4().hex[:8]}"
    opts = container_options(limits, {"buildfix.job": label}, extra_hosts={proxy[0]: proxy[1]})
    with started(client, **opts) as container:
        yield container


def network_container(client: Any, image: str, network: str) -> Any:
    """A throwaway, locked-down container on one of the host's other bridges (runc)."""
    return started(
        client,
        image=image,
        command=["sleep", "infinity"],
        user="10001:10001",
        read_only=True,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges"],
        network=network,
        labels={"buildfix.sandbox": "1", "buildfix.job": "host-check"},
        mem_limit="256m",
        pids_limit=64,
        detach=True,
    )


# --- host configuration ------------------------------------------------------------------------


def test_runs_as_root_on_the_host() -> None:
    assert os.geteuid() == 0, "run make sandbox-host-check as root (sudo) on the sandbox host"


def test_gvisor_is_registered_and_runc_stays_default(client: Any) -> None:
    info = client.info()
    assert "runsc" in (info.get("Runtimes") or {})
    assert info.get("DefaultRuntime") == "runc"


def test_firewall_chains_are_in_place() -> None:
    docker_user = sh("iptables", "-w", "-S", "DOCKER-USER").splitlines()
    assert "-A DOCKER-USER -j BUILDFIX-FWD" in docker_user
    assert docker_user.index("-A DOCKER-USER -j BUILDFIX-FWD") == 1  # first rule (after -N)
    fwd = sh("iptables", "-w", "-S", "BUILDFIX-FWD")
    for net in ("169.254.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"):
        assert f"-d {net} -j DROP" in fwd
    assert "ACCEPT" not in fwd
    assert "-A INPUT -j BUILDFIX-IN" in sh("iptables", "-w", "-S", "INPUT")


@pytest.mark.parametrize(
    "unit",
    [
        "docker.service",
        "buildfix-sandbox-firewall.service",
        "buildfix-sandbox-sweep.timer",
        "buildfix-sandbox-runner.service",
    ],
)
def test_units_are_enabled_and_active(unit: str) -> None:
    assert sh("systemctl", "is-active", unit).strip() == "active"
    assert sh("systemctl", "is-enabled", unit).strip() == "enabled"


def test_the_slice_caps_cpu_and_memory() -> None:
    props = dict(
        line.split("=", 1)
        for line in sh(
            "systemctl", "show", SLICE, "-p", "MemoryMax", "-p", "CPUQuotaPerSecUSec"
        ).splitlines()
    )
    assert props["MemoryMax"] not in ("infinity", "")
    assert props["CPUQuotaPerSecUSec"] not in ("infinity", "")


def test_runner_secret_file_is_root_only() -> None:
    st = os.stat("/etc/buildfix/runner.env")
    assert st.st_uid == 0 and (st.st_mode & 0o077) == 0


# --- what runs on the host ---------------------------------------------------------------------


def test_only_the_runner_and_proxy_run_here(client: Any) -> None:
    for c in client.containers.list():
        labels = c.labels or {}
        service = labels.get("com.docker.compose.service")
        assert (
            service in ("sandbox-runner", "sandbox-proxy") or labels.get("buildfix.sandbox") == "1"
        ), f"unexpected container {c.name}"


def test_runner_env_holds_no_app_secrets(runner_env: dict[str, str]) -> None:
    assert forbidden_env(runner_env) == []
    assert runner_env.get("SANDBOX_REQUIRED_RUNTIME") == "runsc"
    assert runner_env.get("SANDBOX_CGROUP_PARENT") == SLICE
    assert runner_env.get("BUILDFIX_API_URL", "").startswith("https://")
    assert runner_env.get("BUILDFIX_RUNNER_ALLOW_HTTP", "") in ("", "0")


def test_only_the_runner_mounts_the_docker_socket(client: Any, runner: Any) -> None:
    for c in client.containers.list(all=True):
        sources = {m.get("Source", "") for m in c.attrs.get("Mounts") or []}
        has_sock = any(s.endswith("docker.sock") for s in sources)
        assert has_sock == (c.id == runner.id), c.name
    assert runner.attrs["HostConfig"]["ReadonlyRootfs"] is True
    assert runner.attrs["HostConfig"].get("Privileged") is False


def test_docker_never_restarts_the_runner_or_proxy_itself(client: Any) -> None:
    """systemd owns restarts, after the firewall (H1); Docker's own policy would bypass it."""
    for c in client.containers.list(all=True):
        service = (c.labels or {}).get("com.docker.compose.service")
        if service in ("sandbox-runner", "sandbox-proxy"):
            assert c.attrs["HostConfig"]["RestartPolicy"]["Name"] == "no", c.name


# --- containment from a sandbox container (runsc, slice, internal network) ---------------------


def test_sandbox_container_runs_under_gvisor_in_the_slice(client: Any, sandbox: Any) -> None:
    sandbox.reload()
    assert sandbox.attrs["HostConfig"]["Runtime"] == "runsc"
    assert sandbox.attrs["HostConfig"]["CgroupParent"] == SLICE
    code, out = sandbox.exec_run([*PROBE_PYTHON, "import os; print(os.uname().release)"])
    assert code == 0 and b"gvisor" in out, out


def test_sandbox_reaches_only_the_proxy(sandbox: Any, proxy: tuple[str, str]) -> None:
    blocked = [*ALWAYS_BLOCKED, *host_targets(), *vpc_targets(), INTERNET_CONTROL, ("1.1.1.1", 443)]
    results = probe(sandbox, [(proxy[1], 3128), *blocked])
    assert results[f"{proxy[1]}:3128"] == "open", "control: the proxy must be reachable"
    opened = [t for t, state in results.items() if state == "open" and t != f"{proxy[1]}:3128"]
    assert opened == []


@pytest.mark.parametrize(
    ("target", "allowed"),
    [
        ("pypi.org:443", True),
        ("files.pythonhosted.org:443", True),
        ("example.com:443", False),
        ("169.254.169.254:80", False),
        ("pypi.org:80", False),
    ],
)
def test_proxy_allows_only_pypi(
    sandbox: Any, proxy: tuple[str, str], target: str, allowed: bool
) -> None:
    code, out = sandbox.exec_run(
        [*PROBE_PYTHON, CONNECT_PROBE, proxy[1], "3128", target], user="10001"
    )
    status = out.decode(errors="replace").strip()
    if allowed:
        assert code == 0 and " 200" in status, status
    else:
        assert " 200" not in status, status


def test_sandbox_loses_all_network_after_disconnect(
    client: Any, sandbox: Any, proxy: tuple[str, str]
) -> None:
    client.networks.get(SANDBOX_NET).disconnect(sandbox, force=True)
    assert probe(sandbox, [(proxy[1], 3128), INTERNET_CONTROL]) == {
        f"{proxy[1]}:3128": "closed",
        f"{INTERNET_CONTROL[0]}:{INTERNET_CONTROL[1]}": "closed",
    }


# --- the host's other bridges: internet yes, metadata / host / VPC no ---------------------------


@pytest.mark.parametrize("network", [EGRESS_NET, "runner"])
def test_bridges_reach_the_internet_but_not_the_vpc(client: Any, image: str, network: str) -> None:
    if network == "runner":
        nets = [n.name for n in client.networks.list() if n.name.endswith("_runner")]
        assert len(nets) == 1, "the runner's compose network"
        network = nets[0]
    with network_container(client, image, network) as c:
        results = probe(c, [INTERNET_CONTROL, *ALWAYS_BLOCKED, *host_targets(), *vpc_targets()])
    control = f"{INTERNET_CONTROL[0]}:{INTERNET_CONTROL[1]}"
    assert results.pop(control) == "open", "control: HTTPS to the internet must work here"
    assert [t for t, state in results.items() if state == "open"] == []


def test_vpc_targets_were_given() -> None:
    assert vpc_targets(), (
        "set SANDBOX_HOST_CHECK_TARGETS to the RDS, ElastiCache and app-host addresses "
        "(host:port,...) so their isolation is actually tested"
    )


# --- a real job with the production limits -------------------------------------------------------


def test_a_job_runs_end_to_end_with_the_production_limits(
    client: Any, limits: SandboxLimits
) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, body in {
            "test_ok.py": b"def test_ok():\n    assert 1 + 1 == 2\n",
            "test_bad.py": b"def test_bad():\n    assert False\n",
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    job = SandboxJob(
        archive=buf.getvalue(),
        check=["pytest", "-q"],
        install=[["python", "-m", "venv", "--system-site-packages", "/deps/venv"]],
        label=f"host-check-{uuid.uuid4().hex[:8]}",
    )
    result = DockerExecutor(client=client, limits=limits).run(job)
    assert result.error == ""
    assert result.phase == "test" and result.install_ok
    failing = sorted(t["node_id"] for t in result.test_results or [] if t["outcome"] == "failed")
    assert failing == ["test_bad.py::test_bad"]
    assert client.containers.list(all=True, filters={"label": f"buildfix.job={job.label}"}) == []
