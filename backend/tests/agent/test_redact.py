"""Secrets must never reach the LLM, DB or logs (SPEC §4.3, §9)."""

import pytest

from apps.agent_service.redact import REDACTED, redact

# Fake credentials are assembled from parts so secret scanners (and GitHub push
# protection) don't flag the test file; the strings the redactor sees are unchanged.
SECRETS = [
    ("ghp_" + "a" * 36, "GitHub classic token"),
    ("ghs_" + "B1" * 18, "GitHub installation token"),
    ("github_pat_11ABCDEFG0_" + "x" * 40, "GitHub fine-grained PAT"),
    ("sk-proj-" + "Z9" * 24, "OpenAI project key"),
    ("sk-" + "q" * 40, "OpenAI key"),
    ("AKIA" + "IOSFODNN7EXAMPLE", "AWS access key id"),
    (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "JWT",
    ),
    ("xox" + "b-123456789012-1234567890123-" + "AbCdEfGhIjKlMnOpQrStUvWx", "Slack token"),
    ("glpat-" + "x1" * 10, "GitLab token (audit_2 M2)"),
    ("AIza" + "Sy" + "a1" * 16 + "b", "Google API key (audit_2 M2)"),
    ("hf_" + "Ab" * 17, "Hugging Face token (audit_2 M2)"),
    ("npm_" + "c3" * 18, "npm token (audit_2 M2)"),
    ("pypi-" + "AgEI" * 15, "PyPI token (audit_2 M2)"),
    ("sk_" + "live_" + "d4" * 12, "Stripe secret key (audit_2 M2)"),
]


@pytest.mark.parametrize(("secret", "label"), SECRETS)
def test_known_token_shapes_are_masked(secret: str, label: str) -> None:
    line = f"2024-05-01T10:00:00Z Using credential {secret} for upload"
    out = redact(line)
    assert secret not in out, label
    assert REDACTED in out
    assert out.startswith("2024-05-01T10:00:00Z Using credential")


def test_private_key_block_is_masked() -> None:
    marker = "RSA " + "PRIVATE KEY"  # split so secret scanners don't flag this fake key
    pem = f"-----BEGIN {marker}-----\nMIIEow\nIBAAKC\n-----END {marker}-----"
    out = redact(f"before\n{pem}\nafter")
    assert "MIIEow" not in out and "before" in out and "after" in out


@pytest.mark.parametrize(
    "line",
    [
        "DATABASE_PASSWORD=hunter2hunter2",
        "password: 'hunter2hunter2'",
        'api_key = "hunter2hunter2"',
        "AWS_SECRET_ACCESS_KEY=" + "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "Authorization: Bearer abcdef0123456789abcdef",
        "export TOKEN=abcdefghijklmnop1234",
    ],
)
def test_assignments_keep_the_key_but_hide_the_value(line: str) -> None:
    out = redact(line)
    assert "hunter2hunter2" not in out
    assert "wJalrXUtnFEMI" not in out
    assert "abcdef0123456789abcdef" not in out
    assert "abcdefghijklmnop1234" not in out
    assert REDACTED in out


def test_url_credentials_are_masked() -> None:
    out = redact("git clone https://x-access-token:ghs_secretsecretsecret@github.com/o/r.git")
    assert "secretsecretsecret" not in out
    assert "github.com/o/r.git" in out


def test_ordinary_ci_output_is_untouched() -> None:
    text = (
        "##[group]Run pytest -q\n"
        "E   ImportError: cannot import name 'parse' from 'app.utils' (src/app/utils.py)\n"
        "FAILED tests/test_app.py::test_parse - AssertionError: assert 2 == 3\n"
        "commit 3f2a9c1b7e4d5a6b8c9d0e1f2a3b4c5d6e7f8a9b\n"
        "##[error]Process completed with exit code 1."
    )
    assert redact(text) == text


def test_github_masked_values_stay_masked() -> None:
    assert redact("token is ***") == "token is ***"
