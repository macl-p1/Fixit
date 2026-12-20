#!/usr/bin/env python3
# ruff: noqa: T201 - a command-line tool; it reports by printing
"""Forward GitHub webhooks from a smee.io channel to the local API (development only).

Usage: python3 scripts/smee_forward.py <smee-channel-url> [target-url]
       (or `make smee`, which reads SMEE_URL from .env)

smee.io relays each delivery as a server-sent event whose ``body`` is the parsed JSON, not the
original bytes. GitHub signs the original bytes, so the body is re-encoded the way
smee-client does (compact JSON, original key order, non-ASCII kept). GitHub's payloads are
compact JSON, so this reproduces them; if a delivery ever differs, the API rejects it with
401 rather than skipping the signature check. Standard library only.

Only the GitHub headers needed by the receiver are forwarded, and only to ``target``.
Anyone with the channel URL can read the deliveries: keep it out of git (it lives in .env).
"""

import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator
from typing import Any

DEFAULT_TARGET = "http://localhost:8000/api/webhooks/github/"
FORWARDED_HEADERS = ("x-github-event", "x-github-delivery", "x-hub-signature-256")


def encode_body(body: Any) -> bytes:
    """Re-create GitHub's compact JSON bytes (same as JavaScript's JSON.stringify)."""
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()


def events(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Parse server-sent events; yield each ``data:`` payload that is a webhook delivery."""
    data: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif line == "" and data:
            try:
                payload = json.loads("\n".join(data))
            except ValueError:
                payload = None
            data = []
            if isinstance(payload, dict) and payload.get("x-github-event") and "body" in payload:
                yield payload


def build_request(event: dict[str, Any], target: str) -> urllib.request.Request:
    headers = {"Content-Type": "application/json", "User-Agent": "buildfix-smee-forward"}
    for name in FORWARDED_HEADERS:
        if event.get(name):
            headers[name] = str(event[name])
    return urllib.request.Request(  # noqa: S310 - target is the fixed local API URL
        target, data=encode_body(event["body"]), headers=headers, method="POST"
    )


def forward(event: dict[str, Any], target: str) -> int:
    try:
        with urllib.request.urlopen(build_request(event, target), timeout=30) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def run(channel: str, target: str) -> None:
    delay = 1
    while True:
        try:
            request = urllib.request.Request(channel, headers={"Accept": "text/event-stream"})  # noqa: S310
            with urllib.request.urlopen(request, timeout=90) as stream:  # noqa: S310
                print(f"listening on the smee channel; forwarding to {target}", flush=True)
                delay = 1
                lines = (raw.decode("utf-8", errors="replace") for raw in stream)
                for event in events(lines):
                    status = forward(event, target)
                    name, delivery = event.get("x-github-event"), event.get("x-github-delivery")
                    print(f"{name} {delivery} -> {status}", flush=True)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            print(f"connection lost ({exc}); reconnecting in {delay}s", flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 30)


if __name__ == "__main__":
    if len(sys.argv) < 2 or not sys.argv[1].startswith("https://smee.io/"):
        sys.exit("usage: smee_forward.py https://smee.io/<channel> [target-url]")
    run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else DEFAULT_TARGET)
