"""Runs a check inside a locked-down, throwaway Docker container (SPEC §3.6).

Only the sandbox worker imports this. Each run gets a fresh container:

- uid 10001, read-only root filesystem, all capabilities dropped, no-new-privileges, the
  default seccomp/AppArmor profiles, CPU / memory (no swap) / PID limits, an init process;
- size-capped tmpfs mounts for /work (the repo), /deps (the venv) and /tmp, which also act
  as the disk limit; no host mounts, no Docker socket, no devices;
- a minimal environment with no credentials;
- while dependencies install, only an ``internal`` Docker network whose one way out is the
  egress proxy (HTTPS CONNECT to PyPI only, see sandbox-images/egress-proxy). The network has
  no route to the host, other networks, instance metadata or the internet; the executor
  refuses to run if it isn't internal, and refuses to install if the proxy can't be reached
  (fail closed). The network is disconnected (and verified gone) before the check runs;
- every command runs under ``timeout`` and a watchdog kills the container if the overall
  deadline passes. The container is always removed;
- if a runtime is required (``SANDBOX_REQUIRED_RUNTIME``, e.g. gVisor's ``runsc``), the run
  is refused unless that runtime is configured and registered with Docker.

This is not a complete security boundary for arbitrary untrusted code (see SPEC §3.6).
"""

import contextlib
import ipaddress
import logging
import math
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from django.conf import settings

from apps.agent_service.redact import redact

from .commands import (
    JUNIT_PATH,
    RERUN_JUNIT_PATH,
    in_venv,
    is_allowed,
    is_allowed_rerun,
    is_pytest,
    rerun_command,
    safe_node_id,
    with_reporting,
)
from .env_policy import EnvRejected, WorkdirRejected, check_env, check_workdir
from .install import is_allowed_install
from .junit import MAX_REPORT_BYTES, Report, ReportStatus, parse_report

logger = logging.getLogger(__name__)

SANDBOX_USER = "10001:10001"
MAX_OUTPUT_CHARS = 20_000
_TIMEOUT_EXIT_CODES = {124, 137}
_KILL_GRACE_SECONDS = 5
MAX_RERUN_TESTS = 10
MAX_RERUN_SECONDS = 300
_BAD_OUTCOMES = ("failed", "error")

ENVIRONMENT = {
    "HOME": "/tmp",  # noqa: S108 - the container's private, size-capped tmpfs
    "PATH": "/deps/venv/bin:/usr/local/bin:/usr/bin:/bin",
    "PIP_NO_CACHE_DIR": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    # Empty on purpose: nothing (CI env included) can add pytest flags or plugins this way.
    "PYTEST_ADDOPTS": "",
    "PYTEST_PLUGINS": "",
}


class SandboxUnavailable(Exception):
    """A required security control is missing: the run is refused (fail closed)."""


# A plain systemd slice name ("buildfix-sandbox.slice"): no paths, no leading dash.
_SLICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,120}\.slice")


@dataclass(frozen=True)
class SandboxLimits:
    image: str
    runtime: str
    network: str
    cpus: float
    memory: str
    pids: int
    work_size: str
    deps_size: str
    install_timeout: int
    test_timeout: int
    proxy: str = ""  # host:port of the egress proxy on the sandbox network
    required_runtime: str = ""  # refuse to run unless the runtime is exactly this
    # Sandbox host (Phase 6.3 S7): run containers under this systemd slice, whose CPUQuota and
    # MemoryMax cap all runs together so the runner, proxy and dockerd keep headroom.
    cgroup_parent: str = ""

    @classmethod
    def from_settings(cls) -> "SandboxLimits":
        return cls(
            image=settings.SANDBOX_IMAGE,
            runtime=settings.SANDBOX_RUNTIME,
            network=settings.SANDBOX_NETWORK,
            cpus=float(settings.SANDBOX_CPUS),
            memory=settings.SANDBOX_MEMORY,
            pids=int(settings.SANDBOX_PIDS),
            work_size=settings.SANDBOX_WORK_SIZE,
            deps_size=settings.SANDBOX_DEPS_SIZE,
            install_timeout=int(settings.SANDBOX_INSTALL_TIMEOUT),
            test_timeout=int(settings.SANDBOX_TEST_TIMEOUT),
            proxy=str(settings.SANDBOX_PROXY),
            required_runtime=str(settings.SANDBOX_REQUIRED_RUNTIME),
            cgroup_parent=str(getattr(settings, "SANDBOX_CGROUP_PARENT", "")),
        )


@dataclass
class SandboxJob:
    archive: bytes  # tar of the workspace, paths relative to the repo root
    check: list[str]
    install: list[list[str]]
    label: str
    # Patched runs only: node IDs that already failed in the baseline. Any other failing test
    # is re-run once on its own to tell a regression from a flaky test. None = no re-run.
    known_failures: list[str] | None = None
    # Plain `env:` values from the failing workflow (ci_env.py). Test step only, re-checked
    # here, and the sandbox's own ENVIRONMENT always wins.
    env: dict[str, str] = field(default_factory=dict)
    # The failing step's working-directory, relative to /work ("" = /work). Only the check
    # runs there; install and the re-run (pytest names tests from the rootdir) stay at /work.
    workdir: str = ""


@dataclass
class SandboxResult:
    phase: str  # "setup" | "install" | "test"
    install_ok: bool = False
    exit_code: int | None = None
    timed_out: bool = False
    output: str = ""
    junit: dict[str, int] | None = None
    report_status: str = ""  # pytest checks only: a junit.ReportStatus value
    test_results: list[dict[str, Any]] | None = None  # None = no usable per-test results
    rerun: dict[str, Any] | None = None
    duration_ms: int = 0
    error: str = ""
    install_commands: list[list[str]] = field(default_factory=list)
    # BuildFix's control test (audit_2 H1): "skipped" (xfailed) in an honest pytest run; "" when
    # it didn't run or the report was unusable.
    canary: str = ""


def canary_outcome(outcomes: list[str]) -> str:
    """One outcome for the control test: "skipped" only if every copy was (pytest-xdist runs
    one per worker); otherwise the first other outcome; "" if it didn't run."""
    if not outcomes:
        return ""
    return next((o for o in outcomes if o != "skipped"), "skipped")


def container_options(
    limits: SandboxLimits,
    labels: dict[str, str],
    *,
    extra_hosts: dict[str, str] | None = None,
) -> dict[str, Any]:
    tmpfs_exec = "rw,exec,nosuid,nodev,uid=10001,gid=10001,mode=0755"
    options: dict[str, Any] = {
        "image": limits.image,
        "command": ["sleep", "infinity"],
        "user": SANDBOX_USER,
        "working_dir": "/work",
        "read_only": True,
        "privileged": False,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "mem_limit": limits.memory,
        "memswap_limit": limits.memory,
        "nano_cpus": int(limits.cpus * 1_000_000_000),
        "pids_limit": limits.pids,
        "init": True,
        "ipc_mode": "private",
        "tmpfs": {
            "/work": f"{tmpfs_exec},size={limits.work_size}",
            "/deps": f"{tmpfs_exec},size={limits.deps_size}",
            "/tmp": "rw,noexec,nosuid,nodev,size=512m,mode=1777",  # noqa: S108 - container tmpfs
        },
        "environment": dict(ENVIRONMENT),
        "network": limits.network,
        "labels": {"buildfix.sandbox": "1", **labels},
        "detach": True,
    }
    if limits.runtime and limits.runtime != "runc":
        options["runtime"] = limits.runtime
    if limits.cgroup_parent:
        if not _SLICE.fullmatch(limits.cgroup_parent):
            raise SandboxUnavailable(
                "cgroup parent must be a systemd slice name (SANDBOX_CGROUP_PARENT)"
            )
        options["cgroup_parent"] = limits.cgroup_parent
    if extra_hosts:
        # The proxy's address on the sandbox network, pinned in /etc/hosts: Docker's embedded
        # DNS (127.0.0.11) isn't reachable under gVisor, and this needs no DNS at all.
        options["extra_hosts"] = dict(extra_hosts)
    return options


_PROXY = re.compile(r"^(?P<host>[A-Za-z0-9][A-Za-z0-9.-]{0,252}):(?P<port>[0-9]{1,5})$")
# In-container probes run with the image's own interpreter, isolated (-I) and without site
# (-S): nothing the repository installed into the venv (.pth files, sitecustomize) loads.
PROBE_PYTHON = ["/usr/local/bin/python", "-I", "-S", "-c"]
# Before installing: can the egress proxy be reached at all?
_PROXY_PROBE = (
    "import socket,sys\n"
    "socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5).close()\n"
)
# After the disconnect (F3): the proxy, the network's only other member, must be unreachable.
# Only the exact marker with exit 0 counts as proof; anything else refuses the check. Under
# gVisor the interface stays visible after a disconnect, so Docker's view alone isn't proof.
OFFLINE_MARKER = "BUILDFIX-OFFLINE"
_OFFLINE_PROBE = (
    "import socket,sys\n"
    "try:\n"
    "    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3).close()\n"
    "except OSError:\n"
    f"    print('{OFFLINE_MARKER}')\n"
    "    sys.exit(0)\n"
    "print('BUILDFIX-STILL-ONLINE')\n"
    "sys.exit(3)\n"
)
GATEWAY_MODES = (
    "com.docker.network.bridge.gateway_mode_ipv4",
    "com.docker.network.bridge.gateway_mode_ipv6",
)


@dataclass(frozen=True)
class ProxyAddress:
    host: str  # the name pip uses (SANDBOX_PROXY), pinned in the runner's /etc/hosts
    ip: str  # its address on the sandbox network
    port: int


def install_environment(proxy: str) -> dict[str, str]:
    """The install step's environment: everything goes through the egress proxy."""
    url = f"http://{proxy}"
    return {
        **ENVIRONMENT,
        "HTTPS_PROXY": url,
        "HTTP_PROXY": url,
        "https_proxy": url,
        "http_proxy": url,
        "NO_PROXY": "",
        "PIP_INDEX_URL": "https://pypi.org/simple",
    }


def _uses_network(install: list[list[str]]) -> bool:
    return any("pip" in PurePosixPath(cmd[0]).name for cmd in install if cmd)


def _timed_out(code: int, elapsed: float, timeout: int) -> bool:
    return code == 124 or (code in _TIMEOUT_EXIT_CODES and elapsed >= timeout)


def _tail(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = redact(text)
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    newline = cut.find("\n")
    return "… [output truncated]\n" + (cut[newline + 1 :] if newline >= 0 else cut)


class DockerExecutor:
    def __init__(self, client: Any = None, limits: SandboxLimits | None = None) -> None:
        if client is None:
            import docker

            client = docker.from_env()
        self.client = client
        self.limits = limits or SandboxLimits.from_settings()

    def run(self, job: SandboxJob) -> SandboxResult:
        started = time.monotonic()
        result = SandboxResult(phase="setup", install_commands=job.install)
        if not is_allowed(job.check):
            result.error = f"check command not allowed: {job.check!r}"
            return result
        if not all(is_allowed_install(cmd) for cmd in job.install):
            result.error = "install command not allowed"
            return result
        try:
            test_env = {**check_env(job.env), **ENVIRONMENT}
        except EnvRejected as exc:
            result.error = f"CI environment not allowed: {exc}"
            return result
        try:
            check_dir = "/".join(p for p in ("/work", check_workdir(job.workdir)) if p)
        except WorkdirRejected as exc:
            result.error = f"check working directory not allowed: {exc}"
            return result

        output: list[str] = []
        container = None
        watchdog: threading.Timer | None = None
        try:
            try:
                proxy = self.preflight()
            except SandboxUnavailable as exc:
                result.error = f"sandbox unavailable: {exc}"
                return result
            container = self.client.containers.create(
                **container_options(
                    self.limits,
                    {"buildfix.job": job.label},
                    extra_hosts={proxy.host: proxy.ip},
                )
            )
            deadline = (
                self.limits.install_timeout + self.limits.test_timeout + self._rerun_timeout() + 90
            )
            watchdog = threading.Timer(deadline, self._kill, args=(container,))
            watchdog.daemon = True
            watchdog.start()
            container.start()
            self._upload(container, job.archive)

            if _uses_network(job.install) and not self._proxy_reachable(container, proxy):
                result.error = (
                    "sandbox unavailable: the egress proxy can't be reached from the sandbox "
                    "network; refusing to install"
                )
                return result

            result.phase = "install"
            env = install_environment(self.limits.proxy)
            budget_end = time.monotonic() + self.limits.install_timeout
            for command in job.install:
                remaining = max(1, math.ceil(budget_end - time.monotonic()))
                began = time.monotonic()
                code, text = self._exec(container, command, remaining, env=env)
                output.append(f"$ {' '.join(command)}\n{text}")
                if code != 0:
                    result.exit_code = code
                    result.timed_out = _timed_out(code, time.monotonic() - began, remaining)
                    if result.timed_out:
                        output.append(f"[install timed out after {self.limits.install_timeout}s]")
                    return result
            result.install_ok = True

            self.client.networks.get(self.limits.network).disconnect(container, force=True)
            container.reload()
            if container.attrs.get("NetworkSettings", {}).get("Networks"):
                result.phase = "setup"
                result.error = "network was still attached after disconnect; not running the check"
                return result
            if not self._proven_offline(container, proxy):
                result.phase = "setup"
                result.error = (
                    "the sandbox network is still reachable from inside the container after "
                    "the disconnect (or that couldn't be proven); not running the check"
                )
                return result

            result.phase = "test"
            command = in_venv(job.check)
            check = with_reporting(command)
            began = time.monotonic()
            code, text = self._exec(
                container, check, self.limits.test_timeout, env=test_env, workdir=check_dir
            )
            output.append(f"$ {' '.join(command)}\n{text}")
            result.exit_code = code
            result.timed_out = _timed_out(code, time.monotonic() - began, self.limits.test_timeout)
            if code == 137 and not result.timed_out:
                output.append("[process was killed: likely the memory limit]")
            if result.timed_out:
                output.append(f"[check timed out after {self.limits.test_timeout}s]")
            if is_pytest(command):
                report = self._report(container, JUNIT_PATH)
                result.junit = report.summary
                result.report_status = report.status
                result.test_results = report.tests if report.status == ReportStatus.OK else None
                result.canary = canary_outcome(report.canary)
                if job.known_failures is not None and not result.timed_out and code in (0, 1):
                    result.rerun = self._rerun_new_failures(
                        container,
                        result.test_results,
                        job.known_failures,
                        output,
                        job.check,
                        env=test_env,
                    )
            return result
        except Exception as exc:
            logger.exception("sandbox run %s failed", job.label)
            result.phase = "setup"
            result.error = redact(f"{type(exc).__name__}: {exc}")[:500]
            return result
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if container is not None:
                try:
                    container.remove(force=True)
                except Exception:  # noqa: BLE001
                    logger.warning("could not remove sandbox container for %s", job.label)
            result.output = _tail("\n".join(output))
            result.duration_ms = int((time.monotonic() - started) * 1000)

    # -- helpers ----------------------------------------------------------------------------

    def preflight(self) -> ProxyAddress:
        """Refuse to run unless the required runtime, the internal network with an isolated
        gateway, and exactly one egress proxy on it are all in place. Returns the proxy's
        address. Nothing is created here: a missing network is an error, never something to
        improvise (an ordinary bridge network would have internet and host access)."""
        limits = self.limits
        if limits.cgroup_parent and not _SLICE.fullmatch(limits.cgroup_parent):
            raise SandboxUnavailable("cgroup parent must be a systemd slice name")
        if limits.required_runtime:
            if limits.runtime != limits.required_runtime:
                raise SandboxUnavailable(
                    f"runtime {limits.runtime or 'runc'!r} configured, "
                    f"{limits.required_runtime!r} required"
                )
            runtimes = (self.client.info() or {}).get("Runtimes") or {}
            if limits.required_runtime not in runtimes:
                raise SandboxUnavailable(
                    f"Docker has no {limits.required_runtime!r} runtime registered"
                )
        name = limits.network
        # Docker's name filter matches partial names, so compare exactly.
        matches = [n for n in self.client.networks.list(names=[name]) if n.name == name]
        if not matches:
            raise SandboxUnavailable(f"sandbox network {name!r} does not exist")
        # The list endpoint omits containers: inspect the exact network.
        network = self.client.networks.get(getattr(matches[0], "id", name))
        attrs = getattr(network, "attrs", None) or {}
        if attrs.get("Internal") is not True:
            raise SandboxUnavailable(f"sandbox network {name!r} is not an internal network")
        options = attrs.get("Options") or {}
        modes = GATEWAY_MODES if attrs.get("EnableIPv6") else GATEWAY_MODES[:1]
        if any(options.get(mode) != "isolated" for mode in modes):
            # F1: otherwise the host has an address on this network, and any service
            # listening on the host is reachable from the install phase.
            raise SandboxUnavailable(
                f"sandbox network {name!r} must have an isolated gateway "
                "(com.docker.network.bridge.gateway_mode_ipv4/ipv6=isolated)"
            )
        match = _PROXY.match(limits.proxy or "")
        if match is None:
            raise SandboxUnavailable("no valid egress proxy (SANDBOX_PROXY host:port) is set")
        return ProxyAddress(
            match["host"], self._proxy_ip(attrs, name, match["host"]), int(match["port"])
        )

    def _proxy_ip(self, attrs: dict[str, Any], network: str, host: str) -> str:
        """The address of the one container on the sandbox network known as ``host`` (its
        name or a network alias), inside the network's subnet. Anything else: refuse."""
        found: list[str] = []
        for container_id in attrs.get("Containers") or {}:
            try:
                peer = self.client.containers.get(container_id)
            except Exception:  # noqa: BLE001 - gone in the meantime
                logger.info("sandbox network member %s disappeared during preflight", container_id)
                continue
            entry = ((peer.attrs.get("NetworkSettings") or {}).get("Networks") or {}).get(network)
            if not entry:
                continue
            names = {str(peer.name).lstrip("/"), *(entry.get("Aliases") or [])}
            names |= set(entry.get("DNSNames") or [])
            if host in names:
                found.append(str(entry.get("IPAddress") or ""))
        if len(found) != 1:
            raise SandboxUnavailable(
                f"egress proxy {host!r}: expected exactly one container with that name on the "
                f"sandbox network, found {len(found)}"
            )
        subnets = [
            ipaddress.ip_network(c["Subnet"], strict=False)
            for c in ((attrs.get("IPAM") or {}).get("Config") or [])
            if c.get("Subnet")
        ]
        try:
            ip = ipaddress.ip_address(found[0])
        except ValueError as exc:
            raise SandboxUnavailable(f"egress proxy {host!r} has no valid address") from exc
        if not any(ip in subnet for subnet in subnets):
            raise SandboxUnavailable(
                f"egress proxy {host!r} address is outside the sandbox network"
            )
        return str(ip)

    def _proxy_reachable(self, container: Any, proxy: ProxyAddress) -> bool:
        # By name: also proves the /etc/hosts entry pip will rely on.
        argv = [*PROBE_PYTHON, _PROXY_PROBE, proxy.host, str(proxy.port)]
        code, _ = self._exec(container, argv, 15)
        return code == 0

    def _proven_offline(self, container: Any, proxy: ProxyAddress) -> bool:
        argv = [*PROBE_PYTHON, _OFFLINE_PROBE, proxy.ip, str(proxy.port)]
        try:
            code, text = self._exec(container, argv, 15)
        except Exception:  # noqa: BLE001 - no proof, no check
            return False
        return code == 0 and text.strip().splitlines()[-1:] == [OFFLINE_MARKER]

    def _exec(
        self,
        container: Any,
        argv: list[str],
        timeout: int,
        env: dict[str, str] | None = None,
        workdir: str = "/work",
    ) -> tuple[int, str]:
        """Run one command under ``timeout``. Exit 124 = timed out; 137 is a kill (timeout's
        -k, or the OOM killer); callers decide which using the elapsed time."""
        wrapped = ["timeout", "-k", str(_KILL_GRACE_SECONDS), str(timeout), *argv]
        exec_id = self.client.api.exec_create(
            container.id,
            wrapped,
            user=SANDBOX_USER,
            workdir=workdir,
            environment=env if env is not None else ENVIRONMENT,
        )["Id"]
        buffer = bytearray()
        for chunk in self.client.api.exec_start(exec_id, stream=True):
            buffer.extend(chunk)
            if len(buffer) > MAX_OUTPUT_CHARS * 4:
                del buffer[: len(buffer) - MAX_OUTPUT_CHARS * 4]
        code = self.client.api.exec_inspect(exec_id).get("ExitCode")
        return (int(code) if code is not None else -1), buffer.decode("utf-8", errors="replace")

    def _exec_head(
        self, container: Any, argv: list[str], timeout: int, limit: int
    ) -> tuple[int, bytes]:
        """Like ``_exec`` but keeps the first ``limit`` bytes, for reading report files."""
        wrapped = ["timeout", "-k", str(_KILL_GRACE_SECONDS), str(timeout), *argv]
        exec_id = self.client.api.exec_create(
            container.id, wrapped, user=SANDBOX_USER, workdir="/work", environment=ENVIRONMENT
        )["Id"]
        buffer = bytearray()
        for chunk in self.client.api.exec_start(exec_id, stream=True):
            if len(buffer) < limit:
                buffer.extend(chunk[: limit - len(buffer)])
        code = self.client.api.exec_inspect(exec_id).get("ExitCode")
        return (int(code) if code is not None else -1), bytes(buffer)

    def _upload(self, container: Any, archive: bytes) -> None:
        """Stream the workspace tar into /work via ``tar -x`` (Docker refuses put_archive on a
        read-only root filesystem, even into a tmpfs)."""
        exec_id = self.client.api.exec_create(
            container.id,
            ["tar", "-x", "--no-same-owner", "--no-same-permissions", "-C", "/work", "-f", "-"],
            stdin=True,
            user=SANDBOX_USER,
            workdir="/work",
            environment=ENVIRONMENT,
        )["Id"]
        sock = self.client.api.exec_start(exec_id, socket=True)
        raw = getattr(sock, "_sock", sock)
        try:
            raw.sendall(archive)
            raw.shutdown(socket.SHUT_WR)
            while raw.recv(65536):
                pass
        finally:
            raw.close()
        for _ in range(100):
            info = self.client.api.exec_inspect(exec_id)
            if not info.get("Running"):
                break
            time.sleep(0.05)
        if info.get("ExitCode") != 0:
            raise RuntimeError(
                f"could not copy the workspace into the sandbox (exit {info.get('ExitCode')})"
            )

    def _report(self, container: Any, path: str) -> Report:
        """Read a JUnit report with a bounded ``head`` (files on a tmpfs mount are not visible
        to Docker's archive API). One byte past the limit tells us it was cut short."""
        argv = ["head", "-c", str(MAX_REPORT_BYTES + 1), path]
        try:
            code, raw = self._exec_head(container, argv, 30, MAX_REPORT_BYTES + 1)
        except Exception:  # noqa: BLE001 - treated as no report
            return parse_report(None)
        if code != 0:
            return parse_report(None)
        return parse_report(raw, truncated=len(raw) > MAX_REPORT_BYTES)

    def _rerun_timeout(self) -> int:
        return min(self.limits.test_timeout, MAX_RERUN_SECONDS)

    def _rerun_new_failures(
        self,
        container: Any,
        tests: list[dict[str, Any]] | None,
        known_failures: list[str],
        output: list[str],
        check: list[str],
        env: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Re-run, once and on their own, the failing tests that didn't fail in the baseline,
        and (field test S8) baseline failures that now pass, so a flaky test that passed once
        by luck can't count as fixed. New failures come first; fixed tests fill the rest of the
        MAX_RERUN_TESTS budget.

        Same container, same patched files and installed dependencies, still offline.
        """
        if tests is None:
            return None
        known = set(known_failures)
        new = [
            t["node_id"]
            for t in tests
            if t["outcome"] in _BAD_OUTCOMES and t["node_id"] and t["node_id"] not in known
        ]
        fixed = [
            t["node_id"]
            for t in tests
            if t["outcome"] == "passed" and t["node_id"] and t["node_id"] in known
        ]
        if not new and not fixed:
            return None
        if len(new) > MAX_RERUN_TESTS:
            return {
                "tests": new[:MAX_RERUN_TESTS],
                "status": "skipped",
                "detail": f"{len(new)} new failures; only up to {MAX_RERUN_TESTS} are re-run",
                "results": None,
            }
        new = new + fixed[: MAX_RERUN_TESTS - len(new)]
        if not all(safe_node_id(n) for n in new):
            return {"tests": [], "status": "skipped", "detail": "unsafe test IDs", "results": None}
        argv = rerun_command(new, check=check)
        if not is_allowed_rerun(argv):  # second check, as for the main command
            return {
                "tests": [],
                "status": "skipped",
                "detail": "re-run not allowed",
                "results": None,
            }
        timeout = self._rerun_timeout()
        began = time.monotonic()
        code, text = self._exec(container, argv, timeout, env=env)
        output.append(
            f"$ {' '.join(argv)}  # isolated re-run of new failures and fixed tests\n{text}"
        )
        timed_out = _timed_out(code, time.monotonic() - began, timeout)
        report = parse_report(None) if timed_out else self._report(container, RERUN_JUNIT_PATH)
        return {
            "tests": new,
            "status": report.status,
            "exit_code": code,
            "timed_out": timed_out,
            "results": report.tests if report.status == ReportStatus.OK else None,
        }

    @staticmethod
    def _kill(container: Any) -> None:
        with contextlib.suppress(Exception):  # already gone is fine
            container.kill()
