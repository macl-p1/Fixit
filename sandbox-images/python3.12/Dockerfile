# BuildFix sandbox runner (SPEC §3.6). Runs untrusted repository code; holds no credentials.
# Containers from this image are started by the sandbox worker with: uid 10001, read-only
# root, cap_drop=ALL, no-new-privileges, CPU/memory/PID limits, size-capped tmpfs for
# /work, /deps and /tmp, a minimal environment, and no network while the check runs.
FROM python:3.12-slim AS build

# Common check tools, installed system-wide so repos without their own pins can still run.
RUN pip install --no-cache-dir pytest==8.3.3 ruff==0.8.4 flake8==7.1.1 mypy==1.13.0 \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin sandbox \
    && mkdir -p /work /deps \
    && chown sandbox:sandbox /work /deps
# BuildFix's control test (audit_2 H1), loaded with -p buildfix_canary in every pytest run.
COPY buildfix_canary.py /usr/local/lib/python3.12/site-packages/buildfix_canary.py

# Flatten into a fresh image so no environment variables are inherited from the base image
# (it sets GPG_KEY, PYTHON_SHA256, ...). The environment below is the whole environment.
FROM scratch
COPY --from=build / /
ENV PATH=/usr/local/bin:/usr/bin:/bin \
    LANG=C.UTF-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /work
CMD ["sleep", "infinity"]
