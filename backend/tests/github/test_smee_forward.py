"""The dev-only smee.io forwarder (scripts/smee_forward.py) keeps webhook signatures valid."""

import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "smee_forward.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("smee_forward", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reencoded_body_matches_githubs_compact_json() -> None:
    smee = load()
    original = (
        '{"action":"completed","workflow_run":{"id":9,"name":"CI \u2013 tests","head_branch":"main",'
        '"conclusion":"failure","url":"https://api.github.com/x/y","draft":false,"x":null},'
        '"sender":{"login":"dév"}}'
    ).encode()
    assert smee.encode_body(json.loads(original)) == original
    secret = b"s3cret"
    sign = hmac.new(secret, original, hashlib.sha256).hexdigest()
    assert (
        hmac.new(secret, smee.encode_body(json.loads(original)), hashlib.sha256).hexdigest() == sign
    )


def test_events_yield_only_webhook_deliveries() -> None:
    smee = load()
    stream = [
        "id: 0\n",
        "event: ready\n",
        "data: {}\n",
        "\n",
        "id: 1\n",
        'data: {"x-github-event":"ping","x-github-delivery":"d1","body":{"zen":"hi"}}\n',
        "\n",
        "data: not json\n",
        "\n",
    ]
    assert [e["x-github-delivery"] for e in smee.events(stream)] == ["d1"]


def test_only_github_headers_are_forwarded_to_the_target() -> None:
    smee = load()
    event = {
        "x-github-event": "ping",
        "x-github-delivery": "d1",
        "x-hub-signature-256": "sha256=ab",
        "cookie": "session=steal-me",
        "x-forwarded-for": "1.2.3.4",
        "body": {"zen": "hi"},
    }
    request = smee.build_request(event, "http://localhost:8000/api/webhooks/github/")
    headers = {k.lower(): v for k, v in request.header_items()}
    assert request.full_url == "http://localhost:8000/api/webhooks/github/"
    assert headers["x-github-delivery"] == "d1" and headers["x-hub-signature-256"] == "sha256=ab"
    assert "cookie" not in headers and "x-forwarded-for" not in headers
    assert request.data == b'{"zen":"hi"}'
