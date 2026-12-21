"""Fill in the local stack's generated secrets in .env (``make env``). Idempotent.

Only blank or placeholder values are filled, with fresh random values; existing values are
kept. Nothing is printed except key names. Local development only: production secrets live
in AWS Secrets Manager (PLAN Phase 6), never in a file like this.
"""

import secrets
import sys
from pathlib import Path

GENERATED = {
    "DJANGO_SECRET_KEY": lambda: secrets.token_urlsafe(50),
    "POSTGRES_PASSWORD": lambda: secrets.token_urlsafe(24),
    "REDIS_PASSWORD": lambda: secrets.token_urlsafe(24),
    "SANDBOX_DB_PASSWORD": lambda: secrets.token_urlsafe(24),
    "SANDBOX_WORKER_SECRET_KEY": lambda: secrets.token_urlsafe(50),
}
PLACEHOLDERS = {"", "change-me-dev-only", "change-me", "buildfix"}


def main(path: Path) -> None:
    lines = path.read_text().splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key in GENERATED and not line.lstrip().startswith("#"):
            seen.add(key)
            if value.strip() in PLACEHOLDERS:
                line = f"{key}={GENERATED[key]()}"
                print(f"generated {key}")  # noqa: T201 - key names only
        out.append(line)
    for key, make in GENERATED.items():
        if key not in seen:
            out.append(f"{key}={make()}")
            print(f"generated {key}")  # noqa: T201 - key names only
    path.write_text("\n".join(out) + "\n")
    path.chmod(0o600)


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else ".env"))
