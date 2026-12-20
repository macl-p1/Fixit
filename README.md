# BuildFix AI

Diagnoses failed GitHub Actions runs, generates a minimal fix, validates it in a Docker sandbox, and opens a pull request for human review.

- Product + engineering spec: [SPEC.md](SPEC.md)
- Build plan: [PLAN.md](PLAN.md)
- What was built in each phase: [docs.md](docs.md)
- Instructions for coding agents: [CLAUDE.md](CLAUDE.md)

## Quick start (development)

Requirements: Docker with Compose, [uv](https://docs.astral.sh/uv/), make.

```bash
cp .env.example .env      # fill in OPENAI_API_KEY when you reach Phase 2
make up                   # postgres, redis, api, agent-worker, sandbox-worker
make migrate
curl localhost:8000/api/v1/health/
```

Backend only, without Docker:

```bash
cd backend
uv sync
uv run pytest
```

See `make help` for all commands.
