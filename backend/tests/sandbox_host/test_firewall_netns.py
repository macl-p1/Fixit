"""Phase 6.3 S7: the sandbox host firewall against REAL iptables, without root.

`unshare -rn` gives the test root inside a private user + network namespace only; the machine's
own firewall is never touched. netns_firewall.sh builds a Docker-like topology there (a `br-*`
bridge with a "container", plus a "VPC" with an RDS and a DNS resolver, "instance metadata" and
"the internet"), probes everything from the container, runs buildfix-sandbox-firewall, probes
again, and runs it a second time. Skipped where unprivileged namespaces aren't available.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
FIREWALL = ROOT / "infra" / "host" / "sandbox" / "files" / "buildfix-sandbox-firewall"
HARNESS = HERE / "netns_firewall.sh"


def _netns_available() -> bool:
    if not all(shutil.which(t) for t in ("unshare", "nsenter", "iptables", "ip", "python3")):
        return False
    proc = subprocess.run(
        ["unshare", "-rn", "iptables", "-w", "-L", "-n"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return proc.returncode == 0


pytestmark = pytest.mark.skipif(
    not _netns_available(), reason="needs unprivileged user/network namespaces with iptables"
)


@pytest.fixture(scope="module")
def outcome(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    work = tmp_path_factory.mktemp("fw")
    proc = subprocess.run(
        ["unshare", "-rn", "bash", str(HARNESS), str(FIREWALL), str(work)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    lines = {}
    for line in proc.stdout.splitlines():
        key, _, rest = line.partition(" ")
        lines[key] = rest
    lines["stderr"] = proc.stderr
    return lines


def test_everything_is_reachable_before_the_firewall(outcome: dict[str, str]) -> None:
    """Control: every target is up, so a 'closed' afterwards is the firewall's doing."""
    assert set(json.loads(outcome["BEFORE"]).values()) == {"open"}


@pytest.mark.parametrize("key", ["AFTER", "AFTER2"])
def test_firewall_blocks_metadata_vpc_and_host_but_not_internet_or_dns(
    outcome: dict[str, str], key: str
) -> None:
    assert json.loads(outcome[key]) == {
        "203.0.113.10:443": "open",  # the internet
        "10.20.0.2:53": "open",  # the VPC resolver, DNS only
        "10.20.0.5:5432": "closed",  # RDS in the VPC
        "10.20.0.2:5432": "closed",  # any other port on the resolver
        "169.254.169.254:80": "closed",  # instance metadata
        "172.30.0.1:8000": "closed",  # the host, on the bridge gateway
        "10.20.0.1:22": "closed",  # the host, on its VPC address
    }


def test_a_second_run_leaves_identical_rules(outcome: dict[str, str]) -> None:
    first, second = outcome["RULES"].split()
    assert first == second and int(first) > 0
    assert outcome["IDEMPOTENT"] == "yes"
    assert "already exists" not in outcome["stderr"]


def test_no_accept_rules(outcome: dict[str, str]) -> None:
    assert outcome["ACCEPTS"] == "0"


def test_refuses_without_docker_user(tmp_path: Path) -> None:
    config = tmp_path / "firewall.env"
    config.write_text("VPC_CIDR=10.20.0.0/16\nDNS_SERVERS=10.20.0.2\n")
    proc = subprocess.run(
        ["unshare", "-rn", "bash", str(FIREWALL), "--config", str(config)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 1
    assert "DOCKER-USER not found" in proc.stderr
