from .base import *

DEBUG = env.bool("DJANGO_DEBUG", default=True)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=["localhost", "127.0.0.1", "api"])

# The Next.js dev server (docker compose `frontend` service).
FRONTEND_URL = env.str("FRONTEND_URL", default="http://localhost:3000")
CSRF_TRUSTED_ORIGINS = env.list("DJANGO_CSRF_TRUSTED_ORIGINS", default=[FRONTEND_URL])

# The admin is handy locally; production keeps it off (base default).
ADMIN_ENABLED = env.bool("DJANGO_ADMIN_ENABLED", default=True)
