# Backend image: API, agent workers and sandbox workers share it; the command differs.
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /usr/local/bin/uv

# git: the agent dry-runs patches with `git apply --check` (no repo code is executed).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first for layer caching.
COPY pyproject.toml uv.lock ./
ARG UV_GROUPS="--no-dev"
RUN uv sync --frozen $UV_GROUPS

COPY . .

RUN useradd --uid 10001 --create-home app && chown -R app /app \
    && mkdir -p /workspaces && chown app /workspaces  # shared hand-off volume (Phase 3)
USER app

EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]
