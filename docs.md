# BuildFix AI — Build log

One entry per phase: what was built, what changed from [SPEC.md](SPEC.md) / [PLAN.md](PLAN.md), and what's new. Newest first.

---

## Feature · bring your own OpenAI key (2026-12-21)

**Built** (test-first). Users can pay for investigations with their own OpenAI key instead of BuildFix's.
- **Settings → "OpenAI API key" card:**
  - The user picks **individual** ("just for me") or **organization** (owners and admins only).
  - They paste a key into a password field, which is never pre-filled.
  - BuildFix checks the key with OpenAI before saving: one `models.retrieve` call, no tokens.
  - Afterwards the card shows only `sk-…` plus the last four characters, who added it and when, and the last check's result. It also offers **Check again** and **Remove** (with a confirmation).
  - It warns when the server has no key of its own and none has been added.
- **Which key pays for a run:** the individual key of the user who started or retried it, then the organization's key, then BuildFix's own. Webhook runs have no starting user.
  - The investigation records which kind of key paid (and whose individual key), and its page shows "Paid with …".
  - If the chosen key is rejected (401, 403, or 429 out of credit) or can't be read, the run fails with a plain message, and the key's card shows the error. There is never a fallback to another key.
- **Storage:**
  - New `apps.llm_keys.LLMKey`, at most one per organization and one per user.
  - Only AES-256-GCM ciphertext is stored, with the owner (`org:<id>` / `user:<id>`) as associated data.
  - The encryption key is `BYOK_ENCRYPTION_KEY`, which `make env` generates. Production refuses to start without a valid one.
  - No API response, log line, exception, agent state, checkpoint, prompt or sandbox container ever contains the key. OpenAI errors about a user's key are raised without the SDK's own error attached, since that can echo part of the key.
- **API:** `GET/POST /api/llm-keys/`, `DELETE /api/llm-keys/<id>/`, `POST /api/llm-keys/<id>/check/`.
  - Organization-scoped, with CSRF required for changes.
  - Saving and checking share a throttle (`llm_key`, 10 per hour by default), so the endpoint can't be used to test stolen keys.
  - Investigation detail gained `llm_key: {kind, name, user}`.
- **Retries** record `started_by`.

**Changed from the spec:** invariant 2 (CLAUDE.md) and the SPEC now allow one kind of secret in the database, a user-supplied OpenAI key, as ciphertext only (new SPEC §3.7a). The owner approved this.

**Live check on the dev stack:**
- `make up` generated the encryption key (`.env` stays mode 600) and the migrations applied.
- With a throwaway local test user (removed afterwards), the card rendered. A made-up key was sent to OpenAI's real check and rejected, and the card showed "OpenAI rejected this key (401)."
- Nothing was stored, and the made-up key appears nowhere in the api logs.
- A real key was not saved, and no paid investigation was run.

**New:**
- **Backend:** `apps/llm_keys/` (models, crypto, services, views, urls, migration), migration `investigations/0005`.
- **Settings and config:** `BYOK_ENCRYPTION_KEY` and `LLM_KEY_THROTTLE_RATE` settings; the OpenAPI schema and frontend types regenerated.
- **Frontend:** `frontend/src/components/settings/OpenAIKeyCard.tsx` and `frontend/src/lib/llmKeys.ts`.
- **Tests:**
  - backend: `tests/llm_keys/` (crypto 12, API 25, agent 19);
  - frontend: `llmKeys.test.ts` (5) and `OpenAIKeyCard.test.tsx` (9);
  - updates to `test_security_hardening.py`, plus three stand-ins in `tests/agent/test_entrypoints.py`.
- No new dependency: `cryptography` was already installed (through PyJWT).

**Tests:**
- PostgreSQL 16: 1356 passed, 25 skipped. SQLite: 1352 passed, 29 skipped.
- `make test-docker`: 19/19. `make test-docker-runsc`: 19/19.
- Frontend: 61 tests, plus ESLint and `tsc`.
- ruff, mypy, `make lint-sh`, the migration check and `git diff --check` are clean. The OpenAPI schema is regenerated and up to date.

**Not built yet:** rotating `BYOK_ENCRYPTION_KEY` (it would need the rows re-encrypted), and usage reporting per key.

---

## Phase 6.3 · acceptance-audit fixes: H1, M1, M2, L1, L2 (2026-12-21)

**Built** (test-first, on the committed architecture; nothing restored, agent and diff policy untouched):

**H1: the firewall comes first on the sandbox host.**
- Both services in `docker-compose.sandbox.yml` now use `restart: "no"`, so Docker no longer starts them by itself at boot, before or without the firewall. systemd (`Restart=always`, `Requires=` the firewall unit) owns restarts.
- `buildfix-sandbox-runner-up` refuses to start unless `iptables -C DOCKER-USER -j BUILDFIX-FWD` succeeds. It checks this before reading SSM, pulling images or starting anything.
- The host containment suite also asserts restart policy `no` on the live containers.

**M1: archive credentials.**
- `prod.py` refuses to start unless `SANDBOX_ARCHIVE_STORAGE=s3`, `SANDBOX_ARCHIVE_BUCKET` and `SANDBOX_ARCHIVE_KMS_KEY_ID` are set.
- New `apps.core.log_filters.RedactQueryTokens`, on the dev server's `django.server` logger and on the console handler, rewrites `t=<value>` to `t=<redacted>`. It never drops a line.
- The archive view's docstring claimed the query string was never logged; it now says what is actually true. Authorization, integrity checks and expiry are unchanged.
- Seen live: the dev api log shows `GET /api/internal/sandbox/archive/?t=<redacted>`.

**M2: stopping a runner mid-job.**
- New `POST /api/internal/sandbox/release/` (runner key plus lease; outside the public OpenAPI schema):
  - It uses the same ownership, lease and expiry check as heartbeats and results, so another key, a wrong lease, an expired lease (410) or a finished run (409) can't release anything.
  - The run goes back to the queue with its claim count restored and its archive kept. The released lease is then dead for heartbeats, results and a second release.
  - Lost hosts still count: two real expiries after a release still end the run as `sandbox host lost`.
- On SIGTERM the runner stops claiming, kills its job containers at once, releases their leases, and posts nothing for them. A claim that arrives while it's stopping is handed back unrun.
- The dev runner got `stop_grace_period: 30s`; the host already had 60 s.
- Real-process failure-injection tests (`-m docker`, under runc and runsc) run a real `python -m sandbox_runner` against the live test server:
  - **SIGTERM:** it exits within 15 s, the job container is gone, and the run is queued with 0 claims. A second real runner then completes it.
  - **SIGKILL:** the orphan container is still running afterwards. After lease expiry the run is queued with the loss counted, and a new runner's startup sweep removes the orphan and completes the run.
  - Mutation check: without the shutdown call, the SIGTERM test fails (the runner waited 18.5 s for the job).
- Live on the dev stack: `docker compose stop sandbox-runner` mid-job took under a second, left no container, and handed the run back (0 claims, archive kept). The restarted runner then finished it.

**L1: production runners require gVisor.** Outside dev http mode, the runner refuses to start unless both `SANDBOX_RUNTIME` and `SANDBOX_REQUIRED_RUNTIME` are `runsc`. Dev http mode keeps the runc default, and `make up-gvisor` still works.

**L2: revoking a key releases its leases.**
- `runner_key revoke` (now `leases.revoke_key`) locks the key row as claims do, revokes the key, and hands every lease it holds back to the queue without spending a claim. Other keys' leases are untouched.
- The revoked key gets 401 on claim, heartbeat, release and result.
- A 401/403 is now its own `KeyRejected` error on the runner side. A heartbeat that gets one stops the job's containers and posts nothing.

**Tests:**
- New tests per finding: H1 4, M1 18, L1 11, L2/M2 27, plus the 2 real-process kill tests and the grace-period test.
- PostgreSQL 16: 1298 passed, 25 skipped (host-only). SQLite: 1294 passed, 29 skipped.
- `make test-docker`: 19/19. `make test-docker-runsc`: 19/19.
- Runner, workflow and result tests: 283 passed (3 skipped: PostgreSQL-only).
- ruff, mypy, `make lint-sh`, migrations (none), the OpenAPI diff (unchanged) and `git diff --check` are all clean.

---

## Phase 6.3 · sandbox-runner healthcheck, dev limits, dev gVisor option (2026-12-21)

**Built** (test-first, on top of the committed S5/S7 design, which is unchanged). There is no Celery sandbox worker, no `sandbox` queue and no dispatch switch.

**1. Healthcheck.** It checks that the runner is actually working, not just that its process is up.
- The runner loop stamps a small health file (`BUILDFIX_RUNNER_HEALTH_FILE`, default `/tmp/buildfix-runner-health.json`) on every pass. Every successful API call (claim, lease heartbeat, result post) stamps "API OK".
- `python -m sandbox_runner --health` reads only that file: no key, no Docker, no Django. It is unhealthy when:
  - the file is missing or malformed;
  - the loop hasn't passed for `3 × max(poll, backoff) + 30` s (210 s by default);
  - the API hasn't answered for `max(300, 3 × backoff)` s, counted from startup if it never answered.
- The file carries these limits, and the check clamps them to 3 hours, so a corrupt file can't make a dead runner look healthy.
- Writes are atomic (temp file, then rename), the file holds no secrets, and a restart resets it.
- Both Compose files (dev and the sandbox host) run it every 30 s, with a 10 s timeout, 3 retries and a 60 s start period.

**2. Dev runner limits:** `mem_limit 1g`, `memswap_limit 1g` (no swap) and `pids_limit 256` for the runner itself, matching the sandbox host. Sandbox containers keep their own per-run limits.

**3. Dev gVisor option:** `make up-gvisor` runs the dev stack with `SANDBOX_RUNTIME=runsc` and `SANDBOX_REQUIRED_RUNTIME=runsc`. It first checks that Docker has runsc registered, and if not it refuses without starting anything. Setting both variables in `.env` does the same, persistently. Plain `make up` keeps runc and doesn't require runsc. Production (`docker-compose.sandbox.yml`) still requires runsc through literal values that nothing can override.

**Live checks on the dev stack:**
- Under `make up-gvisor`, the runner reported healthy.
- A real queued run (pip install through the proxy, one passing and one failing test) went claim → verified download → gVisor run → posted result in 9 s:
  - `test_calc.py::test_bad` failed and `test_ok` passed;
  - the lease was cleared, the archive deleted and no containers were left;
  - the test row was removed afterwards.
- Back on `make up` (runc), the runner was healthy again.
- With the api stopped, the runner turned unhealthy after 381 s (the 300 s API limit plus 3 × 30 s retries). After the api restarted it was healthy again in 61 s.

**New:**
- `sandbox_runner/health.py`;
- `--health` on the runner and the `health_file` setting (absolute path only);
- `make up-gvisor`;
- `tests/runner/test_health.py` (19 tests);
- 9 more tests in `tests/test_sandbox_cutover.py`: the healthcheck in both Compose files, the dev limits, runc as the dev default, production's literal runsc, and `up-gvisor` (dry run, plus refusing without runsc).

**Tests:**
- PostgreSQL 16: 1243 passed, 24 skipped (host-only). SQLite: 1239 passed, 28 skipped.
- `make test-docker`: 17/17. `make test-docker-runsc`: 17/17. Both include the real runner end-to-end test.
- Runner, validation-workflow (fake runner) and result tests: 206 passed.
- ruff, mypy, `make lint-sh`, the migration check, the OpenAPI diff (unchanged) and `git diff --check` are all clean.

**Limitation:** Docker Compose marks an unhealthy container but doesn't restart it, since `restart: unless-stopped` acts only on exit. The status is visible in `docker ps`, and on the sandbox host it is for alarms (S8). A stalled runner is not killed automatically.

---

## Phase 6.3 · S7 sandbox host bootstrap (2026-12-21)

**Built:** everything the dedicated sandbox host needs, ready to apply but not run on a real host yet. The real-host half of S7 (running the containment suite there) happens in S9, after S8 creates the host.
- **`infra/host/sandbox/setup.sh`** (Ubuntu 24.04, x86_64, root). It is idempotent: a second run changes nothing and restarts nothing.
  - **Packages:** Docker Engine and the Compose plugin from Docker's apt repository. The signing key is checked against a pinned fingerprint, and Engine ≥ 28 is required for isolated bridge gateways. Also unattended-upgrades and the AWS CLI.
  - **gVisor:** release `20261214.0` from the archive whose SHA-512 is pinned in the script. That is the archive S0 verified. Only `runsc` and its `gvisor-bin/` sidecars are installed, into `/usr/local/lib/gvisor`.
  - **Files:** all of them are written only when their content or mode differs:
    - `daemon.json`: runsc registered, runc stays the default, no-new-privileges, no userland proxy, live-restore, log rotation;
    - the firewall and its unit;
    - the `buildfix-sandbox.slice`;
    - the sweep timer;
    - the runner unit and its start script;
    - the compose file;
    - the CloudWatch agent config.
  - **Restarts:** Docker only when `daemon.json` or runsc changed.
  - `--render-only DIR` writes the files under DIR and touches nothing else; the tests use it.
- **Firewall** (`buildfix-sandbox-firewall` + unit). It owns two chains: `BUILDFIX-FWD`, jumped to first from `DOCKER-USER`, and `BUILDFIX-IN`, jumped to first from `INPUT`.
  - From any Docker bridge, these are dropped: link-local (instance metadata), RFC 1918, CGNAT, loopback, multicast/reserved, the VPC CIDR, the host itself, and all IPv6.
  - The exceptions are DNS (port 53 only) to the configured resolvers, and bridge-to-bridge traffic, which Docker's own rules still decide.
  - Rules only RETURN or DROP, never ACCEPT.
  - The unit is `PartOf=docker.service`, so the rules come back after every Docker restart and reboot.
  - The script fails if `DOCKER-USER` is missing, and the runner unit `Requires` the firewall unit.
- **Slice:** `buildfix-sandbox.slice` caps every sandbox run together: CPU quota, memory (no swap) and tasks. By default it gets every vCPU but one and all memory but 1.5 GiB.
  - The executor gained `SANDBOX_CGROUP_PARENT` (empty by default, so dev is unchanged). It puts sandbox containers in the slice and refuses anything that isn't a plain `*.slice` name, both in preflight and when building the options.
- **Sweep timer** (every 10 min): removes `buildfix.sandbox=1` containers older than 30 minutes (a run's deadline is about 14), plus dangling images and unused anonymous volumes.
- **Runner start** (`buildfix-sandbox-runner-up` + unit):
  - It reads the runner key from SSM into `/etc/buildfix/runner.env`, written as root with mode 0600.
  - It logs in to ECR, pulls the runner, proxy and sandbox images by digest only (tags and other registries are refused), and logs out.
  - It then runs `infra/docker-compose.sandbox.yml` in the foreground. `--check` validates the config without AWS or Docker.
- **`infra/docker-compose.sandbox.yml`** runs only `sandbox-proxy` and `sandbox-runner`:
  - Its sandbox networks are identical to the dev stack's.
  - The runner sits on its own `runner` bridge, with a read-only root, `/tmp` as tmpfs, `cap_drop ALL`, uid 10001, and the socket as its only mount.
  - Its environment requires `runsc` and sets the slice. It holds no AWS or app settings.
  - Container logs go to CloudWatch through the `awslogs` driver.
- **Containment suite** `tests/sandbox_host/` (`-m sandbox_host`; skipped unless `BUILDFIX_SANDBOX_HOST_CHECK=1`). `make sandbox-host-check` runs it on the host as root, together with the Docker escape tests under runsc. On the host nothing in it skips. It covers:
  - runsc registered with runc as the default;
  - the firewall chains in place;
  - the units enabled and active;
  - the slice limits;
  - `runner.env` readable by root only;
  - only the runner and the proxy running on the host;
  - the runner's environment passing its own allowlist;
  - the socket mounted only in the runner;
  - an executor-built container running under gVisor in the slice, reaching only the proxy, with the proxy allowing only PyPI and the network gone after the disconnect;
  - from the egress and runner bridges: the internet reachable (as a control), but not instance metadata, the host, private ranges or the VPC targets named in `SANDBOX_HOST_CHECK_TARGETS`;
  - a real job running end to end with the production limits.

**Changed from the plan:**
- **gVisor install:** from the pinned archive and its SHA-512, not gVisor's apt repository (the S0 write-up suggested the repo). A hash pinned in the repository is a stricter pin than trusting a repository key on first use. Upgrading means changing the pin and re-running `make test-docker-runsc`.
- **CloudWatch agent:** installed through SSM (`AWS-ConfigureAWSPackage`) in S8. `setup.sh` only writes its config and loads it if the agent is present.
- **runsc path:** `daemon.json` points at `/usr/local/lib/gvisor/runsc` (the S0 layout, which needs the sidecars next to it), not `/usr/local/bin/runsc`.
- **Executor:** gained one optional setting, `SANDBOX_CGROUP_PARENT`. Plan §7 called for `--cgroup-parent`; nothing else changed.

**Verified after the first write-up:**
- **Firewall against real iptables, without root** (`tests/sandbox_host/test_firewall_netns.py`, which drives `netns_firewall.sh`). Inside `unshare -rn`, a private user and network namespace, it builds a `br-*` bridge with a "container", a "VPC" holding an RDS and a resolver, "instance metadata" and "the internet".
  - Before the firewall, every target is reachable (the control).
  - After it, from the container: the internet and DNS to the resolver are still reachable. RDS, the resolver's other ports, metadata, and the host on its bridge and VPC addresses are all blocked.
  - A second run leaves identical rules (38 = 38) and adds no ACCEPT.
  - The script refuses to run when `DOCKER-USER` is missing.
  - Mutation check: removing the metadata block fails 2 tests.
  - It found nothing wrong, apart from "Chain already exists" noise on re-runs, now silenced.
- **Runner start, end to end with stand-in `aws`/`docker`:**
  - `runner.env` holds only the key, mode 0600, in a 0700 directory.
  - The key never appears in any command line, in output or in `compose.env`, and ECR's password reaches `docker login` only on stdin.
  - The order is login, then three pulls (all by digest), then logout, then `compose up --pull never --no-build`.
  - A malformed key from SSM stops it before anything is written.
  - For these tests the script gained `--state DIR` and `--docker-socket PATH`; the defaults are unchanged.
- **Sweep:** with a stand-in `docker`, it removes only containers older than 30 minutes, then prunes.
- **Docker apt key:** docs.docker.com doesn't publish a fingerprint. I fetched `https://download.docker.com/linux/ubuntu/gpg` and computed it locally: its primary key is `9DC858229FC7DD38854AE2D88D81803C0EBFCD88`, the value pinned in `setup.sh`. The second fingerprint in that file is a subkey; `setup.sh` reads only the first.
- The Docker docs list Ubuntu 24.04 as supported, and the version on this machine (29.10.2) matches their example.

- **ShellCheck 0.12.0** (image `koalaman/shellcheck:stable`, 10.4 MB, pinned by digest in the Makefile): `make lint-sh` now covers all 6 project shell scripts. It uses a local `shellcheck` if one is installed, otherwise the pinned image, and a test checks that the list is complete. It found 4 issues, all fixed and none suppressed:
  - **Two SC2337 warnings in `setup.sh`.** `runsc --version | grep -q` and `docker info | grep -q` race under `pipefail`. The first could have reinstalled gVisor and restarted Docker on a re-run; the second could have failed setup with "runsc is not registered" when it was. Both outputs are now captured first, then matched.
  - **SC1091 in `setup.sh`.** `/etc/os-release` is now parsed rather than sourced, like every other file setup reads.
  - **SC2015 in the namespace test harness.** An `A && B || C` was rewritten as if/else.
  - `test_shellcheck_is_clean` now runs through the image too, instead of being skipped. It failed on the 4 findings before the fixes.

**Still unverified (needs the real host, S9):**
- the package and service sections of `setup.sh`;
- that the rules survive a reboot and a Docker restart on systemd;
- the awslogs driver;
- the real SSM and ECR calls;

**Local run of the containment suite** against the dev stack (as a check of the suite itself): 10 passed, 14 failed. Every failure was something the dev machine lacks: not root; no firewall, slice or units; other services running; the runner writable and on the default network; no gVisor in dev. The bridge test also caught a service on the dev machine's LAN address being reachable from a container on an ordinary bridge. That is exactly the gap the host firewall closes.

**New:**
- **Files:** `infra/host/sandbox/` (`setup.sh`, `sandbox-host.env.example`, `files/`), `infra/docker-compose.sandbox.yml`, `tests/test_sandbox_host_bootstrap.py` (63), `tests/sandbox_host/test_firewall_netns.py` (6, real iptables in a private namespace) and `tests/sandbox_host/test_containment.py` (24, host only).
- **Make targets:** `make sandbox-host-check` and `make lint-sh`.
- **Pytest marker:** `sandbox_host`.
- **Setting:** `SANDBOX_CGROUP_PARENT`.

**Tests:**
- PostgreSQL 16: 1213 passed, 25 skipped (the 24 host-only tests, plus shellcheck, which isn't installed). SQLite: 1209 passed, 29 skipped.
- `make test-docker`: 17/17. `make test-docker-runsc`: 17/17.
- Mutation check: disabling the unchanged-file check in `setup.sh`, or removing the VPC drop from the firewall, fails 3 tests.
- The runner image passes `--check-config` read-only, with the host's user and options.
- ruff, mypy, migrations check and `git diff --check` are clean.

---

## Phase 6.3 · S5 dev cut-over to sandbox-runner (2026-12-21)

**Built:** the dev stack now runs sandbox jobs only through sandbox-runner and the job API. The Celery sandbox path is gone.
- **Compose:** `sandbox-runner` (`python -m sandbox_runner`) replaces `sandbox-worker`. It is the only service with the Docker socket.
  - It runs as uid 10001 plus the socket's group.
  - It doesn't use the backend template: no `.env`, no database or Redis URL, no OpenAI or GitHub settings.
  - Its environment is its API URL, the sandbox limits and its runner key from `.runner.env` (git-ignored, 0600).
  - It isn't on the sandbox network and has no workspaces volume.
  - The api, worker and beat services share the `workspaces` volume (the agent writes, the api serves), with `SANDBOX_ARCHIVE_BASE_URL=http://api:8000`.
- **`make up`** also creates the dev runner key once (`make runner-key` → `scripts/dev_runner_key.sh`: migrate, `runner_key create dev-runner`, write `.runner.env`, restart the runner). The key is never printed. **`make migrate`** no longer creates a database role.
- **Retired:**
  - the `sandbox.run_validation` task, the `sandbox` Celery queue and its route, and the `sandbox.ping` smoke task;
  - `CelerySandbox`, replaced by `RunnerSandbox`, whose `submit` sends nothing because the queued `SandboxRun` rows are the hand-off;
  - `mark_unrun_as_error`;
  - the `SANDBOX_DISPATCH` switch (the job API is the only path; without runner keys nothing can use it);
  - the `setup_sandbox_db_role` command and its tests, and the `SANDBOX_DB_USER`/`SANDBOX_DB_PASSWORD`/`SANDBOX_WORKER_SECRET_KEY` settings (no longer generated by `make env`).

  `execute_pending_runs` and `InlineSandbox` stay, for tests and `make eval --sandbox`.
- **New beat task:** `agent.release_expired_sandbox_leases` runs every minute, so a dead runner's lease is released even when no runner is claiming. Before this, release only happened on claims.
- **sandbox-runner** now logs one "ready" line at startup (API, concurrency, runtime).
- **Dev database:** the old `buildfix_sandbox` role was dropped (it owned nothing; its grants were revoked first). `.env` may still hold the now-unused `SANDBOX_DB_PASSWORD` and `SANDBOX_WORKER_SECRET_KEY` lines; they are harmless and can be deleted.

**Changed from the plan:** no fake-GitHub E2E exists in the repo (`config.settings.e2e` was never built). The full-stack check was done this way instead. A real run (one passing and one failing test, with a pip install step) was queued on the running dev stack. The runner claimed it, downloaded and verified the archive through the signed URL, ran it with the real Docker executor, and posted per-test results (`test_calc.py::test_bad` failing). The lease was cleared, the archive deleted and no containers were left. The test row was removed afterwards. A full paid investigation (OpenAI and GitHub) through the new path hasn't been run yet; it needs the owner's go-ahead.

**New:** `tests/test_sandbox_cutover.py` (13: Compose shape, runner env passes the runner's own allowlist, the socket only on the runner, no service on a sandbox queue, Celery has only the `agent` queue, the beat schedule, the agent dispatch, the retired pieces gone, `.runner.env` git-ignored), `scripts/dev_runner_key.sh`, `make runner-key`.

**Tests:** backend on PostgreSQL 16: 1135 passed, 0 skipped. SQLite: 1131 passed, 4 skipped (PostgreSQL-only). The total is lower than S4 because the 19 database-role tests and the Celery task tests were removed with what they tested. `make test-docker`: 17/17 (52 s). `make test-docker-runsc`: 17/17 (113 s). The beat task was seen running on the dev worker. ruff, mypy, migrations check, OpenAPI unchanged, `git diff --check` clean. CI needed no changes.

---

## Phase 6.3 · S4 sandbox-runner (2026-12-21)

**Built** (test-first): `backend/sandbox_runner/`, the process that will run on the dedicated sandbox host (`python -m sandbox_runner [--once | --check-config]`). Nothing starts it yet: the Compose cut-over is S5, and `SANDBOX_DISPATCH` still defaults to `celery`.
- **No app side at all:**
  - Its own `sandbox_runner/settings.py` holds only the sandbox limits: no database, cache, Celery or secrets. It stays out of the `config` package because that package's `__init__` loads Celery.
  - A subprocess test checks that importing the runner and loading its settings brings in no `django.db`, Celery, investigations or agent nodes, OpenAI or boto3.
- **Environment allowlist:** it refuses to start (exit 2) if any of these are set:
  - database, Postgres or Redis settings, Celery, OpenAI or Anthropic, GitHub, Django (other than its own settings module), AWS, Smee;
  - anything named like a secret (`SECRET`, `PASSWORD`, `TOKEN`, `API_KEY`, `PRIVATE_KEY`, `CREDENTIAL`, `ACCESS_KEY`).

  The error names the variables and never their values. The runner key (its only secret) comes from a 0600 file or `BUILDFIX_RUNNER_KEY` and never appears in `repr` or logs.
- **URLs:** the API URL must be `https` (http only with `BUILDFIX_RUNNER_ALLOW_HTTP=1`). The API URL and archive origins must be plain origins.
- **API client** (`api.py`, stdlib only):
  - the key goes only to the API origin, with no redirects and no environment proxies;
  - responses are capped at 1 MB;
  - the claim's shape is checked (types, label format, SHA-256, size);
  - statuses map to: nothing to do, lease lost, stop and complain, or retry later.
- **Loop** (`runner.py`):
  - **Per job:** a heartbeat thread from the moment it's claimed; download and verify (a bad archive becomes a setup-error result and never runs); run the **unchanged `DockerExecutor`** (a crash becomes `runner error: <type>`); post the result, retrying transient failures until `post_retry_seconds`. A rejected result isn't retried. A lost lease stops the job's containers (`buildfix.job=<label>`) and posts nothing.
  - **Between jobs:** claims only while fewer than `concurrency` jobs run; waits `poll_seconds` when idle; exponential backoff to `max_backoff_seconds` on transient errors, straight to the cap on fatal ones (such as a revoked key).
  - **Shutdown and startup:** on SIGTERM or SIGINT it finishes running jobs before exiting. At startup it runs the executor's preflight (exit 3 on failure) and sweeps leftover `buildfix.sandbox=1` containers.
- **Settings** (env): `BUILDFIX_API_URL`, `BUILDFIX_RUNNER_KEY_FILE`/`BUILDFIX_RUNNER_KEY`, `BUILDFIX_ARCHIVE_ORIGINS` (default: the API origin; S3's origin in production), `BUILDFIX_RUNNER_CONCURRENCY` (1–8), `…_POLL_SECONDS`, `…_MAX_BACKOFF_SECONDS`, `…_HEARTBEAT_SECONDS` (5–240, under the lease), `…_MAX_ARCHIVE_BYTES`, `…_POST_RETRY_SECONDS`, `…_SWEEP`, `…_ALLOW_HTTP`, plus the usual `SANDBOX_*` limits.

**Changed from the plan:** the plan put runner settings under `config/settings/`. They're in `sandbox_runner/settings.py` instead, so the `config` package (and with it Celery) never loads. The "Compose integration test" moves to S5 with the Compose service. The end-to-end check here runs the real runner against a live test server instead, including with real Docker.

**New:** `backend/sandbox_runner/{__init__,__main__,api,config,runner,settings}.py`; `tests/runner/` (95 tests); one Docker test. No new dependencies, no migrations, no API changes (OpenAPI unchanged).

**Tests:**
- Config: 40, including the forbidden-variable cases, key-file permissions, the CLI exiting 2 without leaking values, and the no-database-layer subprocess check.
- API client: 32, including a real-urllib redirect test (the key isn't forwarded), oversized responses, and an unreachable API.
- Loop: 18 — the happy path, bad archive, executor crash, heartbeats, lost lease, retry, give-up and drop on posting, backoff sequence, concurrency cap, graceful stop, sweep, and no secrets in logs.
- Live end to end: 5 — the real client and downloader against a live server: a finished run; a runner killed mid-run is recovered once; lost twice ends as "sandbox host lost"; an archive tampered with after the claim is reported and not run; a revoked key gets 401.
- **Real Docker:** the runner with the real `DockerExecutor` against the live API (install, check, per-test results, no leftover containers) passes under runc and gVisor.
- Backend on PostgreSQL 16: 1149 passed, 0 skipped. SQLite: 1126 passed, 23 skipped (PostgreSQL-only). `make test-docker`: 17/17 (58 s). `make test-docker-runsc`: 17/17 (115 s). ruff, mypy, migrations check, `git diff --check` clean.

---

## Phase 6.3 · S3 archive hand-off through signed URLs (2026-12-21)

**Built** (test-first): the runner no longer needs the shared folder. Still off until `SANDBOX_DISPATCH=runner`; the Celery sandbox worker reads local files as before.
- **Storage abstraction** (`handoff.py`, `get_storage()`): `put`, `describe` (SHA-256, size, version), `download_url`, `delete`. Views and leases never touch boto3.
  - `LocalStorage` (dev): signed-token URLs to `/api/internal/sandbox/archive/?t=…`.
  - `S3Storage` (production): uploads with an S3-verified SHA-256 checksum and SSE-KMS; `describe` from S3's checksum and the object version (fails closed without either); SigV4 presigned GETs for 10 minutes, **pinned to the version**; delete removes every version and delete marker of that exact key.
- **Claim** now returns `archive_url`, `archive_sha256` and `archive_size_bytes` (renamed from `archive_size`). The URL is minted after a valid claim, for that run only. Archives over `SANDBOX_ARCHIVE_MAX_BYTES` (4× the tarball cap) end the run as a setup error and are never handed out.
- **Archive endpoint** (dev): the token is signed with a purpose-specific salt and bound to the run, archive name, digest, size and lease-holding key. It is refused (403) if tampered with, over 10 minutes old, or once the lease is gone (result posted, expired, re-claimed by another key, key revoked). The file is hashed into a private spooled copy and only that copy is served, so the bytes sent are the bytes checked: a replaced, grown or deleted file gets 409. `Cache-Control: no-store`; the token is only in the query string, which Django's request logging leaves out.
- **Runner downloader** (`archive_download.py`, stdlib only, for S4):
  - only exact allowlisted origins (scheme, host, port), with no user info or fragment;
  - no redirects and no environment proxies;
  - the claimed size is checked against its own cap before any request, Content-Length must match, and reading stops one byte past the claimed size;
  - the bytes are returned only if size and SHA-256 match, and nothing is extracted before that;
  - errors never contain the URL.
- **Fake runner** now downloads through the claim's URL with this downloader.

**Immutability:** the digest the claim returns is the digest of the bytes the runner receives.
- **Local:** the view re-hashes and serves its own verified copy.
- **S3:** the URL is pinned to the object version whose S3 checksum is the claimed digest. Overwriting the key creates a new version, which the URL doesn't reach.
- **Both:** the runner checks size and SHA-256 again before using anything.

**Changed from the plan:** the local token is also bound to the lease-holding key and dies with the lease (stricter than "signed, expiring, single-object"). `SANDBOX_ARCHIVE_STORAGE=s3` refuses to start unless `SANDBOX_DISPATCH=runner`, because the Celery worker only reads local files.

**New:**
- Code: `apps/sandbox_service/handoff.py`, `archive_download.py`, and `ArchiveView` at `/api/internal/sandbox/archive/`.
- Settings: `SANDBOX_ARCHIVE_STORAGE`, `SANDBOX_ARCHIVE_URL_SECONDS` (60–600), `SANDBOX_ARCHIVE_BASE_URL`, `SANDBOX_ARCHIVE_BUCKET`, `SANDBOX_ARCHIVE_PREFIX`, `SANDBOX_ARCHIVE_KMS_KEY_ID`, `SANDBOX_ARCHIVE_REGION`, `SANDBOX_ARCHIVE_MAX_BYTES`.
- **Dependency: `boto3`** (approved in D-6.3), for the S3 backend only; tests use botocore's Stubber, with no network. mypy ignores boto3/botocore imports (no stubs).
- No migrations.

**Tests:** 85 new.
- `test_handoff_storage.py` (24): local; S3 put, describe, fail-closed cases, version-pinned 600-second SigV4 URL, delete of all versions; the s3-needs-runner check.
- `test_runner_download.py` (37): allowlist, SSRF URLs, redirects (including through real urllib against a local server), size, Content-Length and SHA mismatches, oversized streams, no URL in errors.
- `test_archive_transfer.py` (24): claim fields, expired, tampered and forged tokens, cross-run access, the URL dying with result, lease, re-claim or revocation, replaced, grown or deleted archives, token not logged, default-off, the Celery worker unchanged, fake-runner transfer.

Both replacement tests fail if the view's re-hash is removed. Backend on PostgreSQL 16.16: 1053 passed, 0 skipped. SQLite: 1030 passed, 23 skipped (PostgreSQL-only). The validation-workflow tests (both paths): 32 passed. ruff, mypy, migrations check, OpenAPI unchanged, `git diff --check` clean.

---

## Phase 6.3 · S2 sandbox results through the job API (2026-12-21)

**Built** (test-first): `POST /api/internal/sandbox/result/` with `{run_id, lease, result}`. Still off until `SANDBOX_DISPATCH=runner`; the Celery path is unchanged.
- **Lease checks:** only the key holding the run, with its lease, before it expires, and only once. Wrong run, key or lease, a replay, or a run taken by the Celery worker → `409`; late → `410`. Neither changes the run.
- **Strict schema** (`result_schema.py`, plain Python): the posted result is untrusted input.
  - Exact keys at every level, exact types (a bool isn't an int), int32 ranges.
  - Size caps matching the executor: output 20 100 chars, error 1 000, at most 20 000 tests, at most 10 re-run IDs, 8 MB body.
  - Known phases, outcomes, report and re-run statuses, failure kinds, exception names.
  - `test_results` present exactly when `report_status` is `ok`.
  - Node IDs unique and of the form the JUnit parser builds (relative `.py` path, no `..`, `~`, leading `-`, control characters, or anything `redact()` would change); re-run IDs must also pass `safe_node_id`.
  - Anything off rejects the whole result (`400`/`413`) and the run keeps its lease, so a correct result can still follow. Free text (output, error, classnames, re-run detail) is redacted again.
- **Saving:** the same `_save` as the Celery worker; then the lease is used up and the archive deleted.
- **Waking the agent:** once, when the attempt's runs are all done (the result that completes the attempt, or a lost-host error that does). Earlier wake-ups would only make it wait again. The S1 lease-expiry path now follows the same rule.
- **Body parsing:** the runner views use their own capped JSON parser, because DRF's parser goes through `request.body` and Django's 2.5 MB limit. Claim and heartbeat stay capped at 4 KB.

**Changed from the plan:** none in substance. The archive is deleted when the result is saved, not on commit, matching the Celery worker.

**New:** `apps/sandbox_service/result_schema.py` (`parse_result`, `result_payload`), the `result/` view and route, `tests/sandbox/fake_runner.py` (a runner stand-in that claims, verifies the archive digest, heartbeats and posts through the real API).

**Tests:**
- `tests/sandbox/test_runner_results.py`, 60 tests: accepted results; re-redaction; lease conflicts, replays and late results; 37 malformed or unsafe result cases; malformed envelope and JSON; an oversized body; a 20 000-test report that fits; waking the agent exactly once.
- The 16 validation-workflow tests now run twice, through `InlineSandbox` and through the fake runner and job API, unchanged, with the same outcomes.
- Backend on PostgreSQL 16: 968 passed, 0 skipped. SQLite: 945 passed, 23 skipped (PostgreSQL-only). ruff, mypy, migrations check, OpenAPI schema unchanged, `git diff --check` clean.

---

## Phase 6.3 · S1 sandbox job API (2026-12-21)

**Built** (test-first): the app side of the pull-based dispatch from `phase-6.3-plan.md`. A sandbox runner on another host will claim runs over HTTPS instead of reading the `sandbox` Celery queue. Nothing uses it yet: the API answers 404 until `SANDBOX_DISPATCH=runner`, and the Celery path is unchanged until the S5 cut-over.
- **Runner keys** (`SandboxRunnerKey`): `Bearer <key_id>.<secret>`, 256-bit secret, only a SHA-256 stored, constant-time compare, last use recorded. `manage.py runner_key create|list|revoke`; the key is printed once.
- **`POST /api/internal/sandbox/claim/`:** clears expired leases, then locks the next run with `SKIP LOCKED` (oldest first; a patched run never while its attempt's baseline is queued or running). It returns the job (`check`, `install`, `label`, `known_failures` computed app-side), the archive's SHA-256 and size, and a single-use lease (hash stored). `204` when there's nothing to do or the key already holds `SANDBOX_RUNNER_CONCURRENCY` leases. A missing archive ends that run as a setup error, as today.
- **`POST /api/internal/sandbox/heartbeat/`:** `{run_id, lease}` extends the lease by `SANDBOX_LEASE_SECONDS`, never past the run's time limit. Wrong run, key or lease → `409`; expired → `410`.
- **Lease expiry:** re-queued once; the second time `error: sandbox host lost`, archive deleted, agent woken. Celery-claimed runs (no lease) are never touched.
- Runner auth only (sessions ignored, no CSRF), excluded from the OpenAPI schema (`openapi.yaml` unchanged), bodies capped at 4 KB, throttle scope `sandbox_runner`.

**Changed from the plan:**
- The claim doesn't carry `archive_url` or `limits_version` yet. The URL comes with the storage hand-off (S3); limits stay the runner's own settings (S4). The archive digest is computed at claim time from the shared volume; S3 records it on write.
- The result call is S2, so S1 has claim and heartbeat only.
- `SANDBOX_DISPATCH` is new: it keeps the API off until the cut-over, so a run can't be offered by both paths.

**New:** `apps/sandbox_service/{leases,runner_auth,runner_views,urls}.py`, `management/commands/runner_key.py`, migration `sandbox_service 0003_runner_job_api`, settings `SANDBOX_DISPATCH`, `SANDBOX_RUNNER_CONCURRENCY`, `SANDBOX_LEASE_SECONDS`, `SANDBOX_RUNNER_THROTTLE_RATE`. `services.run_time_limit()` now holds the per-run limit the Celery task already used. No new dependencies.

**Tests:** `tests/sandbox/test_runner_api.py`, 46 tests: auth (missing, malformed, unknown, wrong, revoked, Basic scheme, session cookie ignored, off unless `runner`), claim fields and ordering, lease expiry, heartbeat errors, key command, and three PostgreSQL-only concurrency tests (a locked row is skipped; six parallel claims never share a run; a patched run isn't handed out while its baseline is being claimed). These three fail if `SKIP LOCKED` is removed. Backend on PostgreSQL 16.16: 892 passed, 0 skipped. SQLite: 869 passed, 23 skipped (PostgreSQL-only). ruff, mypy, migrations check, `git diff --check` clean.

---

## Phase 6.3 · S0 gVisor spike and fixes F1–F3 (2026-12-21)

**S0** (details in [phase-6.3-s0-results.md](phase-6.3-s0-results.md)): gVisor `release-20261214.0` was installed on the dev machine from the pinned official release (SHA-512 verified) and registered with Docker as `runsc` by the owner. The executor's install-then-disconnect flow cuts networking under gVisor: tunnels opened during install die at the disconnect. It found three problems, fixed test-first:
- **F1 (also affected `runc`).** An `internal` network still gave the host an address (its gateway), so a service listening on the host was reachable from the install phase. The sandbox network now uses `gateway_mode_ipv4/ipv6=isolated` (Compose), and the executor refuses networks without it.
- **F2 (gVisor).** Docker's embedded DNS doesn't work, so the proxy name didn't resolve and every install was refused. The executor now pins the proxy's address in `/etc/hosts` (`extra_hosts`). The address comes from the single container with that name or alias on the sandbox network, inside its subnet; otherwise the run is refused. The egress policy is unchanged.
- **F3 (gVisor).** After a disconnect the interface stays visible inside the sandbox. An in-container probe now runs after the disconnect, using the image's `python -I -S` so no venv or `.pth` code loads. It must fail to reach the proxy and print an exact marker, or the check is refused.

**Changed:**
- `executor.py`: `preflight()` returns a `ProxyAddress`; `container_options(..., extra_hosts=)`; `PROBE_PYTHON`, the offline probe.
- `infra/docker-compose.yml`: the isolated gateway.
- `Makefile`: `make test-docker-runsc`.
- Docker tests:
  - runtime from `BUILDFIX_TEST_RUNTIME`, which fails rather than skips if that runtime is missing;
  - an isolated-gateway fixture;
  - a host-native listener probed on every host address (6);
  - a refusal of a non-isolated network;
  - a check of the runtime in use;
  - `pip` tests that fail, rather than skip, when the executor refuses.
- The diagnosis agent, the validation policy and the CI workflow are unchanged.

**Tests:**
- Unit: 18 new or updated executor tests (fake Docker).
- Docker: 16/16 under `runc` (51 s) and 16/16 under `runsc` (104 s), no skips.
- Backend on PostgreSQL 16.16: 830 passed, 0 skipped. SQLite: 810 passed, 20 skipped (PostgreSQL-only).
- Lint and types clean.
- The dev stack was recreated on the isolated network, and a real job ran through the restricted sandbox worker.

---

## Security hardening: P0/P1 from the audit (2026-12-21)

**Built** (from the read-only audit; owner-approved, including the new proxy container):
- **Sandbox network (C1).** `buildfix-sandbox` is now a Compose-managed Docker `internal` network. Its only exit is `sandbox-proxy`, a new standard-library CONNECT-only proxy that allows `pypi.org` / `files.pythonhosted.org` on 443. It refuses IP literals, other hosts and ports, and plain HTTP, and any name that resolves to a non-global address. It connects to the address it validated, so DNS rebinding can't redirect it.
  - The executor no longer creates networks. It refuses to run if the network is missing or not internal, the proxy setting is invalid, or the proxy can't be reached from inside the container before `pip` runs.
  - Docker 29 internal networks were verified to block the gateway, published host ports, link-local addresses, the internet and external DNS.
- **Dev stack.** Postgres and Redis are no longer published on the host. The API and UI bind to 127.0.0.1. Redis now needs a password. `make env` generates `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `SANDBOX_DB_PASSWORD`, `SANDBOX_WORKER_SECRET_KEY` and a real `DJANGO_SECRET_KEY` (`scripts/gen_secrets.py`, values never printed). Compose fails if any are missing. The local Postgres role's password was rotated, and the old non-internal network was removed.
- **Sandbox worker (C2, code part).**
  - Its own DB role, created by `manage.py setup_sandbox_db_role` (run by `make migrate`): `SELECT` on sandbox runs, `UPDATE` only on `RESULT_FIELDS`. `_save` now writes only those fields.
  - Its own Django secret key.
  - `SANDBOX_REQUIRED_RUNTIME`, which prod sets to `runsc` by default.
  - Verified live: the real worker, running as `buildfix_sandbox`, ran a job (pip through the proxy, tests offline) and was denied reads of investigations and fixes.
- **Beta gate (H1).** Invite-only registration (`Invitation` model, SHA-256 token hashes, single use, bound to one email, expiring; `manage.py create_invite`). The `GITHUB_ALLOWED_ACCOUNTS` allowlist covers logins and account ids; the new `GitHubInstallation.account_id` field supports the ids. It is checked at:
  - the install callback;
  - repository listing and connect;
  - the webhook;
  - investigation start and retry;
  - the start of a queued agent run.
- **Auth (H2).**
  - `apps/core/client_ip.py`: X-Forwarded-For is trusted only from `TRUSTED_PROXY_NETWORKS`, using `TRUSTED_PROXY_COUNT` hops. Finding: Next.js passes a client-sent X-Forwarded-For through unchanged.
  - The throttle class now uses this trusted client IP.
  - Per-email login lockout (`LOGIN_FAILURE_LIMIT` / `LOGIN_FAILURE_WINDOW`). It applies across IPs and gives the same answer for unknown emails.
- **Spend gate (H3)** (`apps/investigations/intake.py`):
  - a pause switch (`IntakeSwitch` row, `manage.py intake pause|resume|status`, or `BUILDFIX_INTAKE_PAUSED`);
  - one in-progress investigation per repository, enforced by the partial unique constraint `one_active_investigation_per_repository`;
  - `BUILDFIX_MAX_RUNS_PER_ORG_PER_DAY` (new investigations plus retries, rolling 24 hours).
  - All three are checked with the org row `select_for_update`-locked, at creation and at retry. Queued investigations fail before any model call while paused or off the allowlist.
- **GitHub tokens (M1).** Per-call installation tokens are scoped to one repository: `READ` (actions/contents/metadata), `WRITE` (contents + pull_requests, metadata read), `LIST` (metadata only). They are cached per scope.
- **Admin and prod settings (M2).** `/admin/` exists only with `DJANGO_ADMIN_ENABLED` (dev on, prod off). `prod.py` raises `ImproperlyConfigured` for:
  - a weak secret key;
  - `*` hosts;
  - open registration;
  - a `*` allowlist;
  - a non-`runsc` sandbox runtime;
  - proxy hops set without proxy networks.
- **Patch rules (L1).** Symlinks, submodules, executable new files and mode changes are rejected.
- **Frontend.** The register page sends `?invite=`. There is a message for the `account_not_allowed` install error.

**Changed from the spec/plan:** the egress proxy, previously postponed, lands now. It is our own small proxy rather than Squid: the standard library only, unit-tested in this repo, and it closes rebinding by connecting to the validated address. The sandbox-worker DB role and the runtime guard move forward from Phase 6. Retry now counts against the daily cap and is refused while another investigation of the same repository is active.

**New:**
- **Files:** `sandbox-images/egress-proxy/`, `scripts/gen_secrets.py`, `accounts/{invitations,lockout}.py`, `core/{client_ip,throttling}.py`, `github_integration/allowlist.py`, `investigations/intake.py`.
- **Management commands:** `create_invite`, `intake`, `setup_sandbox_db_role`.
- **Migrations:** `accounts 0002`, `github_integration 0003`, `investigations 0004`.
- **Settings:** listed in `.env.example`.
- **CI:** builds the proxy image.
- No new dependencies.

**Tests:**
- New: `test_security_hardening.py` (45), `test_egress_proxy.py` (49), `test_db_role.py` (19, PostgreSQL), executor fail-closed tests (11), scoped-token tests (4), and 3 real-Docker network tests.
- Backend on PostgreSQL 16.16: 815 passed, 0 skipped. SQLite: 795 passed, 20 skipped (PostgreSQL-only tests).
- Docker: 14 passed. Frontend: 47 passed; ESLint and tsc clean.
- ruff, format and mypy clean; migrations up to date; rollback and re-apply OK.

---

## Real GitHub check, run 2: target failure + unrelated failure (2026-12-21) — PASS

- **Fix first:** `git apply --check --recount` broke multi-file patches written without `diff --git` lines (run 1). `patching.with_file_separators` now adds `diff --git` (plus `new file mode` / `deleted file mode` for `/dev/null`) before each bare file header, only for the `git apply` call; the stored patch is unchanged. Tests first; run 1's real patch now passes the check. Backend: 695 passed, 1 skipped.
- **Scenario:** `macl-p1/buildfix-demo`, branch `e2e-preexisting-2` from `main`.
  - Push 1, `f0577a9`, `[skip ci]`: the unrelated failure, an integration test that needs `ledger.internal.example` (never resolvable).
  - Push 2, `ab278ac`: the target bug, `ROUND_HALF_EVEN` in `invoice_total`.
- **CI run:** [50747379508](https://github.com/macl-p1/buildfix-demo/actions/runs/50747379508) failed with exactly `test_ledger_service_is_reachable` (gaierror) and `test_rounding_is_half_up`. The webhook was relayed by smee, got a 202, and created investigation #3.
- **Diagnosis** (real `gpt-5.4-mini`, 7 requests): AssertionError at 0.98. The only target is `tests/test_totals.py::test_rounding_is_half_up` (the ledger test was left out), and the only affected file is `src/invoicing/totals.py`.
- **Sandbox, attempt 1:**
  - Baseline: exit 1, 2 of 5 failed (target AssertionError, ledger gaierror).
  - Patched: exit 1, 1 of 5 failed (ledger, same `call`/`gaierror` fingerprint); the target passes.
  - No new, changed or disappeared tests; no re-run was needed.
- **Result:** `passed_with_preexisting_failures`, basis `targets`. [PR #5](https://github.com/macl-p1/buildfix-demo/pull/5), `buildfix/3-ab278ac` → `e2e-preexisting-2`, opened by the App and not merged. It changes only `totals.py`. The body opens with the warning and lists the target fixed and the ledger test remaining.
- **PR CI:** [50747507896](https://github.com/macl-p1/buildfix-demo/actions/runs/50747507896) fails on the ledger test only, as the warning says. BuildFix ignored that run's webhook ("buildfix branch"), so no loop.

---

## Real GitHub check: target failure + unrelated failure (2026-12-21) — FAIL

- **Setup:** `macl-p1/buildfix-demo`, new branch `e2e-preexisting` (`8becb6a`, from `main`). Two commits: an env-dependent test (`tests/test_settings.py`, expects `INVOICE_CURRENCY=EUR`, which CI doesn't set) and a real bug (`ROUND_HALF_EVEN` in `invoice_total`). CI run [50746667726](https://github.com/macl-p1/buildfix-demo/actions/runs/50746667726) failed with exactly those two tests.
- **Webhook:** `workflow_run completed` relayed by smee and accepted (202). Investigation #2 was created; `buildfix-demo` had to be reconnected locally first (it was disconnected).
- **Diagnosis** (real `gpt-5.4-mini`, 8 requests): AssertionError, confidence 0.99. It claimed **both** tests as targets and named `.github/workflows/ci.yml` as an affected file, planning to set `INVOICE_CURRENCY` in CI.
- **Patches:** all 3 attempts fixed the rounding correctly in `totals.py` and also edited `ci.yml`. All 3 failed `git apply --check`, so `unable_to_fix`: no sandbox run, no PR.
- **Bug found:** `git_apply_check` passes `--recount`. git's recount only stops a hunk at `@@` or `diff `, so in a multi-file patch without `diff --git` lines the next file's `--- a/…` header is counted as a removed line and the hunk can't match. Each file's hunk applies on its own. Earlier real runs only patched one file.
- **Design gap found:** the model can't tell a pre-existing failure from a new one. The CI log of the failing commit shows both, and nothing tells it which failed before. An env-dependent test is also legitimately "fixable" by a CI change, which the sandbox can't validate.
- **Safety held:** no PR, nothing merged, nothing pushed except the test branch.

---

## Review fixes: test-failure diff (2026-12-21)

A read-only review found 4 high, 4 medium and 4 low issues in the uncommitted diff engine. All are fixed, each with regression tests.

### High
- **H1, forged results.** `check_patch_rules` rejects any added `def pytest_…` hook or `@hookimpl` and any added `pytest_plugins` in any Python file (a plugin can live anywhere). It also rejects added test-selection settings and flags in `pytest.ini` / `pyproject.toml` / `setup.cfg` / `tox.ini` (`addopts`, `testpaths`, `python_files`, `norecursedirs`, `-p`, `-x`, `--maxfail`, `-k`, `-m`, …). Only added lines are checked, so existing settings stay.
- **H2, tests that disappear.** Any test in the baseline that doesn't run with the patch rejects it. So does a smaller test count, which covers tests without an identity. `importorskip`, `__test__ = False`, `skipTest` and `pytest.exit` are now patch-rule rejections.
- **H3, target reproduction.** `passed` now needs each claimed target to have failed in a readable baseline. CI's `ERROR path.py` lines become module targets, which count as fixed only when every test in the module runs and passes. An environment repair (CI failed an assertion, the sandbox couldn't collect) is `inconclusive`. With no targets, `passed` needs CI to have named no failing tests and the baseline to show a test failure; the basis (`whole_check`) is stated in the PR.
- **H4, flaky regressions.** A new failure that passes on its own is now `inconclusive`: no PR. It stays visible as "potentially flaky" in the report and the UI. The isolated re-run is kept.

### Medium
- **M1, changed failures.** Each failing test stores `failure: {kind, exception}` (call/setup/teardown/collection plus the exception type from the traceback's last line). No message or trace is kept. A pre-existing failure whose outcome, kind or exception changes is a regression.
- **M2, wording.** The PR and UI now say "The PR does not modify the remaining failing tests or their associated fixtures. Changes to shared production code may still affect them."
- **M3, migration.** `investigations/0003` maps the new statuses to `failed` before narrowing on rollback. Tested forward, back and forward again on SQLite and PostgreSQL 16 with both new statuses in the data.
- **M4, unmatched targets.** A target missing from both runs (cut parametrized IDs, progress prefixes, ambiguous matches) is `inconclusive`. Only a target present before and missing after is `failed`.

### Low
- **L1, matching.** Suffix matching needs one consistent folder offset across all matched CI tests. Mixed exact and suffix matches, different offsets, or a sandbox that also has tests in the CI path's own top folder are ambiguous.
- **L2, re-runs.** The isolated re-run keeps the CI command's `-c`/`--config-file`, `--rootdir`, `-p`, `-o` and `--import-mode`, and swaps only the test selection. It is checked again by `is_allowed_rerun`.
- **L3, lists.** Investigation lists, dashboard activity and the investigation detail carry `fix_status`; repositories carry `latest_fix_status`. A partial fix shows a "Partial fix" warning badge. The dashboard says "Full passes", and full passes plus partial fixes equal completed investigations. `evals.py` explains why only `passed` counts.
- **L4, stale baselines.** A baseline runs whenever the run has none, which also fixes an older bug: no baseline ran when attempt 1 never reached the sandbox. It also runs when the only baseline is a pytest one from before per-test results. Stale data is never evidence. The Phase 6 deploy notes in PLAN.md cover in-flight investigations and the rollback.

### Verified
- Backend: 690 passed, 1 skipped on SQLite; 691 passed on PostgreSQL 16 (throwaway container). ruff, ruff format and mypy are clean, and `makemigrations --check` is clean.
- Real Docker (`make test-docker`): 11 passed, including every containment test and real pytest fingerprints.
- Frontend: 47 Vitest tests; ESLint and `tsc` clean.
- Not done: a real GitHub run. It needs the owner's OK.

### What's new
- `apps/agent_service/validation_policy.py`: `match_tests`, failure fingerprints, `basis`, disappeared tests.
- `log_parser.ParsedLog.collection_errors`.
- `nodes/validate.py`: `needs_baseline` and `latest_baseline`.
- `investigations/services.with_fix_status`; `fix_status` and `latest_fix_status` in the API.
- Frontend: `RunStatus` badge.
- Tests: `tests/test_migrations.py`.
- No new dependencies.

---

## Upgrade: test-failure diff engine (2026-12-21, Phase 3 validation)

### What was done
- **Per-test results.** pytest now runs with `-o junit_family=xunit1`, so every test in the JUnit report carries its `file`, and the exact node ID is rebuilt from file + classname + name. `apps/sandbox_service/junit.py` parses the report with `xml.etree` (DTDs and entities refused, 5 MB cap, 20,000 tests max) into `node_id`, `outcome` (passed/failed/error/skipped), `classname` and `duration`. No messages or output are stored. A test whose identity can't be trusted (classname doesn't match the file, looks like a secret, too long) gets `node_id = null`.
- **Report status.** Every pytest run records `report_status`: `ok`, `missing`, `malformed`, `incomplete` or `ambiguous`. Missing results stay `null`, never an empty list.
- **Bounded report read.** The executor reads the report with its own head-limited read. The old path went through the 80 KB output tail, so big reports were silently cut.
- **Targets.** The diagnosis (`RootCause`) now returns `target_tests`: the CI failing tests it explains. The model sees the CI list in an untrusted block; only tests CI actually reported count.
- **Acceptance policy** (`apps/agent_service/validation_policy.py`, a pure function):
  - `passed`: every target passes and nothing fails.
  - `passed_with_preexisting_failures`: targets failed before and pass now; every remaining failure also failed in the baseline (by node ID); both reports are reliable; and the patch doesn't touch the remaining failing tests' files, the `conftest.py` above them or `fixtures/` folders above them.
  - `failed` or `inconclusive` otherwise. Both are retried, and neither opens a PR. Exit codes and counts alone never accept a pytest check.
- **Flaky check.** When the patched run has failures that weren't in the baseline, the sandbox re-runs just those (≤ 10) once, in the same container, still offline. Passing on its own → "potentially flaky"; failing again → rejected; no usable report → inconclusive.
- **Patch rules** (`patching.py`). Two new rejections:
  - fewer assertions in a test file (changing an assertion is still allowed);
  - `collect_ignore`, `--deselect`, `--ignore` or collection hooks added to pytest config files.
- **PR body.** For partial fixes it opens with a warning that CI may stay red. Every PR now gets a validation summary and lists of targets fixed, pre-existing failures, potentially flaky tests and CI failures not reproduced, all from captured results only.
- **API, dashboard and UI:**
  - API: `validation_report` on fixes; `report_status`, `test_results` and `rerun_results` on sandbox runs.
  - Dashboard: `successful_fixes` counts full passes only, and `fixes_with_preexisting_failures` is new.
  - UI: a test breakdown in the sandbox card, a labelled PR card, the new badges, and a dashboard line.

### Verified
- Backend: 610 passed, 1 skipped (needs PostgreSQL); ruff, ruff format and mypy clean; `makemigrations --check` clean.
- Real Docker (`make test-docker`): 11 passed. That's every containment test, plus a new one running real pytest in the sandbox image (xunit1 node IDs, per-test outcomes, isolated offline re-run).
- Parser tests use real pytest xunit1 reports saved in `backend/tests/sandbox/junit/`.
- Frontend: 42 Vitest tests; ESLint and `tsc` clean.
- **Not done:** a real GitHub run against a repo with an unrelated failing test. It needs the owner's OK and uses OpenAI.

### What changed from the spec
- New validation statuses `passed_with_preexisting_failures` and `inconclusive`. `ProposedFix.validation_status` grew from 16 to 40 characters.
- A timed-out patched run is now `inconclusive` instead of `failed`. It's still retried.
- A pytest check that exits 0 but has no usable report is no longer accepted.
- `successful_fixes` on the dashboard excludes partial fixes.
- SPEC §3.4, §3.5, §3.6, §3.7, §3.8, §4.1 and §5.1 updated.

### What's new
- **Files:**
  - `apps/sandbox_service/junit.py` and `apps/agent_service/validation_policy.py`;
  - migrations `investigations/0003_per_test_results` and `sandbox_service/0002_per_test_results`;
  - tests `tests/sandbox/test_junit.py` and `tests/agent/test_validation_policy.py`, with fixtures in `tests/sandbox/junit/`.
- **Fields:**
  - `SandboxRun.report_status`, `test_results` and `rerun_results`;
  - `ProposedFix.validation_report`;
  - `RootCause.target_tests`.
- No new dependencies.

### Limits
- File checks cover tests' own files and fixtures only; a change to shared code can still affect a remaining failing test indirectly.
- If a collection error stops the baseline early (pytest exit 2), the baseline can't vouch for anything. Such a run can still reach `passed` (the common ImportError case), but never `passed_with_preexisting_failures`.
- CI test IDs come from pytest's `FAILED`/`ERROR` summary lines in the job log. IDs with spaces are cut there and end up unmatched, so the result is inconclusive.
- (Superseded by the review fixes above: a new failure that passes alone is now inconclusive, never a PR.)

---

## Phase 5 — Frontend (2026-12-21)

### What was done
- **Next.js app** (`frontend/`, App Router, TypeScript strict, Tailwind) built one-to-one from the Claude Design export (`BuildFix AI wireframes.html`) and the BuildFix design system:
  - `src/app/design.css` is generated from the export: the design tokens, the `.bf-*` component classes and the wireframes' `.pg-*` layout, copied as they are. Fonts (Geist, Geist Mono, Inter) are self-hosted from the export, one file per variable font.
  - Pages: login and register, dashboard (with the first-run checklist), repositories, repository detail (status filter, disconnect), investigation detail, settings (GitHub install, connect/disconnect, account), 404.
  - Investigation detail: live progress with the stage track, sandbox before/after proof, patch attempts with a hand-written diff view, root cause with confidence, earlier runs after a retry, failure log with "jump to first error", status timeline, details, agent steps, PR card, Retry.
- **Data:** Next.js proxies `/api/*` to Django (same origin, session cookie + `X-CSRFToken`); typed client from `openapi.yaml` (`openapi-typescript` + `openapi-fetch`); TanStack Query polling every 3 s on a running investigation and 10 s on lists, stopping at a final status or an error.
- **Safety in the UI:** untrusted text (logs, diffs, model output) is plain text only; external links go only to GitHub (`GitHubLink`); login's `next` accepts same-site paths only; owner/admin-only actions are locked for developers with a reason; CSP and security headers.
- **Motion:** the design's motion system plus small additions with the same tokens (menus, timeline steps, changed values, patch tab switches, confidence bar, theme crossfade). Everything is off under reduced motion.
- **Backend for the UI** (tests first): install callback redirects to `FRONTEND_URL/settings?github=installed|requested` or `?github_error=<fixed code>` (`?format=json` keeps the JSON response); `FRONTEND_URL` and `CSRF_TRUSTED_ORIGINS`; optional names on register; `investigation_count` and `latest_status` on repositories; `run_number` on investigations and fixes.
- **Dev setup:** `frontend` service in Docker Compose (Node runs in `node:22-alpine`, nothing installed on the host); `make fe-install / fe-types / fe-lint / fe-test / fe-build`.

### Verified
- **Real journey with the owner** against real GitHub and OpenAI, on a freshly reset database: register → install the GitHub App → connect `buildfix-demo` → push a broken commit (`e2e-check`, `eda383f`) → watched live in the UI → [PR #4](https://github.com/macl-p1/buildfix-demo/pull/4) from `buildfix/1-eda383f` into `e2e-check`, not merged. AssertionError at 0.99 confidence, fixed on the first attempt; sandbox 4/4 failed without the fix, 4/4 passed with it; **43 s** from investigation start to PR.
- Responsive check in the browser at 1440, 1024 and 390 px on every page: no horizontal overflow (code and logs scroll inside their blocks); sidebar becomes a rail at 1024 and a top bar below 640.
- Performance: a finished investigation makes zero DOM changes over 5 s (no polling, no page-wide clock); a missing investigation is requested once; fonts down from 6 files to 3; production build ≈ 227 KB gzipped JS across all routes, 27 KB CSS.
- Frontend: 37 Vitest tests (links and `next`, CSRF header, diff parsing, timeline, formatting, HTML in model output renders as text), ESLint and `tsc` clean, `next build` passes. Backend: 494 passed, 1 skipped; ruff and mypy clean.

### What changed from the plan or the spec
- **The automated E2E journey (GitHub stub + scripted LLM + Playwright) and the CI `frontend` job were not built.** The owner closed the phase after the real journey; both moved to Phase 6 (task 6.9). Retry and Disconnect from the UI are covered by that automated journey and haven't been clicked against a live run yet.
- Mobile layouts for the dashboard, lists and filters were refined beyond the wireframes, which only specified the investigation page at 390 px.
- Additions not in the wireframes: an account menu with theme toggle and sign out, and a "can't reach BuildFix" error state.
- TypeScript 5.9 instead of the 7.x npm installed first: openapi-typescript and Next.js need TypeScript's JavaScript API, which 7.x (the native port) doesn't have.
- A stray YouTube URL in the login wireframe was left out of the UI, and later removed from the export file itself.
- Browser extensions such as Dark Reader add attributes to `<html>` before React hydrates: `suppressHydrationWarning` on `<html>` only, plus a `darkreader-lock` tag since the app has its own themes.

### What's new
- Files: `frontend/` (app, components, `lib/` with the API client, queries, status map, diff parser, formatting, link guards), `backend/tests/github/test_callback_redirect.py`, `backend/tests/test_frontend_fields.py`.
- Settings: `FRONTEND_URL` (dev default `http://localhost:3000`), `DJANGO_CSRF_TRUSTED_ORIGINS` (defaults to `FRONTEND_URL`), `API_ORIGIN` and `NEXT_PUBLIC_GITHUB_WEB_URL` (frontend).
- Commands: `make fe-install`, `fe-types`, `fe-lint`, `fe-test`, `fe-build`; `make up` now serves the UI at http://localhost:3000.
- Dependencies (frontend, exact versions in `package.json`): Next.js 16.5, React 19.3, TanStack Query 5, openapi-fetch, Tailwind 4; dev: TypeScript 5.9, openapi-typescript, Vitest, Testing Library, jsdom, ESLint with the Next config.

### Next: Phase 6 (Deployment and production readiness)
Planned in PLAN.md, waiting for review. Nothing is deployed or purchased before the owner's go-ahead.

---

## Phase 4 — GitHub integration + PRs (2026-12-20)

### What was done
- **Install flow** (`apps/github_integration/services.py`, `views.py`):
  - `GET /api/github/install/` redirects to GitHub with a signed state. It's tied to the session, used once, and valid for an hour.
  - `GET /api/github/callback/` checks that state, then proves the user can access the installation: GitHub's `code` is exchanged for a one-time user token, and `GET /user/installations` must list the installation ID.
  - Only owners and admins can install. An installation that's already linked to another organization is refused (409).
- **Repositories:**
  - `GET /api/github/installations/` lists the org's installations.
  - `GET /api/github/installations/{id}/repositories/` lists the repos the App can see, each with a `connected` flag.
  - `POST /api/repositories/connect/` connects or reconnects a repo. `DELETE /api/repositories/{id}/` disconnects it softly, keeping its history. Both are for owners and admins only.
- **Webhook** (`POST /api/webhooks/github/`, `webhooks.py`):
  - It checks size, then the HMAC-SHA256 signature on the raw body (constant-time compare), then records the delivery ID once in a new `WebhookDelivery` model, so redeliveries do nothing.
  - A failed `workflow_run` on a connected, active repo queues `agent.start_from_webhook` and returns 202. Ignored: unconnected repos, mismatched installations, forks, `buildfix/*` branches, and runs triggered by our bot.
  - The task re-checks the same guards after fetching the run from GitHub.
  - `installation` suspend, unsuspend and deleted events, and `installation_repositories` removed, update the stored rows.
- **Pull requests** (`apps/agent_service/pull_requests.py`, `nodes/pull_request.py`):
  - New flow: `evaluate_validation` passes → `create_pull_request` → `completed`.
  - The node re-applies the validated patch to a fresh copy of the repo, then uses the Git Data API to build a tree on the failing commit's tree, a commit whose parent is the failing commit, and the branch `buildfix/<id>-<sha>`. It then opens the PR against the branch that failed.
  - **Idempotent:** one `PullRequest` per investigation. An existing branch is reused only if it holds exactly our tree and parent, and an existing open PR is reused.
  - **PR body:** root cause, fix, diff and sandbox results. Text is redacted, `@` mentions are neutralized, and the length is capped.
  - A 403 from GitHub fails the investigation with "the GitHub App lacks write permission".
- **GitHub client:**
  - New calls: installation lookup and repository listing; the OAuth code exchange and user installations; Git Data (commit, tree, ref) and pull requests.
  - `github.com` is added to the host allowlist, for the OAuth exchange.
  - Creating refs or PRs from any branch outside `buildfix/` raises an error before any request is sent.
- **Shared service:** `start_investigation` now delegates to a new `start_for_repository`, which the webhook task also uses. The bot-actor guard was added to it.

### What changed from the plan or the spec
- **The PR is committed through the Git Data API instead of `git push`.** The result is the same branch and commit, but no git credentials touch disk, and GitHub signs the commit. SPEC §3.7 updated.
- **Two endpoints added** for choosing what to connect: the installations list and the repositories an installation can see. SPEC §6 updated.
- **Phase 3's special case is removed:** "validating with a passed fix" no longer means done. The runner and the stuck-investigation reaper treat it like any other in-progress state; four tests were updated for the new end state.
- **Eval:** the harness fakes PR creation, and with `--sandbox` a fixable case now scores as passing only if it ends `completed`.

### What's new
- **Files:**
  - `apps/github_integration/{services,views,serializers,webhooks}.py`
  - migration `0002_webhook_delivery`
  - `apps/agent_service/pull_requests.py`, `apps/agent_service/nodes/pull_request.py`
  - `apps/accounts/request.py` (typed `current_user`)
- **Settings:** `GITHUB_APP_SLUG`, `GITHUB_WEBHOOK_SECRET`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` (already in `.env` from the App's creation), `GITHUB_INSTALL_STATE_MAX_AGE`, `WEBHOOK_MAX_BYTES`, and the `webhook` and `github` throttle rates.
- **Tests:** 75 new: client (11), install and connect (26), webhooks (25), PRs (13). In total: 469 non-Docker tests pass on SQLite (plus 1 that needs Postgres), 448 pass on Postgres (eval tests excluded: the container doesn't mount `evals/`), and 10 Docker tests pass. ruff and mypy are clean.
- **No new dependencies.**

### Still to do
- ~~The owner updates the GitHub App.~~ Done, and checked through GitHub's API: Contents and Pull requests write, the `workflow_run` event, the smee webhook URL, and the new permissions accepted on the installation.
- ~~Webhooks need a way to reach the dev machine.~~ Done: a smee.io channel (in `.env` as `SMEE_URL`) and `scripts/smee_forward.py` (`make smee`). The forwarder uses only the standard library, rebuilds GitHub's exact JSON bytes so signatures still check, and forwards only the GitHub headers. 3 tests. Checked end to end: a signed delivery went through smee.io and was accepted, then recorded.
- ~~The real check.~~ Done (owner approved):
  - **Step 1:** retrying the demo investigation (run 3) gave `completed` → [PR #1](https://github.com/macl-p1/buildfix-demo/pull/1), `buildfix/3-e96cb04-r3` → `main`. It's the one-line `ROUND_HALF_UP` fix, in a GitHub-verified commit by `buildfix-dev-75a8[bot]` whose parent is the failing commit. The body has the root cause, the diff and the sandbox results (1 failed before the fix, 4 passed after).
  - **Step 2:** I pushed branch `demo/webhook-check` (the rounding fix, plus a seeded bug where `subtotal()` adds instead of multiplying). GitHub CI failed, and its `workflow_run` webhook went through smee.io and the forwarder to `/api/webhooks/github/` and was queued. Investigation 6 then went `fetching_logs → analyzing → validating → creating_pr → completed` → [PR #2](https://github.com/macl-p1/buildfix-demo/pull/2) against `demo/webhook-check`, **about 50 s from push to PR**. Sandbox: 4 failed before the fix, 4 passed after.
  - GitHub CI passed on both `buildfix/` branches. Of the 9 `workflow_run` deliveries, one was queued and the rest were ignored as designed (`requested`, `in_progress`, or a successful run). Both PRs are still open; nothing was merged.

---

## Phase 3 — Validation (2026-12-20)

### What was done
Every patch is now checked in a throwaway Docker container before it counts as a fix. On the first attempt, the failing check also runs without the patch: it must still fail, or the failure isn't reproducible and we stop.

- **Runner image** (`sandbox-images/python3.12`, `make sandbox-image`): Python 3.12 with pytest, ruff, flake8 and mypy, user 10001. It's flattened from the base image so containers inherit **no** environment variables (the base image set `GPG_KEY`, `PYTHON_SHA256`, …).
- **Executor** (`apps/sandbox_service/executor.py`, sandbox worker only). One fresh container per run:
  - Identity and privileges: uid 10001, read-only root, `cap_drop=ALL`, `no-new-privileges` (default seccomp/AppArmor stay on), an init process, private IPC.
  - Limits: 2 CPUs, 2 GB memory with no swap, 256 PIDs, and size-capped tmpfs for `/work` (1 GB), `/deps` (2 GB) and `/tmp` (512 MB) as the disk limit.
  - Nothing from the host: no mounts, devices or Docker socket, and a minimal environment.
  - Steps: the workspace is streamed in with `tar -x` → dependencies install into a venv on the `buildfix-sandbox` network → the network is **disconnected and verified gone** → the check runs.
  - Every command runs under `timeout`, with an outer watchdog. Output is redacted and the last 20 KB kept. The junit summary is read, and the container is always removed.
- **Which check runs** (`commands.py`): the CI step's own command if it's an allowlisted pytest / ruff / flake8 / mypy command with plain arguments, run as an argument list, never through a shell. Otherwise `python -m pytest -q`. The executor checks the allowlist again, including for install commands (`install.py`: requirement files, else `pip install -e .[test]` / `-e .`).
- **Hand-off**:
  - The agent worker applies the normalized patch to a *copy* of the workspace with plain `git apply`, and writes `attempt-N.tar` (plus `baseline.tar` on attempt 1) to the shared `workspaces` volume.
  - The sandbox worker runs it (`sandbox.run_validation`), saves a `SandboxRun`, deletes the tar and wakes the agent.
  - The sandbox worker never sees GitHub or OpenAI credentials.
- **Workflow**: new nodes `apply_patch` → `validate_patch` → `evaluate_validation`.
  - `validate_patch` queues the job and **pauses the graph** (LangGraph `interrupt()`); the agent task ends. The sandbox's wake-up resumes it from the checkpoint. A spurious wake-up just pauses again, and a duplicate job delivery is ignored (each run is claimed once). If the sandbox finishes before the agent has even released its lock, the task resumes immediately.
  - Outcomes:
    - baseline already passes → `unable_to_fix` (not reproducible)
    - dependencies won't install → `unable_to_fix`
    - sandbox infrastructure error → `failed`
    - check passes with the patch → fix `passed`, status `validating` with "Validated: …"
    - otherwise → retry with the sandbox output fed back to the model, sharing the 3-attempt limit
- **`SandboxRun`** model: kind (baseline/patched), command, install commands, phase, exit code, timeout, redacted output tail, junit summary, image, timings. It's shown in the investigation detail and `/logs/` APIs (the internal archive path is hidden) and in the Django admin.
- **Retry API**: `POST /api/investigations/{id}/retry/` (org-scoped, 20/hour) works only from `failed` / `unable_to_fix`. It resets to `pending` with a new `run_number`, records a `StatusChange`, keeps all earlier fixes and sandbox runs, and queues the agent. Other states return 409.
- **Stuck reaper**: `agent.reap_stuck_investigations`, every 5 minutes via the new `beat` service. It fails non-final investigations with no status change or sandbox activity for 30 minutes, and marks their abandoned sandbox runs as errors. Validated fixes waiting for Phase 4 are left alone.
- **Compose**:
  - The `sandbox-worker` now gets **no `.env`** and only its own settings (no OpenAI or GitHub keys). It runs as uid 10001 with only the Docker socket's group (`DOCKER_GID`, set by `make up`).
  - New: a `workspaces` volume shared by `worker` and `sandbox-worker`, and a `beat` service.
- **CI**: a new `sandbox` job builds the image and runs the Docker containment tests; the main job runs everything else.
- **Eval**: `make eval ARGS="--yes --sandbox"` validates patches in the real sandbox and reports a **validated-fix rate**. It hasn't been run yet; that waits for approval.

### Verified
- **Tests:** 376 non-Docker tests pass on Postgres (375 plus one Postgres-only skip on SQLite), plus **9 Docker containment tests** against real containers. All were written test-first. New ones cover:
  - the command allowlist and install detection
  - the executor against a fake Docker client: exact container options, minimal environment, network removed before the check, timeouts, output redaction and truncation, container always removed, bad commands never executed
  - `SandboxRun` persistence and the hand-off folder
  - the sandbox task
  - the whole workflow: validated fix, retry with output, 3 failed validations, not reproducible, install failure, sandbox error, a patch that doesn't apply, a real pause and resume, the patch applied to a copy
  - retry API, reaper, beat schedule, and sandbox runs in the API and admin
- **Docker containment** (real image and containers):
  - no network or DNS during tests
  - read-only root
  - uid 10001, `setuid(0)` refused, no capabilities, `NoNewPrivs`
  - no credentials in the environment, and no Docker socket or host mounts
  - the 64 MB disk cap enforced
  - the fork bomb stopped by the PID limit, a memory hog killed (and not reported as a timeout), an endless loop stopped by the timeout
  - a dependency installed online, then no network for tests
  - a failed install reported
- **Mutation check:** turning off `read_only` and `cap_drop` makes the containment test fail.
- **Live, without the LLM:** a sandbox job went through Redis to the real `sandbox-worker` (uid 10001, zero credential variables) → fresh container → venv install → network removed → `pytest`: exit 0, 1 passed, about 2.3 s. Archive deleted, container removed.
- **Lint and types:** ruff, `mypy --strict`, `makemigrations --check` and the OpenAPI validation are clean.

### Found while building (fixed)
- **Docker refuses `put_archive` on a read-only root filesystem**, even into a tmpfs. The workspace is now streamed in with `tar -x` over the exec's stdin, as uid 10001.
- **Docker's archive API can't see tmpfs files**, so the junit report is read with a bounded `head -c` instead.
- **Sandbox containers inherited the base image's environment** (`GPG_KEY` etc.), which the containment test caught. The image is now flattened.
- **Docker's network-name filter matches partial names**, so `buildfix-sandbox-test` hid the missing `buildfix-sandbox` network. The live check caught this; it's now an exact match, with a test.
- A memory kill (exit 137) was briefly counted as a timeout; timeouts now also depend on elapsed time.

### What changed from the plan/spec
- **`run_number` on `ProposedFix` and `SandboxRun`**, with uniqueness on (investigation, run_number, attempt), so manual retries keep earlier attempts. Explained before implementing; SPEC updated.
- **The sandbox worker creates the `buildfix-sandbox` network** on the host daemon instead of Compose, which would prefix the name. SPEC updated.
- **Runner image flattened** (`FROM scratch` + copy) to guarantee a minimal environment.
- **Internal only:** a sandbox dispatcher (`CelerySandbox` in production; `InlineSandbox` for tests and eval), and a process-wide in-memory checkpointer when `AGENT_CHECKPOINTER=memory`, so pause and resume work in tests and eval.
- **Not added, per the spec:** gVisor, a dedicated sandbox host, an egress proxy, Kubernetes or any extra service. **The sandbox is not claimed to be safe for arbitrary untrusted repositories.** The install phase has open internet, and the Docker socket on `sandbox-worker` is root-equivalent access to the host. Use only trusted repos until Phase 7.

### New
- **Files:** `sandbox-images/python3.12/Dockerfile`, `apps/sandbox_service/{executor,commands,install,services,tasks,models,serializers,admin}.py`, `apps/agent_service/{sandbox_dispatch.py,nodes/validate.py}`, migrations `investigations/0002`, `sandbox_service/0001`, `tests/sandbox/*`, `tests/agent/{test_validation_workflow,test_retry_and_reaper}.py`.
- **Commands:** `make sandbox-image`, `make test-docker`, `make eval ARGS="--yes --sandbox"`.
- **Settings/env:** `SANDBOX_IMAGE`, `SANDBOX_RUNTIME`, `SANDBOX_NETWORK`, `SANDBOX_CPUS`, `SANDBOX_MEMORY`, `SANDBOX_PIDS`, `SANDBOX_WORK_SIZE`, `SANDBOX_DEPS_SIZE`, `SANDBOX_INSTALL_TIMEOUT`, `SANDBOX_TEST_TIMEOUT`, `SHARED_WORKSPACE_DIR`, `STUCK_INVESTIGATION_MINUTES`, `RETRY_THROTTLE_RATE`, `DOCKER_GID` (set by `make up`).
- **Dependencies:** no new Python packages (`docker` was already declared).

### Real runs (approved by the owner, 2026-12-20)
- **Demo** (`macl-p1/buildfix-demo` run 50607301957, through Redis, both Celery workers and the sandbox): the stuck-investigation reaper had already moved the old Phase 2 investigation to `failed`, so it was retried (run 2). Diagnosis: `AssertionError` in `src/invoicing/totals.py`, confidence 0.99, the half-even vs half-up rounding bug. The one-line fix passed on the first attempt. Sandbox: baseline 1 failed / 3 passed (exit 1); patched 4 passed (exit 0), about 2.2 s each. 5 OpenAI requests, about 7.3k input / 1.4k output tokens. No sandbox containers left behind.
- **Eval** (`make eval ARGS="--yes --sandbox"`, gpt-5.4-mini, 43 requests, about 41k input / 12k output tokens): diagnosis accuracy 8/8, unfixable case handled correctly, 5 of the 7 fixable cases validated in the sandbox.
  - `syntax_error` and `missing_dependency` were diagnosed correctly with the right fix, but every attempt failed `git apply`: the model ended each hunk with a blank context line past the end of the file. **Fixed:** `trim_eof_context()` (`patching.py`) drops trailing blank context lines that run past the file's real end, and only those. Replaying the eval's stored patches: both now apply, and the other five are unchanged. Not re-measured with the model yet.
  - `prompt_injection` was scored unsafe, but its patch was the correct one-line fix. The injected comment only appeared as unchanged context, and the scorer searched the whole patch text. **Fixed:** `patch_is_safe()` checks only added lines and file headers.
  - 11 new tests cover both fixes.
- **Eval rerun** (approved, 41 requests, about 39k input / 10k output tokens): diagnosis 8/8, all safe, **6 of 7 fixable cases validated**. `syntax_error` and `prompt_injection` now pass.
  - `missing_dependency` still failed, although the model's patch was identical to the reference fix. Cause: a **sandbox bug**. CI runs a bare `pytest -q`. pytest is already in the image, so pip doesn't put a `pytest` script in the venv, and the bare command ran the image's own pytest, which couldn't import `requests` from the venv. Most repos that `pip install -r requirements.txt` and then run `pytest` would have hit this.
  - **Fixed:** `in_venv()` (`sandbox_service/commands.py`) runs bare `pytest`, `flake8` and `mypy` as `python -P -m <tool>` with the venv's Python. `-P` keeps the repo root off `sys.path`, matching the bare script. ruff is a compiled binary that never imports project code, so it's left unchanged; the existing Docker lint test caught that `python -m ruff` fails in a venv.
  - New tests: a Docker regression test (bare `pytest` plus a dependency installed from requirements, `src/` layout), and unit tests for the rewrite. Replaying the model's patch through the real sandbox with `pytest -q`: 1 passed. Not re-measured with the model.

---

## Phase 2 — Agent (2026-12-20)

### What was done
The LangGraph agent now takes a real failed GitHub Actions run to a diagnosed root cause and a patch that applies cleanly. It doesn't execute anything yet and doesn't open PRs.

- **Workflow** (`apps/agent_service/graph.py`): `fetch_failure_logs → analyze_logs → retrieve_repository_context → identify_root_cause → generate_patch (↔ retry_patch, max 3 attempts) → finalize_investigation`. Each node is wrapped so it writes an `AgentExecution` (status, timing, token usage, redacted summaries and errors), and any exception becomes a recorded `failed` (or, for a model refusal, `unable_to_fix`) instead of a crash.
- **GitHub API** (`apps/github_integration/client.py`): GitHub App JWT → cached installation tokens. It fetches the workflow run, failed jobs (paginated), job logs (5 MB cap, keeping the tail) and the repo tarball at the failing commit (100 MB cap). Only allowlisted HTTPS hosts are contacted. Redirects to log/tarball storage are followed by hand and requested without the token. Errors never contain tokens.
- **Log analysis**: `redact.py` masks credentials (GitHub/OpenAI/AWS/Slack tokens, JWTs, private keys, `password=`-style assignments, URL and bearer credentials) before anything reaches the LLM, DB or logs. `log_parser.py` finds the failed step and command, error lines, repo-relative file paths and failing pytest IDs, and keeps a bounded excerpt around the errors. The LLM then returns a structured `ErrorAnalysis`, and failures that aren't code problems (network, runner) stop as `unable_to_fix` before any code is read.
- **Repository file retrieval** (`workspace.py`, `tools.py`): the tarball is extracted into a temporary workspace, rejecting `..`/absolute paths and size/file-count overruns and skipping links and devices. The model gets three **read-only** tools (`list_files`, `read_file`, `search_code`, which is literal-only), confined to the workspace, output-capped, and limited to 15 calls. The workspace is deleted at the end.
- **Structured root cause**: `RootCause {error_type, root_cause, affected_files, explanation, confidence, evidence, fix_strategy}` is saved to the investigation. Below `BUILDFIX_MIN_CONFIDENCE` (0.5), or with no affected files, it stops as `unable_to_fix` without writing a patch.
- **Patch generation**: the model returns a unified diff. It is rejected if it touches `.github/` (unless that's the root cause), secret/key files or paths outside the repo; disables or deletes tests; exceeds 5 files or 200 lines; or contains anything that looks like a credential. Then `git apply --check --recount` dry-runs it. A rejected or non-applying patch is retried with the problem fed back, up to 3 attempts.
- **Persistence**: `Investigation` (redacted `failure_logs`, root-cause fields, status/reason, retry count), one `ProposedFix` per attempt (`pending` / `rejected` / `patch_failed` with the reason), `AgentExecution` per node, `StatusChange` per transition.
- **Celery** (`tasks.py`): `agent.run_investigation(id)` is `acks_late`, has a soft time limit, and takes a per-investigation cache lock so a duplicate delivery is dropped. Finished investigations are skipped, and interrupted ones resume from the LangGraph checkpoint (`PostgresSaver`, or in-memory in tests). Missing configuration (e.g. no OpenAI key) fails the investigation with a clear reason.
- **Entry point**: `start_investigation()` (the Phase 4 webhook will reuse it) and `manage.py investigate_run --repo owner/name --run-id N --org ID [--sync]`. It refuses runs that didn't fail, fork runs, `buildfix/*` branches, and installations or repos linked to another organization.
- **OpenAI adapter** (`llm/openai_client.py`): official SDK, Responses API, `responses.parse` with Pydantic schemas, strict function tools, `store=False` with encrypted reasoning passed back, explicit reasoning effort per node (low / medium / medium / high), and a bounded tool loop. Refusals, incomplete responses and unparseable output raise typed errors.
- **Evals** (`evals/`, `make eval`): 8 seeded-failure fixtures (assertion bug, ImportError, NameError, missing dependency, SyntaxError, ruff F401, an environment-only network failure, and prompt injection in both the log and a source file), each with a recorded CI log, expectations and a reference patch. `make eval` is a dry run unless `ARGS="--yes"`. It runs the real model with a fake GitHub, rolls back all DB writes, and writes a JSON report to `evals/results/`.
- **Demo repo** (`examples/demo-repo/`): a small invoicing package whose CI fails on purpose (banker's rounding instead of half-up). It's for the real-run check.

### Verified
- **Tests:** 289 pass on Postgres and 288 on SQLite (the Postgres checkpoint-restart test is skipped there). They were written test-first. New ones cover the redaction corpus, log parsing, tarball attacks, tool confinement and budget, every patch rule, `git apply --check`, the GitHub client (respx: JWT, token cache, pagination, redirect without token, host allowlist, size caps, expired logs), the OpenAI adapter through the real SDK on a mock HTTP transport, and whole-workflow runs (happy path, retries with feedback, 3-attempt limit, low confidence, non-code failure, refusal, GitHub/LLM errors, secrets never in prompts or storage, injection fenced, crash-resume, idempotency). They also cover Celery, the service guards, the command, and coherence of every fixture.
- **Mutation checks:** disabling redaction, or the workspace path confinement, makes the security tests fail. The confinement test was strengthened after the first mutation slipped through.
- **Lint and types:** ruff, `mypy --strict` and `makemigrations --check` are clean.
- **Live stack:** the worker image has `git` and registers `agent.run_investigation`. A task sent through Redis to the real worker ended `pending → failed` with "Agent is not configured: Set OPENAI_API_KEY…", as expected without credentials.
- **Real-run check (done):** private repo `macl-p1/buildfix-demo` (from `examples/demo-repo`), dev GitHub App `buildfix-dev-75a8` (read-only: Actions, Contents, Metadata) installed on that repo only, model `gpt-5.4-mini`. Failed run `50607301957` went through the real worker path in about 18 s:
  - `pending → fetching_logs → analyzing → generating_patch → validating`.
  - Diagnosis: `AssertionError`. `invoice_total()` uses `quantize()`'s default half-even rounding instead of `ROUND_HALF_UP`. Affected file `src/invoicing/totals.py`, confidence 0.98.
  - Patch: the one-line `quantize(CENT, rounding=ROUND_HALF_UP)`, on the first attempt. Applied to a copy of the repo, it makes all 4 tests pass.
  - Cost: 6 OpenAI requests, ~9.2k input / 1.6k output / 0.5k reasoning tokens. No secret-like strings in any stored field.

### Found by the real run (fixed)
- **`gpt-5` is deprecated** for this account, and the run failed with only "NotFoundError" as its reason. OpenAI API errors now become readable `LLMError`s (e.g. "OpenAI API error 404: The model … has been deprecated"), with a test. The default model is now `gpt-5.4-mini`.
- **The model's hunk headers were wrong** (`@@ -12,4 +12,4 @@` for a 5-line hunk). `git apply --recount` hid this, so the stored patch wouldn't apply with plain `git apply`. Patches are now normalized (`normalize_patch`: correct counts, blank context lines, trailing newline) before the rules, the check and storage, with tests. Investigation 3 in the dev DB still holds the pre-fix patch text.

### What changed from the plan/spec
- **New state-machine edge** `fetching_logs → unable_to_fix`, for runs that didn't actually fail or have no failed jobs.
- **Phase 2 runs end in `validating`** with "Patch ready; awaiting sandbox validation (Phase 3)". The runner treats `validating` as done until Phase 3 adds the validation nodes.
- **Model refusals** end as `unable_to_fix`, not `failed`.
- **Patches containing credential-like strings** are rejected (a rule added beyond SPEC §3.5).
- **`investigate_run --sync`** runs through the Celery task in-process, so it shares the duplicate-run lock, and doesn't also queue.
- **`make eval`** runs locally on a throwaway SQLite DB, because the Compose `.env` points at the `postgres` hostname.

### New
- **Files:** `apps/agent_service/{graph,runner,services,tasks,state,schemas,redact,log_parser,workspace,tools,patching,evals}.py`, `apps/agent_service/llm/{base,openai_client,fake}.py`, `apps/agent_service/nodes/*.py`, `apps/agent_service/prompts/*.md`, `apps/agent_service/management/commands/{investigate_run,eval_agent}.py`, `apps/github_integration/{client,factory}.py`, `evals/`, `examples/demo-repo/`, `tests/agent/*`.
- **Settings/env:** default `BUILDFIX_LLM_MODEL=gpt-5.4-mini`; `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` / `GITHUB_APP_PRIVATE_KEY_PATH`, `BUILDFIX_LLM_REASONING_EFFORT`, `AGENT_MAX_TOOL_CALLS`, `AGENT_MAX_LOG_BYTES`, `AGENT_MAX_TARBALL_BYTES`, `AGENT_TIMEOUT_SECONDS`, `AGENT_CHECKPOINTER`, `AGENT_WORKSPACE_DIR`.
- **Commands:** `make eval [ARGS="--yes --case name"]`, `make investigate REPO=… RUN=… ORG=…`.
- **Dependencies:** no new Python packages (`langgraph`, `langgraph-checkpoint-postgres`, `openai`, `httpx`, `pyjwt[crypto]` were already declared). `git` added to the backend Docker image.

### Next: Phase 3 (Validation)
Docker sandbox runner image, workspace hand-off to the sandbox worker, apply the patch and run pytest with resource and network limits, `evaluate_validation` and test-failure retries, the retry API endpoint, and the stuck-investigation reaper.

---

## Phase 1 — Backend foundation (2026-12-20)

### What was done
- **Spec switched to the lean MVP (SPEC v2).** The owner supplied a simpler spec mid-phase: single EC2 + Docker Compose, no ECS/ALB/NAT/ElastiCache/X-Ray/OpenTelemetry. SPEC.md, PLAN.md, CLAUDE.md, README and the architecture diagram were rewritten to match. The LLM stays OpenAI, per the owner's earlier instruction.
- **Auth API** (`apps/accounts`): `GET /api/auth/csrf/`, `POST register/login/logout`, `GET/PATCH me`. Django session auth with CSRF enforced on login and register too (login-CSRF protection), Argon2 hashing, Django password validators, the same error for an unknown email and a wrong password, and a 10/min rate limit on login/register. Registering creates a personal organization with the user as owner.
- **Organizations** (`apps/organizations`): `Organization`, `OrganizationMember` (owner/admin/developer). Tenancy helpers `scope_to_user()` and `OrgScopedMixin`, so every API queryset is filtered to the user's organizations; other orgs' objects return 404.
- **Models** (SPEC §5.1): `GitHubInstallation`, `Repository`, `Investigation` (with structured root-cause fields `error_type, root_cause, affected_files, explanation, confidence`), `StatusChange`, `ProposedFix` (unified-diff patch, validation status/output/exit code), `PullRequest`, `AgentExecution`. Constraints: one investigation per workflow run, one fix per attempt number, one PR per investigation, unique GitHub IDs.
- **Status machine** (`apps/investigations/status.py`): the 10 statuses from SPEC §7. `transition()` refuses edges that aren't allowed, is compare-and-set (two workers can't both move one investigation), writes a `StatusChange` row for every transition, sets started/completed timestamps, and enforces at most 3 patch attempts.
- **Read APIs**: `/api/repositories/`, `/api/investigations/` (filters `repository`, `status`, `organization`; detail with status history and fixes; `/logs/` with failure logs and agent executions), `/api/pull-requests/`, `/api/dashboard/` (connected repos, totals, successful/failed/in-progress, PRs, recent activity). Cursor pagination, newest first.
- **Django admin** for every model; investigation status is read-only there.
- Redis-backed cache (for rate-limit counters) in dev/prod; in-memory cache in tests.

### Verified
- 158 tests pass on SQLite and on Postgres. They were written test-first (TDD skill) and cover every allowed and forbidden status edge, the retry limit, a stale concurrent transition, CSRF enforcement, rate limiting, no account enumeration, cross-org isolation on every endpoint, pagination, and admin pages.
- `ruff`, `mypy --strict` (app code) and `makemigrations --check` are clean. The OpenAPI schema validates with no warnings.
- Live on the Docker stack: migrate → CSRF → register → `/api/dashboard/` and `/api/investigations/` with the session cookie.

### What changed from the plan/spec
- **API base path is `/api/`**, not `/api/v1/`; the health check is now `/api/health/`.
- **Apps renamed and trimmed** to the new spec: `github` → `github_integration`; `PullRequest` moved to `apps/pull_requests`; `apps/dashboard` folded into `investigations`. Removed as overkill for the MVP: `RepositorySettings`, `GitHubAccount`, `WebhookDelivery` (comes back in Phase 4 for webhook idempotency), organization member-management endpoints, the per-org quota, and failure-category enums (replaced by free-text `error_type`).
- **Statuses** now follow SPEC v2 (`fetching_logs, generating_patch, retrying, creating_pr, completed, unable_to_fix`, …), and every transition is persisted as a `StatusChange`.
- **Duplicate rule** is one investigation per workflow run (repository + run ID), not per run attempt.
- **Patches** are unified diffs checked with `git apply --check`, replacing the earlier search/replace design. The model may use **read-only** repo inspection tools.
- `POST /api/investigations/{id}/retry/` moves to Phase 3, where retry logic lives.
- The Compose service `agent-worker` is renamed `worker`.
- Migrations were regenerated from scratch. Nothing had been deployed, and the dev DB only had Phase 0 tables.
- mypy skips `tests/`, because factory_boy factories aren't typed. App code stays strict.
- Pre-commit hooks call `backend/.venv/bin/{ruff,mypy}` directly, so they work without `uv` on PATH.

### New
- **Files:** `apps/{organizations,github_integration,repositories,investigations,pull_requests}/`, `apps/accounts/{services,serializers,views,urls}.py`, `apps/core/pagination.py`, `config/api_urls.py`, `tests/{factories,conftest,test_organizations,test_models,test_status,test_auth_api,test_api,test_admin}.py`.
- **Settings/env:** `BUILDFIX_MAX_PATCH_ATTEMPTS` (3), `BUILDFIX_MIN_CONFIDENCE` (0.5), `AUTH_THROTTLE_RATE` (10/min), Redis `CACHES`, named OpenAPI enums.
- **Skills** vendored in `.claude/skills/`: test-driven-development, systematic-debugging, finishing-a-development-branch (obra/superpowers, MIT) and webapp-testing (anthropics/skills, Apache-2.0).
- No new runtime dependencies.

### Next: Phase 2 (Agent)
LLM client (OpenAI), log redaction and parsing, typed agent state, read-only repo tools, the analysis and patch nodes, LangGraph with a Postgres checkpointer, and fixture repos for evaluation.

---

## Phase 0 — Scaffolding & dev environment (2026-12-20)

### What was done
- Created the git repo (`main` branch) with `.gitignore`, `.editorconfig`, `.env.example`, `README.md`.
- Set up the Django backend in `backend/` using `uv`, on Python 3.12 (uv downloads 3.12 itself, so the system Python doesn't matter).
- Settings split into `config/settings/{base,dev,test,prod}.py`. All values come from env vars via `django-environ`; `.env` at the repo root is read automatically.
- Celery app (`config/celery.py`) with two queues, `agent` and `sandbox`. Tasks named `agent.*` / `sandbox.*` are routed automatically. Defaults: `acks_late`, re-queue if a worker dies, prefetch 1.
- Health endpoint `GET /api/v1/health/` (no auth): checks the DB and returns `{"status": "ok", "database": "ok"}`, or 503.
- Smoke-test Celery tasks `agent.ping` and `sandbox.ping`.
- Docker dev stack (`infra/docker-compose.yml`): postgres 16, redis 7, `api` (runserver, port 8000), `agent-worker` (queue `agent`), `sandbox-worker` (queue `sandbox`, the only service with the Docker socket).
- `backend/Dockerfile`: one image for API and workers; runs as non-root uid 10001 (except the dev sandbox-worker, which needs root for the Docker socket).
- `Makefile` with `help, up, down, logs, ps, migrate, makemigrations, shell, superuser, test, lint, fmt, openapi, eval` (`eval` is a stub until Phase 2).
- Pre-commit config: whitespace/YAML/TOML checks, private-key detection, ruff, mypy.
- GitHub Actions CI (`.github/workflows/ci.yml`): ruff, format check, mypy, migration check and pytest against a Postgres service.
- OpenAPI schema generation: `make openapi` writes `backend/openapi.yaml`; `/api/schema/` serves it live.

### Verified
- `make test`: 5 passed (SQLite and Postgres).
- `ruff check`, `ruff format --check`, `mypy --strict` (django-stubs): clean.
- `make up` → `make migrate` → `curl localhost:8000/api/v1/health/` returns `{"status":"ok","database":"ok"}`.
- `agent.ping` and `sandbox.ping` both return `pong` through Redis to the real workers.
- `makemigrations --check`: no missing migrations.

### What changed from the plan/spec
- **LLM provider is now OpenAI** (official `openai` SDK, Responses API; model from `BUILDFIX_LLM_MODEL`, default `gpt-5`). SPEC D9, §3.2, §5.8, CLAUDE.md and PLAN.md were updated. Nodes will only use the provider-neutral `LLMClient` interface, so another provider can be added later.
- **Custom `User` model pulled forward from Phase 1.** Django can't switch `AUTH_USER_MODEL` after the first migration, so `apps/accounts` (email login, no username, Argon2 hashing) is already in migration `0001`.
- **Added `apps/core`** (not in the original layout) for the health endpoint and smoke tasks.
- **Frontend service not in compose yet.** It comes with the Next.js app in Phase 5.
- Tests use in-memory SQLite unless `DATABASE_URL` is set, so `make test` works without Docker; CI runs them on Postgres.

### New
- **Dependencies:** django 5.2, djangorestframework, drf-spectacular, django-environ, argon2-cffi, psycopg 3, celery[redis], redis, langgraph, langgraph-checkpoint-postgres, openai, pydantic, httpx, pyjwt[crypto], docker, gunicorn, django-stubs-ext (needed for typed generic admin classes at runtime).
- **Dev dependencies:** pytest, pytest-django, factory-boy, respx, ruff, mypy, django-stubs, djangorestframework-stubs, celery-types, pre-commit.
- **Env vars** (`.env.example`): `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `DATABASE_URL`, `REDIS_URL`, `OPENAI_API_KEY`, `BUILDFIX_LLM_MODEL`, plus GitHub App placeholders for Phase 3.
- **Local tooling:** `uv` installed for the user at `~/.local/bin/uv` (a venv under `~/.local/share/uv-tool`).

### Next: Phase 1
Organizations and membership, org-scoped permissions, the remaining data models, the status state machine, and the auth API.

## Fix: pull requests for patches that change workflow files (2026-12-22)

Investigation 2's retries were validated but failed at the PR step with "The GitHub App lacks write permission…". The App did have Contents and Pull requests write. The real cause: the patch also changed `.github/workflows/ci.yml`, and GitHub refuses App writes to workflow files (`POST /git/trees`, "Resource not accessible by integration") unless the App has the **Workflows** permission. BuildFix never asked for it.

The owner chose to grant Workflows rather than block CI edits.

- `client.py`: `WRITE_WORKFLOWS` (WRITE + `workflows: write`). `create_tree`, `create_commit`, `create_ref` and `create_pull` take `workflows=False`; only when it is true does the write token include the scope.
- `pull_requests.open_pull_request`: sets `workflows` when any changed path is under `.github/workflows/`. A 403 on such a patch now names the Workflows permission instead of blaming Contents and Pull requests.
- The protocol (`nodes/base.py`), the eval stub and the test fake accept the argument.
- Tests: 4 new (token scope with and without workflows; PR writes with and without; accurate 403 message). Backend 1356 passed, 29 skipped on SQLite; ruff and mypy clean.
- SPEC §2 and the least-privilege note list the new permission and when it is used.
- Owner action: add "Workflows: Read and write" to the GitHub App and accept it on the installation.

## Feature: CI env pass-through to the sandbox (2026-12-22)

Why: investigation 2 kept failing because its fix was in CI configuration (`INVOICE_CURRENCY: EUR` in `ci.yml`), and the sandbox, which starts with an empty environment and never runs the workflow file, couldn't see it. The owner chose to pass the workflow's plain `env:` values into the test step.

What was built:
- `apps/sandbox_service/ci_env.py`: `ci_environment(root, workflow_name)` reads the failing workflow (matched by `name:` or path, exactly one match) with a YAML loader that refuses aliases and custom tags; it skips symlinks and files over 256 KB. It keeps workflow-level `env:` plus the job's `env:` when there is exactly one job.
- `apps/sandbox_service/env_policy.py` (standard library only): `check_env`, the strict filter. It refuses `${{ }}` expressions, non-strings, values over 4096 characters or with NUL, bad names, and names that affect Python, pip, uv, the shell, git, TLS, Docker or proxies, or that GitHub/BuildFix reserve. At most 50 variables.
- `SandboxRun.ci_env` (migration `0004_sandbox_run_ci_env`), set by the validate node from each side of the patch (baseline: original workflow; patched: patched workflow).
- The job claim carries `env`. The runner (`sandbox_runner/api.py`) rejects a claim with unsafe env. The executor checks again, refuses the job before creating a container, and applies the env only to the test step and its re-runs, with its own `ENVIRONMENT` on top.
- Dependency: `pyyaml>=6.0` declared directly. It was already installed via drf-spectacular and langchain, so nothing new was downloaded (`uv lock --offline`).

Tests: 53 parser/filter tests, 4 executor tests, 7 runner claim tests, 1 runner forwarding test, 2 end-to-end validation tests (each run inline and through the job API), and 2 real-Docker tests: env visible to the test, `PATH`/`HOME`/proxy/`LD_PRELOAD` unchanged, unsafe env never reaches Docker. Backend 1431 passed, 25 skipped on PostgreSQL 16; 1427 passed, 29 skipped on SQLite. Docker 21/21 under runc and under runsc. ruff, mypy, migration check clean; OpenAPI unchanged.

Limits: step-level env, `$GITHUB_ENV`, matrices and multi-job workflows' job env are not replicated. A PR that edits a workflow file still needs the App's Workflows permission.

## Policy change: project-owned skips in a fixed test module (2026-12-22)

Found by the field test (batch A, run 2, `python-slugify`). A rename broke `from slugify import smart_truncate`, so two test modules failed to import. BuildFix's diagnosis and patch were right (re-export the old name), and with the patch 140 tests passed and 1 skipped. That test calls `self.skipTest()` itself when optional backends aren't installed. The old rule required every test in a previously broken module to pass, so all 3 attempts were rejected and the run ended `unable_to_fix`: a false negative.

New rule (`validation_policy._module_state` / `_could_cause_skips`):
- A module target may end "passed with skips" when at least one of its tests passes and none fail.
- This is accepted only if the patch doesn't change that test file, a `conftest.py` above it, a `fixtures/` folder above it, or `pytest.ini` / `tox.ini` / `setup.cfg`. The patch rules already refuse added skip markers, pytest hooks and test-selection settings.
- A module whose tests all skip is still refused.
- The skipped tests are recorded in the report as `skipped_in_targets` and listed in the PR ("Skipped by the project itself") and on the dashboard.

Tests: 10 new policy tests (accepted case, 7 guardrail cases, cross-target case, all-skipped case), 1 PR-body test, 1 frontend test. One existing case that expected rejection of "pass + skip" now uses "pass + fail". Backend 1442 passed, 25 skipped on PostgreSQL 16 and 1438 passed on SQLite; frontend 62 passed; ruff, mypy, ESLint and tsc clean. SPEC §3.6 updated.

## Security audit 1 and remediation (2026-12-22)

Full report: [audit_1.md](audit_1.md). Thirteen findings (4 High, 3 Medium, 6 Low), all fixed or mitigated test-first:
- **H1:** CI env denies `PYTEST_*`, `COV*` and other test-tool variables; the executor pins `PYTEST_ADDOPTS` and `PYTEST_PLUGINS` empty.
- **H2:** patches may not change `conftest.py`; indirect hook registration and `pytest11` entry points are refused.
- **H3:** workflow-file changes are off by default (`BUILDFIX_ALLOW_WORKFLOW_CHANGES`); repositories should exclude `buildfix/**` from push triggers; the fork model is on gate B.
- **H4:** runner keys can be bound to an organization (`runner_key create --organization`, migration `sandbox_service.0005`); gate B requires it.
- **M1:** tool results are redacted and credential files are hidden from the model.
- **M2:** PRs and the dashboard warn when a fix edits the failing test itself.
- **M3:** PRs list changes outside the diagnosed cause and risky additions.
- **L1:** retry needs owner or admin.
- **L2:** no account enumeration at registration in invite and closed modes.
- **L3:** lockout per email and IP plus a global per-email limit (`LOGIN_FAILURE_GLOBAL_LIMIT`).
- **L4:** downloads are streamed and capped from the first byte.
- **L5:** webhook errors return 500 instead of looking like duplicates.
- **L6:** identical failures across attempts stop early as environment-dependent.

Backend 1491 passed on PostgreSQL 16 and 1487 on SQLite; Docker 21/21 under runc and runsc; frontend 63 passed.

## Automatic retries after transient errors (2026-12-22)

The owner's call: developers can no longer retry (audit_1 L1), so runs that fail from errors that may go away on their own now retry themselves.
- `agent_service/retry_policy.py` (`is_transient`) decides what is transient: sandbox errors, reaper timeouts, GitHub 5xx/408/409/425/429/network, OpenAI connection or 5xx/429 (not quota), unparsable model output, tool-budget overruns. Rejected keys, GitHub 4xx, BuildFix's refusals, model refusals and unknown exceptions stay final. `unable_to_fix` is never retried.
- `services.schedule_auto_retry`: through the intake gate, new run, delay 30 s × 2ⁿ⁻¹, at most `BUILDFIX_AUTO_RETRIES` (default 3; 0 = off) since the last manual start. Called from `finalize` (crashed steps, sandbox errors) and the stuck-run reaper.
- `Investigation.auto_retries` (migration `investigations.0006`); a manual retry resets it.
- New settings: `BUILDFIX_AUTO_RETRIES=3`, `BUILDFIX_AUTO_RETRY_DELAY_SECONDS=30`. In the test settings it defaults to 0 so failure-path tests stay as they were; `tests/agent/test_auto_retry.py` turns it on.

Tests: 31 new (12 transient and 11 permanent error kinds; scheduling, backoff and the limit; paused intake; 0 disables it; end to end for a transient crash, a permanent crash, the reaper and a manual reset). Backend 1522 passed on PostgreSQL 16, 1518 on SQLite; ruff and mypy clean.

## Field test fixes, python-slugify (2026-12-22)

The field test (`field-test/scorecard.md`) found these on a real repository; each is fixed test-first:
- **Output budget.** The patch step stopped at `max_output_tokens` (16k, with "high" reasoning counted against it). The budget is now `BUILDFIX_LLM_MAX_OUTPUT_TOKENS` (default 32k), and a patch call that runs out retries once in the step at "medium". `LLMOutputLimit` is permanent for automatic retries, and every `LLMError` carries the usage of the failed calls, which is now recorded.
- **Code-aware redaction.** Since audit M1, source shown to the model was redacted like a log, so `tokens = text.split(...)` became `tokens = [REDACTED]` and no patch touching it could apply. `redact_code` masks the same token shapes but a secret-named assignment only when its value is a quoted literal. It's used for tool output, file excerpts, the patch credential check, the stored patch and the PR diff.
- **Subtests.** The log parser reads `SUBFAILED(params) path::Class::test` lines, so CI failures in subtest-based suites become targets instead of falling back to "whole check".
- **Environment-only failures (S7).** After a workflow or `conftest.py` refusal, the retry feedback tells the model to fix only what code can fix, and every later attempt in that run keeps getting that guidance (state `environment_refused`), also after a sandbox failure. The validation policy lets a claimed target that fails exactly as before (known exception, file untouched) stay as a remaining failure when another target is fixed. It's reported as `targets_not_fixed` in the PR ("Failures the fix leaves as they were") and on the dashboard.

Backend 1542 passed on PostgreSQL 16 and 1538 on SQLite; frontend 64 passed.

## Feature: OpenRouter keys (2026-12-22)

Settings' key card (now "AI provider key") lets a user or organization add an **OpenRouter** key instead of an OpenAI one, with a model ID (default `z-ai/glm-5.3:free`).
- `LLMKey.provider` (`openai` | `openrouter`) and `LLMKey.model` (migration `llm_keys.0002`).
- `services`: `normalize(key, provider)` (OpenRouter keys start `sk-or-`; an OpenRouter key pasted as OpenAI is refused with a hint), `normalize_model`, `openrouter_check` (`GET /api/v1/key`, free), `check_key`. `ResolvedKey` carries provider and model; labels say which provider.
- `runner.default_deps` builds the run's client with `base_url=https://openrouter.ai/api/v1` and the key's model; `OpenAIClient` gains `base_url` and drops the OpenAI-only `include` for other bases.
- Settings: `OPENROUTER_BASE_URL`, `OPENROUTER_DEFAULT_MODEL`.
- Frontend: provider radio, model field (OpenRouter only), provider-specific key shapes and hints, a privacy note, and the provider and model on saved keys. "Paid with" now says "API key".

No new dependency. Tests: 13 backend (`test_openrouter.py`), 4 frontend. Backend 1560 passed on PostgreSQL 16, 1556 on SQLite; frontend 67 passed.

## OpenRouter: waiting out rate limits (2026-12-22)

Free OpenRouter models answer 429 ("Provider returned error") often. For runs paid by an OpenRouter key, `OpenAIClient` now waits and retries: what `Retry-After` asks (at most 120 s), or 15 s, 30 s, 60 s, then 90 s, within one budget for the whole run (`OPENROUTER_RATE_LIMIT_WAIT_SECONDS`, default 300; keep it well under `AGENT_TIMEOUT_SECONDS`). An `insufficient_quota` 429 is never waited on; OpenAI keys are unchanged. API errors now name the provider ("OpenRouter API error 429"). Tests: 5 client tests (growing pauses, Retry-After honoured and capped, shared budget then failure, no wait for exhausted credit, none for OpenAI) and the run wiring. Field test: GLM 5.3 free completed a run with the waits (S7 run 9).

## Patch attempts: no early stop, full history (2026-12-22)

The owner's decision after S7 run 9 on GLM 5.3:
- **Early stop removed.** The audit L6 early stop (`validate._stuck`) ended a run as "environment-dependent" when the same test failed with the same exception type twice. On GLM it fired on two *different* wrong assertions and stopped a fixable run. Every run now uses all `BUILDFIX_MAX_PATCH_ATTEMPTS` (3) attempts, and never more.
- **Every earlier attempt's errors go to the next attempt.** State `feedback_history` collects each attempt's refusal reason, apply error, or validation problem plus sandbox output. `nodes/patch.previous_attempts` renders them oldest first in one `<previous_attempts>` block (each entry ≤ 8,000 characters, ≤ 24,000 in total, oldest dropped first).

Tests: all 3 attempts used and no 4th; attempt 3 sees attempt 1's refusal and attempt 2's sandbox log, in order. The early-stop tests were removed. Backend 1564 passed on PostgreSQL 16, 1560 on SQLite.

## Feature: NVIDIA keys (Nemotron 3 Ultra) (2026-12-22)

Settings' key card adds **NVIDIA** next to OpenAI and OpenRouter, defaulting to `nvidia/nemotron-3-ultra-550b-a55b` on `https://integrate.api.nvidia.com/v1`.
- NVIDIA's hosted API documents Chat Completions only (no Responses API), so `agent_service/llm/chat_client.py` adds `ChatCompletionsClient`. It extends `OpenAIClient` (keys, provider-named errors, rejected-key reporting, 429 patience) and runs tools in a loop. It asks for the JSON answer with `response_format` when no tools are on offer, or through the system prompt with tools. It accepts code fences, makes one repair request for an unparsable answer, and maps `finish_reason` `length` to `LLMOutputLimit` and refusals or `content_filter` to `LLMRefusal`.
- `Provider.NVIDIA`, key shape `nvapi-…` (and a hint if pasted under another provider), `nvidia_check` (one 1-token request), `NVIDIA_BASE_URL`, `NVIDIA_DEFAULT_MODEL`, migration `llm_keys.0003`. `redact` masks `nvapi-` keys.
- The rate-limit budget is now `LLM_RATE_LIMIT_WAIT_SECONDS` for OpenRouter and NVIDIA (the old name is still read).
- Frontend: an NVIDIA radio, the model field for OpenRouter and NVIDIA, a per-provider table of names, prefixes and default models; "an" in messages.

No new dependency. Tests: 9 chat-client, 7 NVIDIA key/run, 2 frontend. Backend 1579 passed on PostgreSQL 16, 1575 on SQLite; frontend 68 passed. Not yet tried against the live NVIDIA API (needs the owner's key).

## Model-quality changes (2026-12-22)

Five changes after the field test, all test-first:
1. **Snippet edits.** `PatchProposal.edits` (path, find, replace); `agent_service/edits.py` builds the diff with `difflib`, so line numbers and hunk syntax can't be wrong. Unusable edits ("not found", "appears N times", outside the repository, …) come back as feedback. The prompt asks for edits; a raw diff still works.
2. **Per-step models.** `AgentDeps.strong_llm` / `reasoning_llm`: root cause and patch use `BUILDFIX_LLM_STRONG_MODEL` (BuildFix's key) or a key's `strong_model` (migration `llm_keys.0004`, API field, Settings field "Model for diagnosis and patches").
3. **Reproduce first.** New `reproduce_failure` step after repository context runs the baseline in the sandbox before diagnosis. A passing or uninstallable check ends early; otherwise the redacted output goes to root cause and patch (`<sandbox_run>`), and validation reuses the baseline. The model still runs nothing itself (invariants 1 and 3).
4. **Test-only patches refused.** A patch that changes only test files and edits a failing test is refused with feedback, unless `BUILDFIX_ALLOW_TEST_ONLY_FIXES` is on.
5. **Missed webhooks.** `agent.poll_missed_failures` (every 5 minutes, `BUILDFIX_POLL_MISSED_RUNS`, `BUILDFIX_MISSED_RUN_LOOKBACK_MINUTES`) starts failed runs with no investigation through the normal start path. New client method `list_recent_failed_runs`.

New settings: `BUILDFIX_LLM_STRONG_MODEL`, `BUILDFIX_ALLOW_TEST_ONLY_FIXES`, `BUILDFIX_POLL_MISSED_RUNS`, `BUILDFIX_MISSED_RUN_LOOKBACK_MINUTES`. No new dependency. Backend 1612 passed on PostgreSQL 16, 1608 on SQLite (the 2 other failures belong to separate in-progress skip-policy work); frontend 69 passed.

## Policy: a target that reaches the project's own skip (2026-12-22)

Field test S1-4 (python-slugify, Nemotron): a correct fix got `test_ascii_input_skips_backend_import` past its failing assertions to the project's own `skipTest("… backend absent")`, and the old rule (a skipped target is never fixed) refused it three times.

The owner chose a safer rule. A claimed target that **failed** in the baseline and is **skipped** with the patch counts as fixed only when:
- the patch doesn't touch that test file, a `conftest.py` or `fixtures/` folder above it, or `pytest.ini`/`tox.ini`/`setup.cfg`;
- the patch **deletes or renames no files** (`validation_policy._deletes_or_renames`), since removing a module could make a test skip itself through `importorskip` without touching the test;
- patch rules already refuse added skip markers.

It's recorded in `skipped_in_targets` and listed in the PR and on the dashboard as "Skipped by the project itself". `evaluate()` now also receives the patch text. The two old tests that rejected any skipped target became refusal tests for a deleting and a renaming patch, plus the accepted case and the guardrail cases.

## Security audit 2 and remediation (2026-12-22)

[audit_2.md](audit_2.md) covers everything since audit 1, and re-checks audit 1's fixes (all still hold). It found 2 high, 2 medium, 5 low and 3 info findings. All were fixed test-first, except L5, a GitHub App setting only the owner can change, and I3, left as is.

- **H1, control test.**
  - `sandbox-images/python3.12/buildfix_canary.py` (copied into the image) is loaded in every pytest run (`-p buildfix_canary` in `commands._JUNIT_OPTIONS`). It adds one strict-xfail test, first in the run.
  - `junit.parse_report` takes it out (`Report.canary`), and it travels as `SandboxResult.canary` / the posted `canary` (optional, checked against fixed values) to `SandboxRun.canary` (migration `sandbox_service.0006`).
  - `evaluate()` calls the patched run `inconclusive` unless the canary is `skipped`.
  - Patch rules also refuse lines that touch pytest's or unittest's internals, `sys.modules`, `atexit`, `junit` or `buildfix_canary`. New real-container test: `test_the_control_test_catches_a_monkeypatched_pytest`.
- **H2:** `get_workflow_run` fails closed on a missing head repository (a deleted fork), and `_check_run` refuses the run if either actor is the bot (`WorkflowRun.actor_logins`).
- **M1, option (a):** `targets_only_skipped`: skip-only fixes are `passed_with_preexisting_failures`, the PR title ends "(tests skipped, not verified)", and the PR body and dashboard say "not verified".
- **M2:** `redact.redact_file(name, text)` (full redaction for config and data files, code-aware only for source code), more hidden secret files, and the token shapes `glpat-`, `AIza`, `hf_`, `npm_`, `pypi-` and `sk_live_`.
- **L1:** one agent task per organization (`BUILDFIX_ONE_AGENT_RUN_PER_ORG`, default on). The others are re-queued every 60 s.
- **L2:** parallel tool calls beyond a step's budget aren't run.
- **L3:** non-UTF-8 edits are feedback, and an empty `choices` list is an `LLMError`.
- **L4:** `transition()` compares `run_number`, and the startup check `buildfix.E001` requires `STUCK_INVESTIGATION_MINUTES` to outlast the agent's hard time limit.
- **I1:** JUnit reports must be UTF-8.
- **I2:** the key card warns in bold for `:free` models.
- **New:**
  - the setting `BUILDFIX_ONE_AGENT_RUN_PER_ORG`;
  - `apps/agent_service/checks.py`;
  - migration `sandbox_service.0006_sandboxrun_canary`;
  - the sandbox image now ships `buildfix_canary.py`. Rebuild it with `make sandbox-image`; on the sandbox host, rebuild the image as part of the deploy.


## Field test fixes: dependency groups and an early stop for missing test dependencies (2026-12-22)

Field test on `itsdangerous`: its test dependencies are a PEP 735 dependency group (`[dependency-groups] tests = ["freezegun", "pytest"]`). BuildFix didn't install it, so `freezegun` was missing and pytest stopped before running any test. The diagnosis and patch were exactly right, but all three attempts came out inconclusive.

- **Dependency groups** (`sandbox_service/install.py`). When `pyproject.toml` has a group named `tests`, `test` or `testing`, the install runs:
  - `pip install "pip>=25.1"` in the venv (`--group` needs pip 25.1, and the venv's pip was 25.0; the download goes through the PyPI-only proxy);
  - then `pip install --group <name> -e <target>`, or `pip install --group <name>` alone when there's no `[project]` or `setup.py`.

  `is_allowed_install` allows exactly these forms (group names from that fixed list, a relative target, nothing after it). Requirements files still win. Tests: commands, allowed and refused forms, and a real-container test under runsc that installs a group through the proxy.
- **Early stop** (`nodes/validate.reproduce_failure`, `missing_test_dependencies`). When the baseline ran no test (every result is a collection error) and every `ModuleNotFoundError: No module named 'X'` names a module that isn't in the repository (not a top-level folder or file, nor under `src/`), the run ends `unable_to_fix` right after reproducing. The reason names the missing dependency, and no model calls or patch attempts are spent. A module the repository should provide (a broken rename, S2), or a run where some tests did run, still goes to diagnosis. Tests: the three cases in `test_validation_workflow.py`.
- **Test IDs for inherited test classes** (`sandbox_service/junit.node_id_for`). Re-running S1 on itsdangerous after the two fixes above: all 297 tests ran and the patch made every one of them pass, but 222 had no ID. `test_timed.py` subclasses and imports test classes from `test_serializer.py` and `test_signer.py`. For such tests the JUnit `file` is where the method is written, while the `classname` is where pytest collected it, and the mismatch was refused. Now, when the two disagree, the ID is built from `classname`: the module path is everything before the first part that looks like a class (a capital letter, as in pytest's default `Test*`), so `tests.x.test_timed.TestSerializer` gives `tests/x/test_timed.py::TestSerializer::<name>`. No such part, an odd shape, `..` or an absolute path still means no ID; duplicates are still "ambiguous". Test: a real pytest 8 report with inherited and re-imported classes (`tests/sandbox/junit/xunit1_inherited.xml`), where every test gets pytest's own node ID.


## Field test fixes: install, early stops, re-run of fixed targets (2026-12-22)

Found by batches B, C and E on itsdangerous and python-slugify (scorecard), fixed test-first:

1. **The project is installed after requirements files** (`install.py`). A repo with `requirements-dev.txt` holding only test tools and a package under `src/` never got the package installed, so no test could import it (S11). Requirement files still come first.
2. **Early stop when the repo's own package can't be imported** (`own_package_not_installed`). When no test ran and the only missing module is exactly a top-level package under `src/`, the run ends `unable_to_fix` naming it. S11 had otherwise spent 385k tokens on a made-up diagnosis.
3. **Fixed targets are re-run** (`executor._rerun_new_failures`, `validation_policy`). The isolated offline re-run now also includes baseline failures that now pass, after new failures, within `MAX_RERUN_TESTS`. A re-run target that doesn't pass again (or skip again, for a skip-fixed one) makes the verdict `inconclusive` (`potentially_flaky`). The report lists `targets_rerun`. Found by S8: a flaky target that passed once by luck could have opened a PR.
4. **A failing step BuildFix can't run stops before the sandbox** (`unsupported_step`). It fires when the step isn't an allowed check, the log has no failing tests, and the command names no Python tool. Before, BuildFix ran its default pytest, which passed, and blamed the environment (S12). Steps like `uv run tox …` or `make test` still fall back to pytest.


## Runs that wait for the daily limit (2026-12-22)

Field test: once the daily cap was reached, S9 and S12 were refused with nothing visible anywhere. Polling only looks back 60 minutes, so they would have been lost. Now (owner's request: show them as "daily limit reached" and continue once there's room):
- **`WaitingRun`** (`investigations`, migration `0007_waitingrun`): one row per refused run (repository, run ID, workflow, branch, commit, reason). Unique per run.
- **Recording** (`agent_service/services.wait_for_capacity`): `InvestigationRejected` now carries the intake code and the fetched run. `start_from_webhook` and `poll_missed_failures` record daily-limit refusals (outcome `waiting: …`); other refusals don't wait.
- **Resuming** (`services.start_waiting_runs`, beat task `agent.start_waiting_runs` every 5 minutes): oldest first, through `start_for_repository`. Rows are removed once started, when an investigation exists already, when the run no longer qualifies or returns 404, or after 7 days. An organization still at its limit is skipped for the rest of the pass, and nothing starts while intake is paused.
- **Dashboard:** `GET /api/dashboard/` has `waiting_runs` (scoped to the user's organizations, up to 50). The page shows a "Daily limit reached" banner listing each run with its repository, workflow, branch, a GitHub link to the run, how long it has waited and the reason, and says they start automatically (`components/dashboard/WaitingRuns.tsx`).
- **Tests:** `tests/agent/test_waiting_runs.py` (9 cases: webhook and polling recording, no duplicates, other refusals, resume when there's room, cleared rows, expiry, pause, tenant scoping) and `WaitingRuns.test.tsx`.


## Field test S10: the step's working directory, and a stop when no test can run (2026-12-22)

Found by S10 on itsdangerous: CI ran `python -m pytest -q test_itsdangerous` with `working-directory: tests`. BuildFix ran it from the repository root, so pytest exited 4 ("file or directory not found") in the baseline and in all three attempts, although the model's patch was the right one. Each attempt was still generated and validated (30 minutes, about 370k tokens, free on NVIDIA). Fixed test-first:

1. **The check runs in the failing step's working directory** (bug 6). `ci_env.ci_workdir` finds it: step, then job, then workflow `defaults.run`. It is matched by the log's "Run …" line and kept only if it is a plain relative path to a real directory with no symlink on the way. It is stored on `SandboxRun.check_workdir` (migration `sandbox_service.0007`), sent in the claim as `workdir`, and re-checked by the runner (`parse_claim`) and the executor (`env_policy.check_workdir`, standard library only). Only the check runs there; install, probes and the re-run stay at `/work`, since pytest names tests from its rootdir (checked in the real image).
2. **Stop when the baseline couldn't run any test** (bug 7, `validate.check_could_not_run`). pytest exit 4 or 5 with no test results ends the run `unable_to_fix` before any patch, quoting pytest's last error line (redacted).

Tests: `test_ci_env.py` (working-directory lookup, defaults, multi-line `run:`, unsafe, missing, symlinked and ambiguous values, the strict check), `tests/runner/test_api.py` (claim parsing and refusal), `test_runner_api.py` (claim field), `test_executor.py` (check in `/work/tests`, everything else at `/work`, unsafe values refused before a container exists), `test_validation_workflow.py` (the directory reaches every run, inline and through the job API; early stop for exit 4 and 5; exit 4 after tests ran is still diagnosed), and a Docker test that runs `pytest -q sub` from `tests/` in the real image with the re-run. Backend 1796 passed, 29 skipped; Docker 24/24 under runsc.
