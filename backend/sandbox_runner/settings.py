"""Settings for sandbox-runner (Phase 6.3 S4) on the sandbox host.

Deliberately standalone (it does not import base.py): no database, no cache, no Celery, no
app secrets. Only the executor's sandbox limits, from the environment. The runner refuses
to start if app credentials are present at all (config.py).
"""

import os
import secrets

SECRET_KEY = secrets.token_urlsafe(50)  # per process; nothing here is signed with it
DEBUG = False
INSTALLED_APPS: list[str] = []
DATABASES: dict[str, dict[str, str]] = {}
USE_TZ = True
LOGGING_CONFIG = None

_env = os.environ.get

SANDBOX_IMAGE = _env("SANDBOX_IMAGE", "buildfix-sandbox:py3.12")
SANDBOX_RUNTIME = _env("SANDBOX_RUNTIME", "runc")
SANDBOX_NETWORK = _env("SANDBOX_NETWORK", "buildfix-sandbox")
SANDBOX_PROXY = _env("SANDBOX_PROXY", "sandbox-proxy:3128")
SANDBOX_REQUIRED_RUNTIME = _env("SANDBOX_REQUIRED_RUNTIME", "")
SANDBOX_CGROUP_PARENT = _env("SANDBOX_CGROUP_PARENT", "")
SANDBOX_CPUS = float(_env("SANDBOX_CPUS", "2"))
SANDBOX_MEMORY = _env("SANDBOX_MEMORY", "2g")
SANDBOX_PIDS = int(_env("SANDBOX_PIDS", "256"))
SANDBOX_WORK_SIZE = _env("SANDBOX_WORK_SIZE", "1g")
SANDBOX_DEPS_SIZE = _env("SANDBOX_DEPS_SIZE", "2g")
SANDBOX_INSTALL_TIMEOUT = int(_env("SANDBOX_INSTALL_TIMEOUT", "240"))
SANDBOX_TEST_TIMEOUT = int(_env("SANDBOX_TEST_TIMEOUT", "180"))
