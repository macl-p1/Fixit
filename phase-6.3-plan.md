# Phase 6.3 plan: dedicated sandbox host with gVisor

Status: **plan for review**. Nothing here is implemented. Written 2026-12-21 against `main` @ `9838c1a` (security hardening).

**Goal.** Repository code (`setup.py`, `conftest.py`, tests, dependency builds) runs only on a dedicated host, under gVisor, holding none of: the database, Redis, GitHub App credentials, OpenAI key or Django secrets. Validation behaviour (baseline vs patched runs, test-failure diff, flaky re-run, `RESULT_FIELDS`) stays exactly as it is. Only *where* the executor runs and *how jobs and results travel* change.

---

## 0. Where we are today (inspected)

| Piece | Today | File |
|---|---|---|
| Executor | One fresh container per run: uid 10001, read-only root, `cap_drop=ALL`, no-new-privileges, CPU/mem/PID limits, tmpfs `/work` `/deps` `/tmp`, empty env, watchdog. Install on the `internal` network through the PyPI proxy, then `network disconnect`, then the check offline. Refuses to run without an internal network, a reachable proxy, or the required runtime. | `sandbox_service/executor.py` |
| Dispatch | Agent writes `inv-<id>-run-<n>/<kind>.tar` to a **shared Docker volume**, creates `SandboxRun` rows, sends Celery `sandbox.run_validation` on the `sandbox` queue (Redis). | `agent_service/nodes/validate.py`, `sandbox_service/tasks.py` |
| Results | The sandbox worker writes `RESULT_FIELDS` to `SandboxRun` with its own DB role, deletes the tar, then enqueues `agent.run_investigation` to resume the LangGraph interrupt. | `sandbox_service/services.py` |
| Flaky-check input | The sandbox worker reads the baseline's failing node IDs from the DB (`baseline_failures`) to decide what to re-run. | `services.py` |
| Placement | **Same host and Docker daemon as the app.** The sandbox worker has the Docker socket (root), Redis AUTH and a restricted DB role. Runtime `runc`. | `infra/docker-compose.yml` |

So the sandbox worker still needs the **database, Redis and a shared filesystem**. Those three are what 6.3 removes.

---

## 1. Target architecture

```
 App host (EC2, Compose)                                   Sandbox host (EC2, ASG of 1, Compose)
┌────────────────────────────────────────────┐            ┌──────────────────────────────────────────────┐
│ api (Django)  ◄── HTTPS via ALB ───────────┼── pull ────┤ sandbox-runner  (no DB, no Redis, no app      │
│   /api/internal/sandbox/{claim,heartbeat,  │  (outbound │   secrets; one API credential; Docker socket) │
│    result}  — runner credential + lease    │   only)    │      │ creates per-run containers             │
│ worker (agent, Celery/Redis)               │            │      ▼                                        │
│ beat, web                                  │            │ dockerd ── runtime runsc (gVisor, systrap)    │
│ secrets: DB, Redis, GitHub App, OpenAI     │            │  ├─ runner containers on `buildfix-sandbox`   │
└──────────────┬─────────────────────────────┘            │  │   (internal network, install phase only)   │
               │ presigned GET (10 min)                   │  └─ sandbox-proxy (CONNECT → PyPI:443 only)   │
               ▼                                          │ host firewall (DOCKER-USER), IMDSv2 hop 1     │
        S3 hand-off bucket (SSE-KMS, 1-day expiry) ◄──────┤ SG inbound: none · SSM only · no SSH          │
                                                           └──────────────────────────────────────────────┘
RDS / ElastiCache: reachable from the app host only (sandbox SG not allowed in)
```

**Recommended shape (simplest secure option):**
- **Pull, not push.** The sandbox host has *no inbound ports*. A small `sandbox-runner` process polls the app's internal job API over HTTPS, claims one run, executes it with the **unchanged executor**, and posts the result back.
- **The app stays the only writer.** It validates every result against the job it leased out, saves it (same `_save` / `RESULT_FIELDS`), deletes the hand-off object, and resumes the agent (same `run_investigation.delay`). The sandbox host gets no DB role and no Redis password. The restricted DB role from the hardening is retired.
- **Hand-off via S3 presigned URLs** minted by the app for each claim. The sandbox host has **no S3 IAM permissions** at all. In dev, the same interface serves the tar from the local volume through a signed, short-lived URL.
- **gVisor (`runsc`, systrap platform)** as the only runtime the runner will use (`SANDBOX_REQUIRED_RUNTIME=runsc`, already enforced).
- **An Auto Scaling group of exactly 1** from a launch template. The sandbox host is stateless, so a failed or compromised host is replaced, not repaired, and deploys are instance refreshes. This is not Kubernetes or ECS: it's one EC2 instance that AWS re-creates.

**Why not the alternatives**

| Option | Verdict |
|---|---|
| Keep Celery over ElastiCache (current D8 in PLAN) | The sandbox host would hold Redis AUTH: it could read every queued message, enqueue any `agent.*` task, or `FLUSHALL`. Scoping Celery's Redis keys with ACLs is fiddly and brittle. Rejected in favour of pull. |
| SQS + IAM role on the sandbox host | Sound, but more IAM and infrastructure, and hard to test locally (LocalStack). The pull API gives the same isolation with code we can test in pytest. |
| Push (app → sandbox host HTTP) | Needs an inbound port on the most exposed machine. Rejected. |
| ECS/Fargate, Kubernetes | Fargate can't run gVisor or a custom Docker daemon. Kubernetes isn't needed for one host. |
| Firecracker microVM per job | Stronger, but a bigger build. Stays Phase 7. |

---

## 2. Dispatch protocol (app ↔ sandbox host)

All endpoints are under `/api/internal/sandbox/`, outside the public OpenAPI schema. They use **runner authentication only** (no session, no CSRF), and the JSON is size-capped.

| Call | What happens |
|---|---|
| `POST claim` | In one transaction with `SELECT … FOR UPDATE SKIP LOCKED`, take the oldest `queued` run whose dependencies are met, then: set `running`, `leased_by`, `lease_expires_at = now+deadline`, `claim_count += 1`; mint a **single-use lease token** (store only its hash); mint a presigned GET URL for the archive (TTL 10 min). Returns `{run_id, lease, archive_url, archive_sha256, archive_size, check, install, known_failures, limits_version}`, or `204` if there is nothing to do. |
| `POST heartbeat` | `{run_id, lease}` extends the lease (the runner sends one every 60 s). A missing heartbeat lets the lease expire. |
| `POST result` | `{run_id, lease, result}`. Accepted once. It must match the leased run and an unexpired lease. Validated with a strict serializer, re-redacted, saved via the existing `_save`. Then the archive is deleted and the agent resumed. |

**Behaviour preserved exactly:**
- **Order:** a `patched` run is only handed out after the same attempt's `baseline` has finished (or there is none). This keeps today's "baseline first" ordering.
- **Flaky check:** `known_failures` is computed **app-side** at claim time with the existing `baseline_failures()` and sent with the job. The executor's re-run logic is unchanged.
- **Same results:** `check`, `install`, limits and the executor are the same code and the same image. The test-failure diff policy (`validation_policy.py`) never sees the transport.
- **Lease expiry (reaper):** the run returns to `queued` once (`claim_count` ≤ 2). After that it is `error: sandbox host lost`, which the agent already treats as an unusable run (`inconclusive`/retry, never a pass).

---

## 3. What moves, and how

| Data | Direction | Channel | Controls |
|---|---|---|---|
| Workspace tar (pristine/patched repo) | app → sandbox | S3 presigned GET (prod) / signed Django URL (dev) | SSE-KMS; key `inv-<id>/run-<n>/<attempt>-<kind>-<random>.tar`; 1-day lifecycle; URL TTL 10 min; **SHA-256 and size in the claim**, checked by the runner before extraction; existing `write_archive` (regular files only); size cap = existing 100 MB tarball cap. |
| Job spec (check, install, limits, known_failures) | app → sandbox | claim response (HTTPS) | Already allowlisted. The executor re-checks `is_allowed`, `is_allowed_install` and `safe_node_id` on the host (unchanged). |
| Result (phase, exit code, timed_out, output tail, JUnit summary, report_status, per-test results, re-run) | sandbox → app | `POST result` (HTTPS) | Strict schema; body ≤ 8 MB; output ≤ 20k chars (existing); ≤ 20k test entries; node IDs must pass `safe_node_id`; outcomes in the allowed enum; re-redacted on the app; stored only in `RESULT_FIELDS`. |
| Logs | sandbox → CloudWatch | CloudWatch agent | Runner logs contain job IDs, durations and decisions; **no output bodies** (output goes only in the result). Proxy allow/deny lines. 30-day retention. |
| Nothing else | — | — | The sandbox host never reads the DB, Redis, S3 lists or other runs. |

---

## 4. Network isolation and egress

Layers on the sandbox host, outermost first:

1. **Security group:** no inbound. Outbound 443 only (app ALB, S3, ECR, SSM, CloudWatch, PyPI through the proxy). The RDS and ElastiCache SGs do **not** admit the sandbox SG.
2. **Instance metadata:** IMDSv2 required, **hop limit 1** (containers can't get a token). A `DOCKER-USER` drop to `169.254.169.254` as well.
3. **Host firewall (`DOCKER-USER` chain, installed by bootstrap):** traffic from any Docker bridge to the VPC CIDR, RFC 1918, link-local, CGNAT and the host itself is dropped. The only exception is the runner network → proxy container on 3128.
4. **Runner network:** the existing `internal` Docker network (`buildfix-sandbox`). There is no route out; the only peer is `sandbox-proxy`.
5. **Egress proxy (existing, unchanged):** CONNECT-only to `pypi.org` / `files.pythonhosted.org`:443. It refuses internal addresses and connects to the validated IP. The proxy's own egress network is also covered by layer 3, so even a proxy bug can't reach the VPC.
6. **Check phase:** no network at all.
7. **Runner process** (`sandbox-runner`, host-side container): it needs HTTPS to the app, S3 and ECR. It sits on its own bridge, not the runner network.

**gVisor caveat to settle first (spike S0).** The executor disconnects the network from a *running* container before the check. gVisor's netstack may not support hot network changes, so Docker could report the network as detached while the sandbox keeps its interface. Two outcomes:
- **(a) Disconnect really works under runsc:** keep the current flow, and add an in-container proof that the network is gone (a socket to the proxy must fail) on top of Docker's view.
- **(b) It doesn't:** switch to a **two-container run**. Container 1 (internal network) installs into `/deps`, and its `/work` + `/deps` are exported as a tar. Container 2 (`network_mode=none`) imports them and runs the check and the re-run. The commands, limits, results and policy stay the same; only the executor's internals change. This is a decision for you if (b) happens (see D-6.3-4).

---

## 5. Authentication between hosts

**Recommended: a runner credential plus single-use leases over TLS.**
- **Runner credential:** a 256-bit random key per sandbox host, stored in **SSM Parameter Store (SecureString, KMS)**. The sandbox instance role may read only that one parameter. The app stores **only a hash** (a `SandboxRunnerKey` row: id, hash, created, last_used, revoked). Requests carry `Authorization: Bearer <key-id>.<secret>`; comparison is constant-time. Rotation: two keys active, new key, then revoke the old (runbook).
- **Lease token:** minted per claim and stored as a hash. `heartbeat` and `result` require both the runner credential **and** the run's lease. A result for a run you don't hold, a second result, or a result after expiry is rejected (`409`/`410`).
- **Transport:** HTTPS through the existing ALB (TLS 1.2+). WAF: a rate-limit rule on `/api/internal/sandbox/*`.
  - *Optional defence in depth:* allow those paths only from the sandbox host's Elastic IP (D-6.3-2).
- **What the credential can do:** claim queued runs, read their workspaces, and post their results. **It can't** read other API data, act as a user, reach the DB/Redis, or touch GitHub. Every internal endpoint ignores sessions.
- **Not chosen:** mTLS (certificate management for one host), HMAC request signing (replay is already covered by single-use leases and TLS), and SigV4 through API Gateway (extra service).

---

## 6. Keeping secrets off the sandbox host

| Secret / access | On the sandbox host? | How it's enforced |
|---|---|---|
| PostgreSQL credentials | **No** | No DB settings in the runner's environment; RDS SG excludes the sandbox SG; the runner runs Django-free (see S4) |
| Redis / Celery | **No** | The runner doesn't use Celery; ElastiCache SG excludes the sandbox SG |
| GitHub App key, installation tokens | **No** | Never rendered on this host; IAM can't read those secrets |
| OpenAI key | **No** | Same |
| Django `SECRET_KEY` | **No** | The runner isn't a Django process |
| S3 hand-off bucket | **No IAM access** | Only presigned URLs, per object, 10 min |
| Runner credential | Yes (its only secret) | One SSM parameter; can only claim/heartbeat/post results |
| Instance role | Yes | ECR pull (two repos), CloudWatch Logs put, SSM core, `ssm:GetParameter` on one ARN. **Nothing else.** |

**Automated checks** (acceptance):
- **Rendered environment:** a CI test that the runner's rendered env and Compose file contain only an allowlist of variable names. It fails on `DATABASE_URL`, `REDIS_URL`, `OPENAI*`, `GITHUB*` and `*SECRET_KEY*`.
- **On the real host:** a script that lists the env of every container, `docker inspect` mounts, the instance role's attached policies (`iam simulate-principal-policy` for `secretsmanager:GetSecretValue`, `rds-db:connect`, `s3:ListBucket` → all denied), and TCP to RDS/ElastiCache endpoints (must fail).

---

## 7. Resources, concurrency, cleanup, recovery

- **Per run (unchanged):** 2 vCPU, 2 GiB (no swap), 256 PIDs, tmpfs 1 GiB `/work` + 2 GiB `/deps` + 512 MiB `/tmp`, install 240 s, check 180 s, re-run ≤ 300 s, watchdog.
- **Host ceiling:** runner containers start with `--cgroup-parent=buildfix-sandbox.slice`, a systemd slice with `CPUQuota` and `MemoryMax`. The runner, proxy, dockerd and agents always keep headroom.
- **Concurrency:** **1** at first (matches today). The runner takes a `--concurrency N` flag, and the API only hands out N leases per runner key. Raise it only after measuring under gVisor.
- **gVisor overhead:** syscall-heavy suites run slower (expect 1.2–2× on file I/O). Measure in S0/S7 with the eval fixtures and the demo repo; adjust the timeouts by measurement, not by guess. A suite that breaks under gVisor shows up as `failed`/`inconclusive`, never a false pass, because the baseline runs under the same runtime.
- **Cleanup:**
  - Per run: the container is always removed (existing).
  - On runner start and every 10 min: a sweep removes containers labelled `buildfix.sandbox=1` older than the run deadline, and dangling volumes.
  - S3: object deleted on result, plus a 1-day lifecycle.
  - Docker images: `docker image prune` on a timer; root disk alarm at 80%.
- **Failure recovery:**

| Failure | Recovery |
|---|---|
| Runner crash mid-run | Compose `restart: unless-stopped`; startup sweep kills the orphan container; the lease expires and the run is re-queued once |
| Sandbox host dies / is replaced | ASG launches a new host from the template; leases expire; runs are re-queued once, then `error`; the existing reaper fails investigations with no progress for 30 min |
| App unreachable | Runner backs off (exponential, max 60 s); nothing is lost because the app owns the state |
| Result post fails | Runner retries with the same lease until the lease expires; the result is idempotent (accepted once) |
| Proxy down | Executor refuses to install (already fail-closed) → `setup` error → run unusable, no PR |
| Queue backlog | CloudWatch metric `sandbox_queue_age`; alarm > 15 min |

---

## 8. Deployment requirements and cost

**Sandbox host:**
- **Instance:** Ubuntu 24.04 LTS on x86_64 (D-6.3-3: `m7i.large` recommended over `t3.large`; burstable credits run out under sustained test load).
- **Docker Engine + Compose plugin** and **gVisor `runsc`** (pinned release, checksum-verified). `daemon.json` sets the runtime `"runsc": {"path": "/usr/local/bin/runsc", "runtimeArgs": ["--platform=systrap"]}` and keeps the default runtime `runc` for the proxy and runner. The executor asks for `runsc` explicitly, and `SANDBOX_REQUIRED_RUNTIME=runsc` refuses anything else.
- **Bootstrap (`infra/host/sandbox/`):** cloud-init plus an idempotent `setup.sh`.
  - Installs Docker, `runsc` and the CloudWatch agent; turns on unattended-upgrades; ensures the SSM agent.
  - Applies the `DOCKER-USER` rules (persisted), the systemd slice and the cleanup timer.
  - Pulls the runner, proxy and sandbox images from ECR **by digest**.
  - Renders the runner env from the SSM parameter.
- **CloudFormation (task 6.1) additions:**
  - **Compute:** launch template (IMDSv2 required, hop 1, encrypted gp3 30 GiB) and an ASG with min=max=1 across 2 AZs.
  - **Access:** SG with no inbound; an instance profile scoped as in §6; the SSM parameter.
  - **Storage:** S3 hand-off bucket (Block Public Access, SSE-KMS, 1-day lifecycle, deny non-TLS).
  - **Edge and alarms:** WAF rate rule for `/api/internal/sandbox/*`; alarms for queue age, runner heartbeat, disk and CPU.
- **App host:** a new boto3 storage backend for presigned URLs (boto3 is a new dependency, prod only; see D-6.3-5), the S3 bucket name, and an IAM permission for `PutObject/DeleteObject` on the hand-off prefix.

**Cost** (on-demand, us-east-1-like pricing, before free tier; verify in the AWS Pricing Calculator for your region):

| Item | Monthly (approx.) |
|---|---|
| `m7i.large` sandbox host (or `t3.large` ≈ $61) | ≈ $74 |
| gp3 30 GiB | ≈ $2.5 |
| Public IPv4 address | ≈ $3.6 |
| S3 hand-off (tiny, 1-day objects) + requests | < $1 |
| CloudWatch logs/metrics/alarms for the host | ≈ $3–8 |
| SSM parameter, KMS requests | < $1 |
| **Sandbox host total** | **≈ $85–90** (≈ $72–77 with `t3.large`) |

This is already inside the Phase 6 estimate ($170–220/month total), which included a `t3.large` sandbox host. No NAT gateway; no internal ALB (it would add ≈ $20).

---

## 9. Threat model and residual risks

**Assets:**
- other tenants' code and results;
- write access to installed repositories (GitHub App);
- the OpenAI key and spend;
- the DB and Redis;
- the AWS account;
- the integrity of what BuildFix proposes as a PR.

**Adversaries:**
- (A1) a malicious repository (tests, `conftest.py`, `setup.py`);
- (A2) a malicious PyPI package;
- (A3) an attacker who escapes the container or gVisor;
- (A4) an attacker with the runner credential;
- (A5) a network attacker;
- (A6) a malicious invited user.

| Threat | Mitigation | Residual |
|---|---|---|
| A1/A2 reach host, VPC, metadata, other services | gVisor, internal network, proxy, DOCKER-USER, IMDS hop 1, no secrets on host | — |
| A1/A2 exfiltrate during install | Only PyPI is reachable | Low-bandwidth channel in request paths to PyPI/Fastly; the repository's *own* code can leak this way |
| A3 escapes gVisor → root on sandbox host | No app secrets, no DB/Redis, no S3 IAM; ASG replacement; GuardDuty | Attacker holds the runner credential and Docker: can read **workspaces of jobs it claims** (other tenants' code passing through) and **forge their results** for as long as undetected |
| Forged results → bad patch proposed | App checks results against the lease and the schema; patch rules re-checked on the app; PRs never merged; human review | A forged "pass" on an attacker-chosen patch is possible after A3. The patch itself is still the model's, made from the repository and logs; the attacker can't inject arbitrary diffs through the result |
| A4 stolen runner credential | Hashed at rest, rotatable, scoped to the internal API, rate-limited; optional EIP allowlist | Same as A3 minus code execution; revoke the key to stop it |
| Replay or duplicate results | Single-use lease, accepted once, expiry | — |
| A5 MITM | TLS to the ALB; presigned URLs over HTTPS; archive SHA-256 check | — |
| A6 resource abuse | Existing caps (daily runs, one active per repo, pause switch), per-run limits, host slice | Queue delay for others at concurrency 1 |
| gVisor compatibility | Baseline under the same runtime; unusable runs never pass | Some suites can't be validated (`inconclusive`) |
| Sandbox host compromise is persistent | Stateless host; instance refresh on every deploy; GuardDuty findings → replace | Dwell time until detection |

**Gate B for the beta needs:** S0–S9 done, the containment suite green **on the real host under runsc**, and this residual-risk table accepted by you in writing.

---

## 10. Implementation steps

Legend: **[L]** testable locally (pytest / Compose on a dev machine), **[H]** needs the real sandbox host, **[L*]** local but needs `runsc` installed on the dev machine.

| # | Step | Acceptance criteria | Tests |
|---|---|---|---|
| S0 | **gVisor spike** [L*]: install `runsc` on the dev machine (a download, so it needs your approval) and run the existing Docker suite with `SANDBOX_RUNTIME=runsc`. | Answers: does `network disconnect` really cut the netstack? Does the internal network + proxy work? Are tmpfs, PID and memory limits enforced? Overhead on the demo repo and the eval fixtures. Written up in docs.md. | Existing 14 Docker tests under runsc, plus a new in-container "network really gone" probe |
| S1 ✅ 2026-12-21 | **Job API** [L]: models (`SandboxRunnerKey`; `SandboxRun` + `leased_by`, `lease_hash`, `lease_expires_at`, `claim_count`, `archive_sha256`), `claim/heartbeat/result` views, runner auth, `SKIP LOCKED` claim, baseline-before-patched ordering, app-side `known_failures`. | Two concurrent claims never get the same run (PostgreSQL); patched is never handed out before its baseline; the claim carries exactly today's job fields. | TDD: auth (missing/wrong/revoked key → 401), ordering, concurrency (two connections), session cookies ignored |
| S2 ✅ 2026-12-21 | **Result validation + resume** [L]: strict serializer, re-redaction, `_save`, archive delete, `run_investigation.delay`. | Forged (wrong run/lease), replayed, late, oversized, malformed and unsafe-node-ID results are rejected; a valid one resumes the agent exactly once. | TDD negative tests for each; the existing validation-workflow tests pass unchanged with a fake runner |
| S3 ✅ 2026-12-21 | **Storage interface** [L]: `HandoffStorage` with `LocalSignedStorage` (dev: Django view that serves a tar through a signed, expiring, single-object URL) and `S3Storage` (presigned GET, SSE-KMS PUT, delete). SHA-256 recorded on write. | Expired or tampered URLs → 403; path traversal impossible; S3 backend sends the right parameters. | TDD; S3 backend tested with a stubbed client (botocore Stubber, no network) |
| S4 ✅ 2026-12-21 | **sandbox-runner** [L]: a standalone process (no Django DB, no Celery) that wraps the **unchanged `DockerExecutor`**: poll → download + verify SHA-256 → run → heartbeat → post result; backoff; startup sweep; `--concurrency`. | Runs end to end against the dev API; no DB/Redis/OpenAI/GitHub env; kill mid-run → lease expiry → re-queue once → `error`. | Unit (fake API + fake Docker); Compose integration test |
| S5 ✅ 2026-12-21 | **Dev Compose cut-over** [L]: replace `sandbox-worker` with `sandbox-runner` (Docker socket, runner key only); retire the `sandbox` Celery queue and the restricted DB role; update SPEC/CLAUDE/docs. | Full local investigation (eval fixture) validates and opens a PR on the fake GitHub E2E; the env allowlist test passes. | Existing suites (backend, Docker, E2E) green; new "no secrets in runner env" test |
| S6 | **Two-container install/test split** [L] *(only if S0 says disconnect is unreliable)* | Same results as today on all Docker tests and eval fixtures; check phase has `network_mode=none`. | Docker suite + new "no interface in check phase" test |
| S7 ✅ 2026-12-21 (local half; the host run is in S9) | **Host bootstrap** [L*/H]: `infra/host/sandbox/setup.sh` (runsc, daemon.json, DOCKER-USER, slice, timers, CloudWatch), idempotent; a `make sandbox-host-check` containment suite (`pytest -m sandbox_host`). | Re-running setup changes nothing; firewall rules survive reboot. | Lint (shellcheck) [L]; containment suite [H] |
| S8 | **Infrastructure** [H] (after your go-ahead): CloudFormation for §8; WAF rule; alarms; runbook (key rotation, host replacement, incident). | Change set reviewed; stack creates and deletes cleanly; sandbox SG has no inbound; IAM simulation denies secrets/RDS/S3-list. | `cfn-lint` [L]; IAM simulation script [H] |
| S9 | **Acceptance on the real host** [H]. | Containment suite green under `runsc` (all existing escape tests plus IMDS, VPC, RDS, ElastiCache and the app host unreachable from runner containers; non-PyPI domains refused); env/IAM check shows no app secrets; a real investigation on `buildfix-demo` validates through S3 + the job API and opens a PR; forced host replacement mid-run recovers. | `pytest -m sandbox_host` on the host; E2E (with your OK, as before) |

**Locally testable vs real-host controls**

| Control | Where it's proven |
|---|---|
| Job API auth, leases, ordering, result validation, re-queue, storage signing, runner behaviour, env allowlist, executor fail-closed, proxy rules, internal-network blocking | **Local** (pytest, Compose, Docker) |
| gVisor behaviour (netstack, disconnect, limits, overhead) | **Local with runsc** (S0), re-confirmed on the host |
| IMDS hop limit, SGs (RDS/ElastiCache unreachable), IAM denials, DOCKER-USER against the real VPC, ALB/WAF rules, S3 SSE-KMS + lifecycle, ASG replacement, CloudWatch alarms | **Real host / AWS only** (S8–S9) |

---

## 11. Recommendation and decisions for you

**Recommendation:** pull-based job API over HTTPS (runner credential + single-use leases), S3 presigned hand-off, and the unchanged executor and validation policy on a stateless gVisor host (ASG of 1, no inbound, no app secrets, no DB/Redis). Start with the gVisor spike (S0), because its answer decides whether the executor needs the two-container split. Everything up to S7 is built and tested locally before any AWS spend.

| # | Decision | Recommendation |
|---|---|---|
| D-6.3-1 | **Dispatch model**: pull job API (recommended) vs Celery over ElastiCache with Redis ACLs (PLAN D8 today) vs SQS. This replaces D8's "results through the agent queue" with "results through the internal API". | Pull job API |
| D-6.3-2 | **Runner auth hardening**: credential + lease over TLS via the public ALB (recommended), optionally also an Elastic-IP allowlist in WAF for the internal paths (+≈$0, slightly more infrastructure) | Credential + lease; add the EIP allowlist if you want defence in depth |
| D-6.3-3 | **Sandbox instance**: `m7i.large` (steady CPU, ≈ $74/mo) vs `t3.large` (burstable, ≈ $61/mo) | `m7i.large` |
| D-6.3-4 | **If S0 shows network disconnect is unreliable under gVisor:** approve the two-container install/test split (same behaviour, executor internals change) | Approve conditionally |
| D-6.3-5 | **New dependency** `boto3` on the app (S3 presigned URLs, prod backend only) | Approve |
| D-6.3-6 | **Download gVisor `runsc`** (official release, pinned version + SHA-512) onto this dev machine for S0 | Approve |
| D-6.3-7 | **Retire** the `sandbox` Celery queue and the restricted `buildfix_sandbox` DB role once S5 lands | Approve |
| D-6.3-8 | **Concurrency** 1 at launch; raise only by measurement | 1 |

Out of scope here (unchanged): per-job microVMs, a Docker socket proxy and signed sandbox results (Phase 7); ECS/Kubernetes.
