"""Runs a check inside a locked-down, throwaway Docker container (SPEC §3.6).

Only the sandbox worker imports this. Each run gets a fresh container:

- uid 10001, read-only root filesystem, all capabilities dropped, no-new-privileges, the
  default seccomp/AppArmor profiles, CPU / memory (no swap) / PID limits, an init process;
- size-capped tmpfs mounts for /work (the repo), /deps (the venv) and /tmp, which also act
  as the disk limit; no host mounts, no Docker socket, no devices;
- a minimal environment with no credentials;
- the network only while dependencies install; it is disconnected (and verified gone)
  before the check runs; every command runs under ``timeout`` and a watchdog kills the
  container if the overall deadline passes. The container is always removed.

This is not a complete security boundary for arbitrary untrusted code (see SPEC §3.6).
"""

import contextlib
import logging
import math
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

from apps.agent_service.redact import redact

from .commands import JUNIT_PATH, in_venv, is_allowed, with_reporting
from .install import is_allowed_install

logger = logging.getLogger(__name__)

SANDBOX_USER = "10001:10001"
MAX_OUTPUT_CHARS = 20_000
_TIMEOUT_EXIT_CODES = {124, 137}
_KILL_GRACE_SECONDS = 5
_JUNIT_ATTR = re.compile(r'\b(tests|failures|errors|skipped)="(\d+)"')

ENVIRONMENT = {
    "HOME": "/tmp",  # noqa: S108 - the container's private, size-capped tmpfs
    "PATH": "/deps/venv/bin:/usr/local/bin:/usr/bin:/bin",
    "PIP_NO_CACHE_DIR": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
}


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
        )


@dataclass
class SandboxJob:
    archive: bytes  # tar of the workspace, paths relative to the repo root
    check: list[str]
    install: list[list[str]]
    label: str


@dataclass
class SandboxResult:
    phase: str  # "setup" | "install" | "test"
    install_ok: bool = False
    exit_code: int | None = None
    timed_out: bool = False
    output: str = ""
    junit: dict[str, int] | None = None
    duration_ms: int = 0
    error: str = ""
    install_commands: list[list[str]] = field(default_factory=list)


def container_options(limits: SandboxLimits, labels: dict[str, str]) -> dict[str, Any]:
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
    return options


def _timed_out(code: int, elapsed: float, timeout: int) -> bool:
    return code == 124 or (code in _TIMEOUT_EXIT_CODES and elapsed >= timeout)


def _tail(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = redact(text)
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    newline = cut.find("\n")
    return "… [output truncated]\n" + (cut[newline + 1 :] if newline >= 0 else cut)


def _parse_junit(raw: bytes) -> dict[str, int] | None:
    text = raw[:1_000_000].decode("utf-8", errors="replace")
    match = re.search(r"<testsuite\b[^>]*>", text)
    if not match:
        return None
    attrs = dict(_JUNIT_ATTR.findall(match.group(0)))
    if "tests" not in attrs:
        return None
    return {key: int(attrs.get(key, "0")) for key in ("tests", "failures", "errors", "skipped")}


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

        output: list[str] = []
        container = None
        watchdog: threading.Timer | None = None
        try:
            self._ensure_network()
            container = self.client.containers.create(
                **container_options(self.limits, {"buildfix.job": job.label})
            )
            deadline = self.limits.install_timeout + self.limits.test_timeout + 60
            watchdog = threading.Timer(deadline, self._kill, args=(container,))
            watchdog.daemon = True
            watchdog.start()
            container.start()
            self._upload(container, job.archive)

            result.phase = "install"
            budget_end = time.monotonic() + self.limits.install_timeout
            for command in job.install:
                remaining = max(1, math.ceil(budget_end - time.monotonic()))
                began = time.monotonic()
                code, text = self._exec(container, command, remaining)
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

            result.phase = "test"
            command = in_venv(job.check)
            check = with_reporting(command)
            began = time.monotonic()
            code, text = self._exec(container, check, self.limits.test_timeout)
            output.append(f"$ {' '.join(command)}\n{text}")
            result.exit_code = code
            result.timed_out = _timed_out(code, time.monotonic() - began, self.limits.test_timeout)
            if code == 137 and not result.timed_out:
                output.append("[process was killed: likely the memory limit]")
            if result.timed_out:
                output.append(f"[check timed out after {self.limits.test_timeout}s]")
            result.junit = self._junit(container)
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

    def _ensure_network(self) -> None:
        name = self.limits.network
        # Docker's name filter matches partial names, so compare exactly.
        if not any(net.name == name for net in self.client.networks.list(names=[name])):
            self.client.networks.create(name, driver="bridge", labels={"buildfix.sandbox": "1"})

    def _exec(self, container: Any, argv: list[str], timeout: int) -> tuple[int, str]:
        """Run one command under ``timeout``. Exit 124 = timed out; 137 is a kill (timeout's
        -k, or the OOM killer); callers decide which using the elapsed time."""
        wrapped = ["timeout", "-k", str(_KILL_GRACE_SECONDS), str(timeout), *argv]
        exec_id = self.client.api.exec_create(
            container.id, wrapped, user=SANDBOX_USER, workdir="/work", environment=ENVIRONMENT
        )["Id"]
        buffer = bytearray()
        for chunk in self.client.api.exec_start(exec_id, stream=True):
            buffer.extend(chunk)
            if len(buffer) > MAX_OUTPUT_CHARS * 4:
                del buffer[: len(buffer) - MAX_OUTPUT_CHARS * 4]
        code = self.client.api.exec_inspect(exec_id).get("ExitCode")
        return (int(code) if code is not None else -1), buffer.decode("utf-8", errors="replace")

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

    def _junit(self, container: Any) -> dict[str, int] | None:
        """Read the pytest junit report with a bounded ``head`` (files on a tmpfs mount are not
        visible to Docker's archive API)."""
        try:
            code, text = self._exec(container, ["head", "-c", "1000000", JUNIT_PATH], 15)
        except Exception:  # noqa: BLE001 - no report (not pytest, crashed, ...) is fine
            return None
        return _parse_junit(text.encode()) if code == 0 else None

    @staticmethod
    def _kill(container: Any) -> None:
        with contextlib.suppress(Exception):  # already gone is fine
            container.kill()
