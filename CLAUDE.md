# CLAUDE.md — BuildFix AI

BuildFix AI diagnoses failed GitHub Actions runs on Python repos, generates a patch, validates it in a Docker sandbox, and opens a PR for human review. Spec: [SPEC.md](SPEC.md). Plan and current phase: [PLAN.md](PLAN.md). Per-phase log: [docs.md](docs.md).

This is a **lean MVP**: build a working product first, no premature infrastructure (SPEC §8 lists what's postponed). Read SPEC §3.5–3.7, §4 and §9 before touching agent, sandbox, GitHub or webhook code.

## Repository layout

```
backend/                    Django project (uv-managed, Python 3.12)
  config/                   settings (base/dev/test/prod), urls, api_urls, celery app
  apps/
    core/                   health endpoint, pagination, smoke tasks
    accounts/               email-login User, auth API (csrf/register/login/logout/me)
    organizations/          Organization, OrganizationMember, scoping helpers (scoping.py, services.py)
    github_integration/     GitHubInstallation, WebhookDelivery; App client (client.py); install
                            flow + repo connect (services.py); webhook handling (webhooks.py)
    repositories/           Repository + API
    investigations/         Investigation, StatusChange, ProposedFix, AgentExecution,
                            status machine (status.py), API, dashboard
    pull_requests/          PullRequest + API
    llm_keys/               bring-your-own OpenAI keys (organization or individual): LLMKey (ciphertext
                            only), crypto.py (AES-256-GCM), services.py (check, store, resolve_for), API
    agent_service/          LangGraph agent (Phase 2): llm/, nodes/, prompts/, graph.py, state.py,
                            schemas.py, redact.py, log_parser.py, workspace.py, tools.py,
                            patching.py, pull_requests.py (PR from a validated fix), tasks.py,
                            management/commands/investigate_run.py
    sandbox_service/        Docker sandbox (Phase 3): executor.py (used by sandbox-runner), commands.py,
                            install.py, tasks.py, SandboxRun model; Phase 6.3 job API: leases.py,
                            runner_auth.py, runner_views.py (/api/internal/sandbox/, runner key only),
                            result_schema.py (posted results are untrusted: strict checks),
                            ci_env.py + env_policy.py (CI env pass-through to the test step),
                            handoff.py (archive storage: local signed URLs / S3 version-pinned),
                            archive_download.py (runner-side verified download, stdlib only)
  tests/                    pytest suite + factories.py
  sandbox_runner/           Phase 6.3 sandbox-runner for the sandbox host: no DB/Celery/app settings,
                            refuses app secrets in its env; wraps the unchanged DockerExecutor
sandbox-images/             runner image(s) for the sandbox (python3.12/) and the PyPI-only egress
                            proxy (egress-proxy/) that is the sandbox network's only way out
frontend/                   Next.js (Phase 5)
evals/fixtures/             seeded-failure repos + recorded CI logs for `make eval` (Phase 2)
infra/                      docker-compose.yml (dev); Phase 6: docker-compose.prod.yml (app host),
                            docker-compose.sandbox.yml (sandbox host), host/ (bootstrap), aws/ (CloudFormation)
.claude/skills/             vendored skills: TDD, systematic debugging, branch finishing, webapp testing
```

## Commands

From the repo root; `make help` lists everything. Needs Docker, make, and `uv` on PATH.

```bash
make up            # compose: postgres, redis, api, worker, beat, sandbox-runner (creates .env, .runner.env)
make up-gvisor     # same, but sandbox containers run under (and require) gVisor runsc; refuses if not registered
make down / logs / ps
make migrate       # migrate inside the api container
make shell         # Django shell in the api container
make test          # backend pytest (SQLite unless DATABASE_URL is set; no network)
make lint          # ruff check + format check + mypy --strict
make fmt           # ruff format + ruff check --fix
make openapi       # regenerate backend/openapi.yaml
make sandbox-image # build buildfix-sandbox:py3.12 and the egress proxy image
make runner-key    # (re)create the dev runner key in .runner.env if missing (`make up` does it)
make test-docker   # build the image, run the Docker containment tests (-m docker)
make test-docker-runsc  # the same tests with runner containers under gVisor (needs runsc registered)
make sandbox-host-check # ON the sandbox host, as root: containment suite (-m sandbox_host) + Docker tests under runsc
make lint-sh       # shellcheck the sandbox host scripts (infra/host/sandbox)
cd backend && uv run python -m sandbox_runner --check-config   # validate a runner environment
make eval          # agent vs evals/fixtures: dry run; ARGS="--yes [--sandbox]" = REAL OpenAI calls (ask first)
make investigate REPO=owner/name RUN=<run-id> ORG=<org-id>   # real failed run (needs App + key)
make fe-install / fe-types / fe-lint / fe-test / fe-build     # frontend, in a node:22-alpine container
```

Single test: `cd backend && uv run pytest tests/test_api.py -k dashboard`.

## Invariants (a change that weakens one is wrong even if tests pass)

1. **Repo code, tests and model-suggested commands run only in the sandbox.** Only `sandbox-runner` (`backend/sandbox_runner`, wrapping `apps/sandbox_service/executor.py`) talks to Docker; it pulls jobs from the internal job API, and there is no `sandbox` Celery queue. The Docker socket is root on its host: only `sandbox-runner` mounts it, never `api`, `worker` or `beat`, and the runner's environment holds only its runner key and sandbox limits (it refuses app secrets). Until the sandbox has a dedicated hardened host, run only trusted repos. The agent worker may extract tarballs and run `git apply` / `git apply --check` (argument list, no shell, timeout), and nothing else. Sandbox containers: fresh per run, uid 10001, read-only root, `cap_drop=ALL`, no-new-privileges, CPU/memory/PID limits, size-capped tmpfs, empty env (the test step alone also gets the failing workflow's plain `env:` values, filtered by `env_policy.check_env` on both sides; SPEC §3.6), no host mounts or socket, network removed before the check runs. During install the container is only on the `internal`, gateway-isolated sandbox network whose sole exit is the egress proxy (HTTPS CONNECT to PyPI, internal addresses refused; its address pinned via `extra_hosts`). The executor fails closed if the network isn't internal or gateway-isolated, the proxy isn't exactly one container on it or is unreachable, the network can't be proven gone from inside the container before the check, or a required runtime is missing. It never creates a network itself. Docker tests must pass under both `make test-docker` and `make test-docker-runsc`. On the sandbox host (`infra/host/sandbox/setup.sh`) runs also sit in `buildfix-sandbox.slice` (`SANDBOX_CGROUP_PARENT`) behind the host firewall (Docker bridges can't reach metadata, the host, private ranges or the VPC; it never ACCEPTs), and `make sandbox-host-check` there must pass. Results come back only through the job API: a lease-checked, strictly validated, re-redacted POST that sets `RESULT_FIELDS` and nothing else; the runner has no database access. Never relax these without an escape test and a SPEC update.
2. **Secrets stay out:** GitHub App key, installation tokens and LLM keys never go into prompts, logs, exceptions, agent state/checkpoints or sandbox containers. They never go into DB rows either, with one exception: a user-supplied OpenAI key (`apps/llm_keys`, SPEC §3.7a) is stored only as AES-256-GCM ciphertext bound to its organization or user (`BYOK_ENCRYPTION_KEY`), is never returned by any API, and is decrypted only in the agent worker for the run it pays for. A chosen key that fails fails the run; never fall back to another key.
3. **The model's tools are read-only** (list/read/search the workspace). It never gets tools that write files, run commands, or call GitHub. Code decides every action.
4. **Never merge, never push to an existing branch.** Only `buildfix/<investigation-id>-<short-sha>` branches.
5. **Every patch passes the patch rules (SPEC §3.5), `git apply --check`, and sandbox validation before a PR.** Validation for pytest checks is the test-failure diff (SPEC §3.6, `validation_policy.py`): only `passed` and `passed_with_preexisting_failures` open a PR. Never accept on exit codes or counts alone, never treat a missing report as an empty suite, and never map `passed_with_preexisting_failures` to `passed`. Every accepted status needs the claimed targets reproduced in a readable baseline; tests may not disappear; potentially flaky new failures are `inconclusive`; patches may not add pytest hooks, `pytest_plugins`, test-selection settings or code that touches pytest's or unittest's internals; the patched run's control test (`buildfix_canary`, in the sandbox image) must come out xfailed, or the run is `inconclusive`.
   Outbound HTTP goes through the allowlisted GitHub client, the OpenAI SDK (OpenAI, or the compatible APIs of OpenRouter and NVIDIA for keys of those providers), the S3 client in `sandbox_service/handoff.py` (archive hand-off) or the runner's `archive_download.py` (allowlisted origins, no redirects) only; downloads are size-capped and archives verified by SHA-256 before use.
6. **Logs and test output are redacted** before reaching the LLM, DB or app logs.
7. **Tenant isolation:** API querysets go through `OrgScopedMixin` / `scope_to_user`. Never fetch by a URL id without scoping.
8. **Status changes only via `apps/investigations/status.transition()`**, which validates the edge, persists a `StatusChange`, and enforces the 3-attempt limit. Every investigation ends in `completed`, `failed` or `unable_to_fix`.

9. **Who may run code in production** (Phase 6): in stage 6A only repositories the owner controls (installation-account allowlist, closed registration, private GitHub App), enforced in code. Repository code runs only on the dedicated sandbox host, which holds no GitHub/OpenAI/Django/database secrets (only its runner key) and returns results only through the job API; runner containers can't reach the host, instance metadata or internal networks. Invited users' repositories (6B) only after gate B in PLAN.md. Don't loosen these without the owner's sign-off.
   In code today: invite-only registration (`REGISTRATION_MODE`), the `GITHUB_ALLOWED_ACCOUNTS` allowlist, and the intake gate (`apps/investigations/intake.py`: pause switch, one active investigation per repository, daily per-org run cap) at every start and retry; installation tokens scoped to one repository and the needed permissions; patches limited to regular files.

## Deployment rules (Phase 6)
- Nothing is created, bought or changed on AWS, and no production GitHub App setting is touched, without the owner's explicit go-ahead in chat.
- Secrets live in AWS Secrets Manager / SSM Parameter Store (KMS) and are rendered per service on each host; the sandbox host gets none of the app secrets. Never bake secrets into images, Compose files, CloudFormation outputs or CI logs. CI reaches AWS only through OIDC.
- Infrastructure changes go through CloudFormation change sets in `infra/aws/`, reviewed before they run.
- Every deploy is reversible: images tagged by git SHA, an RDS snapshot before migrations, migrations that the previous release can run against (expand → contract), rollback to the previous tag.

## Conventions

- Python 3.12, Django 5.2, DRF. Type everything; `mypy --strict` passes (tests are exempt because factory_boy is untyped).
- ruff (line length 100). Business logic in `services.py` / plain functions; views stay thin.
- Celery tasks: idempotent, take IDs, `acks_late`.
- Migrations: one logical change each; never edit an applied migration.
- Config from env vars (`config/settings/`, `.env.example`). No secrets in git.
- No new dependency without saying why. No mocks for core functionality unless asked. External services (GitHub, OpenAI) are faked only in tests: unit tests, and the E2E journey's GitHub stub and scripted LLM. Those stand-ins are allowed only under `config.settings.e2e` and never in `dev` or `prod` code paths. Real-service checks are run by hand, with the owner's OK.

### LLM code (`apps/agent_service`, Phase 2)
- OpenAI via the official `openai` SDK, behind an `LLMClient` protocol: `OpenAIClient` (Responses API: OpenAI, OpenRouter) and `ChatCompletionsClient` (`llm/chat_client.py`, for NVIDIA's hosted API). Nodes never import `openai` directly. Model from `BUILDFIX_LLM_MODEL`; the key is chosen per run by `apps.llm_keys.services.resolve_for` (individual → organization → `OPENAI_API_KEY`).
- Structured output with Pydantic schemas. Check for incomplete or refused responses before reading them.
- Untrusted text (logs, files) goes in delimited blocks in the user message, never the system prompt.
- Record token usage on `AgentExecution`.

### Frontend (Phase 5)
- Next.js + TypeScript + Tailwind. API types generated from OpenAPI. Session cookie + `X-CSRFToken` on unsafe requests; no tokens in localStorage. Poll for status; no WebSockets.
- Markup follows the Claude Design wireframes; `src/app/design.css` is generated from them, don't edit it by hand. App-specific CSS goes in `globals.css`.
- Untrusted text (logs, diffs, model output) renders as plain text; external links only through `GitHubLink` (GitHub origin only).
- Per-second clocks live in leaf components (`components/Live.tsx`), never as page-level state.

## Testing

- Work test-first (`.claude/skills/test-driven-development`). Every change ships with tests; use `tests/factories.py`.
- Security-relevant code needs negative tests: tampered signatures, `../` paths, symlinks, skip markers, secrets in logs, cross-org access.
- Docker-dependent tests are marked `@pytest.mark.docker` (they need the sandbox image; CI builds it). Sandbox changes need an escape test: network, filesystem, privileges, env, PIDs, memory, timeout.

## Working in this repo

- **One phase at a time.** Explain the plan before starting a phase; build only that phase; tick PLAN.md.
- **At the end of each phase, add a docs.md entry:** what was built, what changed from the spec/plan, what's new (files, commands, settings, dependencies). Keep README setup/deploy steps current.
- If a decision contradicts SPEC.md, update SPEC.md in the same change.
- Commits are authored by the repo owner's git identity; don't add AI co-author trailers.
