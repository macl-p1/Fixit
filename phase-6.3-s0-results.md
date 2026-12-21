# Phase 6.3 · S0 results: the gVisor spike

Date: 2026-12-21. Scope: S0 only (see [phase-6.3-plan.md](phase-6.3-plan.md)). No repository code was changed. Every test harness lives in the session scratchpad and uses the **unchanged** executor (`container_options`, `install_environment`, `DockerExecutor`) at `main` @ `9838c1a`.

**Verdict: S0 passes, with three required follow-ups (F1–F3).** Under gVisor, the executor's install-then-disconnect flow really removes network access, from the test phase and from processes left over from the install. But:
- (F1) a gap that already exists in the current design: an `internal` network still lets containers reach services listening on the host through its gateway address;
- (F2) the proxy can't be reached *by name* under gVisor;
- (F3) Docker's view of the network can't be used as proof that the network is gone under gVisor.

The two-container split is **not required**. It's evaluated below as an option.

---

## Environment

| Item | Value |
|---|---|
| Host OS / kernel | Pop!_OS 26.04 LTS, Linux 7.2.15-76070215-generic, x86_64 |
| Docker | Engine 29.10.2, containerd v2.4.3, runc 1.5.3, cgroup v2 (systemd driver) |
| gVisor | **`runsc version release-20261214.0`**, OCI spec 1.2.1, platform `systrap` |
| Release archive | `https://storage.googleapis.com/gvisor/releases/release/20261214.0/x86_64/gvisor.tar.zstd` |
| Archive SHA-512 (published, verified with `sha512sum -c`) | `0017f87e94d855d103158a2d506933ba9ea047010d3edeaba5c8e93a6813a18c5fdb0e9e6c98b9605d8e8377244a121a9937eb0aec4154b4fa6d3c3bef6c51fb` |
| `runsc` binary SHA-512 | `60efc8cea51e874521aaea130aecebe030854d9b8f28143c6fed8f46dde90d3138eaafee94e465d4c6962e7b9721f8bfd0ddbdeea05f884b3d5d3f18de79a772` |
| Install layout | `/usr/local/lib/gvisor/runsc` + `/usr/local/lib/gvisor/gvisor-bin/*` (this release requires the `gvisor-bin/` sidecars next to `runsc`; without them it tries to download them at run time) |
| Docker registration | `/etc/docker/daemon.json`: `{"runtimes": {"runsc": {"path": "/usr/local/lib/gvisor/runsc", "runtimeArgs": ["--platform=systrap"]}}}`, then `systemctl reload docker` (run by the owner with sudo) |
| Images | `buildfix-sandbox:py3.12`, `buildfix-egress-proxy:latest` (built from `main`) |

Notes:
- The `latest` release path returned 404 on 2026-12-21 (a release dated that day was mid-publish), so `20261214.0` is pinned.
- The checksum comes from the same bucket as the archive. It proves integrity, not authorship. The production host should install from gVisor's **GPG-signed apt repository** with a pinned version.
- A container under `runsc` reports kernel `4.19.0-gvisor`. Docker reports `HostConfig.Runtime = runsc`.

**Undo:** delete `/etc/docker/daemon.json` and `/usr/local/lib/gvisor`, then `sudo systemctl reload docker`.

## Commands

From `backend/` (scratch harnesses in `$S = …/scratchpad/s0/`):

```bash
uv run python $S/s0_disconnect_probe.py --runtime runc                       # control
uv run python $S/s0_disconnect_probe.py --runtime runsc
uv run python $S/s0_disconnect_probe.py --runtime runsc --isolated --hosts --host-port <p> --host-ips <ips>
uv run python $S/s0_lingering.py --runtime runsc --isolated                  # and --runtime runc
PYTHONPATH=$S uv run pytest -m docker -p runsc_plugin                        # existing suite under runsc
PYTHONPATH=$S uv run pytest -m docker -p runsc_plugin -p runsc_fix_plugin    # with candidate fixes F1+F2
```

- **`s0_disconnect_probe.py`:** builds the compose topology (internal network + egress proxy) and starts a runner container with the executor's own `container_options`. It probes from **inside** the container in the install phase, then runs the executor's exact disconnect (`networks.get(net).disconnect(c, force=True)`), then probes again in the test phase (twice, 5 s apart).
- **`runsc_plugin.py`:** only swaps the test module's `LIMITS` to `runtime=runsc, required_runtime=runsc`.
- **`runsc_fix_plugin.py`:** applies F1 and F2 inside the test process.

## Results

### 1. Network access by phase (probes from inside the runner container)

Targets probed:
- the proxy (by IP and by name);
- the network's gateway (ports 22, 8000, and a live **host-native** HTTP listener on `0.0.0.0`);
- `docker0` (172.17.0.1);
- 169.254.169.254, 8.8.8.8:53, 1.1.1.1:443;
- every non-loopback host address (6);
- DNS for the proxy name, `pypi.org` and `example.com`.

| Configuration | Install phase | Test phase (after the executor's disconnect) |
|---|---|---|
| **runc**, current network | proxy ✅, CONNECT pypi.org → `200`; metadata/internet/DNS blocked; **gateway answers** (refused on closed ports) | interfaces `lo` only; everything blocked |
| **runsc**, current network | proxy by IP ✅ but **by name ✗** (embedded DNS doesn't work under gVisor); CONNECT pypi.org → `200`; **host-native listener reachable through the gateway (OPEN)** | interfaces still `lo, eth0`; **everything blocked** (timeouts) |
| **runsc + F1 + F2** | proxy by name ✅ (via `/etc/hosts`), CONNECT pypi.org → `200`; host listener blocked on all 6 addresses; metadata/internet/external DNS blocked | interfaces `lo, eth0`; everything blocked |
| **runc + F1 + F2** | same as above | interfaces `lo` only; everything blocked |

### 2. Does an established tunnel survive the disconnect?

A daemon double-forked during "install" held a CONNECT tunnel to pypi.org and sent a TLS `HEAD /simple/` every 2 s.

| Runtime | Before disconnect | After disconnect | Daemon process |
|---|---|---|---|
| runsc (isolated) | `200 OK` ×3 | `TimeoutError` every attempt; tunnel dead | **still running** in the test phase |
| runc (isolated) | `200 OK` ×3 | `TimeoutError` every attempt; tunnel dead | **still running** in the test phase |

### 3. Existing Docker suite (14 tests) with runner containers under gVisor

| Run | Result | Time |
|---|---|---|
| runc (baseline, `make test-docker`) | 14 passed | 33.7 s |
| runsc, unchanged | **10 passed, 2 failed, 2 skipped**. All 4 have one cause: the proxy name doesn't resolve, so the executor refuses to install (fail closed, no false pass) | 52.5 s |
| runsc + F1 + F2 | **13 passed, 1 failed**. The failure is the harness: the network test reads the network's gateway address, which isolated mode removes by design | 69.1 s (two real `pip install`s from PyPI included) |
| runc + F1 + F2 | 13 passed, 1 failed (same harness reason) | 52.5 s |

Passing under gVisor:
- containment (read-only root, uid 10001, no capabilities, no-new-privileges, no credentials in env, no socket or host mounts);
- disk, PID (fork bomb), memory and timeout limits;
- real `pip install` through the proxy, then offline tests;
- bare `pytest` with venv dependencies;
- per-test JUnit results and the isolated flaky re-run;
- ruff;
- fail-closed without the proxy or a non-internal network.

### 4. Other observations

- **tmpfs options are honoured** under gVisor exactly as the executor sets them: `/work` mode 0755 uid 10001, size caps, and `noexec` on `/tmp` (exec from `/tmp` is blocked).
  - One difference: a tmpfs mounted *without* options is 1777 under gVisor, 755 under runc. The executor always passes options.
- **Overhead:**
  - container start + `python -c pass` + remove: runc 228 ms, runsc 202 ms;
  - 6,000 small-file operations on tmpfs: runc 111 ms, runsc 361 ms (**≈3.3× on metadata-heavy I/O**).
  - Suite wall time +56% (33.7 → 52.5 s). Timeouts (install 240 s, check 180 s) stay as they are for now; re-measure with the eval fixtures in S9.
- The runtime's defaults include `net-disconnect-ok: true`: gVisor explicitly supports the NIC disappearing. The interface stays visible inside the sandbox, but its host side is gone.

---

## Required follow-ups

| # | Finding | Fix | Where |
|---|---|---|---|
| **F1** | **An `internal` network still gives containers the host's address on that bridge (its gateway).** Any host service listening on `0.0.0.0`/`::` is reachable from the install phase. This holds with **runc too**, so it's a gap in the current dev stack. Nothing listens on this machine today, so it isn't exploitable here. The earlier escape test only covered Docker-*published* ports. | Create the sandbox network with `com.docker.network.bridge.gateway_mode_ipv4=isolated` (and `_ipv6`): the host gets no address on it. Verified: host listener unreachable on all addresses; proxy still reachable. The executor's preflight should also require this option (fail closed). The escape test should add a host-native listener target. | compose network, executor preflight, test fixture |
| **F2** | Under gVisor, Docker's embedded DNS (127.0.0.11) doesn't work, so `sandbox-proxy:3128` doesn't resolve and every install is refused. | The executor puts the proxy's address into the runner's `/etc/hosts` (`extra_hosts`), looked up from the proxy container on the sandbox network at preflight. Missing proxy → refuse (as now). Verified under runsc and runc. | executor |
| **F3** | Under gVisor, `eth0` stays visible inside the sandbox after disconnect. The executor's current proof (`container.attrs` shows no networks) is Docker's view, not the sandbox's. | After the disconnect, run a short in-container probe: a TCP connect to the proxy address must **fail**; if it succeeds, refuse to run the check (fail closed). Keep the Docker-view check too. | executor |

These touch the executor and Compose, so they need your approval. F1 also hardens the current dev setup.

## The two-container split: evaluated, not required

The idea is to run the install in container A (internal network), export `/work` + `/deps` as a tar, and import them into container B (`network_mode=none`) for the check and the re-run.

| | Single container + F1–F3 (recommended) | Two-container split |
|---|---|---|
| Network in the test phase | None reachable (proven under both runtimes) | No interface at all, from creation |
| Processes left by `setup.py` | **Survive into the test phase** (proven) | Killed with container A |
| Practical impact of leftover processes | Low: the repository's own tests and `conftest.py` already run in that container with the same rights; it can't reach the network after disconnect | Removes them anyway |
| Cost | Small executor changes | Bigger executor change: export/import of `/deps` (venv up to 2 GiB of tmpfs) per run, longer runs, more failure modes (tar size caps, paths) |
| Behaviour/policy | Unchanged | Unchanged in principle, but every Docker test and eval fixture must be re-validated |

**Recommendation:** single container plus F1–F3 now. Keep the split as a hardening option if a future threat model needs install-time processes killed. Leftover processes don't cross a trust boundary today.

## Follow-up status

F1–F3 were implemented test-first on 2026-12-21 (see docs.md). Docker suite: 16/16 under runc and 16/16 under runsc, no skips; the host listener was blocked on all 6 host addresses under both runtimes.

## Proposed next step (as approved)

1. **F1–F3**, test-first: executor preflight + `extra_hosts` + in-container offline proof; compose network option; escape test with a host-native listener. Docker suite green under **both** `runc` and `runsc` locally, plus a way to run it under runsc (`make test-docker-runsc`).
2. Then **S1** (job API) as planned.
