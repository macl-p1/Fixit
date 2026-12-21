"""Phase 6.3 S7: the sandbox host bootstrap (infra/host/sandbox) and its compose file.

Everything here runs locally without root: setup.sh renders its files into a temp directory
(--render-only), the firewall prints its iptables commands (--print), and the runner start
script validates its config (--check). What these files do on a real host is proven by the
containment suite (`make sandbox-host-check`, tests/sandbox_host) on that host.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from sandbox_runner.config import forbidden_env

ROOT = Path(__file__).resolve().parents[2]
HOST = ROOT / "infra" / "host" / "sandbox"
FILES = HOST / "files"
SETUP = HOST / "setup.sh"
FIREWALL = FILES / "buildfix-sandbox-firewall"
RUNNER_UP = FILES / "buildfix-sandbox-runner-up"
SWEEP = FILES / "buildfix-sandbox-sweep"
COMPOSE = ROOT / "infra" / "docker-compose.sandbox.yml"
DEV_COMPOSE = ROOT / "infra" / "docker-compose.yml"
EXAMPLE = HOST / "sandbox-host.env.example"

DIGEST = "sha256:" + "a" * 64
REGISTRY = "123456789012.dkr.ecr.eu-west-1.amazonaws.com"
GOOD_CONFIG = {
    "VPC_CIDR": "10.20.0.0/16",
    "DNS_SERVERS": "10.20.0.2,169.254.169.253",
    "SLICE_CPU_QUOTA": "100%",
    "SLICE_MEMORY_MAX": "6656M",
    "AWS_REGION": "eu-west-1",
    "RUNNER_KEY_PARAMETER": "/buildfix/prod/sandbox/runner-key",
    "API_URL": "https://buildfix.example.com",
    "ARCHIVE_ORIGINS": "https://bucket.s3.eu-west-1.amazonaws.com",
    "LOG_GROUP": "/buildfix/sandbox-host",
    "ECR_REGISTRY": REGISTRY,
    "RUNNER_IMAGE": f"{REGISTRY}/buildfix-backend@{DIGEST}",
    "PROXY_IMAGE": f"{REGISTRY}/buildfix-egress-proxy@{DIGEST}",
    "SANDBOX_IMAGE": f"{REGISTRY}/buildfix-sandbox@{DIGEST}",
    "RUNNER_CONCURRENCY": "1",
}

# Every managed file setup.sh installs, with its mode.
MANAGED = {
    "etc/docker/daemon.json": "644",
    "etc/systemd/system/buildfix-sandbox.slice": "644",
    "etc/buildfix/firewall.env": "644",
    "etc/buildfix/sandbox-host.env": "644",
    "usr/local/sbin/buildfix-sandbox-firewall": "755",
    "etc/systemd/system/buildfix-sandbox-firewall.service": "644",
    "usr/local/sbin/buildfix-sandbox-sweep": "755",
    "etc/systemd/system/buildfix-sandbox-sweep.service": "644",
    "etc/systemd/system/buildfix-sandbox-sweep.timer": "644",
    "usr/local/sbin/buildfix-sandbox-runner-up": "755",
    "etc/systemd/system/buildfix-sandbox-runner.service": "644",
    "opt/buildfix/docker-compose.sandbox.yml": "644",
    "etc/apt/apt.conf.d/20auto-upgrades": "644",
    "etc/buildfix/cloudwatch-agent.json": "644",
}


def write_config(path: Path, **overrides: str) -> Path:
    values = {**GOOD_CONFIG, **overrides}
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return path


def run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", *map(str, args)], capture_output=True, text=True, timeout=60, check=False
    )


def render(tmp_path: Path, **overrides: str) -> tuple[Path, subprocess.CompletedProcess[str]]:
    out = tmp_path / "root"
    out.mkdir(exist_ok=True)
    config = write_config(tmp_path / "sandbox-host.env", **overrides)
    return out, run(SETUP, "--render-only", out, "--config", config)


# --- setup.sh ------------------------------------------------------------------------------------


def test_render_writes_every_managed_file_with_its_mode(tmp_path: Path) -> None:
    out, proc = render(tmp_path)
    assert proc.returncode == 0, proc.stderr
    written = {
        str(p.relative_to(out)): oct(p.stat().st_mode & 0o777)[2:]
        for p in out.rglob("*")
        if p.is_file()
    }
    assert written == MANAGED
    assert f"{len(MANAGED)} change(s)" in proc.stdout


def test_a_second_run_changes_nothing(tmp_path: Path) -> None:
    out, first = render(tmp_path)
    assert first.returncode == 0, first.stderr
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    _, second = render(tmp_path)
    assert second.returncode == 0, second.stderr
    assert "0 change(s)" in second.stdout
    assert "updated" not in second.stdout
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before


def test_a_changed_value_updates_only_the_files_that_depend_on_it(tmp_path: Path) -> None:
    render(tmp_path)
    _, proc = render(tmp_path, VPC_CIDR="10.30.0.0/16")
    assert proc.returncode == 0, proc.stderr
    updated = sorted(re.findall(r"updated (\S+)", proc.stdout))
    assert updated == ["/etc/buildfix/firewall.env", "/etc/buildfix/sandbox-host.env"]


def test_a_mode_change_is_repaired(tmp_path: Path) -> None:
    out, _ = render(tmp_path)
    (out / "usr/local/sbin/buildfix-sandbox-firewall").chmod(0o777)
    _, proc = render(tmp_path)
    assert "updated /usr/local/sbin/buildfix-sandbox-firewall" in proc.stdout
    assert (out / "usr/local/sbin/buildfix-sandbox-firewall").stat().st_mode & 0o777 == 0o755


def test_daemon_json_registers_runsc_and_keeps_runc_default(tmp_path: Path) -> None:
    out, _ = render(tmp_path)
    daemon = json.loads((out / "etc/docker/daemon.json").read_text())
    assert daemon["runtimes"] == {
        "runsc": {
            "path": "/usr/local/lib/gvisor/runsc",
            "runtimeArgs": ["--platform=systrap"],
        }
    }
    assert daemon["default-runtime"] == "runc"
    assert daemon["iptables"] is True  # the DOCKER-USER chain the firewall needs
    assert daemon["no-new-privileges"] is True
    assert daemon["userland-proxy"] is False
    assert daemon["icc"] is False


def test_slice_caps_cpu_memory_swap_and_tasks(tmp_path: Path) -> None:
    out, _ = render(tmp_path)
    text = (out / "etc/systemd/system/buildfix-sandbox.slice").read_text()
    assert "CPUQuota=100%" in text
    assert "MemoryMax=6656M" in text
    assert "MemorySwapMax=0" in text
    assert "TasksMax=" in text
    assert "@" not in text.split("[Slice]")[1]  # every placeholder rendered


def test_slice_values_are_computed_when_left_empty(tmp_path: Path) -> None:
    out, proc = render(tmp_path, SLICE_CPU_QUOTA="", SLICE_MEMORY_MAX="")
    assert proc.returncode == 0, proc.stderr
    text = (out / "etc/systemd/system/buildfix-sandbox.slice").read_text()
    assert re.search(r"^CPUQuota=\d+%$", text, re.M)
    assert re.search(r"^MemoryMax=\d+M$", text, re.M)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("VPC_CIDR", ""),
        ("VPC_CIDR", "10.0.0.0"),
        ("VPC_CIDR", "10.0.0.0/16;reboot"),
        ("DNS_SERVERS", ""),
        ("DNS_SERVERS", "10.0.0.2 8.8.8.8"),
        ("SLICE_CPU_QUOTA", "all"),
        ("SLICE_MEMORY_MAX", "6656M#x"),
    ],
)
def test_setup_refuses_malformed_settings(tmp_path: Path, name: str, value: str) -> None:
    out, proc = render(tmp_path, **{name: value})
    assert proc.returncode != 0
    assert name in proc.stderr
    assert not any(out.rglob("*"))  # nothing written


def test_setup_refuses_a_missing_config(tmp_path: Path) -> None:
    proc = run(SETUP, "--render-only", tmp_path, "--config", tmp_path / "nope.env")
    assert proc.returncode != 0 and "not found" in proc.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="checks the non-root refusal")
def test_setup_without_render_only_needs_root(tmp_path: Path) -> None:
    proc = run(SETUP, "--config", write_config(tmp_path / "c.env"))
    assert proc.returncode != 0 and "root" in proc.stderr


def test_setup_pins_gvisor_and_the_docker_key() -> None:
    text = SETUP.read_text()
    assert re.search(r"^GVISOR_RELEASE=20261214\.0$", text, re.M)
    sha = re.search(r"^GVISOR_SHA512=([0-9a-f]+)$", text, re.M)
    assert sha and len(sha.group(1)) == 128
    # The same archive S0 verified (phase-6.3-s0-results.md).
    assert sha.group(1) in (ROOT / "phase-6.3-s0-results.md").read_text()
    assert "sha512sum -c" in text
    assert re.search(r"^DOCKER_KEY_FINGERPRINT=[0-9A-F]{40}$", text, re.M)
    assert "--proto '=https'" in text
    assert "curl -k" not in text and "--insecure" not in text


def test_every_file_in_files_is_installed_by_setup() -> None:
    text = SETUP.read_text()
    for path in FILES.iterdir():
        assert f'"$FILES/{path.name}"' in text, f"{path.name} is never installed"


# --- firewall ------------------------------------------------------------------------------------


def firewall(tmp_path: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
    values = {"VPC_CIDR": "10.20.0.0/16", "DNS_SERVERS": "10.20.0.2,169.254.169.253"}
    values.update(overrides)
    config = tmp_path / "firewall.env"
    config.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return run(FIREWALL, "--config", config, "--print")


def rules(proc: subprocess.CompletedProcess[str], prefix: str = "iptables ") -> list[str]:
    return [line[len(prefix) :] for line in proc.stdout.splitlines() if line.startswith(prefix)]


def test_firewall_never_accepts(tmp_path: Path) -> None:
    proc = firewall(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "ACCEPT" not in proc.stdout


@pytest.mark.parametrize(
    "net",
    [
        "169.254.0.0/16",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "10.20.0.0/16",
    ],
)
def test_firewall_drops_private_and_metadata_ranges_from_every_bridge(
    tmp_path: Path, net: str
) -> None:
    fwd = rules(firewall(tmp_path))
    for bridge in ("docker0", "br-+"):
        assert f"-A BUILDFIX-FWD -i {bridge} -d {net} -j DROP" in fwd


def test_dns_to_the_resolvers_is_allowed_before_the_drops(tmp_path: Path) -> None:
    fwd = rules(firewall(tmp_path))
    first_drop = next(i for i, r in enumerate(fwd) if r.endswith("-j DROP"))
    for ip in ("10.20.0.2", "169.254.169.253"):
        for proto in ("udp", "tcp"):
            rule = f"-A BUILDFIX-FWD -p {proto} -d {ip} --dport 53 -j RETURN"
            assert rule in fwd and fwd.index(rule) < first_drop
    # DNS only: no other port to the resolvers.
    assert not [r for r in fwd if "-d 10.20.0.2" in r and "--dport 53" not in r]


def test_bridge_to_bridge_traffic_is_left_to_docker(tmp_path: Path) -> None:
    fwd = rules(firewall(tmp_path))
    for a in ("docker0", "br-+"):
        for b in ("docker0", "br-+"):
            assert f"-A BUILDFIX-FWD -i {a} -o {b} -j RETURN" in fwd


def test_containers_cannot_reach_the_host(tmp_path: Path) -> None:
    ipt = rules(firewall(tmp_path))
    assert "-A BUILDFIX-IN -i docker0 -j DROP" in ipt
    assert "-A BUILDFIX-IN -i br-+ -j DROP" in ipt
    assert "-I INPUT 1 -j BUILDFIX-IN" in ipt


def test_chains_are_flushed_and_jumped_to_once(tmp_path: Path) -> None:
    ipt = rules(firewall(tmp_path))
    assert "-F BUILDFIX-FWD" in ipt and "-F BUILDFIX-IN" in ipt
    # Checked first (-C), inserted only if missing: re-running never duplicates the jump.
    assert ipt.index("-C DOCKER-USER -j BUILDFIX-FWD") < ipt.index(
        "-I DOCKER-USER 1 -j BUILDFIX-FWD"
    )
    assert ipt[-1] == "-I INPUT 1 -j BUILDFIX-IN"


def test_containers_get_no_ipv6_at_all(tmp_path: Path) -> None:
    v6 = rules(firewall(tmp_path), "ip6tables ")
    for chain in ("FORWARD", "INPUT"):
        for bridge in ("docker0", "br-+"):
            assert f"-A BUILDFIX-6{chain} -i {bridge} -j DROP" in v6
        assert f"-I {chain} 1 -j BUILDFIX-6{chain}" in v6


@pytest.mark.parametrize(
    "overrides",
    [
        {"VPC_CIDR": ""},
        {"VPC_CIDR": "10.0.0.0/16 -j ACCEPT"},
        {"DNS_SERVERS": ""},
        {"DNS_SERVERS": "10.0.0.2,evil"},
    ],
)
def test_firewall_refuses_a_malformed_config(tmp_path: Path, overrides: dict[str, str]) -> None:
    proc = firewall(tmp_path, **overrides)
    assert proc.returncode == 1
    assert "iptables" not in proc.stdout


# --- runner start script and sweep ---------------------------------------------------------------


def runner_check(tmp_path: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
    return run(RUNNER_UP, "--config", write_config(tmp_path / "c.env", **overrides), "--check")


def test_runner_up_check_prints_only_non_secret_compose_variables(tmp_path: Path) -> None:
    proc = runner_check(tmp_path)
    assert proc.returncode == 0, proc.stderr
    names = {line.split("=", 1)[0] for line in proc.stdout.splitlines()}
    assert names == {
        "AWS_REGION",
        "API_URL",
        "ARCHIVE_ORIGINS",
        "LOG_GROUP",
        "RUNNER_IMAGE",
        "PROXY_IMAGE",
        "SANDBOX_IMAGE",
        "RUNNER_CONCURRENCY",
        "DOCKER_GID",
    }
    assert "RUNNER_KEY" not in proc.stdout


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RUNNER_IMAGE", f"{REGISTRY}/buildfix-backend:latest"),  # a tag, not a digest
        ("SANDBOX_IMAGE", f"docker.io/library/python@{DIGEST}"),  # not our registry
        ("PROXY_IMAGE", f"{REGISTRY}/buildfix-egress-proxy@sha256:abc"),
        ("API_URL", "http://buildfix.example.com"),
        ("API_URL", "https://buildfix.example.com/path?x=1"),
        ("ARCHIVE_ORIGINS", "http://bucket.s3.amazonaws.com"),
        ("RUNNER_KEY_PARAMETER", "runner-key"),
        ("RUNNER_CONCURRENCY", "0"),
        ("ECR_REGISTRY", "evil.example.com"),
    ],
)
def test_runner_up_refuses_bad_settings(tmp_path: Path, name: str, value: str) -> None:
    proc = runner_check(tmp_path, **{name: value})
    assert proc.returncode != 0
    assert proc.stdout == ""


def test_runner_up_keeps_the_key_out_of_argv_logs_and_compose_env() -> None:
    text = RUNNER_UP.read_text()
    assert "umask 077" in text
    assert "set -x" not in text
    assert 'echo "$key"' not in text and "echo $key" not in text
    assert "BUILDFIX_RUNNER_KEY=%s" in text  # written to runner.env only
    assert "docker logout" in text  # ECR credentials don't linger


@pytest.mark.parametrize("age", ["0", "14", "abc", "-1"])
def test_sweep_refuses_an_age_shorter_than_a_run(age: str) -> None:
    proc = run(SWEEP, age)
    assert proc.returncode == 2


def test_units_order_the_runner_after_the_firewall() -> None:
    runner = (FILES / "buildfix-sandbox-runner.service").read_text()
    requires = re.search(r"^Requires=(.*)$", runner, re.M)
    after = re.search(r"^After=(.*)$", runner, re.M)
    assert requires and "buildfix-sandbox-firewall.service" in requires.group(1).split()
    assert after and "buildfix-sandbox-firewall.service" in after.group(1).split()
    fw = (FILES / "buildfix-sandbox-firewall.service").read_text()
    assert "PartOf=docker.service" in fw  # re-applied whenever Docker restarts
    assert re.search(r"^WantedBy=.*docker\.service", fw, re.M)


def _makefile_value(name: str) -> str:
    """A `NAME := value` from the Makefile, joining backslash continuations."""
    text = (ROOT / "Makefile").read_text().replace("\\\n", " ")
    match = re.search(rf"^{name} := (.*)$", text, re.M)
    assert match, name
    return " ".join(match.group(1).split())


def test_lint_sh_covers_every_project_shell_script() -> None:
    listed = set(_makefile_value("SH_SCRIPTS").split())
    found = set()
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT).as_posix()
        if not path.is_file() or rel.startswith(
            (".git/", ".claude/", "research/", "frontend/", "backend/.venv/")
        ):
            continue  # .claude/skills is vendored third-party code
        if path.suffix == ".sh" or path.read_bytes()[:40].startswith(
            (b"#!/usr/bin/env bash", b"#!/bin/sh", b"#!/bin/bash", b"#!/usr/bin/env sh")
        ):
            found.add(rel)
    assert found == listed


def _shellcheck_command() -> list[str] | None:
    if shutil.which("shellcheck"):
        return ["shellcheck"]
    if shutil.which("docker"):
        image = _makefile_value("SHELLCHECK_IMAGE")
        probe = subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, check=False, timeout=30
        )
        if probe.returncode == 0:
            return ["docker", "run", "--rm", "-v", f"{ROOT}:/mnt:ro", "-w", "/mnt", image]
    return None


@pytest.mark.skipif(_shellcheck_command() is None, reason="neither shellcheck nor its image")
def test_shellcheck_is_clean() -> None:
    command = _shellcheck_command()
    assert command
    scripts = _makefile_value("SH_SCRIPTS").split()
    proc = subprocess.run(
        [*command, "-x", *scripts],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --- docker-compose.sandbox.yml ------------------------------------------------------------------


def sandbox_compose() -> dict[str, Any]:
    data = yaml.safe_load(COMPOSE.read_text())
    assert isinstance(data, dict)
    return data


def env_of(service: dict[str, Any]) -> dict[str, str]:
    return {k: str(v) for k, v in (service.get("environment") or {}).items()}


def test_the_host_runs_only_the_runner_and_the_proxy() -> None:
    assert set(sandbox_compose()["services"]) == {"sandbox-runner", "sandbox-proxy"}


def test_runner_env_holds_no_app_secrets_and_requires_gvisor() -> None:
    runner = sandbox_compose()["services"]["sandbox-runner"]
    env = env_of(runner)
    assert forbidden_env(env) == []
    assert env["SANDBOX_RUNTIME"] == "runsc"
    assert env["SANDBOX_REQUIRED_RUNTIME"] == "runsc"
    assert env["SANDBOX_CGROUP_PARENT"] == "buildfix-sandbox.slice"
    assert "BUILDFIX_RUNNER_ALLOW_HTTP" not in env
    assert runner["env_file"] == [{"path": "/etc/buildfix/runner.env", "required": True}]


def test_only_the_runner_has_the_docker_socket_and_nothing_is_published() -> None:
    services = sandbox_compose()["services"]
    for name, svc in services.items():
        mounts = [str(v) for v in svc.get("volumes") or []]
        has_sock = any("docker.sock" in m for m in mounts)
        assert has_sock == (name == "sandbox-runner")
        assert "ports" not in svc
        assert svc.get("privileged") is not True
        assert svc["read_only"] is True
        assert svc["cap_drop"] == ["ALL"]
        assert svc["security_opt"] == ["no-new-privileges:true"]
        assert svc["user"] not in ("0", "root", "0:0")
        assert "network_mode" not in svc
        # The sweep removes every container labelled buildfix.sandbox=1.
        assert "buildfix.sandbox" not in (svc.get("labels") or {})


def test_images_are_pinned_through_the_start_script() -> None:
    for svc in sandbox_compose()["services"].values():
        assert re.fullmatch(r"\$\{[A-Z_]+_IMAGE:\?\}", svc["image"])
        assert "build" not in svc


def test_runner_is_not_on_the_sandbox_network_and_the_proxy_is() -> None:
    services = sandbox_compose()["services"]
    assert services["sandbox-runner"]["networks"] == ["runner"]
    assert set(services["sandbox-proxy"]["networks"]) == {"sandbox", "sandbox-egress"}


def test_sandbox_networks_match_the_dev_stack() -> None:
    dev = yaml.safe_load(DEV_COMPOSE.read_text())["networks"]
    host = sandbox_compose()["networks"]
    for name in ("sandbox", "sandbox-egress"):
        assert host[name] == dev[name]
    assert host["sandbox"]["internal"] is True


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker CLI")
def test_compose_file_is_valid(tmp_path: Path) -> None:
    env = {k: v for k, v in GOOD_CONFIG.items()} | {"DOCKER_GID": "999"}
    env_file = tmp_path / "compose.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    runner_env = tmp_path / "runner.env"
    runner_env.write_text("BUILDFIX_RUNNER_KEY=x\n")
    text = COMPOSE.read_text().replace("/etc/buildfix/runner.env", str(runner_env))
    compose_file = tmp_path / "docker-compose.sandbox.yml"
    compose_file.write_text(text)
    proc = subprocess.run(
        ["docker", "compose", "-f", str(compose_file), "--env-file", str(env_file), "config", "-q"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0 and "is not a docker command" in proc.stderr:
        pytest.skip("docker compose plugin not installed")
    assert proc.returncode == 0, proc.stderr


def test_the_example_config_has_every_setting_and_no_secret_names() -> None:
    names = {
        line.split("=", 1)[0]
        for line in EXAMPLE.read_text().splitlines()
        if line and not line.startswith("#")
    }
    assert names == set(GOOD_CONFIG)
    assert forbidden_env(dict.fromkeys(names - {"AWS_REGION"}, "x")) == []


# --- runner start and sweep, end to end with stand-in aws/docker commands ----------------------

FAKE_KEY = "0123456789abcdef." + "K" * 43


def fake_bin(
    tmp_path: Path, *, key: str = FAKE_KEY, containers: str = "", firewall: bool = True
) -> Path:
    """`aws`, `docker` and `iptables` stand-ins that log their arguments (and docker's stdin)
    to calls.log. `iptables -C` succeeds only when ``firewall`` is True."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    log.touch()
    (bin_dir / "iptables").write_text(
        f'#!/usr/bin/env bash\necho "iptables $*" >> {log}\nexit {0 if firewall else 1}\n'
    )
    (bin_dir / "aws").write_text(
        "#!/usr/bin/env bash\n"
        f'echo "aws $*" >> {log}\n'
        f'case "$*" in *get-parameter*) echo "{key}" ;; *get-login-password*) echo ecr-pass ;; esac\n'
    )
    (bin_dir / "docker").write_text(
        "#!/usr/bin/env bash\n"
        f'echo "docker $*" >> {log}\n'
        f'if [ "$1" = login ]; then echo "stdin:$(cat)" >> {log}; fi\n'
        f'if [ "$1" = ps ]; then printf "%b" "{containers}"; fi\n'
        'if [ "$1" = inspect ]; then\n'
        '  case "$4" in old*) echo 2020-01-01T00:00:00Z ;; *) date -u +%Y-%m-%dT%H:%M:%SZ ;; esac\n'
        "fi\n"
    )
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return bin_dir


def run_with(bin_dir: Path, *args: str | Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )


def test_runner_up_writes_the_key_root_only_and_pulls_by_digest(tmp_path: Path) -> None:
    bin_dir = fake_bin(tmp_path)
    state = tmp_path / "state"
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    config = write_config(tmp_path / "c.env")
    proc = run_with(
        bin_dir, RUNNER_UP, "--config", config, "--state", state, "--docker-socket", sock
    )
    assert proc.returncode == 0, proc.stderr
    runner_env = state / "runner.env"
    assert runner_env.read_text() == f"BUILDFIX_RUNNER_KEY={FAKE_KEY}\n"
    assert runner_env.stat().st_mode & 0o777 == 0o600
    assert state.stat().st_mode & 0o777 == 0o700
    compose_env = (state / "compose.env").read_text()
    assert FAKE_KEY not in compose_env and "RUNNER_KEY" not in compose_env
    assert f"DOCKER_GID={sock.stat().st_gid}" in compose_env
    calls = (tmp_path / "calls.log").read_text()
    # The key never appears in any command line, and ECR's password only on docker's stdin.
    assert FAKE_KEY not in calls
    assert "stdin:ecr-pass" in calls and "ecr-pass" not in calls.replace("stdin:ecr-pass", "")
    lines = calls.splitlines()
    pulls = [line for line in lines if line.startswith("docker pull")]
    assert len(pulls) == 3 and all("@sha256:" in line for line in pulls)
    order = [line.split()[1] for line in lines if line.startswith("docker ")]
    assert (
        order.index("login") < order.index("pull") < order.index("logout") < order.index("compose")
    )
    up = next(line for line in lines if line.startswith("docker compose"))
    assert "--pull never" in up and "--no-build" in up
    assert FAKE_KEY not in proc.stdout + proc.stderr


def test_runner_up_refuses_a_malformed_key_from_ssm(tmp_path: Path) -> None:
    bin_dir = fake_bin(tmp_path, key="not-a-key")
    state = tmp_path / "state"
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    proc = run_with(
        bin_dir,
        RUNNER_UP,
        "--config",
        write_config(tmp_path / "c.env"),
        "--state",
        state,
        "--docker-socket",
        sock,
    )
    assert proc.returncode == 1 and "malformed" in proc.stderr
    assert not (state / "runner.env").exists()
    assert "docker compose" not in (tmp_path / "calls.log").read_text()


def test_sweep_removes_only_old_sandbox_containers(tmp_path: Path) -> None:
    bin_dir = fake_bin(tmp_path, containers="old1\\nnew1\\nold2\\n")
    proc = run_with(bin_dir, SWEEP, "30")
    assert proc.returncode == 0, proc.stderr
    calls = (tmp_path / "calls.log").read_text()
    assert "docker ps -aq --filter label=buildfix.sandbox=1" in calls
    removed = [line.split()[-1] for line in calls.splitlines() if line.startswith("docker rm")]
    assert removed == ["old1", "old2"]
    assert "docker image prune -f" in calls and "docker volume prune -f" in calls
    assert "removed 2" in proc.stdout


# --- H1: the firewall comes before anything starts ------------------------------------------------


def test_sandbox_services_never_restart_on_their_own() -> None:
    """Docker must not start the runner or proxy by itself (at boot, before the firewall unit):
    systemd owns restarts, and its unit requires the firewall."""
    for name, svc in sandbox_compose()["services"].items():
        assert svc["restart"] == "no", name
    unit = (FILES / "buildfix-sandbox-runner.service").read_text()
    assert re.search(r"^Restart=always$", unit, re.M)


def _runner_up(tmp_path: Path, *, firewall: bool) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = fake_bin(tmp_path, firewall=firewall)
    state = tmp_path / "state"
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    proc = run_with(
        bin_dir,
        RUNNER_UP,
        "--config",
        write_config(tmp_path / "c.env"),
        "--state",
        state,
        "--docker-socket",
        sock,
    )
    return proc, state


def test_runner_up_refuses_without_the_firewall_jump(tmp_path: Path) -> None:
    proc, state = _runner_up(tmp_path, firewall=False)
    assert proc.returncode == 1
    assert "BUILDFIX-FWD" in proc.stderr
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls == ["iptables -w -C DOCKER-USER -j BUILDFIX-FWD"]  # no SSM, ECR or Docker
    assert not (state / "runner.env").exists()


def test_runner_up_checks_the_firewall_before_anything_else(tmp_path: Path) -> None:
    proc, _ = _runner_up(tmp_path, firewall=True)
    assert proc.returncode == 0, proc.stderr
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls[0] == "iptables -w -C DOCKER-USER -j BUILDFIX-FWD"
    assert any(c.startswith("docker compose") for c in calls)


def test_runner_up_check_mode_needs_no_firewall(tmp_path: Path) -> None:
    bin_dir = fake_bin(tmp_path, firewall=False)
    proc = run_with(bin_dir, RUNNER_UP, "--config", write_config(tmp_path / "c.env"), "--check")
    assert proc.returncode == 0, proc.stderr
